"""Single-capture analysis: the turnkey diagnostic path.

The point of these tests is that reading a capture requires **no calibration
and no learn period** -- the ~60 s of ordinary motion in the same capture is
the control group.  Every verdict below is reached from one capture alone.
"""

from __future__ import annotations

import pytest

from mouse_trap import report as rp

TRIGGER_REALTIME = 1_700_000_060.0
TRIGGER_US = int(TRIGGER_REALTIME * 1_000_000)


def event(us, type_, code, value):
    return {"us": us, "t": type_, "c": code, "v": value}


def motion_events(deltas, start_us=None, step_us=1000):
    """Build decoded capture events from (dx, dy) pairs, one report each."""
    us = TRIGGER_US - len(deltas) * step_us if start_us is None else start_us
    out = []
    for dx, dy in deltas:
        out.append(event(us, rp.EV_REL, rp.REL_X, dx))
        out.append(event(us, rp.EV_REL, rp.REL_Y, dy))
        out.append(event(us, rp.EV_SYN, rp.SYN_REPORT, 0))
        us += step_us
    return out


def rf_dropout_events(gap_us=40_000):
    """Ordinary motion, then a silence, then the spike -- the RF signature."""
    start = TRIGGER_US - 2_000_000
    baseline = motion_events([(3, 3)] * 50, start_us=start, step_us=1000)
    last_us = start + 49 * 1000
    return baseline + motion_events([(-25000, -25000)],
                                    start_us=last_us + gap_us)


def header(**kwargs):
    base = {
        "capture_id": "20260725-120000.000-manual",
        "trigger_kind": "manual",
        "realtime": TRIGGER_REALTIME,
        "note": "cursor jumped",
        "event_count": 0,
        "self_stats": {"syn_dropped": 0},
        "context": {"device_open": True, "device_path": "/dev/input/event3",
                    "usb": {"speed": "12"}, "kernel_log": ["a", "b", "c"],
                    "mode": "learn"},
        "games": [],
    }
    base.update(kwargs)
    return base


# -- report regrouping ------------------------------------------------------

def test_reports_from_events_groups_by_syn_report():
    reports = rp.reports_from_events(motion_events([(3, 4), (-6, 8)]))
    assert [(r["dx"], r["dy"], r["disp"]) for r in reports] == [(3, 4, 5), (-6, 8, 10)]


def test_reports_from_events_skips_zero_motion_reports():
    """A SYN_REPORT with no motion is not a report about motion."""
    events = motion_events([(0, 0), (2, 0)])
    assert len(rp.reports_from_events(events)) == 1


def test_reports_from_events_computes_gaps_and_leaves_the_first_none():
    reports = rp.reports_from_events(motion_events([(1, 1), (2, 2)], step_us=4000))
    assert reports[0]["gap_us"] is None
    assert reports[1]["gap_us"] == 4000


def test_reports_from_events_gap_counts_from_the_last_report_not_the_last_motion():
    """A motionless SYN_REPORT is still contact with the device, so it resets
    the gap clock -- a gap means silence, not merely stillness."""
    events = motion_events([(1, 1), (0, 0), (2, 2)], step_us=1000)
    reports = rp.reports_from_events(events)
    assert reports[1]["gap_us"] == 1000


def test_reports_from_events_accumulates_repeated_axis_events():
    events = [event(1, rp.EV_REL, rp.REL_X, 3), event(1, rp.EV_REL, rp.REL_X, 4),
              event(1, rp.EV_REL, rp.REL_Y, -1), event(1, rp.EV_SYN, rp.SYN_REPORT, 0)]
    reports = rp.reports_from_events(events)
    assert (reports[0]["dx"], reports[0]["dy"]) == (7, -1)


def test_reports_from_events_ignores_unrelated_event_types():
    events = [event(1, 4, 4, 99)] + motion_events([(2, 0)])
    assert len(rp.reports_from_events(events)) == 1


def test_reports_from_events_clamps_a_backwards_timestamp():
    events = motion_events([(1, 1)], start_us=5000) + motion_events([(2, 2)],
                                                                    start_us=1000)
    assert rp.reports_from_events(events)[1]["gap_us"] == 0


def test_reports_from_events_empty():
    assert rp.reports_from_events([]) == []


