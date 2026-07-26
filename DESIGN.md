# mouse_trap — Design & Implementation Specification

## Task for the implementing agent

> "I want you to build as much of this as you can, from start to finish, without my interaction. Use and track placeholders where needed. If there is anything that requires sudo, lets try to batch them all at the end ahd do it through a single script.
>
> I also want you to develop unit tests where applicable, and make sure the actual coverage is very high so we are hitting all functions, branches, lines, etc."

**Operating instructions derived from the above:**

1. Build the whole of Phase 1 (see §12) autonomously. Do not stop to ask questions. Where a decision is genuinely unresolvable from this document, pick the option this document recommends, record it in `PLACEHOLDERS.md`, and continue.
2. Every value that must be confirmed against real hardware or a real game launch is a **placeholder**. Track all of them in `PLACEHOLDERS.md` with: id, what it is, current assumed value, how to resolve it, and blast radius if wrong. §11 seeds this list.
3. **No `sudo` during development.** Everything requiring privilege goes into a single generated `install.sh` executed once at the very end. The daemon must be fully unit-testable without root.
4. Unit tests with high **branch** coverage are a first-class deliverable, not an afterthought. See §10 for the required seams and targets.

---

## 1. Problem statement

The user's mouse cursor intermittently teleports, generally to the top or top-left corner of the screen. It happens **only on this Linux desktop**, never on the Windows work laptop that uses the same mouse. It happens during ordinary desktop use, not specifically during games.

Nothing in the system logs records the event, and that absence is itself informative: a corrupted-but-valid-length HID report produces **no kernel error at all**. It is indistinguishable, at the kernel level, from a very fast mouse movement.

`mouse_trap` is a diagnostic instrument, not a fix. Its single job is to answer one question:

> When the cursor jumps, does the kernel's evdev stream contain a correspondingly huge relative delta?

- **Yes** → the device or its wireless link genuinely reported that motion. Cause is hardware / RF / firmware.
- **No** → something above the kernel warped the pointer. Cause is compositor or application.

Those two answers lead to completely different remedies, and there is currently no evidence for either.

---

## 2. Investigation findings (already completed — do not redo)

### 2.1 Ruled out

| Suspect | Evidence | Verdict |
|---|---|---|
| KWin scripts warping the cursor | Two custom scripts are enabled: `fancy_snap` and `panel-edge-toggle`. `fancy_snap` only **reads** `workspace.cursorPos`; `panel-edge-toggle` contains no cursor or pointer reference at all. Neither writes, and KWin's JS API exposes no cursor-warp call. | Cleared |
| USB autosuspend on the receiver | `/sys/bus/usb/devices/5-2.1.2/power/control` = `on` (autosuspend disabled) | Cleared |
| 2.4 GHz WiFi contention | WiFi is on channel 161 / 5805 MHz (5 GHz band) | Cleared |
| Bluetooth interference | Adapter powered but zero connected devices (low duty cycle) | Minor at most |
| Multi-monitor edge clamping | Single ultrawide output; no second screen to cross | Cleared |
| Kernel USB/HID errors during use | Journals persistent back to 2026-07-16. Only two `xhci_hcd: bad transfer trb length 4 in event trb`, both at boot enumeration (04:26:16), none during use. | No runtime errors |

### 2.2 Primary hypothesis (unproven — this tool exists to test it)

A dropped or corrupted HID report over the 2.4 GHz Lightspeed link is delivered as a large **negative** relative delta, and lands on screen undamped.

Three supporting observations:

1. **The receiver is buried two USB hubs deep inside a dock.** Topology is root hub → Anker USB2.0 hub (`5-2`) → VIA USB2.0 hub (`5-2.1`) → receiver (`5-2.1.2`). The same dock enclosure carries a 5 Gbps USB 3.0 side. USB 3.0 signalling emits broadband noise in the 2.4 GHz band the Lightspeed link uses. This is the most likely physical difference from the Windows laptop.
2. **Pointer acceleration is flat.** `~/.config/kcminputrc` has `PointerAccelerationProfile=1`, so one corrupt delta maps ~1:1 to pixels with nothing absorbing it. Windows' default acceleration curve would partially swallow the same bad report — a genuine Linux-vs-Windows behavioural difference on identical hardware.
3. **The "top / top-left" bias fits.** The logical desktop is 4096 × 1152, so any large garbage delta saturates Y long before X — jumps clamp vertically far more visibly than horizontally. A bias toward *top* specifically (rather than symmetric top/bottom) is the signature of a sign-extension artifact: a corrupted high byte with the sign bit set yields large negative X **and** Y → up and to the left.

### 2.3 Recommended user action, independent of this tool

Before or alongside deployment, the user should move the Lightspeed receiver out of the dock and into a direct motherboard USB2 port (buses 7/9/11 have free ports), ideally on a short extension cable near the mouse. If that doesn't settle it, run the mouse wired for a few days. If jumps vanish on cable, the RF hypothesis is confirmed and `mouse_trap` becomes confirmatory rather than exploratory.

---

## 3. Target system reference

Confirmed facts. The implementation may assume these but must **degrade gracefully** rather than crash if any differ at runtime.

