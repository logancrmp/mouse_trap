"""Game detection by /proc polling (DOCUMENTATION.md §4, D9).

Measured at 3-4 ms per scan (~0.035% of a core), which is why this is a poll
and not a pidfd/cgroup watcher: the fancier design bought 0.035% of a core in
exchange for PID-reuse races and multi-fd bookkeeping.

Classification order:

1. Wine/Proton signature -- ``comm`` ends in ``.exe``, minus an exclusion list.
   An excluded ``comm`` is **terminal**: Wine infrastructure lives under
   ``steamapps/common/`` too, so letting rule 2 re-match it would defeat the
   exclusion entirely.
2. Path patterns against ``/proc/PID/exe``.
3. Explicit regexes against both ``comm`` and the exe path.

``comm`` is not truncated to 15 chars on this kernel, so name matching is more
reliable than the classic TASK_COMM_LEN caveat suggests.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

RULE_EXE_SUFFIX = "wine_exe_suffix"
RULE_PATH = "path_contains"
RULE_REGEX = "regex"
RULE_EXCLUDED = "excluded_comm"


@dataclass(frozen=True)
class Match:
    pid: int
    comm: str
    exe: str | None
    rule: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {"pid": self.pid, "comm": self.comm, "exe": self.exe,
                "rule": self.rule, "detail": self.detail}


@dataclass
class ScanResult:
    matches: list[Match] = field(default_factory=list)
    excluded: list[Match] = field(default_factory=list)
    scanned: int = 0
    unreadable: int = 0
    exe_reads: int = 0

    @property
    def game_detected(self) -> bool:
        return bool(self.matches)

    @property
    def names(self) -> list[str]:
        return [m.comm for m in self.matches]

    def to_dict(self) -> dict:
        return {
            "game_detected": self.game_detected,
            "matches": [m.to_dict() for m in self.matches],
            "excluded": [m.to_dict() for m in self.excluded],
            "scanned": self.scanned,
            "unreadable": self.unreadable,
            "exe_reads": self.exe_reads,
        }


class ProcessScanner:
    """Reads a /proc tree.  ``proc_root`` is injectable so classification is
    tested against a fake tree in a tmpdir (DOCUMENTATION.md §15)."""

    def __init__(self, games_config, proc_root: str = "/proc"):
        self.config = games_config
        self.proc_root = proc_root
        self._excluded = {name.lower() for name in games_config.exclude_comm}
        self._suffix = games_config.match_exe_suffix.lower()
        self._paths = [p for p in games_config.match_path_contains if p]
        self._regexes = []
        for pattern in games_config.match_regex:
            try:
                self._regexes.append(re.compile(pattern))
            except re.error:  # pragma: no cover - config layer pre-validates
                continue

    # -- /proc access (thin, replaceable) -----------------------------------

    def _pids(self) -> list[int]:
        try:
            entries = os.listdir(self.proc_root)
        except OSError:
            return []
        pids = []
        for entry in entries:
            if entry.isdigit():
                pids.append(int(entry))
        pids.sort()
        return pids

    def _read_comm(self, pid: int) -> str | None:
        try:
            with open(f"{self.proc_root}/{pid}/comm", "r",
                      encoding="utf-8", errors="replace") as handle:
                return handle.read().strip()
        except OSError:
            return None

    def _read_exe(self, pid: int) -> str | None:
        try:
            return os.readlink(f"{self.proc_root}/{pid}/exe")
        except OSError:
            return None

    # -- classification -----------------------------------------------------

    def classify(self, pid: int, comm: str, exe_reader=None) -> Match | None:
        """Classify one process.  ``exe_reader`` is called at most once and
        only if ``comm`` did not already settle the matter (DOCUMENTATION.md §4)."""
        lowered = comm.lower()
        if self._suffix and lowered.endswith(self._suffix):
            if lowered in self._excluded:
                return Match(pid, comm, None, RULE_EXCLUDED, comm)
            return Match(pid, comm, None, RULE_EXE_SUFFIX, self._suffix)
        if lowered in self._excluded:
            return Match(pid, comm, None, RULE_EXCLUDED, comm)

        for regex in self._regexes:
            if regex.search(comm):
                return Match(pid, comm, None, RULE_REGEX, regex.pattern)

        if exe_reader is None:
            return None
        exe = exe_reader(pid)
        if not exe:
            return None
        for needle in self._paths:
            if needle in exe:
                return Match(pid, comm, exe, RULE_PATH, needle)
        for regex in self._regexes:
            if regex.search(exe):
                return Match(pid, comm, exe, RULE_REGEX, regex.pattern)
        return None

    def scan(self) -> ScanResult:
        """One full pass.  A PID vanishing mid-scan is normal, not an error."""
        result = ScanResult()
        if not self.config.enabled:
            return result
        counter = {"n": 0}

        def exe_reader(pid: int) -> str | None:
            counter["n"] += 1
            return self._read_exe(pid)

        for pid in self._pids():
            comm = self._read_comm(pid)
            if comm is None:
                result.unreadable += 1
                continue
            result.scanned += 1
            match = self.classify(pid, comm, exe_reader)
            if match is None:
                continue
            if match.rule == RULE_EXCLUDED:
                result.excluded.append(match)
            else:
                result.matches.append(match)
        result.exe_reads = counter["n"]
        return result


class FakeProcessScanner:
    """Returns scripted ScanResults; lets daemon tests drive transitions."""

    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = 0
        self.last = ScanResult()

    def scan(self) -> ScanResult:
        self.calls += 1
        if self.results:
            self.last = self.results.pop(0)
        return self.last