# -- verdicts ---------------------------------------------------------------

def test_hardware_verdict_from_a_single_capture():
    """A huge delta that dwarfs its own neighbours: the kernel received it."""
    events = motion_events([(4, 3)] * 200 + [(-28000, -17000)] + [(2, 2)] * 50)
    analysis = rp.analyze_capture(header(), events)
    assert analysis["verdict"] == rp.VERDICT_HARDWARE
    assert analysis["peak"]["dx"] == -28000
    assert analysis["ratio"] > rp.OUTLIER_RATIO
    assert "hardware" in analysis["detail"]
    assert analysis["peak_offset_s"] < 0        # before the key press


def test_software_verdict_when_nothing_large_reached_the_kernel():
    analysis = rp.analyze_capture(header(), motion_events([(5, 5)] * 300))
    assert analysis["verdict"] == rp.VERDICT_SOFTWARE
    assert "above the kernel warped the pointer" in analysis["detail"]
    assert str(rp.JUMP_FLOOR) in analysis["detail"]


def test_no_data_verdict_when_the_capture_holds_no_motion():
    analysis = rp.analyze_capture(header(), [])
    assert analysis["verdict"] == rp.VERDICT_NO_DATA
    assert "No mouse motion" in analysis["headline"]
    assert analysis["motion_reports"] == 0


def test_no_data_verdict_ignores_non_motion_events():
    analysis = rp.analyze_capture(header(), [event(1, 4, 4, 7)])
    assert analysis["verdict"] == rp.VERDICT_NO_DATA


def test_inconclusive_when_the_peak_is_large_but_not_an_outlier():
    """A hard flick: big, but in line with the motion around it."""
    events = motion_events([(300, 300)] * 100 + [(400, 400)])
    analysis = rp.analyze_capture(header(), events)
    assert analysis["verdict"] == rp.VERDICT_INCONCLUSIVE
    assert "hard flick" in analysis["detail"]


def test_inconclusive_when_coverage_was_lost():
    """An absent delta proves nothing if the kernel overwrote events."""
    events = motion_events([(3, 3)] * 100)
    analysis = rp.analyze_capture(
        header(self_stats={"syn_dropped": 4}), events)
    assert analysis["verdict"] == rp.VERDICT_INCONCLUSIVE
    assert "P1" in analysis["detail"]
    assert analysis["syn_dropped"] == 4


def test_syn_dropped_does_not_erase_positive_evidence():
    """A coverage gap undermines an argument from absence. It cannot un-record
    a delta that was captured, so a clear finding still stands -- with the gap
    reported alongside it."""
    events = motion_events([(2, 2)] * 100 + [(-30000, -30000)])
    analysis = rp.analyze_capture(header(self_stats={"syn_dropped": 1}), events)
    assert analysis["verdict"] == rp.VERDICT_HARDWARE
    assert "SYN_DROPPED" in analysis["detail"]
    assert "does not affect what was recorded here" in analysis["detail"]


def test_lone_report_has_no_baseline_and_still_counts_as_an_outlier():
    analysis = rp.analyze_capture(header(), motion_events([(-9000, -9000)]))
    assert analysis["verdict"] == rp.VERDICT_HARDWARE
    assert analysis["ratio"] is None
    assert "immeasurably above" in analysis["detail"]


def test_long_gap_before_the_peak_is_reported_as_an_rf_dropout():
    events = rf_dropout_events()
    analysis = rp.analyze_capture(header(), events)
    assert analysis["verdict"] == rp.VERDICT_HARDWARE
    assert analysis["peak"]["gap_us"] == 40_000
    assert "dropout fingerprint" in analysis["detail"]


def test_no_gap_before_the_peak_points_at_corruption_instead():
    events = motion_events([(3, 3)] * 100 + [(-25000, -25000)], step_us=1000)
    analysis = rp.analyze_capture(header(), events)
    assert "no dropout" in analysis["detail"]
    assert "corruption or a parsing fault" in analysis["detail"]