| Property | Value |
|---|---|
| OS | Fedora 44 |
| Kernel | 7.1.4-204.fc44.x86_64 |
| Desktop | KDE Plasma, **Wayland** (`XDG_SESSION_TYPE=wayland`) |
| CPU | AMD Ryzen 7 9800X3D, 8C/16T, `performance` governor |
| Python | 3.14.6 |
| Mouse | Logitech G502 X via Lightspeed receiver |
| Receiver USB ID | `046d:c539` at `5-2.1.2` |
| Device HID++ PID | `046d:407f`, HID++ 4.2, driver `logitech-hidpp` |
| evdev node | `/dev/input/by-id/usb-Logitech_USB_Receiver-if02-event-mouse` → `event3` |
| Device capabilities | `REL=0x1943` (6 axes: X, Y, HWHEEL, WHEEL, WHEEL_HI_RES, HWHEEL_HI_RES), `ABS=0x100000000` (1 bit, ABS_VOLUME) |
| Display | DP-3, 5120×1440 @ 120 Hz, scale 1.25 → **logical 4096×1152** |
| Pointer accel | `PointerAccelerationProfile=1` (flat) |
| Swap | zram 8 GB, swappiness 10 (compressed RAM — page-in costs µs, not ms) |
| Preemption | `CONFIG_PREEMPT_DYNAMIC`, `CONFIG_PREEMPT_LAZY`, `CONFIG_HZ=1000`, `CONFIG_HIGH_RES_TIMERS` |
| RT throttle | `sched_rt_runtime_us=950000` / `sched_rt_period_us=1000000` |
| User | desktop user at uid 1000; in `wheel`, **not** in `input` |
| Process count | ~494 |

**Tooling present:** `libinput`, `evtest`, `usbhid-dump`, `socat`, `nc`, `gdbus`, `dbus-monitor`, `busctl`, `qdbus`, `xprop`, `gamemoded`/`gamemoderun`, `steam`.

**Tooling absent (do not depend on):** `hid-recorder`, `inotifywait`, `xdotool`, `xinput`, `kdotool`, `ydotool`, `wlrctl`, `python3-evdev`, `python-Xlib`.

> **Constraint: the daemon must use the Python standard library only.** No pip installs, no new RPMs. Test-time dev dependencies (`pytest`, `coverage`) are acceptable and should go in a venv, never into the daemon's runtime path.

---

## 4. Measured performance baselines

All measured on the target machine. Use these; do not re-derive from theory.

| Measurement | Result |
|---|---|
| `/proc/*/comm` scan (493 entries) | **1.32 ms** |
| `/proc/*/exe` readlink (102 entries, non-root) | **0.53 ms** |
| Per-event `struct.unpack_from` loop, 3000 events | 0.339 ms → 0.034% of a core |
| `array('i')` stride-6 slicing, 3000 events | **0.035 ms → 0.004% of a core** (9.7× faster) |
| `poll()`+`read()` syscall pair | **0.45 µs** (lower bound; measured on already-ready data, understates a true blocked-thread wakeup — assume 2–5× in practice) |
| `time.sleep()` overshoot @ 5/10/20 ms | mean **0.06 ms**, max **0.073 ms** over 300 samples |
| `XQueryPointer` on XWayland `:0` | 5.7 µs/query, but returns a **frozen (0,0)** — see §9.1 |

**Consequence:** the dominant CPU cost is per-event processing, which is fixed by the mouse's report rate, not by our poll rate. Use the `array('i')` stride-6 approach (§6.3). Do not write a per-event Python loop in the hot path.

---

## 5. Design decisions and their rationale

These were each argued to a conclusion. **Do not silently revise them.** If implementation reveals one is wrong, record it in `PLACEHOLDERS.md` with evidence and proceed with the documented choice unless it is outright unworkable.

