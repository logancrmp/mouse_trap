"""Histogram bucketing, percentiles, persistence, merge (DOCUMENTATION.md §15)."""

from __future__ import annotations

import json
import random

import pytest

from mouse_trap import histogram as hg
from mouse_trap.evdev import Report


# -- bucketing --------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (0, 0), (1, 1), (2, 2), (3, 2), (4, 3), (7, 3), (8, 4),
    (32767, 15), (32768, 16), (65535, 16), (65536, 17), (10 ** 9, 17),
])
def test_magnitude_bucket_boundaries(value, expected):
    assert hg.magnitude_bucket(value) == expected


def test_magnitude_bucket_uses_absolute_value():
    for value in (1, 5, 40000, 999999):
        assert hg.magnitude_bucket(-value) == hg.magnitude_bucket(value)


def test_magnitude_bucket_is_monotonic():
    """Property: bucket assignment never decreases as the value grows."""
    previous = 0
    for value in range(0, 70000, 7):
        current = hg.magnitude_bucket(value)
        assert current >= previous
        previous = current


def test_magnitude_bucket_range_round_trips():
    for index in range(hg.MAGNITUDE_BUCKETS):
        lo, hi = hg.magnitude_bucket_range(index)
        assert hg.magnitude_bucket(lo) == index
        if hi is not None:
            assert hg.magnitude_bucket(hi) == index


def test_magnitude_bucket_range_edges():
    assert hg.magnitude_bucket_range(0) == (0, 0)
    assert hg.magnitude_bucket_range(-3) == (0, 0)
    assert hg.magnitude_bucket_range(hg.MAGNITUDE_BUCKETS - 1) == (65536, None)
    assert len(hg.MAGNITUDE_LABELS) == hg.MAGNITUDE_BUCKETS


@pytest.mark.parametrize("micros,expected", [
    (-5, 0), (0, 0), (124, 0), (125, 1), (249, 1), (250, 2), (999, 3),
    (1000, 4), (63999, 9), (64000, 10), (10 ** 9, 10),
])
def test_gap_bucket_boundaries(micros, expected):
    assert hg.gap_bucket(micros) == expected


def test_gap_labels_match_bucket_count():
    assert len(hg.GAP_LABELS) == hg.GAP_BUCKETS == len(hg.GAP_EDGES)


# -- accumulation -----------------------------------------------------------

def test_add_report_updates_every_accumulator():
    hist = hg.Histogram()
    hist.add_report(3, -4, gap_us=1000)
    assert hist.reports == 1
    assert hist.dx[hg.magnitude_bucket(3)] == 1
    assert hist.dy[hg.magnitude_bucket(4)] == 1
    assert hist.displacement[hg.magnitude_bucket(5)] == 1
    assert hist.gap_us[hg.gap_bucket(1000)] == 1
    assert (hist.max_abs_dx, hist.max_abs_dy) == (3, 4)
    assert hist.max_displacement == 5
    assert hist.max_gap_us == 1000


def test_add_report_without_gap_leaves_gap_histogram_empty():
    hist = hg.Histogram()
    hist.add_report(1, 1)
    assert sum(hist.gap_us) == 0
    assert hist.max_gap_us == 0


def test_add_reports_batch_matches_add_report_one_by_one():
    reports = [Report(1_000_000 + i * 1000, dx, dy)
               for i, (dx, dy) in enumerate([(1, 1), (-9000, 3), (0, 0), (5, 12)])]
    batched = hg.Histogram()
    last = batched.add_reports(reports)
    assert last == reports[-1].micros

    singly = hg.Histogram()
    previous = None
    for report in reports:
        gap = None if previous is None else report.micros - previous
        singly.add_report(report.dx, report.dy, gap)
        previous = report.micros

    assert batched.to_dict() == singly.to_dict()


def test_add_reports_carries_last_micros_between_batches():
    hist = hg.Histogram()
    last = hist.add_reports([Report(1000, 1, 0)])
    hist.add_reports([Report(3000, 1, 0)], last)
    assert sum(hist.gap_us) == 1
    assert hist.max_gap_us == 2000


