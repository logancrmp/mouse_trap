"""`mouse_trap report` rendering (DOCUMENTATION.md §8, §7).

Renders the learn-mode histograms and, from them, the recommended watch-mode
thresholds (P3).  The distribution shape matters as much as the numbers: a
bimodal |delta| histogram with an isolated far-out cluster *is* the jump
signature, so the bars are printed, not just the percentiles.
"""

from __future__ import annotations

import time

from .histogram import (GAP_LABELS, MAGNITUDE_LABELS, Histogram,
                        recommend_thresholds)

BAR_WIDTH = 40


def bar(count: int, peak: int, width: int = BAR_WIDTH) -> str:
    if peak <= 0 or count <= 0:
        return ""
    filled = max(1, round(count * width / peak))
    return "#" * filled


def render_distribution(title: str, counts, labels) -> list[str]:
    total = sum(counts)
    lines = [f"{title}  (n={total})"]
    if total == 0:
        lines.append("  <no data>")
        return lines
    peak = max(counts)
    cumulative = 0
    for label, count in zip(labels, counts):
        cumulative += count
        pct = 100.0 * count / total
        cpct = 100.0 * cumulative / total
        lines.append(f"  {label:>9}  {count:>10}  {pct:6.2f}%  {cpct:6.2f}%  "
                     f"{bar(count, peak)}")
    return lines


def _fmt_time(value) -> str:
    if not value:
        return "unknown"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def render(hist: Histogram, safety: float = 2.0) -> str:
    lines: list[str] = []
    lines.append("mouse_trap learn-mode report")
    lines.append("=" * 60)
    lines.append(f"first sample : {_fmt_time(hist.started_realtime)}")
    lines.append(f"last update  : {_fmt_time(hist.updated_realtime)}")
    span = ""
    if hist.started_realtime and hist.updated_realtime:
        hours = (hist.updated_realtime - hist.started_realtime) / 3600.0
        span = f"{hours:.1f} h"
    lines.append(f"span         : {span or 'unknown'}")
    lines.append(f"reports      : {hist.reports}")
    lines.append(f"drains       : {hist.drains}")
    lines.append(f"SYN_DROPPED  : {hist.syn_dropped}"
                 + ("   <-- kernel buffer overrun; halve batch_window_ms (P1)"
                    if hist.syn_dropped else ""))
    lines.append(f"max |dx|     : {hist.max_abs_dx}")
    lines.append(f"max |dy|     : {hist.max_abs_dy}")
    lines.append(f"max disp     : {hist.max_displacement}")
    lines.append(f"max gap      : {hist.max_gap_us} us")
    lines.append(f"max ev/drain : {hist.max_events_per_drain}")
    lines.append(f"max wake->drain: {hist.max_wake_to_drain_us} us")
    lines.append("")

    for title, counts, labels in (
        ("|dx| per report", hist.dx, MAGNITUDE_LABELS),
        ("|dy| per report", hist.dy, MAGNITUDE_LABELS),
        ("displacement per report", hist.displacement, MAGNITUDE_LABELS),
        ("inter-report gap (us)", hist.gap_us, GAP_LABELS),
        ("events per drain", hist.events_per_drain, MAGNITUDE_LABELS),
        ("wake-to-drain latency (us)", hist.wake_to_drain_us, MAGNITUDE_LABELS),
    ):
        lines.extend(render_distribution(title, counts, labels))
        lines.append("")

    lines.append("percentiles  (upper bounds: the top of the containing bucket,")
    lines.append("              never looser than the exact maximum above)")
    lines.append("-" * 60)
    for name in ("dx", "dy", "displacement", "gap_us", "wake_to_drain_us"):
        p50 = hist.percentile(name, 50)
        p99 = hist.percentile(name, 99)
        p999 = hist.percentile(name, 99.9)
        lines.append(f"  {name:<18} p50={_p(p50):>8}  p99={_p(p99):>8}  "
                     f"p99.9={_p(p999):>8}")
    lines.append("")

    rec = recommend_thresholds(hist, safety=safety)
    lines.append("recommended thresholds  (P3)")
    lines.append("-" * 60)
    if not rec.get("p99_9_displacement"):
        lines.append("  insufficient data: no reports recorded yet")
        return "\n".join(lines)
    if not rec["sufficient_data"]:
        lines.append(f"  NOTE: {rec['reports']} reports so far. These numbers firm up")
        lines.append("        once the histogram spans your full range of normal")
        lines.append("        motion -- gaming flicks as well as desktop work.")
        lines.append("        (This affects AUTOMATIC triggering only. The Pause")
        lines.append("         key already captures jumps, and `mouse_trap check`")
        lines.append("         already reads them, with no calibration at all.)")
    lines.append(f"  p99.9 |dx| = {rec['p99_9_dx']}, |dy| = {rec['p99_9_dy']}, "
                 f"displacement = {rec['p99_9_displacement']}")
    lines.append(f"  safety factor {rec['safety_factor']}x")
    lines.append("")
    lines.append("  [threshold]")
    lines.append("  enabled = true")
    lines.append(f"  single_report_delta = {rec['single_report_delta']}")
    lines.append(f"  window_ms = {rec['window_ms']}")
    lines.append(f"  window_displacement = {rec['window_displacement']}")
    lines.append("")
    lines.append("  Then set [capture] mode = watch and RELOAD.")
    return "\n".join(lines)