| # | Decision | Rationale |
|---|---|---|
| D1 | **Read-only. Never `EVIOCGRAB`.** | The tool must be incapable of breaking the mouse, even on crash. (A future Phase 3 filter *would* grab; this deliberately does not.) |
| D2 | **Blocking `poll()`, not a fixed-cadence timer.** | A timer-driven loop spends part of its buffer budget by design and compounds lateness. Blocking wakes on data, is self-correcting (lateness → bigger batch), and yields the *full* kernel buffer as scheduling slack. There is no "timeslot" to miss. |
| D3 | **Deliberate ~10 ms batch window after wake, adaptive.** | Cuts wakeups ~5× (1000/s → 200/s) at the cost of 10 ms of the ~43 ms budget. Measured sleep overshoot is 0.06 ms, so the window is precise enough to budget exactly. Adaptive sizing (§6.4) self-protects if the real event rate exceeds assumptions. |
| D4 | **`Nice=0`, not `Nice=10`.** | An earlier draft used `Nice=10` to be polite to games. That directly worsens wakeup latency — the exact risk that matters — and at ~0.05% CPU it buys nothing measurable. `IOSchedulingClass=idle` is retained since disk writes are rare and off the hot path. |
| D5 | **Single-threaded.** | With a multithreaded design, `SCHED_FIFO` on a reader thread would be largely defeated by the GIL: `read()` drops it, but the thread needs it back immediately, and the default `sys.setswitchinterval()` is **5 ms** — 12% of the budget lost in userspace, not the kernel. Single-threaded sidesteps this entirely. If this is ever revisited, `sys.setswitchinterval(0.0005)` is mandatory. |
| D6 | **No `SCHED_FIFO`/`SCHED_DEADLINE` initially.** | Available and viable (PREEMPT_LAZY gives RT tasks eager preemption), but unnecessary: a nice-0 task failing to be scheduled for >43 ms on a 16-thread 9800X3D with `performance` governor is pathological. Instrument first (§6.8); escalate only with data. |
| D7 | **Ring buffer sized by *event count*, not wall-clock.** | Makes the stated window a **floor**: it holds N events, which is ≥5 min at peak 1000 Hz motion and far longer when the mouse is idle or slow. Time-based pruning would discard useful history during quiet periods. |
| D8 | **Learn mode first; no thresholds until calibrated.** | A hard flick on a G502 legitimately produces large deltas. A guessed threshold either misses real jumps or cries wolf. Collect the real distribution for several days, then set thresholds from p99.9. The histogram is itself diagnostic — a bimodal distribution with an isolated far-out cluster *is* the jump signature. |
| D9 | **Game gating by `/proc` polling every 10 s, in both states.** | Measured at 3–4 ms/scan = 0.035% of a core. A `pidfd_open` design was prototyped and verified working (including on non-child processes, which `waitpid`/SIGCHLD cannot handle) but **deliberately dropped**: it saved 0.035% of a core in exchange for PID-reuse race handling, multi-process fd tracking, and a two-tier primary/fallback structure. Not worth the complexity. |
| D10 | **When paused, `close()` the evdev fd — don't just stop reading.** | An open-but-idle evdev fd still costs the kernel work on *every input event*: `evdev_pass_values()` takes a spinlock and copies into each registered client's buffer. Closing removes us from that client list, so during gaming we contribute exactly zero to the input hot path — the path where latency actually matters to the user. |
| D11 | **Root system service + control socket** (rather than user service + `input` group). | User's explicit choice. Avoids widening the `input` group, which would let any process running as the user read all input devices including the keyboard. Cost is cross-privilege IPC, solved by the control socket. |
| D12 | **Pause/Break as the trigger key.** | User's explicit choice. A single unmodified key is hittable blind at the moment the cursor has just teleported; a 3-key chord is not. Confirmed free of conflicts in `kglobalshortcutsrc` (the `Pause`/`Play` entries present are XF86 *media* keys, distinct from the physical Pause/Break key). |
| D13 | **The manual trigger is half the experiment, not a convenience.** | Auto-trigger fires → hardware. Manual trigger fires and the ring shows *no* corresponding delta → software warp. The **absence** of evdev data is itself the signal, which is why no compositor-side cursor position is required for the primary discriminator. |
| D14 | **Layers 2 and 3 deferred** (see §9). | If Layer 1 catches a jump with a matching absurd delta, the question is answered and neither is needed. |

---

## 6. Architecture

Single process, single thread, two states.

```
┌─ ACTIVE ────────────────────────────────────────────────────┐
│  evdev fd OPEN                                              │
│                                                             │
│  poll([evdev, control], timeout = ms_until_next_proc_scan)  │
│      ↓ evdev readable                                       │
│  poll([control], timeout = batch_window_ms)   ← batching    │
│      ↓                                                      │
│  drain_all()  →  ring buffer  →  histogram / threshold      │
│                                                             │
│  every 10 s: scan_processes()                               │
│                                                             │
│  ~0.05% of a core during motion; ~0 when the mouse is still │
└─────────────────────────────────────────────────────────────┘
        │ game detected                    │ no game found
        ↓                                  ↑
┌─ PAUSED ────────────────────────────────────────────────────┐
│  evdev fd CLOSED  (removes us from the kernel's per-event   │
│                    client-copy loop entirely)               │
│  subprocesses killed; Layer 3 timer stopped                 │
│                                                             │
│  poll([control], timeout = 10 s)  →  scan_processes()       │
│                                                             │
│  ~0.035% of a core                                          │
└─────────────────────────────────────────────────────────────┘
```

### 6.1 The evdev event record

24 bytes on x86-64:

```c
struct input_event {
    struct timeval time;   /* 16 bytes: __kernel_long_t tv_sec, tv_usec */
    __u16 type;
    __u16 code;
    __s32 value;
};
```

As `array('i')` (int32), stride 6:

| index | meaning |
|---|---|
| 0, 1 | `tv_sec` (little-endian low, high) |
| 2, 3 | `tv_usec` (low, high) |
| 4 | `type` (low u16) \| `code` (high u16) |
| 5 | `value` |

Timestamps default to `CLOCK_REALTIME`, which correlates directly with `journalctl`. **Keep that default** — do not call `EVIOCSCLOCKID`. Record a `CLOCK_MONOTONIC` reading alongside each capture so NTP steps can be detected after the fact.

### 6.2 Kernel evdev buffer budget

Derived from `evdev_compute_buffer_size()` and `input_estimate_events_per_packet()` using this device's real capability bits:

```
events = 1 (SYN_REPORT)
       + 1 (EV_ABS bits set: ABS=0x100000000 → 1)
       + 6 (EV_REL bits set: REL=0x1943 → bits 0,1,6,8,11,12)
       + 7 (fixed headroom for KEY and MSC)
       = 15

buffer = roundup_pow_of_two(max(15 × EVDEV_BUF_PACKETS(8), EVDEV_MIN_BUFFER_SIZE(64)))
       = roundup_pow_of_two(120)
       = 128 events
```

At a peak of 3000 events/s (1000 Hz × REL_X + REL_Y + SYN_REPORT), **128 events ≈ 42.7 ms**. There is no ioctl to enlarge this buffer.

> **PLACEHOLDER P1 — must be verified empirically.** The `+7` term has varied across kernel versions. `install.sh` (or `mouse_trap calibrate`) must confirm the real value by deliberately stalling a read while the user swipes the mouse, then checking for `SYN_DROPPED`. If the true buffer is 64, halve the batch window default from 10 ms to 5 ms.

Budget accounting per cycle:

```
batch_window (10 ms) + sleep overshoot (~0.06 ms) + scheduling delay  <  42.7 ms
                                                    └── 32.6 ms of slack ──┘
```

### 6.3 Draining

On drain: read as much as available into a preallocated `bytearray`, wrap in `array('i')`, and evaluate via **slices**, not a Python loop:

- `arr[4::6]` → packed type|code
- `arr[5::6]` → values
- `max()` / `min()` over the value slice runs in C

Copy the raw bytes into the ring buffer verbatim. **Do not decode events in steady state.** Full decoding happens only when a capture is produced.

`SYN_DROPPED` (`type=EV_SYN(0)`, `code=SYN_DROPPED(3)`) means the kernel overwrote events. On seeing it: discard everything up to and including the next `SYN_REPORT`, increment a counter, and record a coverage gap with its timestamp. This must never be silent — coverage accounting depends on it.

### 6.4 Adaptive batch window

```
capacity      = detected kernel buffer size in events (default 128)
window_ms     = 10.0   (default; range [1.0, 20.0])

after each drain:
    fill = events_read / capacity
    if fill > 0.60:  window_ms = max(1.0,  window_ms / 2)      # back off fast
    if fill < 0.20:  window_ms = min(20.0, window_ms * 1.25)   # grow slowly
```

Asymmetric on purpose: shrink fast to protect the margin, grow slowly to avoid oscillation. Track `max_events_per_drain` for the whole run — if it ever approaches capacity we learn we are near the edge **before** data is actually lost.

### 6.5 Ring buffer

- Capacity **2²⁰ = 1,048,576 events** → 25.2 MB. Power of two so the index wraps with a mask rather than a modulo.
- At peak 3000 events/s that is a **≥5.8 minute guaranteed floor**, and far longer in practice — the mouse is not moving at full report rate continuously, least of all after a jump when the user typically freezes.
- Preallocated `bytearray(1048576 * 24)`. Zero allocation in the hot path.
- `mlockall(MCL_CURRENT | MCL_FUTURE)` via `ctypes` to prevent swap-induced stalls. zram makes this belt-and-braces rather than critical; failure to lock must be logged as a warning, never fatal.

Rationale for the size (D7): the reaction-time worry — "it could take me a few seconds to hit Pause" — is fully absorbed. Even a 30-second reaction under continuous full-rate motion leaves ~10× headroom.

### 6.6 Capture

On trigger (automatic threshold or manual key):

1. Snapshot the ring buffer **backwards** to `pre_capture_seconds` (default 60, config-capped by ring capacity).
2. Continue recording for `post_capture_seconds` (default 2.0) so we see whether the cursor recovered or kept misbehaving.
3. Write one JSON Lines file to `/var/log/mouse_trap/captures/`.

Debounce: at most one capture per `debounce_seconds` (default 2.0). Rate limit: `max_captures_per_hour` (default 20). Total directory size capped at `max_capture_bytes` (default 512 MB) with oldest-first rotation. A mistuned threshold must not fill the disk.

Capture context to include alongside the events:

- wall-clock (`CLOCK_REALTIME`) and `CLOCK_MONOTONIC` at trigger
- trigger kind: `auto` | `manual`
- the deltas that tripped the threshold (for `auto`)
- inter-report gap immediately preceding the trigger — **the key RF fingerprint**: a dropout shows as a gap of tens of ms followed immediately by a spike, whereas a driver/parsing bug produces a spike with *no* preceding gap
- last 200 lines of `dmesg` (via `/dev/kmsg` or `journalctl -k -n 200`)
- USB link state for `5-2.1.2`: `power/control`, `power/runtime_status`, `speed`
- current state (active/paused), matched game processes if any
- daemon self-stats: uptime, `SYN_DROPPED` count, max events/drain, drain-latency percentiles

### 6.7 Learn mode

Default startup mode. No thresholds, no captures. Accumulates fixed-size integer histograms:

- `|dx|` and `|dy|` per report — log-ish bucketing, e.g. 0, 1, 2, 4, 8, … 32768, overflow
- combined displacement `sqrt(dx² + dy²)` bucketed the same way (integer approximation is fine)
- inter-report gap in µs — buckets 0, 125, 250, 500, 1000, 2000, 4000, 8000, 16000, 32000, 64000+
- events per drain
- drain-to-drain latency

