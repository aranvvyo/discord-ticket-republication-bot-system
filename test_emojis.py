"""Custom emoji table, per-emoji fallback and the embeds/views that use them."""
import asyncio

import pytest

import campaign_format as cf
import emojis

# Every custom emoji the server owns, exactly as supplied (markup).
EXPECTED_MARKUP = {
    "<:announcementxx:1576634714868031598>", "<:firexx:1576651574355173507>",
    "<:alertxx:1576651221740032250>", "<:growxx:1576651763644112916>",
    "<:giveawayxx:1576633961566703778>", "<:eyexx:1576651851082895595>",
    "<a:giveawayemojixx:1576633733388312788>", "<:heartxx:1576651439638450257>",
    "<:likexx:1576652175449522187>", "<:dislikexx:1576652262518948072>",
    "<:starxx:1576651311355666493>", "<:trophyxx:1576651671637987420>",
    "<:thunderxx:1576651971254030436>",
    # emoji the bot already used before 2.3
    "<a:loading:1576634168593481779>", "<a:sparklesxx:1576633835523678258>",
    "<:noxx:1576634487763243118>", "<:yesxx:1576634418452365442>", "<a:pingxx:1576634054340517888>",
}


@pytest.fixture(autouse=True)
def _reset_emoji_state():
    emojis.set_custom_enabled(True)
    emojis.set_unavailable([])
    yield
    emojis.set_custom_enabled(True)
    emojis.set_unavailable([])


def test_table_has_every_supplied_emoji():
    assert {custom for custom, _ in emojis.EMOJI.values()} == EXPECTED_MARKUP


def test_every_emoji_has_unicode_fallback_and_matching_ids():
    for name, (custom, fallback) in emojis.EMOJI.items():
        assert fallback and not fallback.startswith("<"), name
    assert len(emojis.custom_ids()) == len(emojis.EMOJI)


def test_animated_flag_is_kept():
    assert emojis.emoji("giveaway_anim").startswith("<a:")
    assert emojis.emoji("trophy").startswith("<:")


def test_only_missing_emoji_fall_back():
    emojis.set_unavailable(["fire", "not-an-emoji"])
    assert emojis.emoji("fire") == "🔥"
    assert emojis.emoji("trophy").startswith("<:trophyxx:")
    assert emojis.unavailable() == {"fire"}


def test_global_switch_forces_unicode():
    emojis.set_custom_enabled(False)
    assert all(not emojis.emoji(n).startswith("<") for n in emojis.EMOJI)


def test_status_icon_is_safe_for_select_options():
    assert cf.status_icon("completed").startswith("<:trophyxx:")
    assert cf.status_icon("paused") == "⏸️"
    assert cf.status_icon("unknown") == ""


def _campaign(status="running"):
    return {"id": 7, "title": "Big *update*", "message": "Hello", "status": status, "total_recipients": 10,
            "delay_seconds": 5, "created_at": "2026-11-29T10:00:00+00:00", "started_at": None,
            "completed_at": None, "cancelled_at": None, "footer": None, "color": "#20C879", "ping": 1,
            "source_url": None, "attachments": []}


def test_embeds_build_and_use_custom_emoji():
    ui = pytest.importorskip("ui")
    counts = {"sent": 3, "failed": 1, "pending": 5, "uncertain": 1, "skipped": 0, "sending": 0}
    camp = _campaign()
    embeds = [
        ui.dashboard_embed(camp, counts, [camp]),
        ui.dashboard_embed(None, None, []),
        ui.campaign_embed(camp, counts, [("Cannot send DMs", 2)]),
        ui.preview_embed(camp, 10),
        ui.preview_embed({**camp, "ping": 0}, 10),
        ui.history_embed([camp]),
        ui.settings_embed({"prefix": ",", "admin_role_ids": [1], "owner_role_ids": []}, 2),
    ]
    for embed in embeds:
        assert embed.to_dict()  # serialisable
        assert len(embed) <= 6000
        for field in embed.fields:
            assert len(field.name) <= 256 and len(field.value) <= 1024
    assert "<:announcementxx:" in embeds[0].title
    assert "<:eyexx:" in embeds[3].title


def test_embeds_work_with_unicode_fallback():
    ui = pytest.importorskip("ui")
    emojis.set_custom_enabled(False)
    embed = ui.dashboard_embed(None, None, [])
    assert "<:" not in embed.title and "<a:" not in embed.title
    assert all("<:" not in f.name and "<a:" not in f.name for f in embed.fields)


def test_views_accept_custom_emoji_in_buttons_and_selects():
    ui = pytest.importorskip("ui")
    camp = _campaign()

    async def build():
        dash = ui.DashboardView(None, 1, [camp, _campaign("completed")])
        preview = ui.PreviewView(None, 1, 7, {**camp, "status": "draft"})
        running = ui.CampaignView(None, 1, camp)
        return [dash, preview, running]

    for view in asyncio.run(build()):
        for item in view.children:
            assert getattr(item, "emoji", None) is None or item.emoji.name
        for item in view.children:
            for option in getattr(item, "options", []):
                if option.emoji is not None:
                    assert option.emoji.name
        assert len(view.children) <= 25