def _p(value) -> str:
    return "-" if value is None else str(value)


# ==========================================================================
# Single-capture analysis (`mouse_trap show`)
#
# No calibration period is required to read a capture, because a capture
# carries its own control group: the ~60 s of ordinary motion immediately
# before the trigger.  A jump is a jump precisely because it is wildly out of
# line with the motion surrounding it, and that is a within-capture judgment.
# The learn-mode histogram makes *automatic* triggering possible later; it was
# never a prerequisite for reading a capture by hand.
# ==========================================================================

#: A hard flick on a G502 legitimately emits 100-200 units in one 1 ms report
#: (DOCUMENTATION.md §6).  Anything below this floor is not evidence of a jump no
#: matter how much it stands out from its neighbours.
JUMP_FLOOR = 300

#: How far the largest report must stand out from the capture's own p99 before
#: it counts as categorically different rather than just "the biggest one".
OUTLIER_RATIO = 8.0

# -- sustained runaway detection -------------------------------------------
#
# A fault that lasts is not a big single report; it is hundreds of consecutive
# ones. That breaks a naive percentile baseline, because the anomaly becomes a
# large enough share of the capture to drag the percentile up to its own level:
# measured on real captures, p99 over all reports read 467 while p99 with the
# bursts excluded read 10. Comparing the peak against the poisoned figure
# turned a 97x outlier into an unremarkable 2.1x.
#
# So bursts are found first and excluded from the baseline, and a burst that is
# both long and internally consistent is itself the finding. Thresholds below
# are set from four measured bursts (angle spread 0.06-0.78 degrees, magnitude
# variation 0.14-0.21) with wide margin, since a hand cannot approach either.

#: A report joins a burst above this, whichever is larger: an absolute floor,
#: or a multiple of the capture's own median. The median is robust while the
#: anomaly is a minority of the capture, which a 60 s window around a burst of
#: a few hundred milliseconds comfortably satisfies; the absolute floor is what
#: carries the rare case of a capture that is mostly burst.
BURST_MIN_UNITS = 40
BURST_MEDIAN_RATIO = 20

#: Long enough that no flick reaches it: 20 reports is 20 ms at 1000 Hz.
BURST_MIN_REPORTS = 20

#: Direction spread over the whole burst. Hand tremor alone exceeds this.
BURST_MAX_ANGLE_SD_DEG = 3.0

#: Magnitude variation. Real motion accelerates and decelerates; a stuck
#: sensor readout repeats almost the same value.
BURST_MAX_MAGNITUDE_CV = 0.35

VERDICT_HARDWARE = "hardware"
VERDICT_SOFTWARE = "software"
VERDICT_INCONCLUSIVE = "inconclusive"
VERDICT_NO_DATA = "no_data"

EV_SYN, EV_REL = 0, 2
SYN_REPORT, REL_X, REL_Y = 0, 0, 1


def reports_from_events(events) -> list[dict]:
    """Regroup decoded capture events into SYN_REPORT-delimited packets."""
    out = []
    dx = dy = 0
    last_us = None
    for event in events:
        etype, code = event.get("t"), event.get("c")
        if etype == EV_REL and code == REL_X:
            dx += event.get("v", 0)
        elif etype == EV_REL and code == REL_Y:
            dy += event.get("v", 0)
        elif etype == EV_SYN and code == SYN_REPORT:
            micros = event.get("us", 0)
            gap = None if last_us is None else max(0, micros - last_us)
            if dx or dy:
                out.append({
                    "us": micros, "dx": dx, "dy": dy,
                    "disp": _isqrt(dx * dx + dy * dy), "gap_us": gap,
                })
            last_us = micros
            dx = dy = 0
    return out


def _circular_sd_deg(angles) -> float:
    """Angular spread, handling wraparound.  0 means perfectly straight."""
    import math
    if len(angles) < 2:
        return 0.0
    cos = sum(math.cos(a) for a in angles) / len(angles)
    sin = sum(math.sin(a) for a in angles) / len(angles)
    r = math.hypot(cos, sin)
    return math.degrees(math.sqrt(max(0.0, -2.0 * math.log(max(r, 1e-12)))))


