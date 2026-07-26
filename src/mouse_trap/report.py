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

    lines.append("percentiles  (each value is the upper bound of the bucket the")
    lines.append("              percentile falls in, so pNN can exceed the max above)")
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

VERDICT_HARDWARE = "hardware"
VERDICT_SOFTWARE = "software"
VERDICT_INCONCLUSIVE = "inconclusive"
VERDICT_NO_DATA = "no_data"
#: Layer 2 only: nothing large reached the kernel, but something large reached
#: the compositor, so the motion was introduced in between
VERDICT_ACCELERATION = "acceleration"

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


def split_layers(events):
    """Separate Layer 1 (evdev) records from Layer 2 (libinput) records.

    Layer 2 entries carry ``"li"``; Layer 1 entries carry ``"t"``. A reader
    that knows only about Layer 1 ignores the rest automatically.
    """
    layer1, layer2 = [], []
    for event in events:
        (layer2 if event.get("li") else layer1).append(event)
    return layer1, layer2


def analyze_layer2(entries, jump_floor: int) -> dict:
    """What the compositor was about to receive.

    The interesting quantity is the peak accelerated displacement. If that is
    large while the kernel saw nothing unusual, the motion was manufactured
    between evdev and the compositor -- which is a far more specific answer
    than "something above the kernel".
    """
    if not entries:
        return {"available": False}
    disps = [(e["dx"] ** 2 + e["dy"] ** 2) ** 0.5 for e in entries]
    index = max(range(len(disps)), key=lambda i: disps[i])
    peak = entries[index]
    ordered = sorted(disps)
    result = {
        "available": True,
        "events": len(entries),
        "peak_displacement": round(disps[index], 2),
        "peak_dx": peak["dx"],
        "peak_dy": peak["dy"],
        "peak_us": peak["us"],
        "p99": round(_percentile(ordered[:-1] or [0.0], 99.0), 2),
        "exceeds_floor": disps[index] >= jump_floor,
    }
    if "ux" in peak:
        result["peak_unaccelerated"] = round(
            (peak["ux"] ** 2 + peak["uy"] ** 2) ** 0.5, 2)
        # with a flat acceleration profile these track each other; a large
        # accelerated value against a small unaccelerated one is acceleration
        # amplifying something small, not the device reporting something big
        if result["peak_unaccelerated"] > 0:
            result["amplification"] = round(
                disps[index] / result["peak_unaccelerated"], 2)
    return result


