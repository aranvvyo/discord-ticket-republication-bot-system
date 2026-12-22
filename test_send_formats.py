"""What a member receives for each announcement format (fake Discord user, real message building)."""
import asyncio
import pathlib

import pytest

bot_module = pytest.importorskip("bot")
import config  # noqa: E402

YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


class FakeUser:
    def __init__(self):
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class FakeGuild:
    name = "Test Guild"
    icon = None


def make_bot(tmp_path, user):
    settings = config.load_settings({"BOT_TOKEN": "x", "DATA_DIR": str(tmp_path)}, load_env_file=False)
    bot = bot_module.build_bot(settings)
    bot.get_guild = lambda guild_id: FakeGuild()
    bot.get_user = lambda user_id: user
    return bot


def campaign(tmp_path, **extra):
    image = pathlib.Path(tmp_path) / "card.png"
    image.write_bytes(b"png")
    return {"id": 7, "guild_id": 1, "title": "Hello", "message": "World", "footer": None,
            "color": "#20C879", "ping": False, "attachments": [], "image_path": str(image),
            "format": "image", "youtube_url": None, "announcement_url": None, **extra}


def send(tmp_path, **extra):
    user = FakeUser()
    bot = make_bot(tmp_path, user)

    async def go():
        await bot._send_campaign_dm(campaign(tmp_path, **extra), 55)
    asyncio.run(go())
    return user.sent[0]


def test_image_format_sends_an_embed_with_the_card(tmp_path):
    sent = send(tmp_path)
    assert sent["embed"] is not None and [f.filename for f in sent["files"]] == ["announcement.png"]
    assert sent.get("view") is None


def test_text_format_is_a_plain_message_without_embed_or_image(tmp_path):
    sent = send(tmp_path, format="text")
    assert "**Hello**" in sent["content"] and "World" in sent["content"]
    assert sent.get("embed") is None and sent["files"] == []


def test_text_format_does_not_need_the_image_file(tmp_path):
    user = FakeUser()
    bot = make_bot(tmp_path, user)
    data = campaign(tmp_path, format="text", image_path=None)  # text announcements have no card
    asyncio.run(bot._send_campaign_dm(data, 55))
    assert user.sent


def test_long_plain_text_falls_back_to_a_text_only_embed(tmp_path):
    sent = send(tmp_path, format="text", message="x" * 3000)
    assert sent["embed"] is not None and sent["files"] == []
    assert len(sent["embed"].description) == 3000


def test_youtube_format_has_the_link_and_two_buttons(tmp_path):
    sent = send(tmp_path, format="youtube", youtube_url=YT, announcement_url="https://discord.com/channels/1/2/3")
    assert sent["content"] == YT and sent["embed"] is not None and sent["files"] == []
    buttons = [(b.label, b.url) for b in sent["view"].children]
    assert buttons == [("Open YouTube", YT), ("Open Announcement", "https://discord.com/channels/1/2/3")]


def test_youtube_without_announcement_link_has_one_button(tmp_path):
    sent = send(tmp_path, format="youtube", youtube_url=YT)
    assert [b.label for b in sent["view"].children] == ["Open YouTube"]


def test_ping_line_comes_first_in_every_format(tmp_path):
    for extra in ({}, {"format": "text"}, {"format": "youtube", "youtube_url": YT}):
        sent = send(tmp_path, ping=True, **extra)
        assert "<@55>" in sent["content"].splitlines()[0]


def test_missing_image_only_fails_the_image_format(tmp_path):
    user = FakeUser()
    bot = make_bot(tmp_path, user)
    data = campaign(tmp_path)
    pathlib.Path(data["image_path"]).unlink()
    with pytest.raises(bot_module.PreSendError):
        asyncio.run(bot._send_campaign_dm(data, 55))
    asyncio.run(bot._send_campaign_dm({**data, "format": "text"}, 55))
    assert len(user.sent) == 1
