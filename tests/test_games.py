"""Game classification against a fake /proc tree (DOCUMENTATION.md §4, §15)."""

from __future__ import annotations

import os

import pytest

from mouse_trap import games
from mouse_trap.config import GamesConfig


def make_proc(tmp_path, processes):
    """Build a fake /proc.  ``processes`` maps pid -> (comm, exe|None)."""
    root = tmp_path / "proc"
    root.mkdir(exist_ok=True)
    for pid, (comm, exe) in processes.items():
        entry = root / str(pid)
        entry.mkdir()
        (entry / "comm").write_text(comm + "\n")
        if exe is not None:
            target = tmp_path / "bin" / str(pid)
            target.parent.mkdir(exist_ok=True)
            target.write_text("")
            link = entry / "exe"
            os.symlink(exe, link)
    # non-numeric entries must be ignored
    (root / "self").mkdir(exist_ok=True)
    (root / "meminfo").write_text("")
    return str(root)


def scanner(tmp_path, processes, **overrides):
    config = GamesConfig(**overrides) if overrides else GamesConfig()
    return games.ProcessScanner(config, proc_root=make_proc(tmp_path, processes))


def test_empty_proc(tmp_path):
    result = scanner(tmp_path, {}).scan()
    assert result.game_detected is False
    assert result.scanned == 0
    assert result.to_dict()["matches"] == []


def test_missing_proc_root():
    result = games.ProcessScanner(GamesConfig(), proc_root="/nonexistent").scan()
    assert result.scanned == 0
    assert result.game_detected is False


def test_wine_exe_suffix_matches(tmp_path):
    result = scanner(tmp_path, {100: ("Wow.exe", None)}).scan()
    assert result.game_detected is True
    assert result.matches[0].rule == games.RULE_EXE_SUFFIX
    assert result.names == ["Wow.exe"]


def test_exclusion_list_blocks_wine_infrastructure(tmp_path):
    result = scanner(tmp_path, {
        101: ("explorer.exe", None),
        102: ("services.exe", None),
        103: ("wineserver", None),
    }).scan()
    assert result.game_detected is False
    assert len(result.excluded) == 3
    assert all(m.rule == games.RULE_EXCLUDED for m in result.excluded)


def test_exclusion_is_terminal_even_under_a_matching_path(tmp_path):
    """Wine infrastructure lives under steamapps/common/ too; letting rule 2
    re-match it would defeat the exclusion entirely."""
    result = scanner(tmp_path, {
        104: ("explorer.exe", "/games/steamapps/common/Game/explorer.exe"),
    }).scan()
    assert result.game_detected is False
    assert result.exe_reads == 0      # and it costs no readlink


def test_exclusion_is_case_insensitive(tmp_path):
    result = scanner(tmp_path, {105: ("Explorer.EXE", None)}).scan()
    assert result.game_detected is False


def test_path_rule_matches(tmp_path):
    result = scanner(tmp_path, {
        200: ("hl2_linux", "/home/x/.steam/steamapps/common/HL2/hl2_linux"),
    }).scan()
    assert result.matches[0].rule == games.RULE_PATH
    assert result.matches[0].detail == "steamapps/common/"
    assert result.exe_reads == 1


def test_lutris_path_rule(tmp_path):
    result = scanner(tmp_path, {201: ("runner", "/opt/lutris/bin/runner")}).scan()
    assert result.matches[0].rule == games.RULE_PATH


def test_regex_rule_on_comm(tmp_path):
    result = scanner(tmp_path, {300: ("factorio", None)},
                     match_regex=("^factorio$",)).scan()
    assert result.matches[0].rule == games.RULE_REGEX
    assert result.exe_reads == 0      # comm settled it, no readlink needed


def test_regex_rule_on_exe_path(tmp_path):
    result = scanner(tmp_path, {301: ("launcher", "/opt/MyGame/bin/launcher")},
                     match_regex=("MyGame",)).scan()
    assert result.matches[0].rule == games.RULE_REGEX
    assert result.matches[0].exe.endswith("launcher")


def test_rule_precedence_suffix_beats_path(tmp_path):
    result = scanner(tmp_path, {
        400: ("Game.exe", "/x/steamapps/common/Game/Game.exe"),
    }).scan()
    assert result.matches[0].rule == games.RULE_EXE_SUFFIX
    assert result.exe_reads == 0


def test_no_match_reads_exe_exactly_once(tmp_path):
    result = scanner(tmp_path, {
        500: ("bash", "/usr/bin/bash"),
        501: ("python3", "/usr/bin/python3"),
    }).scan()
    assert result.game_detected is False
    assert result.exe_reads == 2
    assert result.scanned == 2