Persisted atomically to `/var/log/mouse_trap/histogram.json` every `histogram_flush_seconds` (default 300) and on clean shutdown. Must survive daemon restart by loading and continuing.

`mouse_trap report` renders these and prints **recommended thresholds** derived from p99.9 and max. Manual triggers still produce captures in learn mode — the user pressing Pause is always worth recording.

### 6.8 Self-instrumentation

Non-negotiable, because every coverage claim depends on it:

- histogram of drain-to-drain latency (detects scheduling stalls — the D6 escalation trigger)
- `SYN_DROPPED` count and timestamps
- max events per drain vs. capacity
- total active seconds, total paused seconds, total device-absent seconds
- **coverage %** = active_seconds / (active + paused + absent), reported by `mouse_trap status`

### 6.9 Device lifecycle

The G502 X sleeps and the Lightspeed link drops; the receiver can re-enumerate and `event3` can renumber.

- Always resolve via `/dev/input/by-id/usb-Logitech_USB_Receiver-if02-event-mouse`, never a hardcoded `eventN`. Make the path configurable.
- On `ENODEV`/`EIO`, close, log a disconnect with timestamp, and retry with backoff (0.5 s → 5 s cap). **Never exit.**
- Log every connect/disconnect — given the RF hypothesis, these are themselves data.
- If the device is absent at startup, start anyway and wait.

### 6.10 Game detection

Scan every `scan_interval_seconds` (default 10) in **both** states. Classification rules, in order:

1. **Wine/Proton signature (generic catch-all).** `comm` ends in `.exe`, minus an exclusion list. One rule covering WoW, Battle.net, and every Proton title with no per-game list to maintain.
   Seed exclusions: `explorer.exe`, `services.exe`, `winedevice.exe`, `plugplay.exe`, `rpcss.exe`, `svchost.exe`, `tabtip.exe`, `wineserver`, `wineboot.exe`, `rundll32.exe`, `conhost.exe`, `start.exe`, `winemenubuilder.exe`.
   > **PLACEHOLDER P2** — this list is seeded from general Wine knowledge, not observed on this machine. Refine from a real WoW/Battle.net launch using `mouse_trap scan`.
2. **Path patterns.** `/proc/PID/exe` readlink contains `steamapps/common/`, `/lutris/`, or any configured games root.
3. **Explicit regex list** from config, matched against `comm` and the `exe` path.

`comm` is **not** truncated to 15 characters on this kernel (39-char values observed), so name matching is more reliable than the classic `TASK_COMM_LEN` caveat suggests.

Read `/proc/PID/comm` for all PIDs (1.32 ms) and `readlink /proc/PID/exe` only for PIDs whose `comm` didn't already decide the matter — as root this covers more processes than the 102 measured unprivileged, so budget ~3–4 ms total.

Transitions are **edge-triggered**: `no game → game` pauses, `game → no game` resumes. Log both with the matched process names.

### 6.11 Control socket

`SOCK_STREAM` UNIX socket at `/run/mouse_trap/control`, mode `0660`, group = the invoking desktop user's primary group (uid 1000) so the Pause-key client can reach it from an unprivileged session.

Line-oriented text protocol; one command per connection; server replies then closes.

| Command | Reply | Notes |
|---|---|---|
| `TRIGGER [note]` | `OK <capture-id>` or `OK debounced` | Optional free-text note recorded in the capture |
| `STATUS` | one JSON object | State, uptime, coverage %, counters, thresholds, window size |
| `PAUSE [seconds]` | `OK` | Manual override for testing; expires if seconds given |
| `RESUME` | `OK` | Clears manual override |
| `RELOAD` | `OK` or `ERR <msg>` | Re-read config without restart |
| `PING` | `PONG` | Liveness |

Unknown command → `ERR unknown command`. Malformed input must never crash the daemon. Cap request size (e.g. 4 KB) and set a short socket timeout so a stuck client cannot stall the loop.

Runtime directory via systemd `RuntimeDirectory=mouse_trap` so `/run/mouse_trap` is created and cleaned automatically.

---

## 7. Configuration

`/etc/mouse_trap.conf`, INI format via `configparser`. Every value below must be overridable; the daemon must run correctly with the file **absent** using these defaults.

```ini
[device]
path = /dev/input/by-id/usb-Logitech_USB_Receiver-if02-event-mouse
reconnect_backoff_min_ms = 500
reconnect_backoff_max_ms = 5000

[capture]
mode = learn                  ; learn | watch
ring_capacity_events = 1048576
pre_capture_seconds = 60
post_capture_seconds = 2.0
debounce_seconds = 2.0
max_captures_per_hour = 20
max_capture_bytes = 536870912
output_dir = /var/log/mouse_trap

[threshold]
; Ignored in learn mode. PLACEHOLDER P3 - must be set from `mouse_trap report`.
enabled = false
single_report_delta = 0
window_ms = 20
window_displacement = 0

[timing]
batch_window_ms = 10.0
batch_window_min_ms = 1.0
batch_window_max_ms = 20.0
kernel_buffer_events = 128    ; PLACEHOLDER P1 - verify empirically
adaptive = true

[games]
enabled = true
scan_interval_seconds = 10
match_exe_suffix = .exe
exclude_comm = explorer.exe,services.exe,winedevice.exe,plugplay.exe,rpcss.exe,
               svchost.exe,tabtip.exe,wineserver,wineboot.exe,rundll32.exe,
               conhost.exe,start.exe,winemenubuilder.exe
match_path_contains = steamapps/common/,/lutris/
match_regex =

[control]
socket_path = /run/mouse_trap/control
socket_group = @DESKTOP_GROUP@   ; substituted at install

[logging]
histogram_flush_seconds = 300
level = info
```