def find_bursts(reports, floor: float, min_reports: int = BURST_MIN_REPORTS):
    """Runs of consecutive reports at or above ``floor``."""
    bursts, current = [], []
    for report in reports:
        if report["disp"] >= floor:
            current.append(report)
        elif current:
            if len(current) >= min_reports:
                bursts.append(current)
            current = []
    if len(current) >= min_reports:
        bursts.append(current)
    return bursts


def burst_metrics(burst, trigger_us: int) -> dict:
    """Describe one burst.  The shape is what identifies it, not the size."""
    import math
    mags = [r["disp"] for r in burst]
    angles = [math.atan2(r["dy"], r["dx"]) for r in burst]
    mean = sum(mags) / len(mags)
    variance = sum((m - mean) ** 2 for m in mags) / len(mags)
    angle_sd = _circular_sd_deg(angles)
    cv = (variance ** 0.5 / mean) if mean else 0.0
    duration_us = burst[-1]["us"] - burst[0]["us"]
    return {
        "reports": len(burst),
        "duration_ms": round(duration_us / 1000.0, 1),
        "total_displacement": int(sum(mags)),
        "peak": max(mags),
        "mean": round(mean, 1),
        "angle_deg": round(math.degrees(sum(angles) / len(angles)), 1),
        "angle_sd_deg": round(angle_sd, 2),
        "magnitude_cv": round(cv, 3),
        "start_offset_s": round((burst[0]["us"] - trigger_us) / 1e6, 3)
                          if trigger_us else None,
        "machine_like": (len(burst) >= BURST_MIN_REPORTS
                         and angle_sd <= BURST_MAX_ANGLE_SD_DEG
                         and cv <= BURST_MAX_MAGNITUDE_CV),
    }


