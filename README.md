# mouse_trap

My mouse cursor randomly teleports, usually to the top-left. Only on Linux,
never on Windows with the same mouse. Nothing in the logs.

This tells me whether the kernel actually received that jump.

- **It did** → the mouse or its wireless link really sent it. Hardware / RF.
- **It didn't** → something above the kernel moved the pointer. Compositor or app.

It only diagnoses. It doesn't fix anything, and it can't break the mouse — it
opens the device read-only and never grabs it.

## Install

```bash
sudo ./install.sh
```

Then bind the Pause key: System Settings → Keyboard → Shortcuts → Add Command,
`/usr/local/bin/mouse_trap trigger`, shortcut `Pause`.

## Use

When the cursor jumps:

1. Press **Pause**.
2. Run **`mouse_trap check`**.

That's it. Example output:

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

No setup or calibration period. Each capture is judged against the ordinary
mouse motion recorded in that same capture, seconds earlier.

## Commands

| Command | What it does |
|---|---|
| `mouse_trap check` | Analyse the newest capture. **Start here.** |
| `mouse_trap show` | Same thing, in full detail |
| `mouse_trap list` | All captures, newest first |
| `mouse_trap trigger` | What the Pause key runs |
| `mouse_trap status` | Is it running? how much has it seen? |
| `mouse_trap reload` | Re-read the config |
| `mouse_trap report` | Long-run statistics (optional) |

Root-only: `daemon`, `scan`, `calibrate`.

## Verdicts

| | |
|---|---|
| **HARDWARE / RF** | A huge delta reached the kernel. It's the mouse or the link. |
| **SOFTWARE** | Nothing big arrived. Something above the kernel moved the pointer. |
| **INCONCLUSIVE** | Can't tell — usually a hard flick, or coverage was lost. |
| **NO DATA** | No motion recorded. Check `mouse_trap status`. |

## Notes

- Python standard library only. No dependencies.
- Never logs keystrokes, never opens the keyboard, no network access.
- Pauses itself while a game is running, and closes the device entirely so it
  costs nothing during play.
- ~0.05% of one CPU core. Captures capped at 512 MB total.

## Development

```bash
./run_tests.sh
```

580 tests, 100% branch coverage, no root or hardware needed.

More detail in [DOCUMENTATION.md](DOCUMENTATION.md). Design rationale in
[DESIGN.md](DESIGN.md). Open unknowns in [PLACEHOLDERS.md](PLACEHOLDERS.md).