def analyze_capture(header: dict, events, jump_floor: int = JUMP_FLOOR,
                    outlier_ratio: float = OUTLIER_RATIO) -> dict:
    """Answer the one question the tool exists to answer, for one capture.

    Returns a verdict plus the evidence behind it.  Every threshold used is
    reported alongside the conclusion so nothing is hidden in a constant.
    """
    layer1_events, layer2_events = split_layers(events)
    reports = reports_from_events(layer1_events)
    layer2 = analyze_layer2(layer2_events, jump_floor)
    trigger_us = int(float(header.get("realtime") or 0) * 1_000_000)
    self_stats = header.get("self_stats") or {}
    syn_dropped = self_stats.get("syn_dropped") or 0

    result = {
        "capture_id": header.get("capture_id"),
        "trigger_kind": header.get("trigger_kind"),
        "note": header.get("note"),
        "realtime": header.get("realtime"),
        "trigger_us": trigger_us,
        "event_count": len(layer1_events),
        "motion_reports": len(reports),
        "layer2": layer2,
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
    baseline_p99 = _percentile(displacements, 99.0)
    baseline_median = _percentile(displacements, 50.0)
    # Compare the peak against the capture's own distribution excluding itself,
    # so a single outlier cannot inflate the baseline it is measured against.
    others = displacements[:-1] or [0]
    others_p99 = _percentile(others, 99.0)
    ratio = (peak["disp"] / others_p99) if others_p99 > 0 else None

    result.update(
        peak=peak,
        peak_offset_s=(peak["us"] - trigger_us) / 1e6 if trigger_us else None,
        baseline_p99=baseline_p99,
        baseline_median=baseline_median,
        baseline_excluding_peak_p99=others_p99,
        ratio=ratio,
        max_gap_us=max((r["gap_us"] or 0) for r in reports),
    )

    stands_out = ratio is None or ratio >= outlier_ratio
    above_floor = peak["disp"] >= jump_floor

    if syn_dropped:
        result.update(
            verdict=VERDICT_INCONCLUSIVE,
            headline=f"Coverage gap: {syn_dropped} SYN_DROPPED in this run.",
            detail=(
                "The kernel overwrote events before mouse_trap read them, so "
                "an absent delta cannot be trusted as evidence. Halve "
                "batch_window_ms (PLACEHOLDER P1) and capture again."),
        )
    elif above_floor and stands_out:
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
                f"other report in this same capture ({others_p99}). The device "
                f"or its wireless link genuinely reported that motion, so the "
                f"cause is hardware, RF or firmware -- not the compositor.{rf}"),
        )
    elif above_floor:
        result.update(
            verdict=VERDICT_INCONCLUSIVE,
            headline=(f"Largest report was {peak['disp']} units, but the rest "
                      f"of the capture is comparable."),
            detail=(
                f"It is only {_ratio_text(ratio)} this capture's p99 "
                f"({others_p99}), so it does not stand out as categorically "
                f"different -- consistent with a hard flick. If the cursor "
                f"visibly teleported here, capture again while holding the "
                f"mouse still."),
        )
    elif layer2.get("exceeds_floor"):
        result.update(
            verdict=VERDICT_ACCELERATION,
            headline=(f"Nothing large reached the kernel ({peak['disp']} units), "
                      f"but libinput emitted {layer2['peak_displacement']} "
                      f"toward the compositor."),
            detail=(
                f"The device did not report that motion, yet it existed by the "
                f"time libinput had finished with it, so it was introduced "
                f"between evdev and the compositor -- pointer acceleration or "
                f"the driver stack, not the mouse and not the compositor."
                + (f" libinput's own unaccelerated figure was "
                   f"{layer2['peak_unaccelerated']}, an amplification of "
                   f"{layer2['amplification']}x."
                   if "amplification" in layer2 else "")),
        )
    else:
        detail = (
            f"That is ordinary motion, well under the {jump_floor}-unit "
            f"floor a hard flick already exceeds. If the cursor jumped "
            f"during this window, nothing from the device explains it, so "
            f"something above the kernel warped the pointer -- the "
            f"compositor or an application.")
        if layer2.get("available"):
            detail += (
                f" Layer 2 agrees: libinput's largest output was only "
                f"{layer2['peak_displacement']}, so the acceleration path is "
                f"ruled out too and the compositor is the remaining suspect.")
        else:
            detail += (
                " Layer 2 was not recording, so the acceleration path between "
                "evdev and the compositor has not been ruled out -- enable "
                "[libinput] and capture again to narrow it further.")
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

    layer2 = analysis.get("layer2") or {}
    if layer2.get("available"):
        lines.append("layer 2 (post-acceleration)")
        lines.append("-" * 68)
        lines.append(f"  events                 : {layer2['events']}")
        lines.append(f"  peak displacement      : {layer2['peak_displacement']} "
                     f"(dx={layer2['peak_dx']}, dy={layer2['peak_dy']})")
        lines.append(f"  p99 excluding the peak : {layer2['p99']}")
        if "peak_unaccelerated" in layer2:
            lines.append(f"  unaccelerated at peak  : "
                         f"{layer2['peak_unaccelerated']} "
                         f"({layer2.get('amplification', '-')}x amplification)")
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

VERDICT_LABELS = {
    VERDICT_HARDWARE: "HARDWARE / RF",
    VERDICT_SOFTWARE: "SOFTWARE (pointer warped above the kernel)",
    VERDICT_INCONCLUSIVE: "INCONCLUSIVE",
    VERDICT_NO_DATA: "NO DATA",
    VERDICT_ACCELERATION: "ACCELERATION / DRIVER (between kernel and compositor)",
}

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
    VERDICT_ACCELERATION: [
        "The mouse is not at fault and neither is the compositor. Try a",
        "different pointer acceleration profile (flat vs adaptive) and see",
        "whether the jumps change character:",
        "  kcmshell6 kcm_mouse      # or your desktop's pointer settings",
        "If flat acceleration stops it, the fault is in the acceleration",
        "curve. Report it against libinput with this capture attached.",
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
    "a parsing fault instead. When a 'layer2' block is present it shows what "
    "libinput produced after pointer acceleration, i.e. what the compositor "
    "was about to act on: a large value there against a small one from the "
    "kernel means the motion was manufactured between the two."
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
        "layer2_post_acceleration": analysis.get("layer2"),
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

    lines.append(f"  RESULT     {VERDICT_LABELS.get(analysis['verdict'])}")
    lines.append("")
    for chunk in _wrap(analysis["headline"], 58):
        lines.append(f"             {chunk}")
    lines.append("")
    for chunk in _wrap(analysis["detail"], 58):
        lines.append(f"             {chunk}")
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

    layer2 = analysis.get("layer2") or {}
    if layer2.get("available"):
        lines.append(f"  Layer 2 (post-acceleration)")
        lines.append(f"    peak toward compositor {layer2['peak_displacement']} "
                     f"(dx={layer2['peak_dx']}, dy={layer2['peak_dy']})")
        if "amplification" in layer2:
            lines.append(f"    amplification          "
                         f"{layer2['amplification']}x over unaccelerated")
        lines.append("")

    lines.append("  What to do next")
    for step in VERDICT_NEXT_STEPS.get(analysis["verdict"], []):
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