def test_custom_floor_and_ratio_are_honoured_and_reported():
    events = motion_events([(5, 5)] * 100 + [(60, 60)])
    strict = rp.analyze_capture(header(), events)
    lenient = rp.analyze_capture(header(), events, jump_floor=50,
                                 outlier_ratio=2.0)
    assert strict["verdict"] == rp.VERDICT_SOFTWARE
    assert lenient["verdict"] == rp.VERDICT_HARDWARE
    assert lenient["jump_floor"] == 50
    assert lenient["outlier_ratio_required"] == 2.0


def test_baseline_excludes_the_peak_itself():
    """One outlier must not inflate the baseline it is measured against."""
    events = motion_events([(3, 0)] * 10 + [(9000, 0)])
    analysis = rp.analyze_capture(header(), events)
    assert analysis["baseline_excluding_peak_p99"] == 3


def test_auto_trigger_block_is_carried_through():
    auto = {"kind": "single_report", "dx": -9000, "dy": 0, "limit": 1000}
    analysis = rp.analyze_capture(header(trigger=auto),
                                  motion_events([(1, 1)] * 5))
    assert analysis["auto_trigger"] == auto


def test_analysis_without_a_realtime_header():
    analysis = rp.analyze_capture(header(realtime=None),
                                  motion_events([(1, 1)] * 5))
    assert analysis["trigger_us"] == 0
    assert analysis["peak_offset_s"] is None


# -- helpers ----------------------------------------------------------------

@pytest.mark.parametrize("values,pct,expected", [
    ([], 50, 0), ([7], 99, 7), ([1, 2, 3, 4], 0, 1), ([1, 2, 3, 4], 100, 4),
    ([1, 2, 3, 4], 50, 3),
])
def test_percentile(values, pct, expected):
    assert rp._percentile(values, pct) == expected


def test_ratio_text():
    assert rp._ratio_text(None) == "immeasurably above"
    assert rp._ratio_text(12.34) == "12.3x"


@pytest.mark.parametrize("seconds,fragment", [
    (None, "unknown"), (-5, "seconds ago"), (30, "30 seconds ago"),
    (600, "10 minutes ago"), (7200, "2.0 hours ago"), (200000, "2.3 days ago"),
])
def test_fmt_age(seconds, fragment):
    assert fragment in rp._fmt_age(seconds)


def test_wrap_of_empty_text():
    assert rp._wrap("", 40) == [""]


# -- timeline ---------------------------------------------------------------

def test_timeline_renders_a_strip():
    reports = rp.reports_from_events(motion_events([(5, 5)] * 200))
    lines = rp.timeline(reports, TRIGGER_US)
    assert any("#" in line for line in lines)
    assert "trigger^" in lines[-1]


def test_timeline_without_reports_or_trigger():
    assert rp.timeline([], TRIGGER_US) == []
    assert rp.timeline([{"us": 1, "disp": 1}], 0) == []


def test_timeline_when_all_motion_predates_the_window():
    reports = rp.reports_from_events(
        motion_events([(5, 5)] * 5, start_us=TRIGGER_US - 60_000_000))
    lines = rp.timeline(reports, TRIGGER_US, window_s=5.0)
    assert "no motion in the last" in lines[0]


def test_timeline_clamps_a_report_at_the_trigger_instant():
    reports = rp.reports_from_events(motion_events([(5, 5)], start_us=TRIGGER_US))
    assert any("#" in line for line in rp.timeline(reports, TRIGGER_US))


# -- rendering --------------------------------------------------------------

def test_render_capture_includes_verdict_evidence_and_timeline():
    events = motion_events([(4, 3)] * 200 + [(-28000, -17000)])
    text = rp.render_capture(header(), events)
    assert "VERDICT" in text
    assert "evidence" in text
    assert "largest 10 reports" in text
    assert "peak / p99" in text
    assert "cursor jumped" in text          # the user's note
    assert "trigger^" in text


def test_render_capture_with_no_motion_omits_the_evidence_block():
    text = rp.render_capture(header(note=None), [])
    assert "No mouse motion" in text
    assert "evidence" not in text


def test_render_capture_flags_syn_dropped_and_a_closed_device():
    context = {"device_open": False}
    text = rp.render_capture(
        header(self_stats={"syn_dropped": 2}, context=context),
        motion_events([(1, 1)] * 5))
    assert "coverage gap" in text
    assert "CLOSED during this capture" in text


