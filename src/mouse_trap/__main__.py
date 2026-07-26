"""CLI dispatch (DOCUMENTATION.md §7, plus the turnkey commands).

The everyday path is three steps and needs no calibration or learn period:

    1. the cursor jumps -> press Pause/Break        (or `mouse_trap trigger`)
    2. `mouse_trap check`                           one screen + an LLM digest
    3. `mouse_trap show`                            the full analysis

    daemon     root  run the daemon in the foreground
    trigger    user  send TRIGGER -- this sits on the Pause key, keep it fast
    check      user  analyse the newest capture and write a shareable digest
    show       user  detailed analysis of one capture
    list       user  every capture, newest first
    status     user  send STATUS and pretty-print
    reload     user  re-read the config without restarting
    report     user  render histogram.json + recommended thresholds
    layer2     root  verify Layer 2 against the local libinput build
    scan       root  one-shot game classification dump
    calibrate  root  measure the real kernel evdev buffer size (resolves P1)
    pause/resume  user  manual override for testing

Every subcommand is a plain function taking parsed args and returning an exit
code, so the CLI is testable without spawning processes.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time

from . import config as config_module
from . import evdev as ev
from . import __version__

LOG_FORMAT = "%(message)s"


def _package_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def report_module_jump_floor() -> int:
    from .report import JUMP_FLOOR
    return JUMP_FLOOR


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(level=level, format=LOG_FORMAT, stream=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mouse_trap",
        description="Read-only evdev jump diagnostic for a teleporting cursor.")
    parser.add_argument("--config", default=config_module.DEFAULT_CONFIG_PATH,
                        help="config file path (default: %(default)s)")
    # Show where this copy lives: /usr/local/lib/... is the installed one, a
    # checkout is not.  A stale install silently running old code is otherwise
    # invisible, and cost a real debugging session.
    parser.add_argument("--version", action="version",
                        version=f"{__version__} (from {_package_dir()})")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("daemon", help="run the daemon in the foreground")

    trigger = sub.add_parser("trigger", help="request a capture now")
    trigger.add_argument("note", nargs="*", help="free-text note for the capture")

    sub.add_parser("status", help="print daemon status")

    check = sub.add_parser(
        "check", help="did the last jump come from the hardware? (start here)")
    check.add_argument("capture", nargs="?", default=None,
                       help="capture file (default: the most recent one)")
    check.add_argument("--digest", default=None,
                       help="where to write the LLM digest "
                            "(default: a temp file; '-' to skip)")
    check.add_argument("--stale-after", type=float, default=3600.0,
                       help="warn if the newest capture is older than this "
                            "many seconds (default: %(default)s)")
    check.add_argument("--jump-floor", type=int, default=None)
    check.add_argument("--outlier-ratio", type=float, default=None)

    show = sub.add_parser(
        "show", help="analyse a capture: did a huge delta reach the kernel?")
    show.add_argument("capture", nargs="?", default=None,
                      help="capture file (default: the most recent one)")
    show.add_argument("--json", action="store_true",
                      help="emit the analysis as JSON")
    show.add_argument("--jump-floor", type=int, default=None,
                      help="units below which nothing counts as a jump "
                           "(default: %d)" % report_module_jump_floor())
    show.add_argument("--outlier-ratio", type=float, default=None,
                      help="how far the peak must exceed the capture's own p99")
    show.add_argument("--top", type=int, default=10,
                      help="how many of the largest reports to list")

    listing = sub.add_parser("list", help="list captures, newest first")
    listing.add_argument("--json", action="store_true")

    sub.add_parser("reload", help="re-read the config without restarting")

    layer2 = sub.add_parser(
        "layer2", help="verify Layer 2 parses this machine's libinput output")
    layer2.add_argument("--seconds", type=float, default=3.0,
                        help="how long to sample (default: %(default)s)")
    layer2.add_argument("--raw", action="store_true",
                        help="also print lines the parser did not understand")

    report = sub.add_parser("report", help="render the learn-mode histogram")
    report.add_argument("--safety", type=float, default=2.0,
                        help="safety factor over p99.9 (default: %(default)s)")
    report.add_argument("--json", action="store_true",
                        help="emit the recommendation as JSON")
    report.add_argument("--path", default=None, help="histogram.json path override")

    scan = sub.add_parser("scan", help="one-shot game classification dump")
    scan.add_argument("--proc", default="/proc", help="proc root (for testing)")
    scan.add_argument("--json", action="store_true")

    calibrate = sub.add_parser(
        "calibrate", help="measure the kernel evdev buffer size (P1)")
    calibrate.add_argument("--max-stall", type=float, default=0.300,
                           help="longest probe in seconds (default: %(default)s)")
    calibrate.add_argument("--rounds", type=int, default=3,
                           help="how many times to repeat the probe schedule "
                                "(default: %(default)s)")
    calibrate.add_argument("--yes", action="store_true",
                           help="do not wait for the user to press Enter")

    pause = sub.add_parser("pause", help="manually pause monitoring")
    pause.add_argument("seconds", nargs="?", type=float, default=None)

    sub.add_parser("resume", help="clear a manual pause")
    return parser


# --------------------------------------------------------------------------
# subcommands
# --------------------------------------------------------------------------

def cmd_daemon(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    from .control import ControlSocketError
    from .daemon import build_daemon, ensure_directories

    _configure_logging(cfg.logging.level)
    for problem in ensure_directories(cfg):
        print(f"warning: {problem}", file=err)
    daemon = build_daemon(cfg)
    try:
        daemon.run()
    except PermissionError as exc:
        print(f"mouse_trap daemon: permission denied ({exc}); run as root", file=err)
        return 1
    except ControlSocketError as exc:
        print(f"mouse_trap daemon: {exc}", file=err)
        return 1
    return 0


def _client(cfg):
    from .control import ControlClient
    return ControlClient(cfg.control.socket_path)


def _request(cfg, line, err) -> tuple[int, str]:
    try:
        reply = _client(cfg).request(line)
    except FileNotFoundError:
        print(f"mouse_trap: control socket {cfg.control.socket_path} not found "
              f"(is the daemon running?)", file=err)
        return 2, ""
    except PermissionError:
        print(f"mouse_trap: permission denied on {cfg.control.socket_path} "
              f"(check the socket group -- P7)", file=err)
        return 2, ""
    except OSError as exc:
        print(f"mouse_trap: control socket error: {exc}", file=err)
        return 2, ""
    return (0 if reply.startswith("OK") or reply == "PONG" or reply.startswith("{")
            else 1), reply


def cmd_trigger(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    note = " ".join(args.note).strip()
    code, reply = _request(cfg, f"TRIGGER {note}".strip(), err)
    if reply:
        print(reply, file=out)
    return code


def cmd_status(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    code, reply = _request(cfg, "STATUS", err)
    if code or not reply:
        return code or 1
    try:
        data = json.loads(reply)
    except ValueError:
        print(reply, file=out)
        return 1
    print(format_status(data), file=out)
    return 0


def format_status(data: dict) -> str:
    lines = []
    lines.append(f"state        : {data.get('state')}"
                 f"  (mode={data.get('mode')})")
    lines.append(f"device       : {data.get('device')} "
                 f"[{'open' if data.get('device_open') else 'closed'}]")
    uptime = float(data.get("uptime_seconds") or 0)
    lines.append(f"uptime       : {uptime / 3600:.2f} h")
    lines.append(f"coverage     : {float(data.get('coverage') or 0) * 100:.2f}% "
                 f"(active {data.get('active_seconds')}s / "
                 f"paused {data.get('paused_seconds')}s / "
                 f"absent {data.get('absent_seconds')}s)")
    if data.get("games"):
        lines.append(f"games        : {', '.join(data['games'])}")
    lines.append(f"reports      : {data.get('reports')}")
    lines.append(f"ring         : {data.get('ring_events')} / "
                 f"{data.get('ring_capacity')} events")
    threshold = data.get("threshold", {})
    lines.append(f"threshold    : {'active' if threshold.get('active') else 'inert'}"
                 f" single={threshold.get('single_report_delta')}"
                 f" window={threshold.get('window_displacement')}"
                 f"/{threshold.get('window_ms')}ms")
    captures = data.get("captures", {})
    lines.append(f"captures     : {captures.get('written')} written, "
                 f"{captures.get('rejected_debounce')} debounced, "
                 f"{captures.get('rejected_rate_limit')} rate-limited, "
                 f"{captures.get('rotated')} rotated")
    self_stats = data.get("self", {})
    lines.append(f"drains       : {self_stats.get('drains')} "
                 f"(max {self_stats.get('max_events_per_drain')}/"
                 f"{self_stats.get('kernel_buffer_events')} events, "
                 f"window {self_stats.get('batch_window_ms')} ms)")
    lines.append(f"SYN_DROPPED  : {self_stats.get('syn_dropped')}")
    # Percentiles are bucket upper bounds, so a pNN can read higher than the
    # observed max.  Say so rather than let it look like a bug.
    lines.append(f"wake->drain  : p50<={self_stats.get('wake_to_drain_p50_us')}us "
                 f"p99<={self_stats.get('wake_to_drain_p99_us')}us "
                 f"max={self_stats.get('max_wake_to_drain_us')}us "
                 f"(pNN = upper bound)")
    lines.append(f"device events: {self_stats.get('connects')} connects, "
                 f"{self_stats.get('disconnects')} disconnects")
    lines.append(f"layer 2      : {format_layer2(self_stats.get('layer2'))}")
    return "\n".join(lines)


def format_layer2(stats) -> str:
    """One line for the post-acceleration layer, including whether it is on.

    Silence here is what let an enable path that did nothing go unnoticed, so
    the disabled case is stated explicitly rather than omitted.
    """
    if not stats:
        return "unknown (not reported)"
    if not stats.get("running"):
        if stats.get("enabled") is False:
            return "disabled ([libinput] enabled = true to turn on)"
        return "enabled but not running"
    held = stats.get("held_events", 0)
    rate = stats.get("parse_rate")
    detail = f"{held} events held"
    if rate is not None:
        detail += f", {rate * 100:.1f}% of lines parsed"
    return f"running ({detail})"


def cmd_report(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    from .histogram import Histogram, recommend_thresholds
    from .report import render

    path = args.path or cfg.histogram_path
    if not os.path.exists(path):
        print(f"mouse_trap: no histogram at {path} (has the daemon run?)", file=err)
        return 2
    if not os.access(path, os.R_OK):
        # loading falls back to an empty histogram on any read error, which
        # would render as "no data collected" -- the opposite of the truth
        print(f"mouse_trap: cannot read {path} (permission denied).\n"
              f"Fix it with:  sudo chmod 0644 {path}", file=err)
        return 2
    hist = Histogram.load(path)
    if args.json:
        print(json.dumps(recommend_thresholds(hist, safety=args.safety), indent=2),
              file=out)
    else:
        print(render(hist, safety=args.safety), file=out)
    return 0


def cmd_check(args, cfg, out=sys.stdout, err=sys.stderr, clock=None) -> int:
    """The turnkey path: hit the key, run this, read one screen.

    Needs no learn period and no calibrated threshold -- the capture's own
    surrounding motion is the control group.
    """
    from .capture import CaptureReadError, read_capture, scan_capture_dir
    from .clock import Clock
    from .report import (JUMP_FLOOR, OUTLIER_RATIO, analyze_capture,
                         build_digest, render_check)

    clock = clock or Clock()
    path = args.capture
    age = None
    if path is None:
        entries = scan_capture_dir(cfg.captures_dir)
        if not entries:
            print(f"mouse_trap: no captures in {cfg.captures_dir} yet.\n"
                  f"\n"
                  f"  1. Check the daemon is running:  mouse_trap status\n"
                  f"  2. Press Pause/Break (or run `mouse_trap trigger`)\n"
                  f"  3. Wait ~2 seconds, then run this again.", file=err)
            return 2
        newest = entries[0]
        path = newest["path"]
        if newest.get("realtime"):
            age = clock.realtime() - float(newest["realtime"])
    try:
        header, events = read_capture(path)
    except CaptureReadError as exc:
        print(f"mouse_trap: {exc}", file=err)
        return 2

    floor = args.jump_floor if args.jump_floor is not None else JUMP_FLOOR
    ratio = (args.outlier_ratio if args.outlier_ratio is not None
             else OUTLIER_RATIO)
    analysis = analyze_capture(header, events, floor, ratio)
    analysis["source_path"] = os.path.abspath(path)

    digest_path, digest_bytes = None, None
    if args.digest != "-":
        digest = build_digest(analysis, header)
        digest_path = args.digest or os.path.join(
            tempfile.gettempdir(),
            f"mouse_trap-digest-{analysis.get('capture_id') or 'capture'}.json")
        try:
            with open(digest_path, "w", encoding="utf-8") as handle:
                json.dump(digest, handle, indent=2, default=str)
            digest_bytes = os.path.getsize(digest_path)
        except OSError as exc:
            print(f"warning: could not write the digest to {digest_path}: {exc}",
                  file=err)
            digest_path = None

    print(render_check(analysis, age, digest_path, digest_bytes,
                       os.path.abspath(path), stale_after=args.stale_after),
          file=out)
    return 0


def cmd_show(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    """Analyse one capture.  Needs no calibration and no learn period: the
    capture's own surrounding motion is the baseline."""
    from .capture import CaptureReadError, latest_capture, read_capture
    from .report import (JUMP_FLOOR, OUTLIER_RATIO, analyze_capture,
                         render_capture)

    path = args.capture
    if path is None:
        path = latest_capture(cfg.captures_dir)
        if path is None:
            print(f"mouse_trap: no captures in {cfg.captures_dir}.\n"
                  f"Press Pause/Break when the cursor jumps, wait ~2 s, then "
                  f"run this again.", file=err)
            return 2
    try:
        header, events = read_capture(path)
    except CaptureReadError as exc:
        print(f"mouse_trap: {exc}", file=err)
        return 2

    floor = args.jump_floor if args.jump_floor is not None else JUMP_FLOOR
    ratio = (args.outlier_ratio if args.outlier_ratio is not None
             else OUTLIER_RATIO)
    if args.json:
        analysis = analyze_capture(header, events, floor, ratio)
        analysis.pop("reports", None)      # the bulk data is in the file itself
        print(json.dumps(analysis, indent=2, default=str), file=out)
    else:
        print(render_capture(header, events, floor, ratio, top=args.top),
              file=out)
    return 0