---

## 8. CLI surface

Single executable `/usr/local/bin/mouse_trap`.

| Subcommand | Privilege | Behaviour |
|---|---|---|
| `daemon` | root | Run the daemon in the foreground (systemd `Type=simple`, `notify` optional) |
| `trigger [note]` | user | Send `TRIGGER` to the control socket; exit 0 on `OK`. **Must be fast and dependency-free — this is on the Pause key.** |
| `status` | user | Send `STATUS`, pretty-print |
| `report` | user | Render `histogram.json`: distributions, percentiles, **recommended thresholds** |
| `scan` | root | One-shot game classification dump — which PIDs match, which rule matched, which were excluded. Used to validate §6.10 rules against a real game launch |
| `calibrate` | root | Empirically determine the kernel evdev buffer size (resolves P1). Prompts the user to swipe the mouse, deliberately stalls, checks for `SYN_DROPPED` |
| `pause` / `resume` | user | Manual override, for testing |

---

## 9. Deferred layers (do NOT build in Phase 1)

Documented so the eventual full picture is clear and so nobody re-derives the dead ends.

### 9.1 Layer 2 — libinput (post-acceleration deltas)

`libinput debug-events` shows deltas *after* acceleration, i.e. between evdev and the compositor. Comparing raw evdev against accelerated output catches acceleration/driver misbehaviour. Read-only by default (`--grab` is opt-in), so safe. Run as a managed subprocess, killed on pause.

### 9.2 Layer 3 — KWin cursor position

**Verified dead ends — do not retry:**

- **XWayland `XQueryPointer`.** Tested: returns a frozen `(0,0)` regardless of actual cursor position, because KWin only forwards pointer events to XWayland while the cursor is over an X11 surface. (It may work *inside* an XWayland game, but those are exactly the sessions we pause.)
- **D-Bus.** All KWin object paths were introspected. `/Scripting` exposes only `loadScript`, `loadDeclarativeScript`, `unloadScript`, `isScriptLoaded`, `start`. Nothing on `/KWin`, `/Compositor`, `/ColorPicker`, or `/Effects` exposes cursor or pointer position. Wayland does not give clients global cursor position, by design.

**The only viable route** is a KWin script reading `workspace.cursorPos`. Note the user's existing scripts are `X-Plasma-API: javascript` (QJSEngine) which has **no timer** — hence `fancy_snap` only logs cursor position on window signals. Periodic sampling requires `loadDeclarativeScript` (QML), which provides a real `Timer` element.

Key insight for whoever builds this: **sampling rate does not need to match the mouse.** A jump is a step function, not a trajectory — you need to bracket it (position before, position after), not trace it. 60 Hz is ample; the microsecond precision lives on the evdev side. Sampling at 1000 Hz would mean 8 timer ticks per frame inside the compositor for zero diagnostic gain.

Design: the script keeps a small in-memory ring and emits a `console.info` line **only** when inter-sample displacement exceeds a threshold — making it an independent, self-filtering, compositor-level jump detector rather than a 60-entries/sec firehose. Correlate with the daemon by journal timestamp.

**The real discriminator is the ratio**, not either signal alone: cursor displacement vs. the sum of evdev deltas over the same interval.

- displacement ≈ Σ(deltas), deltas absurd → **hardware/RF**
- displacement ≫ Σ(deltas), or deltas empty → **pointer was warped**

This also dissolves the false-positive problem: a hard flick produces a big displacement too, but with *proportional* deltas. Only a mismatch is pathological.

> **PLACEHOLDER P4** — the evdev-units → logical-pixels constant (flat accel, scale 1.25) needs one-time calibration before the ratio test is meaningful.

**Risk to flag to the user before enabling:** this puts code inside the compositor on their daily driver. A buggy script can degrade or hang KWin. Keep it tiny, wrap the timer body in try/catch, and note that `unloadScript` over D-Bus is a one-line back-out.

Pause signalling for Layer 3: the daemon (root, no session bus) writes `/run/mouse_trap/state`; the QML script polls it at 1 Hz via `XMLHttpRequest` on a `file://` URL and stops its 60 Hz timer when paused. **Unverified** — KWin's QML sandbox may forbid `file://` XHR. Fallbacks: unload/reload over D-Bus, or accept that an idle 60 Hz property read is ~0.06% of one frame and leave it running.

### 9.3 Phase 3 — mitigation, if the cause proves unfixable

Not part of this project, recorded for continuity.

