"""Report rendering (DOCUMENTATION.md §8, §7)."""

from __future__ import annotations

from mouse_trap import report as rp
from mouse_trap.histogram import GAP_LABELS, MAGNITUDE_LABELS, Histogram


def populated(reports=1000):
    hist = Histogram()
    for index in range(reports):
        hist.add_report(index % 9, index % 5, gap_us=1000 + index % 3)
    hist.add_drain(30, 4000)
    hist.started_realtime = 1_700_000_000.0
    hist.updated_realtime = 1_700_086_400.0
    return hist


def test_bar_scaling():
    assert rp.bar(0, 100) == ""
    assert rp.bar(100, 100) == "#" * rp.BAR_WIDTH
    assert rp.bar(1, 1000) == "#"          # never rounds a nonzero count away
    assert rp.bar(5, 0) == ""


def test_render_distribution_with_data():
    lines = rp.render_distribution("x", [1, 2, 3], ["a", "b", "c"])
    assert lines[0].startswith("x  (n=6)")
    assert len(lines) == 4
    assert "50.00%" in lines[3]            # cumulative reaches 100%


def test_render_distribution_empty():
    lines = rp.render_distribution("x", [0, 0], ["a", "b"])
    assert lines[1].strip() == "<no data>"


def test_render_includes_every_distribution_and_a_recommendation():
    text = rp.render(populated())
    for title in ("|dx| per report", "|dy| per report",
                  "displacement per report", "inter-report gap (us)",
                  "events per drain", "wake-to-drain latency (us)"):
        assert title in text
    assert "recommended thresholds" in text
    assert "single_report_delta" in text
    assert "mode = watch" in text
    assert "24.0 h" in text


def test_render_notes_thin_data_without_implying_a_gate():
    """Thin data affects automatic triggering only -- the note must say so
    rather than reading like a mandatory waiting period."""
    hist = Histogram()
    hist.add_report(3, 3)
    text = rp.render(hist)
    assert "NOTE:" in text
    assert "AUTOMATIC triggering only" in text
    assert "no calibration at all" in text
    assert "3 days" not in text


def test_render_of_an_empty_histogram():
    text = rp.render(Histogram())
    assert "insufficient data" in text
    assert "unknown" in text               # no timestamps yet


def test_render_flags_syn_dropped():
    hist = populated()
    hist.note_syn_dropped(4)
    text = rp.render(hist)
    assert "SYN_DROPPED  : 4" in text
    assert "halve batch_window_ms" in text


def test_render_omits_the_syn_dropped_warning_when_clean():
    assert "halve batch_window_ms" not in rp.render(populated())


def test_render_percentile_section_handles_missing_data():
    hist = Histogram()
    hist.add_report(1, 1)                  # no gaps, no drains
    text = rp.render(hist)
    assert "gap_us             p50=       -" in text


def test_render_uses_all_labels():
    text = rp.render(populated())
    for label in MAGNITUDE_LABELS[:5] + GAP_LABELS[:3]:
        assert label in text


def test_render_safety_factor_is_applied():
    hist = populated()
    low = rp.render(hist, safety=1.0)
    high = rp.render(hist, safety=10.0)
    assert "safety factor 1.0x" in low
    assert "safety factor 10.0x" in high
    assert low != high


def test_render_without_the_thin_data_note():
    hist = populated()
    hist.reports = 200_000
    text = rp.render(hist)
    assert "NOTE:" not in text
    assert "single_report_delta" in text


def test_render_labels_percentiles_as_upper_bounds():
    text = rp.render(populated())
    assert "upper bounds" in text
    assert "never looser than the exact maximum" in text
