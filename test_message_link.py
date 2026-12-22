"""Message-link parsing and title/body splitting."""
import pytest

from validators import ValidationError, parse_message_link, split_title_body

GOOD = "https://discord.com/channels/111111111111111111/222222222222222222/333333333333333333"


def test_parses_standard_and_variant_hosts():
    link = parse_message_link(f"look: {GOOD}?x=1")
    assert (link.guild_id, link.channel_id, link.message_id) == (
        111111111111111111, 222222222222222222, 333333333333333333)
    assert parse_message_link(GOOD.replace("discord.com", "ptb.discord.com")).message_id == 333333333333333333
    assert parse_message_link(GOOD.replace("discord.com", "discordapp.com")).channel_id == 222222222222222222


@pytest.mark.parametrize("bad", ["", None, "hello", "https://example.com/channels/1/2/3",
                                 "https://discord.com/channels/@me/222222222222222222/333333333333333333"])
def test_rejects_non_server_links(bad):
    with pytest.raises(ValidationError):
        parse_message_link(bad)


def test_first_line_becomes_title_when_more_text_follows():
    assert split_title_body("# Big News\nLine two\nLine three") == ("Big News", "Line two\nLine three")


def test_single_line_keeps_default_title():
    assert split_title_body("Just one line") == ("Announcement", "Just one line")


def test_overlong_first_line_is_not_used_as_title():
    long_line = "x" * 150
    assert split_title_body(f"{long_line}\nmore") == ("Announcement", f"{long_line}\nmore")


def test_too_many_lines_is_rejected():
    with pytest.raises(ValidationError):
        split_title_body("\n".join(["a"] * 100))