- **libinput has no jump filter for relative devices.** Its hysteresis/jump suppression is touchpad-only. No config knob exists.
- **udev/hwdb** can remap axes and set resolution but cannot filter by magnitude.
- **Userspace evdev filter** — `EVIOCGRAB` the real device, forward via `uinput`, drop reports exceeding a magnitude threshold. `interception-tools` is purpose-built for this. Two caveats: threshold calibration is genuinely hard (a hard flick legitimately emits 100–200 per 1 ms report), and `EVIOCGRAB` means a crashed daemon takes the mouse with it (`Restart=always`, keep the keyboard out of the pipeline).
- **HID-BPF** — kernel 7.1 ships `hid_bpf`. Attach a BPF program that inspects and rewrites raw report bytes before the HID core parses them. No out-of-tree module, no device grab, no added userspace latency, survives reboots. In-tree examples live under `drivers/hid/bpf/progs/`. This is the clean permanent fix if one is needed.

Thresholds for any of these **must** come from `mouse_trap`'s learn-mode data, which is the entire reason Phase 1 comes first.

---

## 10. Testing requirements

High branch coverage is an explicit deliverable. Achieving it requires designing for testability up front — retrofitting it will fail.

### 10.1 Required seams

Inject all of these; never call them directly from logic:

| Seam | Why |
|---|---|
| `EventSource` | Abstract the evdev fd. Tests feed synthetic byte streams — no hardware, no root. Must be able to simulate: normal motion, a jump, `SYN_DROPPED`, partial reads, `ENODEV` mid-read, device absent at start, reconnect. |
| `Clock` | Injectable `monotonic()`, `realtime()`, `sleep()`. Makes debounce, rate limiting, scan intervals, and adaptive-window behaviour deterministic. **No real sleeping in unit tests.** |
| `ProcessScanner` | Point at a fake `/proc` tree (tmpdir) so classification rules are tested exhaustively without launching games. |
| `FileSystem`/output dir | Captures, histogram, rotation all under tmpdir. |
| `ControlServer` transport | Test the protocol over a socketpair without binding a real path. |

### 10.2 Pure functions to isolate and test exhaustively

These carry the real logic and should be free of I/O:

- ring buffer: append, wrap, snapshot-last-N, snapshot-by-time, capacity edges, empty, exactly-full, wrap-during-snapshot
- `array('i')` stride-6 decode: type/code unpacking, value extraction, min/max, odd-sized buffers, partial trailing record
- `SYN_DROPPED` resync: drop-until-next-`SYN_REPORT`, dropped at buffer start, at end, consecutive drops
- adaptive window: shrink >60%, grow <20%, no-change band, clamping at both bounds, oscillation resistance
- histogram bucketing: boundary values, zero, negatives, overflow bucket, merge on reload
- percentile/threshold recommendation from a histogram
- game classification: every rule, every exclusion, rule precedence, empty `/proc`, unreadable PID, PID vanishing mid-scan, `comm` with trailing newline/spaces
- config parsing: absent file, empty file, malformed values, out-of-range clamping, unknown keys, every default
- control protocol: every command, unknown command, malformed input, oversize request, truncated line, client disconnecting mid-request
- capture serialization: JSON Lines shape, debounce, hourly rate limit, size-based rotation, oldest-first eviction
- coverage accounting: active/paused/absent seconds sum correctly across transitions

### 10.3 Coverage targets

- **≥95% branch coverage** on all pure-logic modules
- **≥90% overall**, with a short, explicitly justified exclusion list (`# pragma: no cover`) limited to thin syscall wrappers and the `__main__` entry point
- Use `coverage run --branch` and fail CI below target
- Publish `coverage report -m` output in the final summary

### 10.4 Integration tests (separate suite)

Skipped automatically without privilege — never let their absence hide a unit-test failure.

- Create a virtual mouse via `uinput`, inject known event sequences, assert the daemon captures them correctly. Requires root; mark `@pytest.mark.integration`.
- Round-trip the control socket against a real bound path in a tmpdir.
- Verify `mouse_trap trigger` latency is low enough to sit on a keybind.

### 10.5 Property-based testing

If `hypothesis` is available in the dev venv, use it for the ring buffer (arbitrary append/snapshot sequences must never lose ordering or exceed capacity) and for the histogram (bucket assignment must be monotonic). If unavailable, hand-write equivalent randomized tests with a fixed seed. Do not add it as a runtime dependency.

---

## 11. Placeholders to track

Seed `PLACEHOLDERS.md` with these and add any others discovered during implementation.

| ID | Item | Assumed | How to resolve | If wrong |
|---|---|---|---|---|
| P1 | Kernel evdev buffer size | 128 events (~42.7 ms) | `mouse_trap calibrate` | If actually 64, halve `batch_window_ms` to 5. Margin shrinks; `SYN_DROPPED` would reveal it |
| P2 | Wine infrastructure exclusion list | Seeded from general knowledge | `mouse_trap scan` during a real WoW/Battle.net launch | False pause (monitoring off during desktop use) or false active (harmless) |
| P3 | Jump thresholds | Unset; learn mode only | `mouse_trap report` after ≥3 days of real use | The entire reason learn mode exists — do not guess |
| P4 | evdev units → logical px | Unknown | One-time calibrated move, Σdx vs cursorPos delta | Only affects deferred Layer 3 |
| P5 | Mouse report rate | 1000 Hz | Measure inter-report gaps in learn mode | Adaptive window (§6.4) self-corrects |
| P6 | KWin QML `file://` XHR permitted | Unknown | Test a throwaway declarative script | Only affects deferred Layer 3; fallbacks documented in §9.2 |
| P7 | Control socket group | primary group of uid 1000 | Confirm at install | Pause key silently fails if wrong — install script must verify |