def test_render_capture_shows_the_auto_trigger():
    auto = {"kind": "single_report", "dx": -9000, "dy": 1, "limit": 1000}
    text = rp.render_capture(header(trigger=auto), motion_events([(1, 1)] * 3))
    assert "tripped by   : single_report" in text


def test_render_capture_respects_top():
    events = motion_events([(5, 5)] * 50)
    assert "largest 3 reports" in rp.render_capture(header(), events, top=3)


def test_render_capture_list_empty():
    text = rp.render_capture_list([])
    assert "no captures yet" in text
    assert "Pause/Break" in text


def test_render_capture_list_entries():
    text = rp.render_capture_list([
        {"name": "a.jsonl", "readable": True, "realtime": TRIGGER_REALTIME,
         "trigger_kind": "manual", "event_count": 12, "note": "jumped"},
        {"name": "b.jsonl", "readable": True, "mtime": TRIGGER_REALTIME,
         "trigger_kind": None, "event_count": None, "note": None},
    ])
    assert "jumped" in text
    assert "manual" in text
    assert "mouse_trap show" in text


def test_render_capture_list_unreadable_entry():
    text = rp.render_capture_list([
        {"name": "bad.jsonl", "readable": False, "error": "bad header"}])
    assert "unreadable" in text


# -- digest -----------------------------------------------------------------

def test_digest_is_self_describing_and_small():
    import json
    events = motion_events([(4, 3)] * 300 + [(-28000, -17000)])
    analysis = rp.analyze_capture(header(), events)
    analysis["source_path"] = "/var/log/mouse_trap/captures/x.jsonl"
    digest = rp.build_digest(analysis, header())

    assert "teleports" in digest["briefing"]
    assert "DID THE KERNEL" in digest["briefing"]
    assert digest["verdict"] == rp.VERDICT_HARDWARE
    assert digest["verdict_label"] == "HARDWARE / RF"
    assert digest["evidence"]["peak_displacement_units"] == analysis["peak"]["disp"]
    assert digest["evidence"]["peak_dx"] == -28000
    assert digest["capture"]["user_note"] == "cursor jumped"
    assert digest["system"]["device_path"] == "/dev/input/event3"
    assert digest["source_capture_file"].endswith("x.jsonl")

    payload = json.dumps(digest)
    assert len(payload) < 60_000, "digest must stay pasteable"


def test_digest_caps_the_report_list_and_the_kernel_log():
    events = motion_events([(9, 9)] * 500)
    analysis = rp.analyze_capture(header(), events)
    head = header(context={"kernel_log": [f"line{i}" for i in range(500)]})
    digest = rp.build_digest(analysis, head, top=5, kernel_log_lines=3)
    assert len(digest["largest_reports"]) == 5
    assert digest["system"]["kernel_log_tail"] == ["line497", "line498", "line499"]


def test_digest_of_an_empty_capture_still_has_the_briefing():
    analysis = rp.analyze_capture(header(), [])
    digest = rp.build_digest(analysis, header())
    assert digest["briefing"]
    assert digest["verdict"] == rp.VERDICT_NO_DATA
    assert digest["largest_reports"] == []
    assert digest["evidence"]["peak_displacement_units"] is None


def test_digest_offsets_are_relative_to_the_key_press():
    events = motion_events([(9000, 0)], start_us=TRIGGER_US - 2_000_000)
    analysis = rp.analyze_capture(header(), events)
    digest = rp.build_digest(analysis, header())
    assert digest["largest_reports"][0]["seconds_relative_to_keypress"] == -2.0


def test_digest_without_a_trigger_time():
    analysis = rp.analyze_capture(header(realtime=None), motion_events([(1, 1)]))
    digest = rp.build_digest(analysis, header(realtime=None))
    assert digest["largest_reports"][0]["seconds_relative_to_keypress"] is None


# -- check rendering --------------------------------------------------------

def check_text(events, age=12.0, digest="/tmp/d.json", bytes_=13000, **kw):
    analysis = rp.analyze_capture(header(**kw), events)
    return rp.render_check(analysis, age, digest, bytes_, "/var/log/x.jsonl")


