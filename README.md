# mouse_trap

A diagnostic tool for mice whose cursor randomly teleports across the screen —
usually toward a corner, usually with nothing in the system logs.

It answers one question: **did the kernel actually receive that jump?**

- **Yes** → the mouse or its wireless link really sent it. Hardware, RF, firmware.
- **No** → something above the kernel moved the pointer. Compositor or application.

Those need completely different fixes, and without evidence it's guesswork. A
corrupted-but-valid mouse report produces no kernel error at all, so there is
normally nothing to find.

This only diagnoses. It doesn't fix anything, and it can't break your mouse —
the device is opened read-only and never grabbed.

## Install

```bash
sudo ./install.sh
```

Then bind a key to `/usr/local/bin/mouse_trap trigger`. On KDE Plasma:
System Settings → Keyboard → Shortcuts → Add Command, shortcut `Pause`.

Requires Linux, Python 3.9+, and systemd. No packages to install — standard
library only.

## Use

When the cursor jumps:

1. Press the key.
2. Run **`mouse_trap check`**.

That's it. Example:

```
  RESULT     HARDWARE / RF

             The kernel received a 32756-unit report (dx=-28000, dy=-17000).

             That is 3275.6x the 99th percentile of every other report in
             this same capture (10). ... It was preceded by a 33.1 ms
             silence -- the dropout fingerprint of a lost RF packet.

  Data
    full capture   /var/log/mouse_trap/captures/20260725-215717.866-manual.jsonl
    LLM digest     /tmp/mouse_trap-digest-20260725-215717.866-manual.json (13 KB)
```

The digest is a small self-describing file — paste it into an LLM and ask what
it shows.

No calibration or learning period. Each capture is judged against the ordinary
mouse motion recorded in that same capture, seconds earlier.

## Commands

| Command | What it does |
|---|---|
| `mouse_trap check` | Analyse the newest capture. **Start here.** |
| `mouse_trap show` | Same thing, in full detail |
| `mouse_trap list` | All captures, newest first |
| `mouse_trap trigger` | What the hotkey runs |
| `mouse_trap status` | Is it running? how much has it seen? |
| `mouse_trap reload` | Re-read the config |
| `mouse_trap report` | Long-run statistics (optional) |

Root-only: `daemon`, `scan`, `calibrate`, `layer2`.

## Verdicts

| | |
|---|---|
| **HARDWARE / RF** | A huge delta reached the kernel. It's the mouse or the link. |
| **SOFTWARE** | Nothing big arrived. Something above the kernel moved the pointer. |
| **ACCELERATION** | The kernel saw nothing big, but libinput did — introduced in between. Needs Layer 2 on. |
| **INCONCLUSIVE** | Can't tell — usually a hard flick, or coverage was lost. |
| **NO DATA** | No motion recorded. Check `mouse_trap status`. |

## Notes

- Never logs keystrokes, never opens the keyboard, no network access.
- Pauses itself while a game is running, and closes the device entirely so it
  costs nothing during play.
- ~0.05% of one CPU core. Captures capped at 512 MB total.
- A second layer watches the *post-acceleration* stream, telling an
  acceleration/driver fault apart from a compositor fault. It is off by
  default; `sudo mouse_trap layer2` checks it works, then set
  `[libinput] enabled = true`.
- A third layer, reading the compositor's own cursor position, is possible but
  optional and not built: with the first two recording, a compositor fault is
  already identified by elimination, and running code inside the compositor is
  a risk the first two layers do not carry. See
  [DOCUMENTATION.md §6](DOCUMENTATION.md#6-the-diagnostic-layers).
- Before blaming the hardware, rule out the cheap causes first —
  [DOCUMENTATION.md §2](DOCUMENTATION.md#2-before-you-suspect-the-hardware)
  lists them and how to check each.

## Development

```bash
./run_tests.sh
```

708 tests, 100% branch coverage, no root or hardware needed.

Full reference in [DOCUMENTATION.md](DOCUMENTATION.md). Unconfirmed
assumptions in [PLACEHOLDERS.md](PLACEHOLDERS.md).
