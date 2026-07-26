"""Watch-mode threshold evaluation (DOCUMENTATION.md §8, D8)."""

from __future__ import annotations

from mouse_trap.evdev import Report
from mouse_trap.threshold import ThresholdEvaluator, summarize_deltas


def make(**kwargs):
    params = dict(enabled=True, single_report_delta=1000, window_ms=20,
                  window_displacement=5000)
    params.update(kwargs)
    return ThresholdEvaluator(**params)


def test_disabled_evaluator_never_fires():
    evaluator = make(enabled=False)
    assert evaluator.active is False
    assert evaluator.observe(Report(0, 100000, 100000)) is None


def test_zero_limits_never_fire():
    evaluator = make(single_report_delta=0, window_displacement=0)
    assert evaluator.active is False
    assert evaluator.observe(Report(0, 999999, 999999)) is None


def test_single_report_fires_on_dx():
    evaluator = make()
    trigger = evaluator.observe(Report(1000, -1500, 2))
    assert trigger is not None
    assert trigger.kind == "single_report"
    assert trigger.dx == -1500 and trigger.limit == 1000
    assert trigger.micros == 1000


def test_single_report_fires_on_dy():
    trigger = make().observe(Report(0, 1, 4000))
    assert trigger is not None and trigger.dy == 4000


def test_single_report_fires_on_displacement_alone():
    """Neither axis exceeds the limit, but their combination does."""
    evaluator = make(single_report_delta=1000)
    trigger = evaluator.observe(Report(0, 800, 800))
    assert trigger is not None and trigger.displacement == 1131


def test_single_report_boundary_is_inclusive():
    assert make(single_report_delta=100).observe(Report(0, 100, 0)) is not None
    assert make(single_report_delta=100).observe(Report(0, 99, 0)) is None


def test_window_accumulates_across_reports():
    evaluator = make(single_report_delta=0, window_displacement=300)
    assert evaluator.observe(Report(1000, 100, 0)) is None
    assert evaluator.observe(Report(2000, 100, 0)) is None
    trigger = evaluator.observe(Report(3000, 100, 0))
    assert trigger is not None
    assert trigger.kind == "window"
    assert trigger.displacement == 300
    assert trigger.window_reports == 3


def test_window_expires_old_reports():
    evaluator = make(single_report_delta=0, window_ms=10, window_displacement=300)
    evaluator.observe(Report(0, 200, 0))
    # 50 ms later the first report has fallen out of the 10 ms window
    assert evaluator.observe(Report(50_000, 200, 0)) is None


def test_window_resets_after_firing():
    evaluator = make(single_report_delta=0, window_displacement=200)
    assert evaluator.observe(Report(0, 200, 0)) is not None
    assert evaluator.observe(Report(1000, 100, 0)) is None


def test_single_report_reset_clears_the_window():
    evaluator = make(single_report_delta=500, window_displacement=600)
    evaluator.observe(Report(0, 300, 0))
    assert evaluator.observe(Report(1000, 500, 0)).kind == "single_report"
    assert evaluator.observe(Report(2000, 300, 0)) is None


def test_gap_micros_is_none_for_the_first_report():
    evaluator = make()
    report = Report(1000, 1, 1)
    assert evaluator.gap_micros(report) is None
    evaluator.observe(report)
    assert evaluator.gap_micros(Report(4000, 1, 1)) == 3000


def test_gap_micros_clamps_a_backwards_clock():
    evaluator = make()
    evaluator.observe(Report(5000, 1, 1))
    assert evaluator.gap_micros(Report(1000, 1, 1)) == 0


def test_trigger_records_the_preceding_gap():
    """The inter-report gap is the RF fingerprint (DOCUMENTATION.md §10)."""
    evaluator = make()
    evaluator.observe(Report(0, 1, 1))
    trigger = evaluator.observe(Report(40_000, 9000, 9000))
    assert trigger.details["gap_us"] == 40_000


def test_first_report_trigger_has_no_gap_detail():
    trigger = make().observe(Report(0, 9000, 0))
    assert trigger.details == {}


def test_disabled_evaluator_still_tracks_gaps():
    evaluator = make(enabled=False)
    evaluator.observe(Report(1000, 1, 1))
    assert evaluator.last_report_micros == 1000


def test_observe_all_returns_the_first_trigger_and_keeps_going():
    evaluator = make(single_report_delta=1000)
    reports = [Report(0, 1, 1), Report(1000, 5000, 0), Report(2000, 6000, 0)]
    trigger = evaluator.observe_all(reports)
    assert trigger.micros == 1000
    assert evaluator.last_report_micros == 2000   # gap accounting stayed continuous


def test_observe_all_with_no_triggers():
    assert make().observe_all([Report(0, 1, 1), Report(1000, 2, 2)]) is None


def test_observe_all_empty():
    assert make().observe_all([]) is None


def test_trigger_to_dict():
    trigger = make().observe(Report(1234, 2000, 3))
    payload = trigger.to_dict()
    assert payload["kind"] == "single_report"
    assert payload["micros"] == 1234
    assert payload["dx"] == 2000
    assert "details" not in payload or isinstance(payload["details"], dict)


def test_trigger_to_dict_omits_empty_details():
    trigger = make().observe(Report(0, 5000, 0))
    assert "details" not in trigger.to_dict()


def test_reset_is_idempotent():
    evaluator = make()
    evaluator.reset()
    evaluator.reset()
    assert evaluator.observe(Report(0, 1, 1)) is None


def test_summarize_deltas_empty():
    assert summarize_deltas([]) == {"reports": 0}


def test_summarize_deltas():
    summary = summarize_deltas([Report(100, 3, -4), Report(200, -10, 2)])
    assert summary["reports"] == 2
    assert summary["sum_dx"] == -7
    assert summary["sum_dy"] == -2
    assert summary["max_abs_dx"] == 10
    assert summary["max_abs_dy"] == 4
    assert summary["max_displacement"] == 10
    assert summary["first_us"] == 100 and summary["last_us"] == 200


def test_single_report_only_evaluator_skips_the_window_entirely():
    evaluator = make(window_displacement=0)
    assert evaluator.observe(Report(0, 5, 5)) is None
    assert evaluator._window_sum == 0
