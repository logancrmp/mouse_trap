# mouse_trap — Documentation

Complete reference: what it does, how it works, every command, every config
key, and how to read what it produces.

For the short version see [README.md](README.md). For *why* each decision was
made, see [DESIGN.md](DESIGN.md). For what is still assumed, see
[PLACEHOLDERS.md](PLACEHOLDERS.md).

---

## Contents

1. [The problem and the question](#1-the-problem-and-the-question)
2. [How it answers that question](#2-how-it-answers-that-question)
3. [Architecture](#3-architecture)
4. [The diagnostic layers](#4-the-diagnostic-layers)
5. [Commands](#5-commands)
6. [Configuration](#6-configuration)
7. [Output formats](#7-output-formats)
8. [Reading a capture](#8-reading-a-capture)
9. [Safety properties](#9-safety-properties)
10. [Performance](#10-performance)
11. [Installation and files](#11-installation-and-files)
12. [Troubleshooting](#12-troubleshooting)
13. [Development](#13-development)

---

## 1. The problem and the question

A mouse cursor intermittently teleports, generally to the top or top-left of
the screen. It happens only on this Linux desktop, never on Windows with the
same mouse, during ordinary desktop use rather than in games.

Nothing appears in the system logs, and that absence is informative: a
corrupted-but-valid-length HID report produces no kernel error at all. At the
kernel level it is indistinguishable from a very fast mouse movement.

So `mouse_trap` asks exactly one question:

> When the cursor jumps, does the kernel's evdev stream contain a
> correspondingly huge relative delta?

| Answer | Meaning | Where to look next |
|---|---|---|
| **Yes** | The device or its wireless link genuinely reported that motion | Hardware, RF interference, firmware |
| **No** | Something above the kernel warped the pointer | Compositor (KWin/Wayland), or an application |

Those lead to completely different remedies. The **absence** of a matching
delta is as much a result as its presence — which is why a manual trigger key
is half the experiment, not a convenience.

### Why a wireless-interference hypothesis is the starting suspicion

The receiver sits two USB hubs deep inside a dock whose other side carries USB
3.0, which emits broadband noise in the 2.4 GHz band the wireless link uses.
Pointer acceleration is flat, so one corrupt delta maps ~1:1 to pixels with
nothing absorbing it — whereas Windows' default acceleration curve would
partially swallow the same bad report. And a bias toward *top-left*
specifically is the signature of a sign-extension artifact: a corrupted high
byte with the sign bit set yields large negative X **and** Y.

This is a hypothesis, not a conclusion. The tool exists to test it.

---

## 2. How it answers that question

### The capture

The daemon continuously records raw kernel input events into a ring buffer
holding **1,048,576 events (~25 MB)** — at a peak of 3000 events/s that is a
guaranteed floor of **≥5.8 minutes** of history, and far longer in practice
since a mouse is not moving at full rate continuously.

When you press the trigger key, it writes out the preceding 60 seconds plus 2
seconds of what happens next, as a single JSON Lines file. The reaction-time
worry — "it might take me a few seconds to hit the key" — is entirely absorbed.

### The analysis, and why no calibration is needed

**Every capture carries its own control group.** The ~60 seconds of ordinary
motion immediately before the jump was recorded seconds earlier, by the same
device, under the same conditions. A jump is a jump precisely because it is
wildly out of line with the motion around it — a comparison available within a
single capture, on the very first one.

`mouse_trap check` computes, for the capture:

- the **peak** single-report displacement `sqrt(dx² + dy²)`
- that capture's own **99th percentile, excluding the peak itself**, so one
  outlier cannot inflate the baseline it is measured against
- the **inter-report gap** immediately preceding the peak

and returns a verdict only when the peak clears **both**:

| Test | Default | Why |
|---|---|---|
| Absolute floor | ≥ **300 units** | A hard flick legitimately reaches 100–200 units in one 1 ms report |
| Relative outlier | ≥ **8×** the capture's own p99 | Distinguishes "big" from "categorically different" |

Both are printed with every result and overridable with `--jump-floor` and
`--outlier-ratio`.

### The gap is the RF fingerprint

The inter-report gap before the spike separates two different faults:

| Pattern | Reading |
|---|---|
| Long silence (tens of ms), then a spike | A dropped wireless packet — RF |
| Spike with **no** preceding gap | Corruption or a parsing fault |

### The four verdicts

| Verdict | Conditions |
|---|---|
| **HARDWARE / RF** | Peak ≥ floor **and** ≥ ratio × p99, no coverage loss |
| **SOFTWARE** | Peak below the floor — nothing large reached the kernel |
| **INCONCLUSIVE** | Peak above the floor but not an outlier (a hard flick), **or** any `SYN_DROPPED` in the run |
| **NO DATA** | No motion reports in the window at all |

`SYN_DROPPED` forces INCONCLUSIVE deliberately: if the kernel overwrote events
before we read them, an absent delta proves nothing.

---

## 3. Architecture

One process, one thread, two states.

```
┌─ ACTIVE ────────────────────────────────────────────────────┐
│  evdev fd OPEN                                              │
│                                                             │
│  poll([evdev, control], timeout = until next /proc scan)    │
│      ↓ evdev readable                                       │
│  deliberate ~10 ms batch window (adaptive)                  │
│      ↓                                                      │
│  drain → ring buffer → histogram / threshold                │
│                                                             │
│  every 10 s: scan /proc for games                           │
└─────────────────────────────────────────────────────────────┘
        │ game detected                    │ no game found
        ↓                                  ↑
┌─ PAUSED ────────────────────────────────────────────────────┐
│  evdev fd CLOSED — removes us from the kernel's per-event   │
│                    client-copy loop entirely                │
│  poll([control], timeout = 10 s) → scan                     │
└─────────────────────────────────────────────────────────────┘
```

### Key mechanics

**Blocking poll, not a timer.** A timer-driven loop spends part of its buffer
budget by design and compounds lateness. Blocking wakes on data, is
self-correcting (lateness → bigger batch), and yields the full kernel buffer as
scheduling slack.

**A deliberate batch window.** After waking, it waits ~10 ms before draining,
cutting wakeups roughly 5× (1000/s → 200/s). The kernel's evdev buffer holds
**128 events ≈ 42.7 ms** at peak rate — measured, see PLACEHOLDERS P1 — so a
10 ms window leaves ~32 ms of scheduling slack.

**Adaptive window.** After each drain, `fill = events_read / capacity`:

```
fill > 0.60  →  window = max(1 ms,  window / 2)      # back off fast
fill < 0.20  →  window = min(20 ms, window * 1.25)   # grow slowly
```

Asymmetric on purpose: shrink fast to protect the margin, grow slowly to avoid
oscillation.

**No decoding in steady state.** Events are copied into the ring verbatim.
Batch summaries use `array('i')` slices, which run in C. Full per-event
decoding happens only when a capture is written.

**Closing the fd when paused.** An open-but-idle evdev fd still costs the
kernel a spinlock and a buffer copy on *every* input event. Closing removes us
from that client list, so during gaming we contribute exactly zero to the input
hot path — the path where latency actually matters.

### Coverage accounting

Every second is attributed to exactly one of **active**, **paused**, or
**device-absent**, and `mouse_trap status` reports

```
coverage % = active / (active + paused + absent)
```

so a claim of "no jumps were recorded" can always be checked against how much
of the time the tool was actually watching.

### Device lifecycle

The mouse sleeps, the link drops, the receiver re-enumerates and `eventN` can
renumber. Therefore:

- the device is always resolved via its stable `/dev/input/by-id/...` path
- on `ENODEV`/`EIO`: close, log, retry with backoff (0.5 s → 5 s cap), **never
  exit**
- if absent at startup, start anyway and wait
- every connect and disconnect is logged — under the RF hypothesis these are
  themselves data

### Game detection

`/proc` is scanned every 10 s in **both** states (measured 3–4 ms per scan).
Classification, in order:

1. **Wine/Proton signature** — `comm` ends in `.exe`, minus an exclusion list
   of Wine infrastructure (`explorer.exe`, `services.exe`, `wineserver`, …).
   One rule covering every Proton title, with no per-game list to maintain.
   An excluded name is **terminal** — Wine infrastructure lives under
   `steamapps/common/` too, so letting rule 2 re-match it would void the
   exclusion.
2. **Path patterns** — `/proc/PID/exe` contains `steamapps/common/`,
   `/lutris/`, or a configured games root.
3. **Explicit regexes** from config, matched against `comm` and the exe path.

Transitions are edge-triggered and logged with the matched process names.

---

## 4. The diagnostic layers

The design defines three layers. **Only Layer 1 is built**, because if it
catches a jump with a matching absurd delta the question is answered and the
others are unnecessary.

### Layer 1 — raw evdev (built)

Reads the kernel's evdev stream directly: relative deltas exactly as the driver
produced them, before the compositor sees anything. Answers the primary
question on its own. Everything in this document describes Layer 1.

### Layer 2 — libinput, post-acceleration (not built)

`libinput debug-events` shows deltas *after* pointer acceleration, i.e. between
evdev and the compositor. Comparing raw evdev against accelerated output would
catch acceleration or driver misbehaviour — a fault that is invisible to Layer
1 because the corruption happens downstream of it. Read-only by default, so it
is safe; it would run as a managed subprocess killed on pause.

### Layer 3 — compositor cursor position (not built)

Wayland deliberately does not give clients the global cursor position, and
several routes are **verified dead ends**:

- **XWayland `XQueryPointer`** returns a frozen `(0,0)`, because KWin only
  forwards pointer events to XWayland while the cursor is over an X11 surface.
- **D-Bus** — every KWin object path was introspected. Nothing exposes cursor
  position.

The only viable route is a KWin script reading `workspace.cursorPos`, sampled
by a QML `Timer` (the plain JS engine has no timer). 60 Hz is ample: a jump is
a step function, not a trajectory — you need to *bracket* it, not trace it.

**The real discriminator would be the ratio**, not either signal alone:

| Observation | Conclusion |
|---|---|
| cursor displacement ≈ Σ(evdev deltas), deltas absurd | Hardware / RF |
| cursor displacement ≫ Σ(deltas), or deltas empty | Pointer was warped |

This also dissolves the false-positive problem: a hard flick produces a big
displacement too, but with *proportional* deltas. Only a mismatch is
pathological.

**Risk if ever enabled:** it puts code inside the compositor on a daily
driver. A buggy script can degrade or hang KWin.

### Phase 3 — mitigation (out of scope)

Recorded so the options are known, should the cause prove unfixable:

| Approach | Verdict |
|---|---|
| libinput jump filter | **Does not exist** for relative devices — its hysteresis is touchpad-only |
| udev/hwdb | Can remap axes and resolution, **cannot** filter by magnitude |
| Userspace evdev filter | Grab the device, forward via `uinput`, drop oversized reports. Works, but a crash takes the mouse with it |
| **HID-BPF** | Kernel 7.1 ships `hid_bpf`: inspect and rewrite raw report bytes before the HID core parses them. No device grab, no added latency, survives reboots. **The clean permanent fix** |

Any threshold for these must come from real captured data — which is the entire
reason Layer 1 comes first.

---

## 5. Commands

### Everyday

#### `mouse_trap check [capture]`

The one to run. Analyses the newest capture (or a named one) and prints a
verdict, the evidence, what to do next, and the path to an LLM digest.

| Option | Default | Meaning |
|---|---|---|
| `--digest PATH` | a temp file | Where to write the digest; `-` skips it |
| `--stale-after SECONDS` | 3600 | Warn if the newest capture is older than this |
| `--jump-floor UNITS` | 300 | Below this, nothing counts as a jump |
| `--outlier-ratio N` | 8.0 | How far the peak must exceed the capture's own p99 |

Warns loudly if the newest capture is old — if you just pressed the key and the
newest capture is four hours old, the key is not working.

#### `mouse_trap show [capture]`

The same analysis in full: every threshold, the ten largest reports with their
offsets relative to your key press, and a magnitude-over-time strip for the 5
seconds before the trigger.

`--json` emits the analysis as data. `--top N` changes how many reports are
listed.

#### `mouse_trap list`

Every capture, newest first, with time, trigger kind, event count and your
note. `--json` for machine output.

#### `mouse_trap trigger [note]`

What the Pause key runs. Requests a capture and prints `OK <capture-id>`, or
`OK debounced` / `OK rate_limited` if gated. Deliberately fast and
dependency-free.

Anything you type after it is recorded as a note in the capture:

```bash
mouse_trap trigger "jumped to top-left while typing in Firefox"
```

#### `mouse_trap status`

State, uptime, honest coverage %, ring occupancy, threshold state, capture
counters, drain statistics, `SYN_DROPPED` count, connect/disconnect counts.

#### `mouse_trap reload`

Re-reads the config without restarting. Everything applies live except
`ring_capacity_events`, which is reported as needing a restart rather than
silently ignored.

#### `mouse_trap report`

Long-run histograms — `|dx|`, `|dy|`, displacement, inter-report gaps, events
per drain, drain latency — plus recommended thresholds for automatic
triggering. Optional; see [§6](#optional-automatic-triggering).

`--json` for the recommendation alone, `--safety N` to change the margin over
p99.9, `--path` to read a specific histogram file.

### Privileged

#### `sudo mouse_trap daemon`

Runs the daemon in the foreground. systemd does this for you.

#### `sudo mouse_trap scan`

One-shot game classification dump: which processes matched, which rule matched
them, which were excluded. Run it during a real game launch to validate the
exclusion list (PLACEHOLDERS P2).

`--json` for machine output, `--proc PATH` to point at a fake `/proc` tree.

#### `sudo mouse_trap calibrate`

Measures the kernel's evdev buffer size empirically, and the mouse's report
rate as a side effect.

It probes with stalls from 10 ms to 300 ms while you swipe continuously. A
clean read of N events proves the buffer holds at least N; the answer is the
largest clean read rounded up to a power of two, confirmed by at least one
trial that did overrun.

> **It cannot be done the obvious way.** Counting events delivered before the
> first `SYN_DROPPED` always yields zero, because the kernel discards the
> entire backlog on overrun, keeping only the drop marker plus the newest
> event. See PLACEHOLDERS P1.

| Option | Default | Meaning |
|---|---|---|
| `--max-stall SECONDS` | 0.300 | Longest probe |
| `--rounds N` | 3 | Repeats, so a moment of stillness doesn't spoil it |
| `--yes` | off | Skip the Enter prompt |

#### `mouse_trap pause [seconds]` / `mouse_trap resume`

Manual override, for testing. `pause` with no argument is indefinite.

---

## 6. Configuration

`/etc/mouse_trap.conf`, INI format. **The daemon runs correctly with this file
absent** — every value has a built-in default. Bad values produce a warning and
fall back; out-of-range values are clamped rather than rejected.

### `[device]`

| Key | Default | Meaning |
|---|---|---|
| `path` | `/dev/input/by-id/usb-Logitech_USB_Receiver-if02-event-mouse` | Always a stable by-id path, never `eventN` |
| `reconnect_backoff_min_ms` | 500 | First retry delay after a disconnect |
| `reconnect_backoff_max_ms` | 5000 | Backoff ceiling |

### `[capture]`

| Key | Default | Meaning |
|---|---|---|
| `mode` | `learn` | `learn` = manual triggers only; `watch` = also automatic |
| `ring_capacity_events` | 1048576 | Rounded up to a power of two; 25 MB |
| `pre_capture_seconds` | 60 | How far back a capture reaches |
| `post_capture_seconds` | 2.0 | How long it keeps recording after the trigger |
| `debounce_seconds` | 2.0 | Minimum gap between captures |
| `max_captures_per_hour` | 20 | Sliding-hour rate limit |
| `max_capture_bytes` | 536870912 | Directory cap, oldest-first eviction |
| `output_dir` | `/var/log/mouse_trap` | Captures and histogram live here |

### `[threshold]`

Ignored entirely in `learn` mode. See
[Optional: automatic triggering](#optional-automatic-triggering).

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Master switch |
| `single_report_delta` | 0 | One report's dx/dy/displacement exceeding this fires |
| `window_ms` | 20 | Sliding window length |
| `window_displacement` | 0 | Summed displacement over the window that fires |

### `[timing]`

| Key | Default | Meaning |
|---|---|---|
| `batch_window_ms` | 10.0 | Deliberate wait after wake before draining |
| `batch_window_min_ms` | 1.0 | Adaptive lower bound |
| `batch_window_max_ms` | 20.0 | Adaptive upper bound |
| `kernel_buffer_events` | 128 | Measured with `calibrate` |
| `adaptive` | `true` | Whether the window adapts at all |

### `[games]`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Whether to pause during games |
| `scan_interval_seconds` | 10 | How often `/proc` is scanned |
| `match_exe_suffix` | `.exe` | Wine/Proton signature |
| `exclude_comm` | 13 Wine infrastructure names | Terminal exclusions |
| `match_path_contains` | `steamapps/common/,/lutris/` | Path rule |
| `match_regex` | *(empty)* | Extra regexes for `comm` and exe path |

### `[control]`

| Key | Default | Meaning |
|---|---|---|
| `socket_path` | `/run/mouse_trap/control` | Must be under 108 bytes (kernel limit) |
| `socket_group` | primary group of uid 1000 | Group allowed to trigger — **get this wrong and the key silently does nothing** |

### `[logging]`

| Key | Default | Meaning |
|---|---|---|
| `histogram_flush_seconds` | 300 | How often stats are written to disk |
| `level` | `info` | `debug`, `info`, `warning`, `error` |

### Optional: automatic triggering

Everything above works manually with no setup. If you also want jumps caught
when you *don't* react in time, the daemon needs to know what your normal
motion looks like before it can flag an outlier unattended.

Leave it running through a representative range of use — gaming flicks as well
as desktop work — then:

```bash
mouse_trap report          # prints a ready-to-paste [threshold] block
sudo $EDITOR /etc/mouse_trap.conf
mouse_trap reload
```

**Three things must all be true** for automatic triggering to be live:
`[capture] mode = watch`, `[threshold] enabled = true`, and at least one
nonzero limit. `mouse_trap status` shows `threshold : active` or `inert`, so
confirm rather than assume.

Histograms accumulate in both modes, so switching later loses nothing.

---

## 7. Output formats

### The control protocol

A line-oriented text protocol over a UNIX socket at `/run/mouse_trap/control`,
mode 0660. One command per connection; the server replies and closes.

| Command | Reply |
|---|---|
| `TRIGGER [note]` | `OK <capture-id>` or `OK debounced` |
| `STATUS` | one JSON object |
| `PAUSE [seconds]` | `OK` |
| `RESUME` | `OK` |
| `RELOAD` | `OK` or `ERR <msg>` |
| `PING` | `PONG` |

Requests are capped at 4 KB with a short timeout, so a stuck or hostile client
cannot stall the daemon. Malformed input is answered, never fatal.

### The LLM digest

`mouse_trap check` writes a small self-describing JSON file — a few KB from a
capture that may be tens of MB. It contains:

- a **briefing** paragraph explaining the hardware, the symptom, what the
  numbers mean, and how to tell an RF dropout from a parsing fault
- the verdict, headline and detail
- the evidence block, with every threshold used
- the largest reports, timed relative to your key press
- system context: USB link state, device state, kernel log tail
- daemon self-statistics

It is designed so you paste the file and ask "what does this show" with no
further explanation.

---

## 8. Reading a capture

Each capture is one JSON Lines file in `/var/log/mouse_trap/captures/`, named
`YYYYMMDD-HHMMSS.mmm-{auto,manual}.jsonl`. JSON Lines means a file truncated by
a crash or a full disk is still readable up to its last complete line.

**Line 1 is the header:**

```jsonc
{
  "capture_id": "20260725-193012.418-manual",
  "trigger_kind": "manual",              // or "auto"
  "realtime": 1785000612.418,            // CLOCK_REALTIME — correlates with journalctl
  "monotonic": 84213.9,                  // CLOCK_MONOTONIC — detects NTP steps
  "event_count": 41233,
  "note": "jumped to top-left while typing",
  "trigger": {...},                      // which threshold tripped (auto only)
  "batch": {...},                        // summed deltas of the tripping batch
  "state": "active",
  "games": [],
  "self_stats": {...},                   // uptime, SYN_DROPPED, drain latencies
  "context": {
    "kernel_log": ["..."],               // last 200 lines of journalctl -k
    "usb": {"power_control": "on", ...}, // receiver link state
    "device_open": true
  }
}
```

**Every following line is one raw evdev event:**

```jsonc
{"us": 1785000612418123, "t": 2, "c": 0, "v": -3}
```

`us` = CLOCK_REALTIME microseconds, `t` = type (`2` = `EV_REL`, `0` = `EV_SYN`),
`c` = code (`0` = `REL_X`, `1` = `REL_Y`), `v` = value.

Timestamps are CLOCK_REALTIME deliberately, so they line up directly with
`journalctl`.

### By hand

```bash
CAP=$(ls -t /var/log/mouse_trap/captures/*.jsonl | head -1)
head -1 "$CAP" | jq '{capture_id, trigger_kind, event_count, note}'
tail -n +2 "$CAP" | jq -c 'select(.t==2 and (.v > 500 or .v < -500))'
```

---

## 9. Safety properties

These are structural, not conventions:

| Property | How it is guaranteed |
|---|---|
| **Cannot break the mouse** | The device is opened read-only and `EVIOCGRAB` is never called. Even a crash cannot take the pointer with it |
| **Never logs keystrokes** | The keyboard device is never opened. Only the configured mouse node is read |
| **No network access, ever** | The systemd unit sets `PrivateNetwork=yes` and `RestrictAddressFamilies=AF_UNIX` |
| **Cannot fill the disk** | Three independent guards: 2 s debounce, 20 captures/hour, 512 MB directory cap with oldest-first eviction |
| **Zero cost during games** | The device fd is *closed*, not merely idle, removing the process from the kernel's per-event copy loop |
| **Never exits on device loss** | Disconnects are logged and retried with backoff, indefinitely |
| **No dependencies** | Python standard library only. Test tools live in a venv and never reach the daemon's path |

Additional systemd hardening: `ProtectHome=read-only`, `PrivateTmp=yes`,
`NoNewPrivileges=yes`, `ProtectKernelModules=yes`. `PrivateDevices` is
deliberately **not** set — it would hide `/dev/input`.

---

## 10. Performance

Measured on the target machine:

| Measurement | Result |
|---|---|
| `/proc/*/comm` scan (493 entries) | 1.32 ms |
| `array('i')` stride-6 slicing, 3000 events | 0.035 ms (0.004% of a core) |
| `poll()`+`read()` syscall pair | 0.45 µs |
| `sleep()` overshoot at 5/10/20 ms | mean 0.06 ms, max 0.073 ms |
| Kernel evdev buffer | 128 events ≈ 42.7 ms (measured) |
| Mouse report rate | 1000 Hz (measured) |

Budget per cycle:

```
batch window (10 ms) + sleep overshoot (0.06 ms) + scheduling  <  42.7 ms
                                                  └── ~32.6 ms of slack ──┘
```

Targets: **≤0.1% of one core** during active mouse use, **≤0.05%** while
paused, effectively zero while the mouse is still. The ring buffer is a 25 MB
preallocation locked against swap with `mlockall` (failure is a warning, never
fatal).

The daemon runs at `Nice=0` deliberately. A positive nice value would directly
worsen wakeup latency — the exact risk that matters — and at ~0.05% CPU it
would buy nothing. `IOSchedulingClass=idle` is used instead, since disk writes
are rare and off the hot path.

---

## 11. Installation and files

```bash
sudo ./install.sh              # full install
sudo ./install.sh --update     # refresh the code only, restart the service
sudo ./uninstall.sh            # remove (add --purge-data to delete captures)
```

`install.sh` is the **only** privileged step, and it is idempotent. It never
overwrites an existing `/etc/mouse_trap.conf` (it writes `.new` and shows a
diff), backs up `kglobalshortcutsrc` before touching it, and refuses to
continue if the control-socket group does not match the desktop user's primary
group.

| Path | Contents |
|---|---|
| `/usr/local/bin/mouse_trap` | Launcher shim |
| `/usr/local/lib/mouse_trap/` | The package |
| `/usr/local/share/mouse_trap/` | Docs |
| `/etc/mouse_trap.conf` | Configuration |
| `/etc/systemd/system/mouse_trap.service` | Unit |
| `/var/log/mouse_trap/captures/` | Captures |
| `/var/log/mouse_trap/histogram.json` | Long-run statistics |
| `/run/mouse_trap/control` | Control socket (systemd-managed) |
| `~/.local/share/applications/mouse_trap-trigger.desktop` | Trigger entry |

`mouse_trap --version` prints the path it is running from, so a stale install
shadowing a working tree is visible at a glance.

---

## 12. Troubleshooting

### The trigger key does nothing

First isolate which half is broken:

```bash
mouse_trap trigger "test"      # OK <id> means the daemon and socket are fine
```

If that works, the problem is the desktop shortcut, not `mouse_trap`.

**On Plasma 6 Wayland the global-shortcut server lives inside KWin**, and KWin
reads `kglobalshortcutsrc` only at startup. `plasma-kglobalaccel.service` is
inactive by design — restarting it does nothing. So either log out and back in,
or bind it through the GUI, which takes effect immediately:

> System Settings → Keyboard → Shortcuts → Add Command
> Command: `/usr/local/bin/mouse_trap trigger`
> Shortcut: `Pause`

If `mouse_trap trigger` reports **permission denied**, the socket group is
wrong — see `socket_group` in `[control]`.

### `mouse_trap check` says the newest capture is hours old

The trigger is not reaching the daemon. Same diagnosis as above.

### Verdict is INCONCLUSIVE with a `SYN_DROPPED` warning

The kernel overwrote events before they were read, so an absent delta cannot be
trusted. Run `sudo mouse_trap calibrate`; if the buffer is smaller than
configured, halve `batch_window_ms`.

### It pauses when no game is running

The exclusion list is matching something it shouldn't. Run `sudo mouse_trap
scan` and check what it classified. `mouse_trap status` shows coverage %, so a
low coverage with no game running is this bug.

### The daemon will not start

```bash
systemctl status mouse_trap.service
journalctl -u mouse_trap -n 50
```

A control-socket path longer than 107 bytes is refused with a clear message —
the kernel's `sockaddr_un` limit.

---

## 13. Development

```bash
./run_tests.sh                 # unit tests + branch coverage, no root needed
```

580 tests, 100% statement and branch coverage on every module. No unit test
touches real hardware, real privilege, or real time — the event source, clock,
process scanner, output directory and control transport are all injected.

```bash
# integration tests: creates a real uinput virtual mouse
sudo PYTHONPATH=src .venv/bin/python -m pytest tests/integration -m integration -v
```

### Layout

```
src/mouse_trap/
  __main__.py   CLI dispatch            daemon.py     state machine, poll loop
  evdev.py      EventSource, decoding   ring.py       ring buffer
  histogram.py  long-run accumulation   threshold.py  automatic triggering
  games.py      /proc classification    control.py    socket server + client
  capture.py    serialization, rotation config.py     parsing, defaults, clamping
  clock.py      injectable time         report.py     analysis and rendering
```

The 23 `# pragma: no cover` exclusions are: ten abstract interface stubs, the
`__main__` entry point, the signal handler, the one real libc load, and seven
defensive branches unreachable without a backwards monotonic clock, a
post-2038 timestamp, an EINTR race, or a failing `close()`.