---

## 12. Deliverables and phasing

### Phase 1 — build this now

```
mouse_trap/
├── DESIGN.md                  this document
├── PLACEHOLDERS.md            tracked unknowns, updated as resolved
├── README.md                  what it is, how to run, how to read output
├── src/mouse_trap/            package (stdlib only)
│   ├── __main__.py            CLI dispatch
│   ├── daemon.py              state machine, poll loop
│   ├── evdev.py               EventSource, decode, SYN_DROPPED resync
│   ├── ring.py                ring buffer
│   ├── histogram.py           learn-mode accumulation, percentiles
│   ├── threshold.py           watch-mode evaluation
│   ├── games.py               ProcessScanner, classification
│   ├── control.py             socket server + client
│   ├── capture.py             serialization, rotation, rate limiting
│   ├── config.py              parsing, defaults, clamping
│   ├── clock.py               injectable time
│   └── report.py              `report` rendering
├── tests/                     unit tests (no root, no hardware)
├── tests/integration/         uinput-based, privilege-gated
├── packaging/
│   ├── mouse_trap.service
│   ├── mouse_trap.conf
│   └── mouse_trap-trigger.desktop
└── install.sh                 the single batched sudo step
```

### Phase 2 — after ≥3 days of learn-mode data

Set thresholds from `mouse_trap report`, flip `mode = watch`, enable captures.

### Phase 3 — only if Layer 1 proves insufficient

Layers 2 and 3 (§9), then mitigation if warranted.

---

## 13. `install.sh` — the single batched privileged step

Generate this; do not run any `sudo` before it. It must be idempotent and re-runnable.

1. Install `/usr/local/bin/mouse_trap` (0755) and the `mouse_trap` package.
2. Install `/etc/mouse_trap.conf` — **never overwrite** an existing file; write `/etc/mouse_trap.conf.new` and report the difference instead.
3. `install -d -m 0755 /var/log/mouse_trap /var/log/mouse_trap/captures`.
4. Install `/etc/systemd/system/mouse_trap.service`:
   - `Type=simple`, `ExecStart=/usr/local/bin/mouse_trap daemon`
   - `Nice=0` (**D4** — do not "improve" this to a positive nice value)
   - `IOSchedulingClass=idle`
   - `Restart=always`, `RestartSec=2`
   - `RuntimeDirectory=mouse_trap`, `RuntimeDirectoryMode=0755`
   - `LimitMEMLOCK=infinity` (for `mlockall`)
   - Hardening that does **not** interfere: `ProtectHome=read-only`, `PrivateTmp=yes`, `NoNewPrivileges=yes`. Do **not** set `PrivateDevices=yes` — it hides `/dev/input`.
5. Install `~/.local/share/applications/mouse_trap-trigger.desktop` (owned by the desktop user, **not** root) running `mouse_trap trigger`.
6. Add the Pause binding to `~/.config/kglobalshortcutsrc` under `[services][mouse_trap-trigger.desktop]`. **Back the file up first.** There is currently no `[services]` section, so this is a clean addition. Run `kquitapp6 kglobalaccel5 && kglobalaccel5 &` or advise a re-login for it to take effect.
7. Verify P7: confirm the `socket_group` in config matches the desktop user's actual primary group, and fail loudly if not — a mismatch makes the Pause key silently do nothing.
8. `systemctl daemon-reload && systemctl enable --now mouse_trap.service`.
9. Print a verification checklist: `systemctl status`, `mouse_trap status`, press Pause and confirm a capture appears.

Also generate `uninstall.sh` that reverses all of it, including restoring the `kglobalshortcutsrc` backup.

---

## 14. Non-goals

- Not a fix. It diagnoses; mitigation is Phase 3 and separately scoped.
- Not a general input logger. It records relative motion for jump analysis — it must **not** log keyboard input, and the keyboard device must never be opened.
- Not a performance tool.
- No network access, ever.

---

## 15. Definition of done for Phase 1

- [ ] `mouse_trap daemon` runs stably for 24 h with no crash, no unbounded memory growth, no runaway logs
- [ ] Measured CPU ≤0.1% of one core during active mouse use; ≤0.05% while paused
- [ ] `SYN_DROPPED` count is zero over 24 h of normal use (if not, P1 was wrong — halve the batch window)
- [ ] Pause key produces a capture containing the preceding ≥60 s of events
- [ ] Game launch pauses within 10 s and closes the evdev fd; exit resumes within 10 s
- [ ] Receiver unplug/replug is survived without restart, and logged
- [ ] `mouse_trap report` renders real distributions and recommends thresholds
- [ ] `mouse_trap status` reports honest coverage %, accounting for every paused and absent second
- [ ] Branch coverage ≥95% on logic modules, ≥90% overall, report included in the summary
- [ ] `install.sh` is the only privileged step and is idempotent
- [ ] `PLACEHOLDERS.md` lists every unresolved assumption with its resolution path
