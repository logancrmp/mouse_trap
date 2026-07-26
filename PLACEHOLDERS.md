# PLACEHOLDERS

Every value in this project that could not be confirmed without real hardware,
a real game launch, or a real Plasma session. Each row says what it is, what
was assumed, how to resolve it, and what breaks if the assumption is wrong.

Status legend: **OPEN** = still assumed · **RESOLVED** = confirmed on the
target machine · **DEFERRED** = only matters for a layer not built in Phase 1.

| ID | Item | Status |
|---|---|---|
| [P1](#p1) | Kernel evdev buffer size | **RESOLVED 2026-07-25: 128 events** |
| [P2](#p2) | Wine infrastructure exclusion list | OPEN |
| [P3](#p3) | Jump thresholds | OPEN (by design) |
| [P4](#p4) | evdev units → compositor units | **RESOLVED 2026-07-26: exactly 2.0x** |
| [P5](#p5) | Mouse report rate | **RESOLVED 2026-07-25: 1000 Hz** |
| [P6](#p6) | KWin QML `file://` XHR permitted | OPTIONAL (Layer 3 only) |
| [P7](#p7) | Control socket group | OPEN (verified by `install.sh`) |
| [P8](#p8) | Applying a new global shortcut | **RESOLVED 2026-07-25** |
| [P9](#p9) | Receiver USB sysfs path | **RESOLVED 2026-07-25: 5-2.1.2 correct** |
| [P10](#p10) | Exclusion-list precedence over path matching | OPEN (design choice) |

---

# Open

## P2 — Wine infrastructure exclusion list

- **Assumed:** the thirteen names in `[games] exclude_comm`, seeded from
  general Wine knowledge rather than observed on this machine.
- **How to resolve:** launch WoW/Battle.net for real, then
  `sudo mouse_trap scan`. It prints every match with the rule that matched and
  every exclusion. Anything listed under "excluded" that is actually the game,
  or listed under "matches" that is actually infrastructure, needs moving.
- **If wrong, two directions:**
  - *False pause* (infrastructure not excluded, so the daemon pauses during
    ordinary desktop use): monitoring is off exactly when jumps happen.
    Detectable — `mouse_trap status` reports coverage %, and a low coverage
    with no game running is this bug.
  - *False active* (a real game process missed): the daemon keeps monitoring
    during play. Harmless; costs ~0.05% of a core.

## P3 — Jump thresholds

- **Assumed:** nothing. This is deliberately unset (D8). Learn mode runs
  with no thresholds and no automatic captures until real data exists.
- **This blocks nothing.** Manual Pause-key captures work from the first
  second, and `mouse_trap check` reads them with no calibration at all — each
  capture is judged against the ordinary motion recorded in that same capture.
  P3 governs *automatic* triggering only, which is a bonus for jumps the user
  does not react to in time.
- **How to resolve:** leave the daemon running through a representative range
  of normal use — gaming flicks as well as desktop work — then
  `mouse_trap report`, which prints a ready-to-paste `[threshold]` block
  derived from p99.9 × a safety factor. `recommend_thresholds()` declines to
  call the data sufficient below 100,000 reports and says so. The honest
  stopping criterion is that the tail buckets of the |dx|/|dy| histograms have
  stopped gaining new occupancy. A rule of thumb of "a few days" stands in for
  that; it is not a statistical requirement, since 100k reports is roughly 100
  seconds of actual motion.
- **If wrong:** a threshold guessed too low cries wolf (the debounce, the
  20/hour cap and the 512 MB directory cap keep it from filling the disk); too
  high and it misses the event automatically — though the Pause key still
  catches it. **Do not guess it.**

## P6 — KWin QML `file://` XHR permitted

- **Assumed:** unknown. The pause signalling sketched for the deferred Layer 3
  has the root daemon write `/run/mouse_trap/state` and a KWin QML script poll
  it at 1 Hz via `XMLHttpRequest` on a `file://` URL. KWin's QML sandbox may
  forbid that.
- **Only matters for:** Layer 3, which is optional and not built.
  Nothing depends on this unless that layer is ever wanted.
- **How to resolve:** load a throwaway declarative script with
  `loadDeclarativeScript` over D-Bus and see whether the XHR succeeds.
- **If wrong:** documented fallbacks exist — unload/reload the script over
  D-Bus, or simply leave the 60 Hz timer running, since an idle property read
  costs ~0.06% of one frame.

## P7 — Control socket group

- **Assumed:** the primary group of uid 1000, resolved at runtime, so the unprivileged
  Pause-key client can reach a socket owned by the root daemon.
- **How to resolve:** `install.sh` step 7 compares `[control] socket_group`
  against the desktop user's actual primary group and **refuses to continue**
  on a mismatch. The daemon also logs a WARNING naming P7 if the group does not
  exist or `chown` fails.
- **If wrong:** the Pause key silently does nothing — the worst failure mode in
  the project, because it looks like "no jumps happened". Hence the loud check
  in both places.

## P10 — Exclusion-list precedence over path matching

- **Assumed (an implementation decision, not dictated by the spec):** a `comm` in
  `exclude_comm` is **terminal** — rules 2 (path) and 3 (regex) are not tried
  for it. The rules run "in order", which does not by itself say whether an
  exclusion is final.
- **Why:** Wine infrastructure lives under `steamapps/common/` too. Letting
  rule 2 re-match `explorer.exe` at that path would defeat the exclusion list
  entirely and pause the daemon for every Proton title's helper processes.
- **How to resolve:** `sudo mouse_trap scan` during a real game launch. If a
  process that should count as a game is being excluded by name, remove it from
  `exclude_comm`.
- **If wrong:** a genuinely game-ish process named like Wine infrastructure
  would not trigger a pause. Harmless (the daemon keeps monitoring); costs
  ~0.05% of a core during play.

---

# Resolved

What was assumed, and what measurement replaced it.

### P1 — Kernel evdev buffer size = **128 events** (2026-07-25)

Measured on the target machine with `sudo mouse_trap calibrate`, three rounds
of seventeen probes each:

```
     stall   events   overran
      10ms       21   -
      15ms       42   -
      20ms       58   -
      25ms       75   -
      30ms       67   -
      35ms       81   -
      40ms      106   -
      40ms      120   -        <- largest clean read
      45ms      110   -
      45ms        6   yes
      50ms       17   yes
      ...              yes     (every trial >= 45 ms overran)
```

Clean reads scale linearly at ~3 events/ms, and the overrun threshold sits
between 40 ms and 45 ms. The largest clean read was **120 events**, so capacity
≥ 120; the next power of two is **128**, and `evdev_compute_buffer_size()`
guarantees a power of two.

**This confirms the derivation in DOCUMENTATION.md §4**, including the `+7` fixed
headroom term that had varied across kernel versions. 128 events ÷ 3000
events/s = 42.7 ms, and the measured transition is 40–45 ms.

**Consequences:** none — `[timing] kernel_buffer_events = 128` was already
correct, and `batch_window_ms` stays at 10.0. The budget in DOCUMENTATION.md §4 holds: a 10 ms
window against a 42.7 ms buffer leaves ~32.6 ms of scheduling slack.

The erratic event counts in the overrun rows (6, 17, 39, 104, 54…) are the
kernel discarding its backlog and refilling by an arbitrary amount before the
read — visible confirmation of the `__pass_event()` behaviour that made the
original measurement method impossible.

#### How it is measured, and why the obvious method cannot work

The intuitive approach — stall a read, then count the events delivered before
the first `SYN_DROPPED` — produces this:

```
read 41 events after a 1.0 s stall
SYN_DROPPED x1: the buffer overran.
  events delivered before the first drop: 0
  -> kernel_buffer_events ~= 0
```

That count is **structurally always zero**, on every machine. The kernel's
`__pass_event()` discards the entire queued backlog on overrun, keeping only
`SYN_DROPPED` plus the newest event:

```c
client->tail = (client->head - 2) & (client->bufsize - 1);
client->buffer[client->tail] = (struct input_event){ .type = EV_SYN,
                                                     .code = SYN_DROPPED };
```

So `SYN_DROPPED` is always the *first* event read back after an overrun, and
the events that were buffered at the moment it filled — exactly the ones worth
counting — are gone. The 41 events observed were the drop marker plus ~13 ms of
refill afterwards.

**The method that works is bracketing.** Drain to empty, stall a known time while the
mouse moves, read. A clean read of N events proves the buffer holds at least N.
Probe with stalls from 10 ms to 300 ms, repeated, take the largest clean read,
and require at least one trial that *did* overrun to confirm the bracket. The
capacity is the next power of two, because `evdev_compute_buffer_size()` rounds
up to one.

`calibrate` refuses to output a number it cannot justify: no overrun observed,
every trial overran, or no events at all each produce a specific message and a
nonzero exit rather than a bogus value.

- **If wrong:** If the real buffer is 64, the batch window must halve from 10 ms
  to 5 ms or the margin disappears — `calibrate` prints both config lines when
  it finds a buffer smaller than the configured one. The failure is not silent
  either way: `SYN_DROPPED` is counted, logged at WARNING, surfaced by
  `mouse_trap status`, flagged in `mouse_trap report`, and forces an
  INCONCLUSIVE verdict in `mouse_trap check` — an absent delta proves nothing if
  coverage was lost.
- **Self-protection meanwhile:** the adaptive window halves on any drain above
  60% fill, so an over-estimated capacity narrows the window before data is
  actually lost. `max_events_per_drain` is tracked for the whole run.

### P4 — evdev units → compositor units = **exactly 2.0x** (2026-07-26)

Measured with `sudo mouse_trap layer2`, comparing libinput's accelerated
output against its own unaccelerated figures:

```
   unaccel dx    accel dx     ratio
        -9.00       -3.21     0.357   <- smoothing ramp
       -11.00      -19.09     1.735   <- smoothing ramp
        -9.00      -18.00     2.000
       -12.00      -24.00     2.000
        -8.00      -16.00     2.000
       -13.00      -26.00     2.000
```

After two events of libinput's motion smoothing the ratio holds at exactly
2.000 on both axes, for every subsequent sample. A constant factor is what a
flat acceleration profile produces, and the compositor confirms the profile
independently:

```
.pointerAccelerationProfileFlat      true
.pointerAccelerationProfileAdaptive  false
.pointerAcceleration                 0
```

**Why exactly 2.** libinput normalises pointer motion to a nominal 1000 dpi
baseline, so a device reporting at half that is scaled up by two. Raising the
mouse's own resolution would move the factor toward 1 and halve the on-screen
distance of any corrupt report -- a change in symptom severity, not a fix, and
one that leaves Layer 1's evidence untouched since it is all downstream of the
kernel.

**Why it matters.** Nothing damps a corrupt delta on the way to the screen --
it is doubled. A corrupted report of 15,000 units lands as roughly 30,000
compositor units, which on a 4096-wide desktop is far off-screen in either
axis and clamps to an edge. That is consistent with a cursor that appears to
teleport to a corner rather than merely jumping some distance.

**The trap when measuring it.** Sample the steady state. The first two events
of any movement are libinput's smoothing ramping up, and reading them as the
factor gives both a wrong number and a wrong conclusion about which
acceleration profile is in use.

**For Layer 3.** The ratio test needs no calibration constant at all if cursor
displacement is compared against Layer 2's accelerated output, which is
already in the units the compositor consumes.

### P5 — Mouse report rate = **1000 Hz** (2026-07-25)

Measured in the same run: the largest clean probe read 120 events in 40 ms,
which at three events per report (REL_X + REL_Y + SYN_REPORT) is 1000 reports
per second. This is the value every buffer calculation assumed, so the
3000 events/s peak stands.
### P8 — Applying a new global shortcut (2026-07-25)

On **Plasma 6 Wayland the global-shortcut server lives inside KWin**, not in a
separate daemon. `plasma-kglobalaccel.service` exists but stays inactive — that
binary is the X11 fallback — while `org.kde.kglobalaccel` is owned by
`kwin_wayland`. Restarting the systemd unit therefore does nothing.

KWin reads `kglobalshortcutsrc` only at startup, so a binding written to that
file by an installer is invisible until the next login, and querying
`allComponents` over D-Bus will not list it.

Two ways to apply one:

- **Log out and back in** — KWin re-reads the file at startup.
- **Bind it through the GUI**, which registers with the running KWin
  immediately: System Settings → Keyboard → Shortcuts → Add Command.

The GUI route is the reliable one and needs no session restart.

### P9 — Receiver USB sysfs path = **`/sys/bus/usb/devices/5-2.1.2`** (2026-07-25)

Verified on the target machine:

```
idVendor   046d        idProduct  c539        product  USB Receiver
speed      12          (full-speed, as expected for a Lightspeed receiver)
```

Matches the documented topology, and the by-id mouse node
resolves to `event3` as documented. The `power/control`, `power/runtime_status`
and `speed` reads in every capture header are therefore looking at the right
device. The path is hardcoded in `read_usb_state()`. If the receiver is moved to a
different port permanently, that default needs editing; an unreadable file is
recorded in the capture header as `<unavailable: ...>` rather than raising, so
the evidence itself is never at risk.
