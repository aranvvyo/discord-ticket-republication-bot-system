"""Access levels (owner / admin / none) and prefix validation."""
import pytest

import validators as v
from config import DEFAULT_ADMIN_ROLE_IDS, DEFAULT_OWNER_USER_IDS, load_settings

BASE = dict(administrator=False, manage_guild=False, user_id=1, role_ids=[], guild_owner_id=999,
            global_owner_ids=[], owner_role_ids=[], admin_role_ids=[])


def level(**overrides):
    return v.access_level(**{**BASE, **overrides})


def test_plain_member_has_no_access():
    assert level() is None


def test_administrator_and_server_owner_are_owners():
    assert level(administrator=True) == "owner"
    assert level(user_id=999) == "owner"


def test_manage_server_is_admin_not_owner():
    assert level(manage_guild=True) == "admin"


def test_global_owner_is_owner_everywhere():
    assert level(user_id=5, global_owner_ids=[5]) == "owner"


def test_admin_role_grants_admin_access_only():
    assert level(role_ids=[10], admin_role_ids=[10]) == "admin"


def test_owner_role_grants_owner_access():
    assert level(role_ids=[20], owner_role_ids=[20]) == "owner"


def test_role_from_another_server_grants_nothing():
    assert level(role_ids=[777], admin_role_ids=[10], owner_role_ids=[20]) is None


def test_owner_outranks_admin_when_both_match():
    assert level(manage_guild=True, role_ids=[20], owner_role_ids=[20]) == "owner"


def test_default_roles_and_owners_from_the_brief():
    assert set(DEFAULT_ADMIN_ROLE_IDS) == {1552998371269017681, 1539827114239336586, 1539827114239336587}
    assert set(DEFAULT_OWNER_USER_IDS) == {975637404344004639, 1366824047534542910}
    settings = load_settings({}, load_env_file=False)
    assert set(DEFAULT_OWNER_USER_IDS) <= settings.owner_ids
    assert settings.default_admin_role_ids == frozenset(DEFAULT_ADMIN_ROLE_IDS)
    assert settings.default_prefix == ","


def test_env_can_override_default_roles_and_prefix():
    settings = load_settings({"DEFAULT_ADMIN_ROLE_IDS": "5,6", "DEFAULT_PREFIX": "!"}, load_env_file=False)
    assert settings.default_admin_role_ids == frozenset({5, 6})
    assert settings.default_prefix == "!"


@pytest.mark.parametrize("value", [",", "!!", "ab", "k!", "x"])
def test_valid_prefixes(value):
    assert v.validate_prefix(value) == value


@pytest.mark.parametrize("value", ["", "   ", "toolong", "a b", "<@1>", "@", "`", "#"])
def test_invalid_prefixes(value):
    with pytest.raises(v.ValidationError):
        v.validate_prefix(value)