def test_check_renders_the_hardware_case():
    text = check_text(motion_events([(4, 3)] * 200 + [(-28000, -17000)]))
    assert "HARDWARE / RF" in text
    assert "12 seconds ago" in text
    assert "Move the Lightspeed receiver out of the dock" in text
    assert "/tmp/d.json (12 KB)" in text
    assert "/var/log/x.jsonl" in text
    assert "gap before the peak" in text


def test_check_renders_the_software_case_with_its_own_next_steps():
    text = check_text(motion_events([(5, 5)] * 100))
    assert "SOFTWARE (pointer warped above the kernel)" in text
    assert "what had focus" in text
    assert "Lightspeed" not in text


def test_check_renders_the_no_data_case():
    text = check_text([])
    assert "NO DATA" in text
    assert "mouse_trap status" in text
    assert "Evidence" not in text


def test_check_renders_the_inconclusive_case():
    text = check_text(motion_events([(300, 300)] * 50 + [(400, 400)]))
    assert "INCONCLUSIVE" in text
    assert "Capture again" in text


def test_check_warns_when_the_newest_capture_is_stale():
    text = check_text(motion_events([(5, 5)] * 10), age=7200)
    assert "did not reach the daemon" in text
    assert "2.0 hours ago" in text


def test_check_does_not_warn_within_the_freshness_window():
    assert "did not reach the daemon" not in check_text(
        motion_events([(5, 5)] * 10), age=30)


def test_check_without_a_digest_or_an_age():
    text = check_text(motion_events([(5, 5)] * 10), age=None, digest=None,
                      bytes_=None)
    assert "LLM digest" not in text
    assert "full capture" in text


def test_check_shows_an_rf_dropout_marker():
    assert "RF dropout fingerprint" in check_text(rf_dropout_events())


def test_check_includes_the_user_note():
    assert "cursor jumped" in check_text(motion_events([(1, 1)] * 5))


def test_render_capture_without_a_trigger_time():
    """A header with no realtime (hand-edited or truncated) must still render:
    offsets and the timeline are simply omitted rather than crashing."""
    text = rp.render_capture(header(realtime=None), motion_events([(4, 3)] * 20))
    assert "peak displacement" in text
    assert "relative to the trigger" not in text
    assert "trigger^" not in text


def test_check_without_a_note_or_a_trigger_time():
    analysis = rp.analyze_capture(header(realtime=None, note=None),
                                  motion_events([(4, 3)] * 20))
    text = rp.render_check(analysis, None, None, None, "/var/log/x.jsonl")
    assert "Your note" not in text
    assert "from your key press" not in text
    assert "peak displacement" in text


def accel(dx, dy, us=None, ux=None, uy=None):
    entry = {"li": 1, "us": us if us is not None else TRIGGER_US, "dx": dx, "dy": dy}
    if ux is not None:
        entry["ux"], entry["uy"] = ux, uy
    return entry


# -- sustained runaway ------------------------------------------------------
#
# Shapes taken from real captures of a failing mouse: 82-228 consecutive
# reports holding a direction to within 0.06-0.78 degrees with magnitude
# variation of 0.14-0.21, against normal motion whose p99 was 9-13 units.

def runaway_events(n=228, dx=376, dy=275, jitter=1, quiet=200):
    """Ordinary motion, then a burst of near-identical reports, then quiet."""
    import random
    rng = random.Random(4)
    before = [(rng.randint(-4, 4), rng.randint(-4, 4)) for _ in range(quiet)]
    burst = [(dx + rng.randint(-jitter, jitter), dy + rng.randint(-jitter, jitter))
             for _ in range(n)]
    after = [(rng.randint(-4, 4), rng.randint(-4, 4)) for _ in range(quiet)]
    return motion_events(before + burst + after)


def test_a_sustained_runaway_is_hardware():
    analysis = rp.analyze_capture(header(), runaway_events())
    assert analysis["verdict"] == rp.VERDICT_HARDWARE
    assert analysis["pattern"] == "sustained"
    assert analysis["runaway"]["reports"] == 228
    assert "consecutive reports" in analysis["headline"]