def test_unreadable_comm_is_counted_not_fatal(tmp_path):
    root = make_proc(tmp_path, {600: ("ok", None)})
    os.mkdir(os.path.join(root, "601"))       # a pid with no comm file
    result = games.ProcessScanner(GamesConfig(), proc_root=root).scan()
    assert result.scanned == 1
    assert result.unreadable == 1


def test_unreadable_exe_link_is_tolerated(tmp_path):
    result = scanner(tmp_path, {700: ("someproc", None)}).scan()
    assert result.game_detected is False
    assert result.exe_reads == 1


def test_comm_whitespace_is_stripped(tmp_path):
    scan = scanner(tmp_path, {800: ("  Wow.exe  ", None)})
    assert scan.scan().game_detected is True


def test_disabled_games_config_short_circuits(tmp_path):
    result = scanner(tmp_path, {900: ("Wow.exe", None)}, enabled=False).scan()
    assert result.game_detected is False
    assert result.scanned == 0


def test_classify_without_exe_reader_returns_none(tmp_path):
    scan = scanner(tmp_path, {})
    assert scan.classify(1, "bash", exe_reader=None) is None


def test_classify_with_empty_exe(tmp_path):
    scan = scanner(tmp_path, {})
    assert scan.classify(1, "bash", exe_reader=lambda pid: None) is None
    assert scan.classify(1, "bash", exe_reader=lambda pid: "") is None


def test_classify_with_empty_suffix_config(tmp_path):
    """An empty match_exe_suffix disables rule 1 without disabling the rest."""
    scan = games.ProcessScanner(GamesConfig(match_exe_suffix="",
                                            match_path_contains=("/games/",)),
                                proc_root=make_proc(tmp_path, {}))
    assert scan.classify(1, "Wow.exe", exe_reader=lambda pid: None) is None
    match = scan.classify(2, "x", exe_reader=lambda pid: "/games/x")
    assert match.rule == games.RULE_PATH


def test_pid_vanishing_mid_scan(tmp_path, monkeypatch):
    scan = scanner(tmp_path, {1000: ("Wow.exe", None), 1001: ("bash", None)})
    real_open = open

    def flaky_open(path, *args, **kwargs):
        if path.endswith("/1000/comm"):
            raise FileNotFoundError(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", flaky_open)
    result = scan.scan()
    assert result.unreadable == 1
    assert result.scanned == 1
    assert result.game_detected is False


def test_permission_denied_on_comm(tmp_path, monkeypatch):
    scan = scanner(tmp_path, {1100: ("x", None)})
    monkeypatch.setattr("builtins.open",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError()))
    result = scan.scan()
    assert result.unreadable == 1


def test_readlink_permission_denied(tmp_path, monkeypatch):
    scan = scanner(tmp_path, {1200: ("x", "/usr/bin/x")})
    monkeypatch.setattr(games.os, "readlink",
                        lambda *a: (_ for _ in ()).throw(PermissionError()))
    assert scan.scan().game_detected is False


def test_scan_result_to_dict_shape(tmp_path):
    result = scanner(tmp_path, {1300: ("Wow.exe", None),
                                1301: ("explorer.exe", None)}).scan()
    payload = result.to_dict()
    assert payload["game_detected"] is True
    assert payload["matches"][0]["comm"] == "Wow.exe"
    assert payload["excluded"][0]["comm"] == "explorer.exe"
    assert set(payload) == {"game_detected", "matches", "excluded", "scanned",
                            "unreadable", "exe_reads"}


def test_pids_are_sorted(tmp_path):
    scan = scanner(tmp_path, {30: ("a", None), 4: ("b", None), 100: ("c", None)})
    assert scan._pids() == [4, 30, 100]


def test_invalid_regex_in_scanner_is_skipped(tmp_path):
    """The config layer normally filters these; the scanner is belt-and-braces."""
    config = GamesConfig(match_regex=("[unclosed",))
    scan = games.ProcessScanner(config, proc_root=make_proc(tmp_path, {}))
    assert scan._regexes == []


def test_fake_scanner_scripts_transitions():
    detected = games.ScanResult(matches=[games.Match(1, "Wow.exe", None,
                                                     games.RULE_EXE_SUFFIX)])
    fake = games.FakeProcessScanner([games.ScanResult(), detected])
    assert fake.scan().game_detected is False
    assert fake.scan().game_detected is True
    assert fake.scan().game_detected is True   # last result repeats
    assert fake.calls == 3


@pytest.mark.parametrize("comm", ["a.exe", "A.EXE", "long_process_name_over_15.exe"])
def test_untruncated_comm_names_match(tmp_path, comm):
    assert scanner(tmp_path, {2000: (comm, None)}).scan().game_detected is True


def test_regex_that_matches_neither_comm_nor_exe(tmp_path):
    result = scanner(tmp_path, {3000: ("worker", "/usr/bin/worker")},
                     match_regex=("nevermatches",)).scan()
    assert result.game_detected is False
    assert result.exe_reads == 1
