import pytest

import campaign_format as cf


def test_progress_counts_all_finished_states():
    counts = {"sent": 3, "failed": 1, "skipped": 1, "uncertain": 1, "pending": 4, "sending": 0}
    assert cf.finished_count(counts) == 6
    assert cf.progress_percent(counts, 10) == 60


def test_empty_campaign_is_complete_and_bar_bounds():
    assert cf.progress_percent({}, 0) == 100
    assert cf.progress_bar(0) == "▱" * 14
    assert cf.progress_bar(100) == "▰" * 14
    assert cf.progress_bar(250) == "▰" * 14
    assert len(cf.progress_bar(37)) == 14


@pytest.mark.parametrize("pending, delay, expected", [
    (4, 5, "about 20s"), (60, 5, "about 5 min"), (720, 10, "about 2.0 h"),
])
def test_duration_estimate(pending, delay, expected):
    assert cf.estimate_duration(pending, delay) == expected


def test_status_labels_and_timestamps():
    assert cf.status_label("paused").startswith("⏸")
    assert cf.status_label("weird") == "Weird"
    assert cf.short_time("2026-11-29T10:05:00+00:00") == "2026-11-29 10:05 UTC"
    assert cf.short_time(None) == "—"


def test_status_labels_use_custom_emoji_when_enabled_and_fallback_otherwise():
    import emojis
    try:
        emojis.set_custom_enabled(True)
        assert cf.status_label("completed").startswith("<:trophyxx:")
        assert cf.status_label("running").startswith("<a:loading:")
        emojis.set_custom_enabled(False)
        assert cf.status_label("completed") == "🏆 Completed"
        assert cf.status_label("running") == "⏳ Sending"
        assert cf.status_label("paused") == "⏸️ Paused"
    finally:
        emojis.set_custom_enabled(True)


def test_custom_emoji_table_is_well_formed():
    import emojis
    ids = emojis.custom_ids()
    assert set(ids) == set(emojis.EMOJI)
    assert all(isinstance(v, int) and v > 0 for v in ids.values())
