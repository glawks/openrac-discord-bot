import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from panel import PinForums
from pins import toggle_pin
from store import Store
from test_bot import make_bot
from test_panel import Clicks
from test_schedule import World

OWNER, OTHER, FORUM = 7, 8, 30


class Place:
    def __init__(self, tmp_path):
        self.bot = make_bot(tmp_path)
        self.bot.store.set_pin_forum(FORUM, True)
        self.message = MagicMock(spec=discord.Message, id=100, pinned=False)
        self.message.is_system.return_value = False
        self.message.pin, self.message.unpin = AsyncMock(side_effect=self.set(True)), AsyncMock(side_effect=self.set(False))
        self.thread = MagicMock(spec=discord.Thread, id=50, parent_id=FORUM, owner_id=OWNER, locked=False)
        self.thread.fetch_message = AsyncMock(return_value=self.message)
        self.guild = SimpleNamespace(fetch_channel=AsyncMock(return_value=self.thread))

    def set(self, value):
        def change(**kw):
            assert "who started the thread" in kw["reason"]
            self.message.pinned = value
        return change

    async def ask(self, user=OWNER):
        i = SimpleNamespace(guild=self.guild, channel_id=50, user=MagicMock(spec=discord.Member, id=user))
        return await toggle_pin(self.bot, i, self.message)


@pytest.fixture
def place(tmp_path):
    return Place(tmp_path)


def test_the_owner_pins_and_unpins(place):
    async def go():
        assert (await place.ask()).startswith("Pinned") and place.message.pinned
        assert (await place.ask()) == "Unpinned." and not place.message.pinned
    asyncio.run(go())


def test_nobody_else_can(place):
    async def go():
        assert "Only the person who started" in await place.ask(OTHER)
        await place.ask()
        assert "Only the person who started" in await place.ask(OTHER)
        assert place.message.pinned and place.message.pin.await_count == 1
    asyncio.run(go())


@pytest.mark.parametrize("case, reply", [
    ("forum", "moderators have turned it on"), ("not a thread", "moderators have turned it on"), ("locked", "locked"),
    ("system", "kind of message"), ("hidden", "can't see this thread"),
])
def test_refused(place, case, reply):
    async def go():
        if case == "forum":
            place.thread.parent_id = 31
        if case == "not a thread":
            place.guild.fetch_channel.return_value = MagicMock(spec=discord.TextChannel, id=FORUM)
        if case == "locked":
            place.thread.locked = True
        if case == "system":
            place.message.is_system.return_value = True
        if case == "hidden":
            place.guild.fetch_channel.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="x"), "x")
        assert reply in await place.ask()
        place.message.pin.assert_not_awaited()
    asyncio.run(go())


def test_a_moderators_pin_stays(place):
    async def go():
        place.message.pinned = True
        assert "a moderator has to unpin it" in await place.ask()
        place.message.unpin.assert_not_awaited()
    asyncio.run(go())


@pytest.mark.parametrize("error, status, reply", [
    (discord.Forbidden, 403, "Pin Messages"), (discord.NotFound, 404, "deleted"), (discord.HTTPException, 400, "too many pins"),
])
def test_when_discord_refuses(place, error, status, reply):
    async def go():
        place.message.pin.side_effect = error(SimpleNamespace(status=status, reason="x"), "x")
        assert reply in await place.ask()
        assert place.bot.store.pinned_by(100) is None
    asyncio.run(go())


def test_choosing_forums_in_the_panel(tmp_path, monkeypatch):
    async def go():
        world = World(tmp_path, monkeypatch)
        world.channel.type = discord.ChannelType.forum
        c, forum = Clicks(world), SimpleNamespace(id=3)
        await c.press("Thread pins")
        assert isinstance(c.page, PinForums)
        await c.choose([forum], discord.ui.ChannelSelect)
        assert world.store.pin_forums == {3} and "Give me" in c.page.note and world.store.auto_channels == set()
        await c.choose([], discord.ui.ChannelSelect)
        world.allowed = discord.Permissions.all()
        await c.choose([forum], discord.ui.ChannelSelect)
        assert c.page.note == "Saved."
        await c.press("Back")
        assert "**Forums with thread pins:** 1" in c.page.embed().description
        world.store.close()
        assert Store(tmp_path).pin_forums == {3}
    asyncio.run(go())
