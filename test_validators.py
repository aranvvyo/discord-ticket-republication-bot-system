"""Input validation, configuration parsing and the admin permission rule."""
import logging

import pytest

import validators as v
from config import ConfigError, load_settings
from logging_config import REDACTED, RedactingFilter


def test_title_is_trimmed_and_collapsed():
    assert v.clean_title("  Hello \n  there ") == "Hello there"


@pytest.mark.parametrize("bad", ["", "   ", "​"])
def test_empty_title_is_rejected(bad):
    with pytest.raises(v.ValidationError):
        v.clean_title(bad)


def test_overlong_title_is_rejected():
    with pytest.raises(v.ValidationError):
        v.clean_title("x" * (v.MAX_TITLE + 1))


def test_message_keeps_paragraphs_and_limits_blank_runs():
    assert v.clean_message("one\r\n\r\n\r\n\r\ntwo") == "one\n\ntwo"


def test_message_length_and_line_limits():
    with pytest.raises(v.ValidationError):
        v.clean_message("x" * (v.MAX_MESSAGE + 1))
    with pytest.raises(v.ValidationError):
        v.clean_message("\n".join(["a"] * (v.MAX_MESSAGE_LINES + 1)))
    assert v.clean_message("\n".join(["a"] * v.MAX_MESSAGE_LINES))


def test_control_characters_are_stripped_from_message():
    assert v.clean_message("ok\x00\x1b[31m text") == "ok[31m text"


def test_footer_is_optional():
    assert v.clean_footer(None) is None
    assert v.clean_footer("   ") is None
    assert v.clean_footer(" Team  Ops ") == "Team Ops"
    with pytest.raises(v.ValidationError):
        v.clean_footer("f" * (v.MAX_FOOTER + 1))


@pytest.mark.parametrize("raw, expected", [("#20c879", "#20C879"), ("20C879", "#20C879"), (None, "#20C879")])
def test_hex_colours(raw, expected):
    assert v.parse_hex_color(raw) == expected


@pytest.mark.parametrize("raw", ["red", "#12345", "#GGGGGG", "#1234567"])
def test_invalid_colours_are_rejected(raw):
    with pytest.raises(v.ValidationError):
        v.parse_hex_color(raw)


@pytest.mark.parametrize("raw, expected", [(5, 5), ("10", 10), ("15", 15)])
def test_delay_choices(raw, expected):
    assert v.parse_delay(raw) == expected


@pytest.mark.parametrize("raw", [0, 7, "fast", None, 30])
def test_invalid_delays_are_rejected(raw):
    with pytest.raises(v.ValidationError):
        v.parse_delay(raw)


def test_campaign_id_validation():
    assert v.parse_campaign_id("12") == 12
    for bad in ("abc", 0, -3, None):
        with pytest.raises(v.ValidationError):
            v.parse_campaign_id(bad)


# ------------------------------------------------------------------ permissions
@pytest.mark.parametrize("admin, manage, owner, expected", [
    (True, False, False, True),
    (False, True, False, True),
    (False, False, True, True),
    (False, False, False, False),
])
def test_admin_permission_matrix(admin, manage, owner, expected):
    result = v.is_admin(administrator=admin, manage_guild=manage, user_id=42,
                        owner_ids=[42] if owner else [99])
    assert result is expected


def test_owner_id_list_does_not_grant_access_to_others():
    assert v.is_admin(administrator=False, manage_guild=False, user_id=7, owner_ids={8}) is False


# ------------------------------------------------------------------ configuration
def test_settings_defaults_and_paths(tmp_path):
    settings = load_settings({"BOT_TOKEN": " abc "}, load_env_file=False)
    assert settings.bot_token == "abc"
    assert settings.guild_id is None
    assert settings.default_delay == 5
    assert str(settings.sqlite_path) == "data/announcements.sqlite3"
    assert str(settings.generated_dir) == "data/generated"


def test_settings_parse_owner_ids_and_guild():
    settings = load_settings({"GUILD_ID": "123", "OWNER_IDS": "1, 2,x,3"}, load_env_file=False)
    assert settings.guild_id == 123
    assert {1, 2, 3} <= settings.owner_ids  # env owners are added to the built-in defaults


@pytest.mark.parametrize("env", [
    {"DEFAULT_DELAY": "7"},
    {"MAX_CAMPAIGN_MEMBERS": "0"},
    {"GUILD_ID": "abc"},
])
def test_invalid_settings_fail_fast(env):
    with pytest.raises(ConfigError):
        load_settings(env, load_env_file=False)


def test_token_is_not_shown_in_repr():
    settings = load_settings({"BOT_TOKEN": "SUPER-SECRET-VALUE-123456"}, load_env_file=False)
    assert "SUPER-SECRET" not in repr(settings)


# ------------------------------------------------------------------ log redaction
def test_redactor_masks_configured_secret_and_token_shapes():
    redactor = RedactingFilter(["my-real-token-value"])
    text = "using my-real-token-value and MTIzNDU2Nzg5MDEyMzQ1Njc4.Gabcde.abcdefghijklmnopqrstuvwxyz1234"
    cleaned = redactor.redact(text)
    assert "my-real-token-value" not in cleaned
    assert "MTIzNDU2" not in cleaned
    assert cleaned.count(REDACTED) == 2


def test_redactor_applies_to_formatted_records_and_tracebacks(caplog):
    redactor = RedactingFilter(["hidden-secret-token"])
    logger = logging.getLogger("test.redaction")
    handler = logging.StreamHandler()
    handler.addFilter(redactor)
    from logging_config import _FORMAT
    handler.setFormatter(logging.Formatter(_FORMAT))
    logger.addHandler(handler)
    logger.propagate = False
    try:
        try:
            raise RuntimeError("failed with hidden-secret-token inside")
        except RuntimeError:
            logger.exception("value %s", "hidden-secret-token")
        import io
        stream = io.StringIO()
        handler.setStream(stream)
        logger.error("again %s", "hidden-secret-token")
        output = stream.getvalue()
        assert "hidden-secret-token" not in output and REDACTED in output
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