def cmd_list(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    from .capture import scan_capture_dir
    from .report import render_capture_list

    entries = scan_capture_dir(cfg.captures_dir)
    if args.json:
        print(json.dumps(entries, indent=2, default=str), file=out)
        return 0
    print(render_capture_list(entries), file=out)
    return 0


def cmd_reload(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    code, reply = _request(cfg, "RELOAD", err)
    if reply:
        print(reply, file=out)
    return code


def cmd_layer2(args, cfg, out=sys.stdout, err=sys.stderr,
               monitor=None, sleeper=time.sleep) -> int:
    """Confirm Layer 2 works against the locally installed libinput.

    The output format of `libinput debug-events` has shifted across releases,
    so the parser is deliberately tolerant -- and deliberately verifiable,
    rather than trusted.
    """
    from .clock import Clock
    from .libinput import LibinputMonitor, LibinputUnavailable, is_available

    if monitor is None:
        if not is_available(cfg.libinput.binary):
            print(f"mouse_trap layer2: {cfg.libinput.binary} not found. "
                  f"Install libinput-utils (Fedora) or libinput-tools (Debian).",
                  file=err)
            return 2
        monitor = LibinputMonitor(cfg.device.path, Clock(),
                                  binary=cfg.libinput.binary)
    try:
        monitor.start()
    except LibinputUnavailable as exc:
        print(f"mouse_trap layer2: {exc}", file=err)
        return 2

    print(f"Sampling libinput for {args.seconds:.1f} s -- move the mouse now.",
          file=out)
    deadline_steps = max(1, int(args.seconds / 0.1))
    for _ in range(deadline_steps):
        sleeper(0.1)
        monitor.drain()
    stats = monitor.stats()
    events = list(monitor.events)
    monitor.stop()

    print("", file=out)
    print(f"  lines seen     : {stats['lines_seen']}", file=out)
    print(f"  parsed as motion: {stats['lines_parsed']}", file=out)
    print(f"  not motion      : {stats['lines_unparsed']}", file=out)

    samples = getattr(monitor, "unparsed_samples", [])

    def show_samples():
        if not samples:
            return
        print("", file=out)
        print("  lines the parser did not understand:", file=out)
        for line in samples[:10]:
            print(f"    {line!r}", file=out)

    # A healthy sample is almost entirely motion: DEVICE_ADDED and friends are
    # a handful of lines at startup.  Anything else means the parser does not
    # match this libinput build, which is exactly what this command is for.
    rate = stats["parse_rate"] or 0.0
    if not events or rate < 0.5:
        print("", file=out)
        if stats["lines_seen"] == 0:
            print("  No output at all. Either the mouse was not moved, or "
                  "libinput could not open the device (it needs root).",
                  file=err)
        elif not events:
            print(f"  None of {stats['lines_seen']} lines parsed as pointer "
                  f"motion.", file=err)
        else:
            print(f"  Only {stats['lines_parsed']} of {stats['lines_seen']} "
                  f"lines parsed as pointer motion ({rate * 100:.1f}%). If you "
                  f"were moving the mouse, nearly all of them should have.",
                  file=err)
        print("  The output format varies between libinput releases; the "
              "samples below\n  show what this build emits.", file=err)
        show_samples()
        return 1

    print("", file=out)
    print("  sample of parsed motion (accelerated -> what the compositor acts on):",
          file=out)
    print(f"    {'offset':>10} {'dx':>9} {'dy':>9} {'unaccel dx':>11} "
          f"{'unaccel dy':>11}", file=out)
    for _stamp, ev in events[:8]:
        ux = "-" if ev.ux is None else f"{ev.ux:.2f}"
        uy = "-" if ev.uy is None else f"{ev.uy:.2f}"
        print(f"    {ev.offset:>9.3f}s {ev.dx:>9.2f} {ev.dy:>9.2f} "
              f"{ux:>11} {uy:>11}", file=out)
    if args.raw:
        show_samples()

    unaccel = sum(1 for _s, e in events if e.ux is not None)
    print("", file=out)
    if unaccel == 0:
        print("  NOTE: this libinput does not report unaccelerated values, "
              "so Layer 2 can compare against evdev but cannot measure "
              "amplification directly.", file=out)
    print(f"  Layer 2 works on this machine ({len(events)} motion events "
          f"parsed).", file=out)
    print("  Enable it with:  [libinput] enabled = true   in "
          f"{cfg.source_path or '/etc/mouse_trap.conf'}", file=out)
    print("  then:  mouse_trap reload", file=out)
    return 0


def cmd_scan(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    from .games import ProcessScanner

    scanner = ProcessScanner(cfg.games, proc_root=args.proc)
    started = time.perf_counter()
    result = scanner.scan()
    elapsed_ms = (time.perf_counter() - started) * 1000
    if args.json:
        payload = result.to_dict()
        payload["elapsed_ms"] = round(elapsed_ms, 3)
        print(json.dumps(payload, indent=2), file=out)
        return 0
    print(f"scanned {result.scanned} processes in {elapsed_ms:.2f} ms "
          f"({result.exe_reads} exe readlinks, {result.unreadable} unreadable)",
          file=out)
    print(f"game detected: {result.game_detected}", file=out)
    if result.matches:
        print("matches:", file=out)
        for match in result.matches:
            print(f"  {match.pid:>7}  {match.comm:<32} rule={match.rule} "
                  f"detail={match.detail} exe={match.exe or '-'}", file=out)
    if result.excluded:
        print("excluded (P2 -- refine this list from a real game launch):", file=out)
        for match in result.excluded:
            print(f"  {match.pid:>7}  {match.comm}", file=out)
    return 0


def cmd_calibrate(args, cfg, out=sys.stdout, err=sys.stderr,
                  source=None, sleeper=time.sleep, reader=input) -> int:
    """Resolve P1 by bracketing the kernel evdev buffer (DOCUMENTATION.md §4).

    Counting the events delivered before the first SYN_DROPPED does not work:
    the kernel discards the backlog on overrun, so that count is always zero.
    Instead, probe with increasing stalls and take the largest clean read,
    confirmed by a trial that did overrun.
    """
    source = source or ev.DeviceEventSource(cfg.device.path)
    try:
        source.open()
    except ev.DeviceGone as exc:
        print(f"mouse_trap calibrate: cannot open {cfg.device.path}: {exc}", file=err)
        return 2

    schedule = ev.calibration_schedule(args.max_stall, args.rounds)
    total_swipe = sum(schedule)
    print("Kernel evdev buffer calibration (PLACEHOLDER P1)", file=out)
    print("", file=out)
    print(f"Swipe the mouse hard and CONTINUOUSLY for about "
          f"{total_swipe + 1:.0f} seconds -- large fast circles, without "
          f"pausing.", file=out)
    print("The measurement only works while the mouse is actually moving.",
          file=out)
    if not args.yes:
        print("", file=out)
        print("Start swiping now, and press Enter with your other hand to "
              "begin...", file=out)
        reader()

    trials = []
    try:
        for stall in schedule:
            ev.drain(source)                  # start each probe from empty
            sleeper(stall)
            arr = ev.decode(ev.drain(source))
            trials.append({
                "stall": stall,
                "events": len(arr) // ev.INTS_PER_EVENT,
                "dropped": ev.summarize(arr).has_syn_dropped,
            })
    except ev.DeviceGone as exc:
        print(f"mouse_trap calibrate: device disappeared: {exc}", file=err)
        return 2
    finally:
        source.close()

    result = ev.analyze_calibration(trials, cfg.timing.kernel_buffer_events)
    print("", file=out)
    print(f"  {'stall':>8}  {'events':>7}   overran", file=out)
    best_marked = False
    for trial in result["trials"]:
        mark = "yes" if trial["dropped"] else "-"
        note = ""
        if (not trial["dropped"] and not best_marked
                and trial["events"] == result["max_clean_events"]
                and result["max_clean_events"] > 0):
            note = "   <- largest clean read"
            best_marked = True
        print(f"  {trial['stall'] * 1000:>6.0f}ms  {trial['events']:>7}   "
              f"{mark}{note}", file=out)
    print("", file=out)
    print(f"  {result['message']}", file=out)

    if result["reports_per_second"]:
        print("", file=out)
        print(f"  Observed report rate: ~{result['reports_per_second']} Hz "
              f"(resolves P5)", file=out)

    if result["status"] != "ok":
        return 1

    estimate = result["estimate"]
    print("", file=out)
    if estimate == result["configured"]:
        print(f"  Config is already correct: [timing] kernel_buffer_events = "
              f"{estimate}", file=out)
    else:
        print(f"  Set this in {cfg.source_path or 'the config'}:", file=out)
        print("", file=out)
        print("    [timing]", file=out)
        print(f"    kernel_buffer_events = {estimate}", file=out)
        if estimate < result["configured"]:
            window = max(1.0, round(cfg.timing.batch_window_ms / 2, 1))
            print(f"    batch_window_ms = {window}", file=out)
            print("", file=out)
            print(f"  The buffer is smaller than the assumed "
                  f"{result['configured']}, so halve the batch window to keep "
                  f"the margin (P1).", file=out)
        print("", file=out)
        print("  Then:  mouse_trap reload", file=out)
    return 0


def cmd_pause(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    line = "PAUSE" if args.seconds is None else f"PAUSE {args.seconds}"
    code, reply = _request(cfg, line, err)
    if reply:
        print(reply, file=out)
    return code


def cmd_resume(args, cfg, out=sys.stdout, err=sys.stderr) -> int:
    code, reply = _request(cfg, "RESUME", err)
    if reply:
        print(reply, file=out)
    return code


COMMANDS = {
    "daemon": cmd_daemon,
    "trigger": cmd_trigger,
    "status": cmd_status,
    "check": cmd_check,
    "show": cmd_show,
    "list": cmd_list,
    "reload": cmd_reload,
    "layer2": cmd_layer2,
    "report": cmd_report,
    "scan": cmd_scan,
    "calibrate": cmd_calibrate,
    "pause": cmd_pause,
    "resume": cmd_resume,
}


def main(argv=None, out=sys.stdout, err=sys.stderr) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help(file=out)
        return 2
    cfg = config_module.load(args.config)
    handler = COMMANDS[args.command]
    return handler(args, cfg, out=out, err=err)


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