def analyze_capture(header: dict, events, jump_floor: int = JUMP_FLOOR,
                    outlier_ratio: float = OUTLIER_RATIO) -> dict:
    """Answer the one question the tool exists to answer, for one capture.

    Returns a verdict plus the evidence behind it.  Every threshold used is
    reported alongside the conclusion so nothing is hidden in a constant.
    """
    reports = reports_from_events(events)
    trigger_us = int(float(header.get("realtime") or 0) * 1_000_000)
    self_stats = header.get("self_stats") or {}
    syn_dropped = self_stats.get("syn_dropped") or 0

    result = {
        "capture_id": header.get("capture_id"),
        "trigger_kind": header.get("trigger_kind"),
        "note": header.get("note"),
        "realtime": header.get("realtime"),
        "trigger_us": trigger_us,
        "event_count": len(events),
        "motion_reports": len(reports),
        "syn_dropped": syn_dropped,
        "jump_floor": jump_floor,
        "outlier_ratio_required": outlier_ratio,
        "auto_trigger": header.get("trigger"),
        "device_open": (header.get("context") or {}).get("device_open"),
        "reports": reports,
    }

    if not reports:
        result.update(
            verdict=VERDICT_NO_DATA,
            headline="No mouse motion at all in this window.",
            detail=(
                "The capture contains no REL_X/REL_Y reports. Either the "
                "device was closed or absent (check device_open in the "
                "header), or the pointer moved with nothing arriving from the "
                "device -- which is itself the software-warp signature, but "
                "with no surrounding motion to compare against."),
        )
        return result

    displacements = sorted(r["disp"] for r in reports)
    peak = max(reports, key=lambda r: r["disp"])
    baseline_median = _percentile(displacements, 50.0)

    # Find sustained runs first, then measure everything else against a
    # baseline they are excluded from -- a burst long enough to matter is also
    # long enough to drag a percentile up to its own level.
    burst_floor = max(float(BURST_MIN_UNITS), baseline_median * BURST_MEDIAN_RATIO)
    bursts = find_bursts(reports, burst_floor)
    # A report never sets the baseline it is judged against: exclude the peak,
    # and exclude every burst member, since a burst long enough to matter is
    # long enough to drag a percentile up to its own level.
    excluded = {id(r) for b in bursts for r in b}
    excluded.add(id(peak))
    outside = sorted(r["disp"] for r in reports if id(r) not in excluded)
    baseline_p99 = _percentile(outside or displacements[:-1] or [0], 99.0)
    ratio = (peak["disp"] / baseline_p99) if baseline_p99 > 0 else None

    metrics = [burst_metrics(b, trigger_us) for b in bursts]
    machine_like = [m for m in metrics if m["machine_like"]]
    # report the largest, which is the one the peak evidence also refers to
    runaway = (max(machine_like, key=lambda m: m["total_displacement"])
               if machine_like else None)

    result.update(
        peak=peak,
        peak_offset_s=(peak["us"] - trigger_us) / 1e6 if trigger_us else None,
        baseline_p99=baseline_p99,
        baseline_median=baseline_median,
        baseline_excluding_peak_p99=baseline_p99,
        burst_floor=burst_floor,
        bursts=metrics,
        runaway=runaway,
        ratio=ratio,
        max_gap_us=max((r["gap_us"] or 0) for r in reports),
    )

    stands_out = ratio is None or ratio >= outlier_ratio
    above_floor = peak["disp"] >= jump_floor

    # A coverage gap undermines an argument from *absence*, not one from
    # presence: events the kernel overwrote cannot un-record a burst that was
    # captured. So SYN_DROPPED is reported alongside a positive finding, and
    # only decides the verdict when there is nothing else to go on.
    dropped_note = (
        f" ({syn_dropped} SYN_DROPPED occurred during this run, so some events "
        f"were lost; that does not affect what was recorded here.)"
        if syn_dropped else "")

    if runaway is not None:
        result.update(
            verdict=VERDICT_HARDWARE,
            pattern="sustained",
            headline=(
                f"The device emitted {runaway['reports']} consecutive reports of "
                f"near-identical motion over {runaway['duration_ms']} ms."),
            detail=(
                f"Mean {runaway['mean']} units per report, peaking at "
                f"{runaway['peak']}, holding a direction of "
                f"{runaway['angle_deg']} degrees to within "
                f"{runaway['angle_sd_deg']} degrees for the whole run, and "
                f"totalling {runaway['total_displacement']} units. A hand "
                f"cannot hold a direction that steadily or a speed that "
                f"constantly, and normal motion in this same capture peaks "
                f"around {baseline_p99} units per report. The device reported "
                f"motion that did not happen, so the fault is in the mouse or "
                f"its link -- not the compositor and not this machine."
                + dropped_note),
        )
    elif above_floor and stands_out:
        result["pattern"] = "single_report"
        gap = peak["gap_us"]
        rf = ""
        if gap is not None and gap >= 8000:
            rf = (f" It was preceded by a {gap / 1000:.1f} ms silence -- the "
                  f"dropout fingerprint of a lost RF packet.")
        elif gap is not None:
            rf = (f" The preceding inter-report gap was only {gap} us, i.e. no "
                  f"dropout: this looks like corruption or a parsing fault "
                  f"rather than a lost packet.")
        result.update(
            verdict=VERDICT_HARDWARE,
            headline=(f"The kernel received a {peak['disp']}-unit report "
                      f"(dx={peak['dx']}, dy={peak['dy']})."),
            detail=(
                f"That is {_ratio_text(ratio)} the 99th percentile of every "
                f"other report in this same capture ({baseline_p99}). The "
                f"device or its wireless link genuinely reported that motion, "
                f"so the cause is hardware, RF or firmware -- not the "
                f"compositor.{rf}" + dropped_note),
        )
    elif syn_dropped:
        result.update(
            verdict=VERDICT_INCONCLUSIVE,
            headline=f"Coverage gap: {syn_dropped} SYN_DROPPED in this run.",
            detail=(
                "The kernel overwrote events before mouse_trap read them, so "
                "an absent delta cannot be trusted as evidence. Halve "
                "batch_window_ms (PLACEHOLDER P1) and capture again."),
        )
    elif above_floor:
        result.update(
            verdict=VERDICT_INCONCLUSIVE,
            headline=(f"Largest report was {peak['disp']} units, but the rest "
                      f"of the capture is comparable."),
            detail=(
                f"It is only {_ratio_text(ratio)} this capture's p99 "
                f"({baseline_p99}), so it does not stand out as categorically "
                f"different -- consistent with a hard flick. If the cursor "
                f"visibly teleported here, capture again while holding the "
                f"mouse still."),
        )
    else:
        detail = (
            f"That is ordinary motion, well under the {jump_floor}-unit "
            f"floor a hard flick already exceeds. If the cursor jumped "
            f"during this window, nothing from the device explains it, so "
            f"something above the kernel warped the pointer -- the "
            f"compositor or an application.")
        result.update(
            verdict=VERDICT_SOFTWARE,
            headline=(f"No large delta reached the kernel: the biggest single "
                      f"report in this window was {peak['disp']} units."),
            detail=detail,
        )
    return result


def _ratio_text(ratio) -> str:
    if ratio is None:
        return "immeasurably above"
    return f"{ratio:.1f}x"