def test_the_burst_does_not_set_its_own_baseline():
    """The failure this replaced: a 228-report burst dragged p99 up to its own
    level, turning a 97x outlier into an unremarkable 2.1x."""
    events = runaway_events()
    analysis = rp.analyze_capture(header(), events)
    reports = rp.reports_from_events(events)
    naive_p99 = rp._percentile(sorted(r["disp"] for r in reports), 99.0)
    assert naive_p99 > 300              # the poisoned figure
    assert analysis["baseline_p99"] < 20  # the honest one
    assert analysis["ratio"] > rp.OUTLIER_RATIO


def test_burst_metrics_describe_the_shape():
    analysis = rp.analyze_capture(header(), runaway_events())
    burst = analysis["runaway"]
    assert burst["angle_sd_deg"] < rp.BURST_MAX_ANGLE_SD_DEG
    assert burst["magnitude_cv"] < rp.BURST_MAX_MAGNITUDE_CV
    assert burst["duration_ms"] > 0
    assert burst["total_displacement"] > 100_000
    assert burst["machine_like"] is True


def test_the_largest_burst_is_the_one_reported():
    """Two bursts: the headline must describe the same one the peak refers to."""
    import random
    rng = random.Random(7)
    # realistic proportions: a capture is mostly ordinary motion
    quiet = [(rng.randint(-3, 3), rng.randint(-3, 3)) for _ in range(600)]
    small = [(200, 150)] * 40
    large = [(400, 300)] * 200
    analysis = rp.analyze_capture(
        header(), motion_events(quiet + small + quiet + large + quiet))
    assert len(analysis["bursts"]) == 2
    assert analysis["runaway"]["reports"] == 200


def test_a_hand_flick_is_not_a_runaway():
    """Real motion ramps up and down and wanders in direction."""
    import math, random
    rng = random.Random(11)
    flick = []
    for i in range(60):
        speed = 300 * math.sin(math.pi * i / 60)       # accelerate, decelerate
        angle = math.radians(40 + rng.uniform(-12, 12))  # hand wander
        flick.append((int(speed * math.cos(angle)), int(speed * math.sin(angle))))
    analysis = rp.analyze_capture(header(), motion_events(flick))
    assert analysis["runaway"] is None
    assert analysis["verdict"] != rp.VERDICT_HARDWARE


def test_a_short_burst_is_not_enough():
    """Below the minimum length it is not distinguishable from a flick."""
    events = runaway_events(n=rp.BURST_MIN_REPORTS - 1)
    assert rp.analyze_capture(header(), events)["runaway"] is None


def test_a_wandering_burst_is_not_machine_like():
    import random
    rng = random.Random(3)
    burst = [(400 + rng.randint(-200, 200), 300 + rng.randint(-200, 200))
             for _ in range(120)]
    analysis = rp.analyze_capture(header(), motion_events([(2, 2)] * 200 + burst))
    assert analysis["runaway"] is None


def test_find_bursts_needs_consecutive_reports():
    reports = rp.reports_from_events(motion_events(
        [(500, 0), (1, 0)] * 60))                     # alternating, never a run
    assert rp.find_bursts(reports, floor=100) == []


def test_find_bursts_closes_a_run_at_the_end():
    reports = rp.reports_from_events(motion_events([(1, 0)] * 5 + [(500, 0)] * 40))
    assert len(rp.find_bursts(reports, floor=100)) == 1


def test_circular_sd_handles_wraparound():
    import math
    around_pi = [math.pi - 0.01, -math.pi + 0.01, math.pi]
    assert rp._circular_sd_deg(around_pi) < 2.0
    assert rp._circular_sd_deg([0.0]) == 0.0


def test_render_capture_lists_the_bursts():
    text = rp.render_capture(header(), runaway_events())
    assert "sustained bursts" in text
    assert "machine-like" in text
    assert "YES" in text


def test_check_shows_the_runaway_and_points_at_the_device():
    text = check_text(runaway_events())
    assert "HARDWARE (the device itself)" in text
    assert "Sustained runaway" in text
    assert "direction held" in text
    assert "Clean the sensor lens" in text
    assert "wired" in text


def test_digest_carries_the_runaway():
    analysis = rp.analyze_capture(header(), runaway_events())
    digest = rp.build_digest(analysis, header())
    assert digest["pattern"] == "sustained"
    assert digest["runaway"]["reports"] == 228
    assert len(digest["sustained_bursts"]) == 1
    assert "hundreds that agree" in digest["briefing"]
