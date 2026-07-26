"""mouse_trap -- a read-only evdev diagnostic instrument.

It answers exactly one question: when the cursor jumps, does the kernel's
evdev stream contain a correspondingly huge relative delta?  Yes means
hardware/RF; no means something above the kernel warped the pointer.

Standard library only (DOCUMENTATION.md §1).  Read-only, never EVIOCGRAB (D1).
"""

__version__ = "1.1.0"