def _percentile(sorted_values, pct: float):
    """Nearest-rank percentile over an already-sorted list."""
    if not sorted_values:
        return 0
    index = int(round(pct / 100.0 * (len(sorted_values) - 1)))
    return sorted_values[min(max(index, 0), len(sorted_values) - 1)]


def _isqrt(value: int) -> int:
    from math import isqrt
    return isqrt(value)


def timeline(reports, trigger_us: int, columns: int = 56,
             window_s: float = 5.0) -> list[str]:
    """A compact magnitude-over-time strip for the seconds before the trigger.

    The point is to see at a glance whether anything at all arrived from the
    device near the moment the cursor jumped.
    """
    if not reports or not trigger_us:
        return []
    start_us = trigger_us - int(window_s * 1_000_000)
    recent = [r for r in reports if r["us"] >= start_us]
    if not recent:
        return ["  (no motion in the last "
                f"{window_s:.0f} s before the trigger -- see above)"]
    span = max(1, trigger_us - start_us)
    buckets = [0] * columns
    for report in recent:
        index = int((report["us"] - start_us) / span * (columns - 1))
        index = min(max(index, 0), columns - 1)
        buckets[index] = max(buckets[index], report["disp"])
    peak = max(buckets) or 1
    rows = 6
    lines = [f"  peak displacement per column, {window_s:.0f} s -> trigger "
             f"(max {peak} units)"]
    for row in range(rows, 0, -1):
        threshold = peak * row / rows
        line = "".join("#" if value >= threshold else " " for value in buckets)
        lines.append(f"  |{line}|")
    lines.append("  +" + "-" * columns + "+")
    lines.append(f"   {-window_s:.0f}s" + " " * (columns - 8) + "trigger^")
    return lines


def render_capture(header: dict, events, jump_floor: int = JUMP_FLOOR,
                   outlier_ratio: float = OUTLIER_RATIO,
                   top: int = 10) -> str:
    """Human-readable analysis of one capture."""
    analysis = analyze_capture(header, events, jump_floor, outlier_ratio)
    lines: list[str] = []
    lines.append(f"capture {analysis['capture_id']}")
    lines.append("=" * 68)
    lines.append(f"triggered    : {_fmt_time(analysis['realtime'])} "
                 f"({analysis['trigger_kind']})")
    if analysis["note"]:
        lines.append(f"note         : {analysis['note']}")
    lines.append(f"events       : {analysis['event_count']} "
                 f"({analysis['motion_reports']} motion reports)")
    if analysis["syn_dropped"]:
        lines.append(f"SYN_DROPPED  : {analysis['syn_dropped']}  <-- coverage gap")
    if analysis["device_open"] is False:
        lines.append("device       : CLOSED during this capture")
    auto = analysis.get("auto_trigger")
    if auto:
        lines.append(f"tripped by   : {auto.get('kind')} "
                     f"dx={auto.get('dx')} dy={auto.get('dy')} "
                     f"(limit {auto.get('limit')})")
    lines.append("")

    lines.append("VERDICT")
    lines.append("-" * 68)
    lines.append(f"  {analysis['headline']}")
    lines.append("")
    for chunk in _wrap(analysis["detail"], 66):
        lines.append(f"  {chunk}")
    lines.append("")

    bursts = analysis.get("bursts") or []
    if bursts:
        lines.append(f"sustained bursts ({len(bursts)} found, floor "
                     f"{analysis['burst_floor']:.0f} units)")
        lines.append("-" * 68)
        lines.append(f"  {'start':>10} {'ms':>7} {'reports':>8} {'mean':>7} "
                     f"{'peak':>7} {'angle':>9} {'+/-':>7} {'mag cv':>7}  machine-like")
        for b in bursts:
            start = f"{b['start_offset_s']:+.3f}s" if b["start_offset_s"] is not None else "-"
            lines.append(f"  {start:>10} {b['duration_ms']:>7.0f} {b['reports']:>8} "
                         f"{b['mean']:>7.0f} {b['peak']:>7} {b['angle_deg']:>8.1f}d "
                         f"{b['angle_sd_deg']:>6.2f}d {b['magnitude_cv']:>7.3f}  "
                         f"{'YES' if b['machine_like'] else 'no'}")
        lines.append("")

    if analysis["motion_reports"]:
        lines.append("evidence")
        lines.append("-" * 68)
        lines.append(f"  peak displacement      : {analysis['peak']['disp']} units "
                     f"(dx={analysis['peak']['dx']}, dy={analysis['peak']['dy']})")
        if analysis["peak_offset_s"] is not None:
            lines.append(f"  when                   : "
                         f"{analysis['peak_offset_s']:+.3f} s relative to the trigger")
        lines.append(f"  this capture's median  : {analysis['baseline_median']} units")
        lines.append(f"  this capture's p99     : "
                     f"{analysis['baseline_excluding_peak_p99']} units "
                     f"(excluding the peak)")
        lines.append(f"  peak / p99             : {_ratio_text(analysis['ratio'])} "
                     f"(>= {outlier_ratio}x counts as an outlier)")
        lines.append(f"  jump floor             : {jump_floor} units "
                     f"(a hard flick reaches 100-200)")
        lines.append(f"  longest gap between    : {analysis['max_gap_us']} us")
        lines.append("")

        ranked = sorted(analysis["reports"], key=lambda r: -r["disp"])[:top]
        lines.append(f"largest {len(ranked)} reports")
        lines.append("-" * 68)
        lines.append("      offset       dx       dy     disp    gap(us)")
        for report in ranked:
            offset = ((report["us"] - analysis["trigger_us"]) / 1e6
                      if analysis["trigger_us"] else 0.0)
            gap = "-" if report["gap_us"] is None else str(report["gap_us"])
            lines.append(f"  {offset:+10.3f}s {report['dx']:>8} {report['dy']:>8} "
                         f"{report['disp']:>8} {gap:>10}")
        lines.append("")
        strip = timeline(analysis["reports"], analysis["trigger_us"])
        if strip:
            lines.extend(strip)
            lines.append("")

    return "\n".join(lines)


