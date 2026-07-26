# mouse_trap — Documentation

Complete reference: what it does, how it decides, every command, every config
key, and the engineering rationale behind the parts that look unusual.

For the short version see [README.md](README.md). For assumptions that are not
yet confirmed, see [PLACEHOLDERS.md](PLACEHOLDERS.md).

---

## Contents

1. [What this is](#1-what-this-is)
2. [Before you suspect the hardware](#2-before-you-suspect-the-hardware)
3. [How it decides](#3-how-it-decides)
4. [Architecture](#4-architecture)
5. [Design decisions](#5-design-decisions)
6. [The diagnostic layers](#6-the-diagnostic-layers)
7. [Commands](#7-commands)
8. [Configuration](#8-configuration)
9. [Protocol and digest formats](#9-protocol-and-digest-formats)
10. [Reading a capture](#10-reading-a-capture)
11. [Safety and non-goals](#11-safety-and-non-goals)
12. [Performance](#12-performance)
13. [Installation and files](#13-installation-and-files)
14. [Troubleshooting](#14-troubleshooting)
15. [Development](#15-development)

---

## 1. What this is

A cursor that intermittently teleports — often to a screen corner — is one of
the harder desktop faults to pin down, because the usual evidence is missing. A
corrupted-but-valid-length HID report produces **no kernel error at all**. At
the kernel level it is indistinguishable from a very fast mouse movement, so
nothing appears in the logs and there is nothing to grep for.

`mouse_trap` asks exactly one question:

> When the cursor jumps, does the kernel's evdev stream contain a
> correspondingly huge relative delta?

| Answer | Meaning | Where to look next |
|---|---|---|
| **Yes** | The device or its link genuinely reported that motion | Hardware, RF interference, firmware |
| **No** | Something above the kernel warped the pointer | Compositor, or an application |

Those lead to completely different remedies. The **absence** of a matching
delta is as much a result as its presence — which is why a manual trigger key
is half the experiment, not a convenience.

### Requirements

- Linux with evdev (`/dev/input/`)
- Python 3.9+ — **standard library only**, no packages to install
- systemd, for running the daemon
- Any desktop for the trigger hotkey; the installer can wire up KDE Plasma
  automatically

It is a diagnostic instrument, not a fix. Mitigation is a separate problem, and
[§6](#6-the-diagnostic-layers) records the options.

---

## 2. Before you suspect the hardware

A jumping cursor has several plausible causes. Ruling out the cheap ones first
costs minutes and can save days.

| Suspect | How to check it | What clears it |
|---|---|---|
| **Compositor scripts warping the pointer** | Audit any window-management or snapping scripts you have enabled. On KWin, check whether they *write* a cursor position or merely read one — the KWin JS API exposes no cursor-warp call at all, so a script that only reads `workspace.cursorPos` cannot be responsible | No script writes a pointer position |
| **USB autosuspend on the receiver** | `cat /sys/bus/usb/devices/<dev>/power/control` | Reads `on` (autosuspend disabled) |
| **2.4 GHz Wi-Fi contention** with a wireless receiver | Check the band your AP uses — `iw dev` or your router's UI | The AP is on 5 GHz, so it is not sharing the band with the mouse link |
| **Bluetooth interference** | `bluetoothctl devices Connected` | Adapter idle or powered off; a busy adapter shares 2.4 GHz with the mouse |
| **Multi-monitor edge clamping** | Reproduce with a single output enabled | Single-screen setups cannot exhibit it |
| **Kernel USB/HID errors** | `journalctl -k --since "-7 days" \| grep -Ei "usb\|hid\|xhci"` | Errors only at boot enumeration, none during use |

Two more worth knowing:

**Pointer acceleration transforms the fault -- measure it, don't infer it.**
What the kernel receives is not what lands on screen, and the difference is
measurable with `sudo mouse_trap layer2`, which prints libinput's accelerated
and unaccelerated values side by side.

Two profiles behave differently:

- **Flat** applies one constant multiplier. A corrupt delta is scaled by that
  same constant, predictably.
- **Adaptive** scales with speed, multiplying hardest exactly where a corrupt
  delta sits, so it makes such a jump larger still.

Read the *steady state*, not the first few events. libinput smooths pointer
motion, so at the start of a movement the accelerated values ramp up from well
below the true factor before settling. On one measured machine the ratio ran
0.30, 0.88, 1.31, 1.66 and then held at 1.94-2.00: that is a constant factor of
2 with a smoothing ramp in front of it, not a speed-dependent curve. Judging
from the first samples alone would invert the conclusion.

A constant factor above 1 still matters: it means the screen sees a corrupt
report multiplied. A factor of 2 commonly indicates resolution normalisation,
where libinput scales a device reporting below its nominal baseline.

Do not take the desktop's configured value on trust either -- it is an integer
whose meaning is not self-evident. On KDE the authoritative answer is the
compositor's own view of the device:

```bash
busctl --user introspect org.kde.KWin /org/kde/KWin/InputDevice/eventN \
    org.kde.KWin.InputDevice | grep -i accel
```

**Where the receiver is plugged in matters.** A wireless receiver buried in a
hub or a dock sits next to USB 3.0 signalling, which emits broadband noise in
the 2.4 GHz band that wireless mice use. Moving the receiver to a direct
motherboard port — ideally on a short extension cable near the mouse — is the
single highest-value experiment, and it is free.

> Do that experiment *after* you have captured a jump, not before. Changing the
> hardware first destroys the evidence you were about to collect.

**A jump biased toward the top-left specifically** is the signature of a
sign-extension artifact: a corrupted high byte with the sign bit set yields a
large negative X **and** Y at once. A wide desktop saturates Y long before X,
so jumps clamp vertically far more visibly than horizontally.

---

## 3. How it decides

### The capture

The daemon continuously records raw kernel input events into a ring buffer
holding **1,048,576 events (~25 MB)**. At a peak of 3000 events/s that is a
guaranteed floor of **≥5.8 minutes** of history, and far longer in practice
since a mouse is not moving at full rate continuously.

When you press the trigger key it writes out the preceding 60 seconds plus 2
seconds of what happens next, as a single JSON Lines file. The reaction-time
worry — "it might take me a few seconds to hit the key" — is entirely absorbed;
even a 30-second reaction under continuous full-rate motion leaves ~10×
headroom.

### The analysis, and why no calibration is needed

**Every capture carries its own control group.** The ~60 seconds of ordinary
motion immediately before the jump was recorded seconds earlier, by the same
device, under the same conditions. A jump is a jump precisely because it is
wildly out of line with the motion around it — a comparison available within a
single capture, on the very first one.

For each capture, `check` computes:

- the **peak** single-report displacement `sqrt(dx² + dy²)`
- that capture's own **99th percentile, excluding the peak itself**, so one
  outlier cannot inflate the baseline it is measured against
- the **inter-report gap** immediately preceding the peak

and returns a hardware verdict only when the peak clears **both** tests:

| Test | Default | Why |
|---|---|---|
| Absolute floor | ≥ **300 units** | A hard flick legitimately reaches 100–200 units in a single 1 ms report |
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
| **HARDWARE / RF** | Peak ≥ floor **and** ≥ ratio × p99, with no coverage loss |
| **SOFTWARE** | Peak below the floor — nothing large reached the kernel |
| **INCONCLUSIVE** | Peak above the floor but not an outlier (a hard flick), **or** any `SYN_DROPPED` in the run |
| **ACCELERATION / DRIVER** | Layer 2 only: nothing large reached the kernel, but libinput emitted something large toward the compositor |
| **NO DATA** | No motion reports in the window at all |

`SYN_DROPPED` forces INCONCLUSIVE deliberately: if the kernel overwrote events
before they were read, an absent delta proves nothing.

---

## 4. Architecture

One process, one thread, two states.

```
┌─ ACTIVE ────────────────────────────────────────────────────┐
│  evdev fd OPEN                                              │
│                                                             │
│  poll([evdev, control], timeout = until next /proc scan)    │
│      ↓ evdev readable                                       │
│  deliberate ~10 ms batch window (adaptive)                  │
│      ↓                                                      │
│  drain → ring buffer → statistics / threshold               │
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

### The evdev record

Events arrive as `struct input_event`, 24 bytes on x86-64:

```c
struct input_event {
    struct timeval time;   /* 16 bytes: tv_sec, tv_usec */
    __u16 type;
    __u16 code;
    __s32 value;
};
```

Read as `array('i')` with stride 6, that is:

| index | meaning |
|---|---|
| 0, 1 | `tv_sec` (low, high) |
| 2, 3 | `tv_usec` (low, high) |
| 4 | `type` \| `code << 16` |
| 5 | `value` |

Timestamps are `CLOCK_REALTIME`, deliberately left at the kernel default so
they correlate directly with `journalctl`. A `CLOCK_MONOTONIC` reading is
recorded alongside each capture so NTP steps can be detected after the fact.

### The batch window and the kernel's buffer

The kernel gives each evdev client a fixed ring. For a plain relative mouse it
works out to **128 events**, which at a peak of 3000 events/s is **≈42.7 ms**
of headroom. There is no ioctl to enlarge it. Exceed it and the kernel emits
`SYN_DROPPED` and discards the backlog.

So after waking, the daemon deliberately waits ~10 ms before draining. That
cuts wakeups roughly 5× (1000/s → 200/s) at the cost of 10 ms out of the 42.7,
leaving ~32 ms of scheduling slack. Measured `sleep()` overshoot is 0.06 ms, so
the window is precise enough to budget against exactly.

The window then adapts:

```
fill = events_read / capacity
fill > 0.60  →  window = max(1 ms,  window / 2)      # back off fast
fill < 0.20  →  window = min(20 ms, window * 1.25)   # grow slowly
```

Asymmetric on purpose: shrink fast to protect the margin, grow slowly to avoid
oscillation. The high-water mark of events-per-drain is tracked for the whole
run, so approaching the edge is visible *before* data is lost.

### Draining

Read everything available into a preallocated buffer, wrap it in `array('i')`,
and evaluate with slices — `arr[4::6]` for type/code, `arr[5::6]` for values —
so `min`/`max` run in C. Raw bytes go into the ring verbatim; **nothing is
decoded in steady state**. Full per-event decoding happens only when a capture
is written.

On `SYN_DROPPED`: discard everything up to and including the next
`SYN_REPORT`, increment a counter, and record a coverage gap with its
timestamp. This is never silent — coverage accounting depends on it.

### The ring buffer

Sized by **event count, not wall-clock**, which makes the retention window a
floor rather than a target: it holds N events, which is ≥5 minutes at peak rate
and far longer when the mouse is idle or slow. Time-based pruning would discard
useful history during quiet periods.

Capacity is a power of two so the index wraps with a mask rather than a modulo.
The backing store is preallocated once, so there is zero allocation on the
append path, and `mlockall` pins it against swap (failure is a warning, never
fatal).

### Closing the fd when paused

An open-but-idle evdev fd still costs the kernel work on *every* input event:
the driver takes a spinlock and copies into each registered client's buffer.
Closing removes the process from that client list entirely, so while a game is
running the tool contributes exactly zero to the input hot path — the path
where latency actually matters.

### Detecting scheduling stalls

The number that matters is **wake-to-drain**: from the kernel reporting the
device readable to the drain completing. That interval is time the kernel spent
holding events we had not yet collected, and it is what would eventually
overrun the 42.7 ms buffer. It normally sits at roughly the batch window, since
the window is deliberate delay we have budgeted for.

Time *between* drains is not that figure and is not recorded as such: a drain
only happens when the mouse produces data, so an idle mouse produces
arbitrarily long gaps that say nothing about whether the process was starved.

### Coverage accounting

Every second is attributed to exactly one of **active**, **paused**, or
**device-absent**, and `mouse_trap status` reports

```
coverage % = active / (active + paused + absent)
```

so a claim of "no jumps were recorded" can always be checked against how much
of the time the tool was actually watching.

### Device lifecycle

Wireless mice sleep, links drop, receivers re-enumerate, and `eventN` can
renumber. Therefore:

- the device is always resolved via its stable `/dev/input/by-id/...` path
- on `ENODEV`/`EIO`: close, log, retry with backoff (0.5 s → 5 s cap), **never
  exit**
- if the device is absent at startup, start anyway and wait
- every connect and disconnect is logged — for a suspected RF fault these are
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

`comm` is read for every PID; `readlink /proc/PID/exe` runs only for processes
whose name did not already settle the matter. Transitions are edge-triggered
and logged with the matched process names.

---

## 5. Design decisions

The parts of this design that look unusual are deliberate. Each of these was
argued to a conclusion, and the reasoning is recorded so it is not silently
undone later.

| # | Decision | Rationale |
|---|---|---|
| **D1** | **Read-only; never `EVIOCGRAB`** | The tool must be incapable of breaking the mouse, even on crash. A filtering layer *would* need to grab; this deliberately does not |
| **D2** | **Blocking `poll()`, not a fixed-cadence timer** | A timer-driven loop spends part of its buffer budget by design and compounds lateness. Blocking wakes on data, is self-correcting (lateness → bigger batch), and yields the full kernel buffer as slack. There is no timeslot to miss |
| **D3** | **A deliberate ~10 ms batch window, adaptive** | Cuts wakeups ~5× for 10 ms of the ~43 ms budget. Measured sleep overshoot is 0.06 ms, so the window can be budgeted exactly. Adaptive sizing self-protects if the real event rate exceeds assumptions |
| **D4** | **`Nice=0`, not a positive nice value** | Being "polite" directly worsens wakeup latency — the exact risk that matters — and at ~0.05% CPU it buys nothing measurable. `IOSchedulingClass=idle` is used instead, since disk writes are rare and off the hot path |
| **D5** | **Single-threaded** | With threads, `SCHED_FIFO` on a reader would be largely defeated by the GIL: `read()` drops it, but the thread needs it back immediately, and the default switch interval is 5 ms — 12% of the budget lost in userspace, not the kernel. Single-threaded sidesteps this entirely |
| **D6** | **No `SCHED_FIFO`/`SCHED_DEADLINE`** | Viable, but unnecessary: a nice-0 task failing to be scheduled for >43 ms on a modern multicore machine is pathological. Instrument first; escalate only with data |
| **D7** | **Ring sized by event count, not wall-clock** | Makes the stated window a floor rather than a target. Time-based pruning would discard useful history during quiet periods |
| **D8** | **No thresholds until there is data** | A hard flick legitimately produces large deltas. A guessed threshold either misses real jumps or cries wolf. The distribution is itself diagnostic — a bimodal one with an isolated far-out cluster *is* the jump signature |
| **D9** | **Game gating by `/proc` polling, in both states** | Measured at 0.035% of a core. A `pidfd`-based design was prototyped and working, then deliberately dropped: it saved 0.035% of a core in exchange for PID-reuse races and multi-fd bookkeeping |
| **D10** | **When paused, `close()` the fd — don't just stop reading** | An open-but-idle evdev fd still costs the kernel a spinlock and a copy per event. Closing removes us from that list entirely |
| **D11** | **Root service plus a control socket**, rather than a user service in the `input` group | Widening the `input` group would let any process running as the user read *all* input devices, including the keyboard. The cost is cross-privilege IPC, solved by the socket |
| **D12** | **A single unmodified key as the trigger** | It must be hittable blind at the moment the cursor has just teleported. A three-key chord is not |
| **D13** | **The manual trigger is half the experiment** | Auto-trigger fires → hardware. Manual trigger fires and the ring shows *no* corresponding delta → software warp. The absence of evdev data is itself the signal, which is why no compositor-side cursor position is required for the primary discriminator |
| **D14** | **Layers 2 and 3 deferred** | If Layer 1 catches a jump with a matching absurd delta, the question is answered and neither is needed |

---

## 6. The diagnostic layers

Three layers are possible. **Layers 1 and 2 are built**; Layer 3 is optional
and deliberately left for later (D14).

Layer 1 alone answers the primary question -- hardware or not. Layer 2 splits
the "not hardware" half into an acceleration fault and a compositor fault.
Together they attribute a jump to one of three places, which is as far as this
tool needs to go for the remedy to be obvious. Layer 3 would confirm the third
of those directly instead of by elimination, at the cost of running code inside
the compositor.

### Layer 1 — raw evdev (built)

Reads the kernel's evdev stream directly: relative deltas exactly as the driver
produced them, before the compositor sees anything. Answers the primary
question on its own. Everything else in this document describes Layer 1.

### Layer 2 — libinput, post-acceleration (built, off by default)

`libinput debug-events` shows deltas *after* pointer acceleration — what the
compositor is about to act on. Comparing that against raw evdev catches a fault
Layer 1 is structurally blind to: motion manufactured *downstream* of the
kernel, in acceleration or the driver stack.

That turns the vaguest verdict into a specific one. Without Layer 2, a capture
with no large evdev delta can only say "something above the kernel warped the
pointer". With it, the answer splits in two:

| Layer 1 | Layer 2 | Verdict |
|---|---|---|
| no large delta | large delta | **ACCELERATION / DRIVER** — introduced between the two |
| no large delta | no large delta | **SOFTWARE**, and now narrowed to the compositor |

It also reports libinput's *unaccelerated* figures where the build provides
them, so an accelerated spike against a small unaccelerated one is identifiable
as amplification rather than a bad report.

**Safety.** `debug-events` without `--grab` only observes, and `--device`
restricts it to the configured mouse, so the keyboard is never opened — the
same guarantee Layer 1 makes. It runs as a managed subprocess: if it dies, is
missing, or emits something unparseable, Layer 1 continues unaffected and
Layer 2 reports itself unavailable.

**Why it is off by default.** It opens a second client on the same evdev node
and parses a line of text per motion event, which costs meaningfully more than
Layer 1's ~0.05% of a core. Turn it on when a capture comes back SOFTWARE.

```bash
sudo mouse_trap layer2      # verify the parser against your libinput build
# then set [libinput] enabled = true and:
mouse_trap reload
```

`mouse_trap layer2` exists because `debug-events` output has shifted across
libinput releases. The parser is deliberately tolerant, and deliberately
verifiable rather than trusted.

### Layer 3 — compositor cursor position (optional, not built)

Layer 3 would sample the compositor's own cursor position and compare its
displacement against the motion the lower layers recorded. It is deliberately
optional, and most users will never need it.

**Why it is usually unnecessary.** With Layers 1 and 2 both recording, a jump
that appears in neither has already been narrowed to the compositor by
elimination: the device did not report it, and it did not exist by the time
libinput had finished with it, so it was introduced after that. Layer 3 would
confirm that conclusion *directly* rather than by inference. That is a real
gain in certainty, but it is a second opinion on an answer you already have.

**Why it is not on by default.** It requires running a script inside the
compositor, on what is usually the user's only desktop. A buggy script can
degrade or hang the session. That is a categorically different risk from
Layers 1 and 2, which are read-only observers in their own processes and
cannot affect the pointer at all.

**When it is worth building.** Two cases justify the risk:

- A capture comes back SOFTWARE, the compositor is the remaining suspect, and
  something more specific than "by elimination" is needed -- for instance to
  file a bug against it with direct evidence.
- The jump needs to be *quantified* at the screen, not just attributed: how
  far the cursor actually travelled, against how far the input said it should.

**What it would look like.** Wayland does not give clients the global cursor
position, and two routes are verified dead ends, recorded so nobody re-derives
them:

- **XWayland `XQueryPointer`** returns a frozen `(0,0)`, because KWin only
  forwards pointer events to XWayland while the cursor is over an X11 surface.
  (It may work *inside* an XWayland game -- but those are exactly the sessions
  the tool pauses for.)
- **D-Bus** -- every KWin object path was introspected. `/Scripting` exposes
  only script loading and unloading; nothing on `/KWin`, `/Compositor`,
  `/ColorPicker` or `/Effects` exposes a cursor or pointer position.

The only viable route is a compositor script reading `workspace.cursorPos`,
sampled by a QML `Timer` -- the plain JS engine has no timer, which is why a
read-only script can otherwise only log on window signals.

**Sampling rate does not need to match the mouse.** A jump is a step function,
not a trajectory: you need to bracket it (position before, position after), not
trace it. 60 Hz is ample; the microsecond precision lives on the evdev side.
The script should keep a small in-memory ring and emit a line **only** when
inter-sample displacement exceeds a threshold, making it an independent,
self-filtering, compositor-level jump detector rather than a
sixty-per-second firehose.

**The comparison it enables** is a ratio, not either signal alone:

| Observation | Conclusion |
|---|---|
| cursor displacement ≈ the motion below it, and that motion is absurd | Hardware / RF |
| cursor displacement ≫ the motion below it, or that motion is absent | Pointer was warped |

This also dissolves the false-positive problem: a hard flick produces a big
displacement too, but with *proportional* deltas. Only a mismatch is
pathological.

Layer 2 has already removed the hardest part of the calibration. Compare cursor
displacement against Layer 2's accelerated output, which is in the units the
compositor consumes, and no evdev-to-pixel constant is needed at all.

**If it is ever built**, keep the script tiny, wrap the timer body in
try/catch, and remember that unloading it over D-Bus is a one-line back-out
that can be run blind:

```bash
qdbus6 org.kde.KWin /Scripting unloadScript mouse_trap
```

### Mitigation, if the cause proves unfixable

Out of scope for this tool, recorded so the options are known:

| Approach | Verdict |
|---|---|
| libinput jump filter | **Does not exist** for relative devices — its hysteresis and jump suppression are touchpad-only, with no config knob |
| udev/hwdb | Can remap axes and set resolution, **cannot** filter by magnitude |
| Userspace evdev filter | Grab the real device, forward via `uinput`, drop reports exceeding a magnitude threshold. `interception-tools` is purpose-built for it. Two caveats: threshold calibration is genuinely hard, and a grab means a crashed daemon takes the mouse with it |
| **HID-BPF** | Kernel 6.3+ ships `hid_bpf`: attach a program that inspects and rewrites raw report bytes before the HID core parses them. No out-of-tree module, no device grab, no added userspace latency, survives reboots. **The clean permanent fix** |

Any threshold for these must come from real captured data — which is the entire
reason Layer 1 comes first.

---

## 7. Commands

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

It warns loudly if the newest capture is old — if you just pressed the key and
the newest capture is four hours old, the key is not working.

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

What the hotkey runs. Requests a capture and prints `OK <capture-id>`, or
`OK debounced` / `OK rate_limited` if gated. Deliberately fast and
dependency-free, because it sits on a keypress.

Anything you type after it is recorded in the capture:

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
per drain, wake-to-drain latency — plus recommended thresholds for automatic
triggering. Optional; see [§8](#optional-automatic-triggering).

`--json` for the recommendation alone, `--safety N` to change the margin over
p99.9, `--path` to read a specific histogram file.

### Privileged

#### `sudo mouse_trap daemon`

Runs the daemon in the foreground. systemd does this for you.

#### `sudo mouse_trap layer2`

Verifies that Layer 2 can parse the locally installed `libinput debug-events`
output, and prints a sample of what it parsed. Run it once before enabling
Layer 2.

| Option | Default | Meaning |
|---|---|---|
| `--seconds N` | 3.0 | How long to sample |
| `--raw` | off | Also note that the shown lines are what matched, for debugging the parser |

#### `sudo mouse_trap scan`

One-shot game classification dump: which processes matched, which rule matched
them, which were excluded. Run it during a real game launch to validate the
exclusion list.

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

## 8. Configuration

`/etc/mouse_trap.conf`, INI format. **The daemon runs correctly with this file
absent** — every value has a built-in default. Bad values produce a warning and
fall back; out-of-range values are clamped rather than rejected.

### `[device]`

| Key | Default | Meaning |
|---|---|---|
| `path` | a `/dev/input/by-id/...` mouse node | Always a stable by-id path, never `eventN` |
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
| `output_dir` | `/var/log/mouse_trap` | Captures and statistics live here |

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
| `kernel_buffer_events` | 128 | Measure it with `calibrate` |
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

### `[libinput]`

Layer 2. See [§6](#6-the-diagnostic-layers).

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Whether to run `libinput debug-events` alongside Layer 1 |
| `binary` | `libinput` | Path to the libinput tool |
| `capacity_events` | 60000 | Post-acceleration events retained (~60 s at 1000 Hz) |

### `[control]`

| Key | Default | Meaning |
|---|---|---|
| `socket_path` | `/run/mouse_trap/control` | Must be under 108 bytes (kernel limit) |
| `socket_group` | primary group of uid 1000 | Group allowed to trigger — **get this wrong and the hotkey silently does nothing** |

### `[logging]`

| Key | Default | Meaning |
|---|---|---|
| `histogram_flush_seconds` | 300 | How often statistics are written to disk |
| `level` | `info` | `debug`, `info`, `warning`, `error` |

### Optional: automatic triggering

Everything above works manually with no setup. If you also want jumps caught
when you *don't* react in time, the daemon needs to know what your normal
motion looks like before it can flag an outlier unattended (D8).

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

Statistics accumulate in both modes, so switching later loses nothing.

---

## 9. Protocol and digest formats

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

Unknown commands return `ERR unknown command`. Requests are capped at 4 KB with
a short socket timeout, so a stuck or hostile client cannot stall the daemon.
Malformed input is always answered, never fatal.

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

## 10. Reading a capture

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

### By hand

```bash
CAP=$(ls -t /var/log/mouse_trap/captures/*.jsonl | head -1)
head -1 "$CAP" | jq '{capture_id, trigger_kind, event_count, note}'
tail -n +2 "$CAP" | jq -c 'select(.t==2 and (.v > 500 or .v < -500))'
```

---

## 11. Safety and non-goals

These properties are structural, not conventions:

| Property | How it is guaranteed |
|---|---|
| **Cannot break the mouse** | The device is opened read-only and `EVIOCGRAB` is never called (D1). Even a crash cannot take the pointer with it |
| **Never logs keystrokes** | The keyboard device is never opened. Only the configured mouse node is read |
| **No network access, ever** | The systemd unit sets `PrivateNetwork=yes` and `RestrictAddressFamilies=AF_UNIX` |
| **Cannot fill the disk** | Three independent guards: a 2 s debounce, 20 captures/hour, and a 512 MB directory cap with oldest-first eviction |
| **Zero cost during games** | The device fd is *closed*, not merely idle (D10) |
| **Never exits on device loss** | Disconnects are logged and retried with backoff, indefinitely |
| **No dependencies** | Python standard library only. Test tools live in a venv and never reach the daemon's runtime path |

Additional systemd hardening: `ProtectHome=read-only`, `PrivateTmp=yes`,
`NoNewPrivileges=yes`, `ProtectKernelModules=yes`. `PrivateDevices` is
deliberately **not** set — it would hide `/dev/input`.

**Non-goals.** It is not a fix; mitigation is separately scoped. It is not a
general input logger — it records relative motion for jump analysis only. It is
not a performance tool.

---

## 12. Performance

| Measurement | Result |
|---|---|
| `/proc/*/comm` scan (~500 entries) | 1.32 ms |
| `array('i')` stride-6 slicing, 3000 events | 0.035 ms (0.004% of a core) |
| Per-event `struct.unpack_from` loop, 3000 events | 0.339 ms — 9.7× slower, which is why slices are used |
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
paused, and effectively zero while the mouse is still. The ring buffer is a
25 MB preallocation locked against swap.

---

## 13. Installation and files

```bash
sudo ./install.sh              # full install
sudo ./install.sh --update     # refresh the code only, restart the service
sudo ./uninstall.sh            # remove (add --purge-data to delete captures)
```

`install.sh` is the **only** privileged step, and it is idempotent. It never
overwrites an existing `/etc/mouse_trap.conf` (it writes `.new` and shows a
diff), backs up any shortcuts file before touching it, and refuses to continue
if the control-socket group does not match the desktop user's primary group.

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

`mouse_trap --version` prints the path it is running from, so a stale install
shadowing a working tree is visible at a glance.

### The trigger hotkey

The installer wires up KDE Plasma automatically. On **Plasma 6 Wayland the
global-shortcut server lives inside KWin**, and KWin reads its shortcut config
only at startup — so a freshly written binding needs either a re-login or the
GUI route, which takes effect immediately:

> System Settings → Keyboard → Shortcuts → Add Command
> Command: `/usr/local/bin/mouse_trap trigger`
> Shortcut: `Pause`

On other desktops, bind `mouse_trap trigger` to a key however that desktop
does it. A single unmodified key is strongly preferred (D12).

---

## 14. Troubleshooting

### The trigger key does nothing

First isolate which half is broken:

```bash
mouse_trap trigger "test"      # OK <id> means the daemon and socket are fine
```

If that works, the problem is the desktop shortcut, not `mouse_trap` — see
[the hotkey notes above](#the-trigger-hotkey).

If it reports **permission denied**, the socket group is wrong; see
`socket_group` in `[control]`.

### `mouse_trap check` says the newest capture is hours old

The trigger is not reaching the daemon. Same diagnosis as above.

### Verdict is INCONCLUSIVE with a `SYN_DROPPED` warning

The kernel overwrote events before they were read, so an absent delta cannot be
trusted. Run `sudo mouse_trap calibrate`; if the buffer is smaller than
configured, halve `batch_window_ms`.

### It pauses when no game is running

The exclusion list is matching something it shouldn't. Run `sudo mouse_trap
scan` and check what it classified. `mouse_trap status` reports coverage %, so
a low coverage with no game running is this bug.

### The daemon will not start

```bash
systemctl status mouse_trap.service
journalctl -u mouse_trap -n 50
```

A control-socket path longer than 107 bytes is refused with a clear message —
the kernel's `sockaddr_un` limit.

---

## 15. Development

```bash
./run_tests.sh                 # unit tests + branch coverage, no root needed
```

100% statement and branch coverage on every module. No unit test touches real
hardware, real privilege, or real time.

```bash
# integration tests: creates a real uinput virtual mouse
sudo PYTHONPATH=src .venv/bin/python -m pytest tests/integration -m integration -v
```

### Testability seams

High branch coverage requires designing for it up front; retrofitting fails.
Everything below is injected, never called directly from logic:

| Seam | Why |
|---|---|
| `EventSource` | Abstracts the evdev fd. Tests feed synthetic byte streams — no hardware, no root. Simulates normal motion, a jump, `SYN_DROPPED`, partial reads, `ENODEV` mid-read, device absent at start, and reconnect |
| `Clock` | Injectable `monotonic()`, `realtime()`, `sleep()`. Makes debounce, rate limiting, scan intervals and adaptive-window behaviour deterministic. **No unit test ever really sleeps** |
| `ProcessScanner` | Points at a fake `/proc` tree in a tmpdir, so classification rules are tested exhaustively without launching games |
| Output directory | Captures, statistics and rotation all under a tmpdir |
| Control transport | The protocol is tested over a socketpair without binding a real path |

The pure logic — ring buffer wrap and snapshots, stride-6 decoding,
`SYN_DROPPED` resync, adaptive window bounds, histogram bucketing, percentiles,
game classification precedence, config clamping, protocol dispatch, capture
gating and rotation, coverage accounting — is all free of I/O and tested
directly.

Property-based tests run under `hypothesis` if it is present in the dev venv,
and are skipped cleanly if not; hand-written randomized equivalents with a
fixed seed cover the same invariants either way.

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

The `# pragma: no cover` exclusions are limited to abstract interface stubs,
the `__main__` entry point, the signal handler, the one real libc load, and a
handful of defensive branches unreachable without a backwards monotonic clock,
a post-2038 timestamp, an EINTR race, or a failing `close()`.