def test_add_reports_empty_batch_is_a_no_op():
    hist = hg.Histogram()
    assert hist.add_reports([], 42) == 42
    assert hist.reports == 0


def test_add_reports_clamps_negative_gaps():
    """A CLOCK_REALTIME step backwards must not produce a negative bucket."""
    hist = hg.Histogram()
    last = hist.add_reports([Report(5_000_000, 1, 1)])
    hist.add_reports([Report(1_000_000, 1, 1)], last)
    assert hist.gap_us[0] == 1


def test_add_drain():
    hist = hg.Histogram()
    hist.add_drain(events=40, wake_to_drain_us=9000)
    assert hist.drains == 1
    assert hist.events_per_drain[hg.magnitude_bucket(40)] == 1
    assert hist.wake_to_drain_us[hg.magnitude_bucket(9000)] == 1
    assert hist.max_events_per_drain == 40
    assert hist.max_wake_to_drain_us == 9000


def test_add_drain_without_a_wake_time_records_only_the_event_count():
    """A drain not triggered by a poll wakeup has no meaningful delay, so it
    must not pollute the stall histogram with a fabricated one."""
    hist = hg.Histogram()
    hist.add_drain(events=12)
    assert hist.drains == 1
    assert hist.events_per_drain[hg.magnitude_bucket(12)] == 1
    assert sum(hist.wake_to_drain_us) == 0
    assert hist.max_wake_to_drain_us == 0


def test_note_syn_dropped():
    hist = hg.Histogram()
    hist.note_syn_dropped()
    hist.note_syn_dropped(3)
    assert hist.syn_dropped == 4


# -- percentiles ------------------------------------------------------------

def test_percentile_of_empty_histogram_is_none():
    hist = hg.Histogram()
    assert hist.percentile("dx", 50) is None
    assert hg.percentile_from_counts([0, 0, 0], 99) is None


def test_percentile_picks_the_containing_bucket():
    hist = hg.Histogram()
    for _ in range(999):
        hist.add_report(1, 1, gap_us=1000)
    hist.add_report(20000, 20000, gap_us=70000)
    assert hist.percentile("dx", 50) == 1
    assert hist.percentile("dx", 99.9) == 1
    assert hist.percentile("dx", 100) == 20000      # the exact max, not 32767
    assert hist.percentile("gap_us", 50) == 1999
    assert hist.percentile("gap_us", 100) == 64000


def test_percentile_clamps_out_of_range_percentages():
    counts = [5, 5]
    assert hg.percentile_from_counts(counts, -10) == 0
    assert hg.percentile_from_counts(counts, 500) == 1


def test_percentile_overflow_bucket_returns_lower_bound():
    counts = [0] * hg.MAGNITUDE_BUCKETS
    counts[-1] = 3
    assert hg.percentile_from_counts(counts, 50) == 65536


def test_total():
    hist = hg.Histogram()
    hist.add_report(1, 1)
    hist.add_report(2, 2)
    assert hist.total("dx") == 2


# -- persistence and merge --------------------------------------------------

def test_save_and_load_round_trip(tmp_path):
    hist = hg.Histogram()
    hist.add_report(9, 9, gap_us=1200)
    hist.add_drain(10, 500)
    hist.note_syn_dropped()
    path = str(tmp_path / "sub" / "histogram.json")
    hist.save(path, now=1234.5)
    loaded = hg.Histogram.load(path)
    assert loaded.to_dict() == hist.to_dict()
    assert loaded.started_realtime == 1234.5
    assert loaded.updated_realtime == 1234.5


def test_save_is_atomic_and_leaves_no_temp_files(tmp_path):
    path = str(tmp_path / "histogram.json")
    hist = hg.Histogram()
    hist.save(path, now=1.0)
    hist.add_report(1, 1)
    hist.save(path, now=2.0)
    names = [p.name for p in tmp_path.iterdir()]
    assert names == ["histogram.json"]
    assert hg.Histogram.load(path).updated_realtime == 2.0