def render_capture_list(entries) -> str:
    if not entries:
        return ("no captures yet.\n"
                "Press Pause/Break when the cursor jumps, wait ~2 s, and run "
                "this again.")
    lines = ["captures (newest first)", "=" * 68]
    lines.append(f"  {'when':<20} {'kind':<7} {'events':>8}  note")
    for entry in entries:
        if not entry.get("readable", True):
            lines.append(f"  {entry['name']}  <unreadable: {entry.get('error')}>")
            continue
        when = _fmt_time(entry.get("realtime") or entry.get("mtime"))
        lines.append(f"  {when:<20} {str(entry.get('trigger_kind') or '-'):<7} "
                     f"{str(entry.get('event_count') or 0):>8}  "
                     f"{entry.get('note') or ''}")
    lines.append("")
    lines.append("  mouse_trap show            # analyse the newest")
    lines.append("  mouse_trap show <path>     # analyse a specific one")
    return "\n".join(lines)


def _wrap(text: str, width: int) -> list[str]:
    import textwrap
    return textwrap.wrap(text, width) or [""]


# ==========================================================================
# `mouse_trap check` -- the turnkey path.
#
# Hit the key when the cursor jumps, run this a few seconds or a few minutes
# later, read one screen, and get a small self-describing file to hand to an
# LLM.  Nothing here needs a learn period or a calibrated threshold.
# ==========================================================================

#: a sustained runaway is the device itself; RF corruption cannot sustain
SUSTAINED_LABEL = "HARDWARE (the device itself)"

VERDICT_LABELS = {
    VERDICT_HARDWARE: "HARDWARE / RF",
    VERDICT_SOFTWARE: "SOFTWARE (pointer warped above the kernel)",
    VERDICT_INCONCLUSIVE: "INCONCLUSIVE",
    VERDICT_NO_DATA: "NO DATA",
}

#: A sustained runaway points at the device itself rather than the link: a
#: dropped or corrupted packet yields one bad report, never hundreds that
#: agree with each other.
SUSTAINED_NEXT_STEPS = [
    "The device reported motion that did not happen, for long enough that a",
    "corrupted packet cannot explain it -- a lost packet gives one bad report,",
    "not hundreds that agree. Suspect the sensor or its firmware:",
    "  1. Clean the sensor lens and try a different surface. Debris causing",
    "     tracking runaway is the cheapest explanation.",
    "  2. Run the mouse wired for a day. If it still happens on cable, the",
    "     wireless link is exonerated and it is the mouse.",
    "  3. Check for a firmware update from the vendor.",
    "  4. If it persists, the mouse is faulty. Keep these captures as",
    "     evidence for a warranty claim.",
]

VERDICT_NEXT_STEPS = {
    VERDICT_HARDWARE: [
        "Move the Lightspeed receiver out of the dock into a direct",
        "motherboard USB2 port, ideally on a short extension near the mouse.",
        "If the jumps stop, the RF hypothesis is confirmed. If they do not,",
        "run the mouse wired for a few days to separate RF from firmware.",
    ],
    VERDICT_SOFTWARE: [
        "Nothing from the device explains this, so the pointer was warped by",
        "the compositor or an application. Note what had focus at the time.",
        "Repeat a few times: if it always coincides with the same app or the",
        "same window action, that is the culprit.",
    ],
    VERDICT_INCONCLUSIVE: [
        "Capture again. If the cursor visibly teleported, try to hit the key",
        "faster, and keep the mouse still afterwards so the jump stands out",
        "against a quiet background.",
    ],
    VERDICT_NO_DATA: [
        "Check that the daemon is running and the device is open:",
        "  mouse_trap status",
        "If device shows [closed], the receiver is unplugged or the path in",
        "/etc/mouse_trap.conf is wrong.",
    ],
}

