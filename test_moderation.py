"""Pure helpers of the moderation commands, checked with fake guild objects."""
import asyncio
from types import SimpleNamespace

import pytest

moderation = pytest.importorskip("moderation")


class Role:
    def __init__(self, position): self.position = position
    def __ge__(self, other): return self.position >= other.position


def member(uid, name, *, nick=None, global_name=None, role=1):
    return SimpleNamespace(id=uid, name=name, display_name=nick or name, global_name=global_name,
                           top_role=Role(role), bot=False)


def guild_with(*members, owner_id=0, bot_role=10):
    by_id = {m.id: m for m in members}
    lowered = {m.name.lower(): m for m in members}
    return SimpleNamespace(
        members=list(members), owner_id=owner_id, me=SimpleNamespace(top_role=Role(bot_role)),
        get_member=by_id.get, get_member_named=lambda name: lowered.get(name.lower()))


ALICE = member(111111111111111111, "alice", nick="Ally", global_name="Alice W")
BOB = member(222222222222222222, "bob")
GUILD = guild_with(ALICE, BOB)


def test_find_member_by_mention_id_and_names():
    find = moderation.find_member
    assert find(GUILD, "<@111111111111111111>") is ALICE
    assert find(GUILD, "<@!222222222222222222>") is BOB
    assert find(GUILD, "222222222222222222") is BOB
    assert find(GUILD, "alice") is ALICE
    assert find(GUILD, "@Alice") is ALICE
    assert find(GUILD, "ally") is ALICE        # display name
    assert find(GUILD, "alice w") is ALICE     # global name


def test_find_member_returns_none_for_plain_words_and_unknown_ids():
    find = moderation.find_member
    assert find(GUILD, "hello") is None
    assert find(GUILD, "") is None
    assert find(GUILD, "999999999999999999") is None
    assert find(GUILD, "<@999999999999999999>") is None
    assert find(GUILD, "12") is None


def ctx_for(author, guild, bot_id=555):
    return SimpleNamespace(author=author, guild=guild, bot=SimpleNamespace(user=SimpleNamespace(id=bot_id)))


def test_hierarchy_blocks_self_bot_owner_and_higher_roles():
    mod = member(1, "mod", role=5)
    low = member(2, "low", role=2)
    high = member(3, "high", role=6)
    peer = member(4, "peer", role=5)
    top = member(5, "top", role=11)
    boss = member(6, "boss", role=3)
    guild = guild_with(mod, low, high, peer, top, boss, owner_id=6)
    ctx = ctx_for(mod, guild)
    check = moderation.hierarchy_problem
    assert check(ctx, low, "kick") is None
    assert "yourself" in check(ctx, mod, "kick")
    assert "myself" in check(ctx, member(555, "bot"), "kick")
    assert "owner" in check(ctx, boss, "kick")
    assert "yours" in check(ctx, high, "kick")
    assert "yours" in check(ctx, peer, "kick")      # equal roles are not allowed either
    assert "mine" in check(ctx_for(boss, guild), top, "kick")  # owner passes the author check, not the bot's


def test_server_owner_may_act_on_members_above_their_own_role_if_the_bot_can():
    owner = member(9, "owner", role=1)
    target = member(8, "target", role=5)
    guild = guild_with(owner, target, owner_id=9, bot_role=10)
    assert moderation.hierarchy_problem(ctx_for(owner, guild), target, "ban") is None


def test_audit_reason_is_bounded_and_names_the_moderator():
    ctx = SimpleNamespace(author=SimpleNamespace(id=7, __str__=lambda self: "mod#0"))
    text = moderation.audit_reason(ctx, "x" * 900)
    assert len(text) <= 500 and "(7)" in text
    assert "No reason given" in moderation.audit_reason(ctx, "")


def test_dm_problem_rejects_bots_and_long_text():
    check = moderation.ModerationCog._dm_problem
    assert check(SimpleNamespace(bot=True), "hi")
    assert check(SimpleNamespace(bot=False), "x" * 2000)
    assert check(SimpleNamespace(bot=False), "x" * 1900) is None


# ------------------------------------------------------------------ purge selection and deletion
from datetime import datetime, timedelta, timezone  # noqa: E402


class FakeMessage:
    def __init__(self, mid, author_id=1, *, age_days=0.0, pinned=False):
        self.id, self.pinned = mid, pinned
        self.author = SimpleNamespace(id=author_id)
        self.created_at = datetime.now(timezone.utc) - timedelta(days=age_days)
        self.deleted_alone = False

    async def delete(self):
        self.deleted_alone = True


class FakeChannel:
    def __init__(self, messages):
        self.messages, self.bulk_calls, self.history_args = messages, [], None  # newest first

    async def history(self, limit=None, oldest_first=None):
        self.history_args = (limit, oldest_first)
        for index, message in enumerate(self.messages):
            if limit is not None and index >= limit:
                return
            yield message

    async def delete_messages(self, batch, reason=None):
        self.bulk_calls.append(list(batch))


def collect(channel, count, member=None):
    return asyncio.run(moderation.ModerationCog._collect(channel, count, member))


def test_collect_takes_the_newest_n_and_reads_newest_first():
    channel = FakeChannel([FakeMessage(i) for i in range(10)])
    found = collect(channel, 3)
    assert [m.id for m in found] == [0, 1, 2]
    assert channel.history_args == (None, False)


def test_collect_skips_pinned_and_old_messages():
    channel = FakeChannel([FakeMessage(1), FakeMessage(2, pinned=True), FakeMessage(3),
                           FakeMessage(4, age_days=20), FakeMessage(5)])
    assert [m.id for m in collect(channel, None)] == [1, 3]  # stops at the first message past 14 days


def test_collect_filters_by_member_and_counts_only_their_messages():
    channel = FakeChannel([FakeMessage(1, 7), FakeMessage(2, 8), FakeMessage(3, 7), FakeMessage(4, 7)])
    found = collect(channel, 2, SimpleNamespace(id=7))
    assert [m.id for m in found] == [1, 3]
    assert channel.history_args[0] == moderation.FILTERED_SCAN_LIMIT


def test_delete_uses_batches_of_100_and_single_delete_for_one_message():
    channel = FakeChannel([])
    messages = [FakeMessage(i) for i in range(250)]
    assert asyncio.run(moderation.ModerationCog._delete(channel, messages, "r")) == 250
    assert [len(b) for b in channel.bulk_calls] == [100, 100, 50]
    one = FakeChannel([])
    lone = [FakeMessage(1)]
    assert asyncio.run(moderation.ModerationCog._delete(one, lone, "r")) == 1
    assert lone[0].deleted_alone and one.bulk_calls == []
    assert asyncio.run(moderation.ModerationCog._delete(one, [], "r")) == 0