def test_save_keeps_original_start_time(tmp_path):
    path = str(tmp_path / "histogram.json")
    hist = hg.Histogram()
    hist.save(path, now=100.0)
    hist.save(path, now=200.0)
    assert hg.Histogram.load(path).started_realtime == 100.0


def test_save_cleans_up_on_failure(tmp_path, monkeypatch):
    path = str(tmp_path / "histogram.json")

    def boom(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(hg.os, "replace", boom)
    with pytest.raises(OSError):
        hg.Histogram().save(path)
    assert list(tmp_path.iterdir()) == []


def test_load_missing_file_returns_empty():
    assert hg.Histogram.load("/nonexistent/histogram.json").reports == 0


def test_load_discards_a_histogram_from_an_older_version(tmp_path):
    """Accumulators have changed meaning between versions; merging them would
    be worse than starting over."""
    path = tmp_path / "histogram.json"
    stale = hg.Histogram()
    stale.add_report(5, 5)
    payload = stale.to_dict()
    payload["version"] = hg.Histogram.VERSION - 1
    path.write_text(json.dumps(payload))
    assert hg.Histogram.load(str(path)).reports == 0


def test_load_accepts_the_current_version(tmp_path):
    path = tmp_path / "histogram.json"
    hist = hg.Histogram()
    hist.add_report(5, 5)
    hist.save(str(path))
    assert hg.Histogram.load(str(path)).reports == 1


def test_load_corrupt_json_returns_empty(tmp_path):
    path = tmp_path / "histogram.json"
    path.write_text("{not json")
    assert hg.Histogram.load(str(path)).reports == 0


def test_load_non_object_json_returns_empty(tmp_path):
    path = tmp_path / "histogram.json"
    path.write_text("[1, 2, 3]")
    assert hg.Histogram.load(str(path)).reports == 0


def test_from_dict_tolerates_garbage():
    hist = hg.Histogram.from_dict({
        "dx": "not a list",
        "dy": [1, 2],                       # short list
        "displacement": [None, "x", -5, 4],  # bad members
        "gap_us": list(range(100)),          # long list
        "reports": "many",
        "drains": -3,
        "max_abs_dx": True,
        "started_realtime": "soon",
        "updated_realtime": 5,
    })
    assert hist.dx == [0] * hg.MAGNITUDE_BUCKETS
    assert hist.dy[:3] == [1, 2, 0]
    assert hist.displacement[:4] == [0, 0, 0, 4]
    assert len(hist.gap_us) == hg.GAP_BUCKETS
    assert hist.reports == 0
    assert hist.drains == 0
    assert hist.max_abs_dx == 0
    assert hist.started_realtime is None
    assert hist.updated_realtime == 5.0


def test_merge_adds_counts_and_takes_extremes():
    first = hg.Histogram()
    first.add_report(1, 1, gap_us=100)
    first.add_drain(5, 50)
    first.note_syn_dropped()
    first.started_realtime, first.updated_realtime = 10.0, 20.0

    second = hg.Histogram()
    second.add_report(5000, 6000, gap_us=90000)
    second.add_drain(120, 40000)
    second.started_realtime, second.updated_realtime = 5.0, 30.0

    first.merge(second)
    assert first.reports == 2
    assert first.drains == 2
    assert first.syn_dropped == 1
    assert first.max_abs_dx == 5000
    assert first.max_abs_dy == 6000
    assert first.max_gap_us == 90000
    assert first.max_events_per_drain == 120
    assert first.max_wake_to_drain_us == 40000
    assert first.started_realtime == 5.0
    assert first.updated_realtime == 30.0
    assert sum(first.dx) == 2


def test_merge_with_empty_timestamps():
    first, second = hg.Histogram(), hg.Histogram()
    first.merge(second)
    assert first.started_realtime is None and first.updated_realtime is None


def test_merge_survives_a_restart_cycle(tmp_path):
    path = str(tmp_path / "histogram.json")
    first = hg.Histogram()
    for _ in range(10):
        first.add_report(2, 2)
    first.save(path, now=1.0)

    second = hg.Histogram()
    second.add_report(3, 3)
    second.merge(hg.Histogram.load(path))
    assert second.reports == 11


def test_to_dict_is_json_serialisable():
    payload = json.dumps(hg.Histogram().to_dict())
    assert json.loads(payload)["version"] == hg.Histogram.VERSION


# -- recommendations --------------------------------------------------------

def test_recommend_thresholds_without_data():
    rec = hg.recommend_thresholds(hg.Histogram())
    assert rec["sufficient_data"] is False
    assert "no reports" in rec["reason"]


def test_recommend_thresholds_from_a_realistic_distribution():
    hist = hg.Histogram()
    rng = random.Random(7)
    for _ in range(200_000):
        hist.add_report(rng.randint(0, 12), rng.randint(0, 12))
    rec = hg.recommend_thresholds(hist, safety=2.0)
    assert rec["sufficient_data"] is True
    assert rec["single_report_delta"] >= 2
    assert rec["window_displacement"] >= 2
    assert rec["window_ms"] == 20


def test_recommend_thresholds_flags_thin_data():
    hist = hg.Histogram()
    hist.add_report(4, 4)
    rec = hg.recommend_thresholds(hist)
    assert rec["sufficient_data"] is False
    assert rec["reports"] == 1
    assert rec["single_report_delta"] >= 1


def test_recommend_thresholds_never_returns_zero():
    hist = hg.Histogram()
    for _ in range(10):
        hist.add_report(0, 0)
    rec = hg.recommend_thresholds(hist)
    assert rec["single_report_delta"] == 1
    assert rec["window_displacement"] == 1


def test_save_cleanup_tolerates_a_failed_unlink(tmp_path, monkeypatch):
    path = str(tmp_path / "histogram.json")
    monkeypatch.setattr(hg.os, "replace",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
    monkeypatch.setattr(hg.os, "unlink",
                        lambda *a: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(OSError):
        hg.Histogram().save(path)


def test_percentile_never_exceeds_the_recorded_maximum():
    """A pNN reading higher than the max beside it looks like a fault. The
    max is exact, so it is always the tighter bound."""
    hist = hg.Histogram()
    for _ in range(10):
        hist.add_drain(events=1, wake_to_drain_us=20_934)
    # 20934 lands in the 16384..32767 bucket, whose top is 32767
    assert hg.percentile_from_counts(hist.wake_to_drain_us, 50) == 32767
    assert hist.percentile("wake_to_drain_us", 50) == 20_934
    assert hist.percentile("wake_to_drain_us", 99) == 20_934


def test_percentile_still_reports_the_bucket_top_when_it_is_tighter():
    hist = hg.Histogram()
    hist.add_report(3, 3)          # bucket 2 covers 2..3
    hist.add_report(2, 2)
    hist.max_abs_dx = 9999         # a max from elsewhere must not loosen it
    assert hist.percentile("dx", 50) == 3


@pytest.mark.parametrize("name", list(hg.Histogram.MAX_FIELDS))
def test_every_distribution_has_a_matching_maximum(name):
    hist = hg.Histogram()
    assert hasattr(hist, hg.Histogram.MAX_FIELDS[name])
    assert hist.percentile(name, 50) is None      # empty stays None


def test_saved_histogram_is_readable_by_other_users(tmp_path):
    """`report` runs unprivileged against a file the root daemon wrote.
    mkstemp creates 0600 whatever the umask, so the mode must be set."""
    import stat
    path = tmp_path / "histogram.json"
    hg.Histogram().save(str(path))
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode & stat.S_IROTH, f"world-unreadable: {oct(mode)}"
    assert mode == hg.FILE_MODE


def test_rewriting_a_histogram_keeps_it_readable(tmp_path):
    path = tmp_path / "histogram.json"
    hist = hg.Histogram()
    hist.save(str(path))
    path.chmod(0o600)
    hist.add_report(1, 1)
    hist.save(str(path))          # os.replace must not reinstate 0600
    import stat
    assert stat.S_IMODE(path.stat().st_mode) & stat.S_IROTH