BRIEFING = (
    "This is a diagnostic capture from `mouse_trap`, a read-only Linux evdev "
    "recorder. Its single purpose: a user's mouse cursor intermittently "
    "teleports (usually toward the top or top-left of a 4096x1152 logical "
    "desktop). The user presses a key the moment it happens, which saves the "
    "preceding ~60 seconds of raw kernel input events. The question this data "
    "answers is: DID THE KERNEL'S EVDEV STREAM CONTAIN A CORRESPONDINGLY HUGE "
    "RELATIVE DELTA AT THAT MOMENT? If yes, the device or its 2.4 GHz "
    "Lightspeed wireless link genuinely reported that motion, so the cause is "
    "hardware, RF interference or firmware. If no, something above the kernel "
    "warped the pointer, so the cause is the compositor (KWin/Wayland) or an "
    "application. Deltas are relative motion in device units, one report per "
    "~1 ms at 1000 Hz. 'displacement' is sqrt(dx^2+dy^2). A hard flick "
    "legitimately reaches 100-200 units in a single report, so only much "
    "larger values are anomalous. The peak is compared against the 99th "
    "percentile of every other report in the same capture, which acts as a "
    "control group recorded seconds earlier under identical conditions. A "
    "long inter-report gap immediately before a spike is the fingerprint of a "
    "dropped RF packet; a spike with no preceding gap points to corruption or "
"a parsing fault instead. A 'runaway' block, when present, is the "
"stronger finding: the device emitted many consecutive reports holding a "
"near-constant direction and magnitude, which a hand cannot produce and a "
"corrupted packet cannot explain, since a lost packet yields one bad "
"report rather than hundreds that agree."
)


def build_digest(analysis: dict, header: dict, top: int = 40,
                 kernel_log_lines: int = 40) -> dict:
    """A small self-describing bundle to paste into an LLM.

    The raw capture can be tens of MB; this is the same evidence at a few KB,
    with enough framing that a model needs no further explanation.
    """
    context = header.get("context") or {}
    ranked = sorted(analysis.get("reports") or [], key=lambda r: -r["disp"])[:top]
    trigger_us = analysis.get("trigger_us") or 0
    return {
        "briefing": BRIEFING,
        "verdict": analysis["verdict"],
        "verdict_label": VERDICT_LABELS.get(analysis["verdict"]),
        "headline": analysis["headline"],
        "detail": analysis["detail"],
        "capture": {
            "id": analysis.get("capture_id"),
            "trigger_kind": analysis.get("trigger_kind"),
            "triggered_at": _fmt_time(analysis.get("realtime")),
            "realtime_epoch": analysis.get("realtime"),
            "user_note": analysis.get("note"),
            "events_recorded": analysis.get("event_count"),
            "motion_reports": analysis.get("motion_reports"),
            "auto_trigger": analysis.get("auto_trigger"),
        },
        "evidence": {
            "peak_displacement_units": (analysis.get("peak") or {}).get("disp"),
            "peak_dx": (analysis.get("peak") or {}).get("dx"),
            "peak_dy": (analysis.get("peak") or {}).get("dy"),
            "peak_seconds_relative_to_keypress": analysis.get("peak_offset_s"),
            "gap_before_peak_us": (analysis.get("peak") or {}).get("gap_us"),
            "same_capture_median_units": analysis.get("baseline_median"),
            "same_capture_p99_excluding_peak": analysis.get(
                "baseline_excluding_peak_p99"),
            "peak_over_p99_ratio": analysis.get("ratio"),
            "longest_inter_report_gap_us": analysis.get("max_gap_us"),
            "jump_floor_units": analysis.get("jump_floor"),
            "outlier_ratio_required": analysis.get("outlier_ratio_required"),
            "syn_dropped_in_run": analysis.get("syn_dropped"),
        },
        "sustained_bursts": analysis.get("bursts"),
        "runaway": analysis.get("runaway"),
        "pattern": analysis.get("pattern"),
        "largest_reports": [
            {
                "seconds_relative_to_keypress": round(
                    (r["us"] - trigger_us) / 1e6, 6) if trigger_us else None,
                "dx": r["dx"], "dy": r["dy"], "displacement": r["disp"],
                "gap_before_us": r["gap_us"],
            }
            for r in ranked
        ],
        "system": {
            "device_path": context.get("device_path"),
            "device_open": context.get("device_open"),
            "mode": context.get("mode"),
            "usb_receiver": context.get("usb"),
            "kernel_log_tail": (context.get("kernel_log") or [])[-kernel_log_lines:],
        },
        "daemon_self_stats": header.get("self_stats"),
        "games_running": header.get("games"),
        "source_capture_file": analysis.get("source_path"),
    }


def render_check(analysis: dict, age_seconds: float | None,
                 digest_path: str | None, digest_bytes: int | None,
                 capture_path: str, stale_after: float = 3600.0) -> str:
    """One screen: what happened, the evidence, and what to do next."""
    rule = "-" * 68
    lines = [rule, " mouse_trap check", rule, ""]

    when = _fmt_time(analysis.get("realtime"))
    age = f"({_fmt_age(age_seconds)})" if age_seconds is not None else ""
    lines.append(f"  Capture    {analysis.get('capture_id')}")
    lines.append(f"  Triggered  {when} {age}".rstrip())
    if analysis.get("note"):
        lines.append(f"  Your note  {analysis['note']}")
    lines.append(f"  Recorded   {analysis.get('event_count')} events, "
                 f"{analysis.get('motion_reports')} motion reports")
    lines.append("")

    if age_seconds is not None and age_seconds > stale_after:
        lines.append(f"  !! The newest capture is {_fmt_age(age_seconds)} old. If you just")
        lines.append("     pressed the key, it did not reach the daemon -- check")
        lines.append("     `mouse_trap status` and the Pause binding.")
        lines.append("")

    label = (SUSTAINED_LABEL if analysis.get("pattern") == "sustained"
             else VERDICT_LABELS.get(analysis["verdict"]))
    lines.append(f"  RESULT     {label}")
    lines.append("")
    for chunk in _wrap(analysis["headline"], 58):
        lines.append(f"             {chunk}")
    lines.append("")
    for chunk in _wrap(analysis["detail"], 58):
        lines.append(f"             {chunk}")
    lines.append("")

    runaway = analysis.get("runaway")
    if runaway:
        lines.append("  Sustained runaway")
        lines.append(f"    duration               {runaway['duration_ms']} ms "
                     f"over {runaway['reports']} consecutive reports")
        lines.append(f"    mean / peak            {runaway['mean']} / "
                     f"{runaway['peak']} units per report")
        lines.append(f"    direction held         {runaway['angle_deg']}deg "
                     f"+/- {runaway['angle_sd_deg']}deg for the whole run")
        lines.append(f"    magnitude variation    "
                     f"{runaway['magnitude_cv']} (a hand ramps; this does not)")
        lines.append(f"    total motion           "
                     f"{runaway['total_displacement']} units")
        lines.append("")

    if analysis.get("motion_reports"):
        peak = analysis["peak"]
        lines.append("  Evidence")
        lines.append(f"    peak displacement      {peak['disp']} units "
                     f"(dx={peak['dx']}, dy={peak['dy']})")
        if analysis.get("peak_offset_s") is not None:
            lines.append(f"    when                   "
                         f"{analysis['peak_offset_s']:+.3f} s from your key press")
        lines.append(f"    normal for this window  median "
                     f"{analysis['baseline_median']}, p99 "
                     f"{analysis['baseline_excluding_peak_p99']} units")
        lines.append(f"    peak / p99             "
                     f"{_ratio_text(analysis['ratio'])}")
        gap = peak.get("gap_us")
        if gap is not None:
            note = "  <-- RF dropout fingerprint" if gap >= 8000 else ""
            lines.append(f"    gap before the peak    {gap} us{note}")
        lines.append("")

    lines.append("  What to do next")
    steps = (SUSTAINED_NEXT_STEPS if analysis.get("pattern") == "sustained"
             else VERDICT_NEXT_STEPS.get(analysis["verdict"], []))
    for step in steps:
        lines.append(f"    {step}")
    lines.append("")

    lines.append("  Data")
    lines.append(f"    full capture   {capture_path}")
    if digest_path:
        size = f" ({digest_bytes // 1024} KB)" if digest_bytes else ""
        lines.append(f"    LLM digest     {digest_path}{size}")
        lines.append("    That digest is self-describing -- paste it into a chat and")
        lines.append("    ask what it shows. No further explanation needed.")
    lines.append("")
    lines.append("  More detail:  mouse_trap show          (full analysis)")
    lines.append("                mouse_trap list          (all captures)")
    lines.append(rule)
    return "\n".join(lines)


def _fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "unknown age"
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f} seconds ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} minutes ago"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} hours ago"
    return f"{seconds / 86400:.1f} days ago"
