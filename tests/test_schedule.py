import asyncio
import os
import stat
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

import schedule
from schedule import PostForm, Problem, TimeForm, image_type, parse_when
from test_bot import make_bot
from test_staff import interaction, member

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"


def test_times():
    def at(text, zone="UTC"):
        return datetime.fromtimestamp(parse_when(text, zone, NOW), timezone.utc).strftime("%Y-%m-%d %H:%M")
    assert at("2026-12-25 18:30") == "2026-12-25 18:30"
    assert at("2027-07-01 18:30", "Europe/London") == "2027-07-01 17:30"
    assert at("2h") == "2026-12-22 11:00" and at("in 3 d") == "2026-12-25 09:00"
    for bad in ("tomorrow", "2026-12-21 10:00", "2030-01-01 10:00", "0m", "99999d", "2026-13-01 10:00"):
        with pytest.raises(Problem):
            at(bad)
    with pytest.raises(Problem):
        at("2027-03-28 01:30", "Europe/London")  # skipped when the clocks go forward
    with pytest.raises(Problem):
        at("2026-12-25 18:30", "../../etc/passwd")


def test_image_types():
    assert [image_type(b) for b in (PNG, b"\xff\xd8\xff\xe0", b"GIF89a", b"RIFF0000WEBP")] == ["png", "jpg", "gif", "webp"]
    assert image_type(b"MZ\x90") is None and image_type(b"<svg>") is None


class World:
    """A bot with one server and one channel, all pretend."""

    def __init__(self, tmp_path, monkeypatch):
        self.bot, self.path = make_bot(tmp_path), tmp_path
        self.author = member()
        self.allowed = discord.Permissions(view_channel=True, send_messages=True, attach_files=True)
        self.channel = SimpleNamespace(id=3, name="news", mention="<#3>", type=discord.ChannelType.text, permissions_for=lambda m: self.allowed, send=AsyncMock(side_effect=self.sent))
        self.guild = SimpleNamespace(
            id=5, unavailable=False, channels=[self.channel], filesize_limit=10 * 2**20,
            get_channel=lambda i: self.channel if i == 3 else None, fetch_member=AsyncMock(return_value=self.author),
        )
        self.guild.me = object()
        self.guild.get_channel_or_thread = self.guild.get_channel
        self.dm = AsyncMock()
        cls = type(self.bot)
        monkeypatch.setattr(cls, "get_guild", lambda s, i: self.guild)
        monkeypatch.setattr(cls, "get_channel", lambda s, i: self.guild.get_channel(i))
        monkeypatch.setattr(cls, "fetch_user", AsyncMock(return_value=SimpleNamespace(send=self.dm)))
        self.posted, self.s, self.store = [], self.bot.scheduler, self.bot.store

    async def sent(self, text, files, allowed_mentions):
        self.posted.append((text, [f.filename for f in files], allowed_mentions.to_dict()))

    def add(self, at=None, text="SECRET reveal", images=(PNG, PNG)):
        return self.store.add_post(5, 3, 7, at or time.time() - 1, text, self.s.files.save(list(images)))

    async def tick(self):
        await self.s.loop.coro(self.s)

    def held(self):
        return [p.held for p in self.store.posts(guild_id=5)]

    def folders(self):
        return list((self.path / "scheduled").iterdir())


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_goes_out_once_on_time_and_leaves_nothing_behind(world):
    async def go():
        waiting = world.add(at=time.time() + 60)
        await world.tick()
        assert not world.posted
        world.store.change_post(waiting.id, 7, at=time.time() - 1)
        await asyncio.gather(world.tick(), world.tick())
        text, names, mentions = world.posted[0]
        assert len(world.posted) == 1 and text == "SECRET reveal"
        assert names == ["screenshot-1.png", "screenshot-2.png"] and mentions == {"parse": []}
        assert world.store.posts() == [] and world.folders() == []
        assert b"SECRET" not in (world.path / "bot.db").read_bytes()
    asyncio.run(go())


@pytest.mark.parametrize("case", ["late", "left", "demoted", "channel", "forbidden", "gone", "dropped"])
def test_held_back_when_it_should_be(world, case, caplog):
    async def go():
        response = SimpleNamespace(status=403, reason="x")
        if case == "left":
            world.guild.fetch_member.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="x"), "x")
        if case == "demoted":
            world.author.guild_permissions = discord.Permissions.none()
        if case == "channel":
            world.allowed = discord.Permissions(view_channel=True)
        if case == "forbidden":
            world.channel.send.side_effect = discord.Forbidden(response, "x")
        if case == "dropped":
            world.channel.send.side_effect = aiohttp.ClientError()
        if case == "gone":
            world.guild.get_channel = lambda i: None
        world.add(at=time.time() - (7200 if case == "late" else 1))
        await world.tick()
        await world.tick()  # and it doesn't try again by itself
        assert not world.posted and world.channel.send.await_count <= 1
        assert world.held()[0] and len(world.folders()) == 1
        world.dm.assert_awaited_once()
        assert "SECRET" not in world.dm.await_args.args[0] and "SECRET" not in caplog.text
    asyncio.run(go())


def test_restart(world, monkeypatch):
    async def go():
        monkeypatch.setattr(schedule.Scheduler.loop, "start", lambda *a: None, raising=False)
        half_sent, waiting = world.add(), world.add(at=time.time() + 60)
        world.store.claim(half_sent.id)
        world.s.files.save([PNG])  # left over from a crash
        world.s.loop.start = lambda: None
        world.s.start()
        assert len(world.folders()) == 2
        assert [bool(p.held) for p in world.store.posts()] == [True, False]
        await world.tick()
        assert not world.posted
    asyncio.run(go())


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such modes")
def test_files_are_private(world):
    post = world.add()
    folder = world.path / "scheduled" / post.folder
    assert stat.S_IMODE(folder.stat().st_mode) == stat.S_IMODE(folder.parent.stat().st_mode) == 0o700


def form(world, text="hello", uploads=(), user=None, **more):
    async def go():
        f = PostForm(world.s, **{"channel_id": 3, "at": time.time() + 600, **more})
        f.to_dict()
        f.text._value, f.upload._values = text, list(uploads)
        i = interaction(user or world.author)
        i.guild = world.guild
        await f.on_submit(i)
        sent = i.followup.send.await_args_list
        assert all(c.kwargs["ephemeral"] for c in sent)
        return (sent or i.response.send_message.await_args_list)[0].args[0]
    return go()


def upload(data, size=None):
    return SimpleNamespace(size=size or len(data), filename="GIVEAWAY.png", read=AsyncMock(return_value=data))


def test_the_form(world):
    async def go():
        assert (await form(world, uploads=[upload(PNG)])).startswith("Scheduled")
        assert not list(world.path.rglob("*GIVEAWAY*"))
        refused = [
            form(world, uploads=[upload(b"MZ")]), form(world, uploads=[upload(PNG, size=11 * 2**20)]),
            form(world, uploads=[upload(PNG, size=9 * 2**20)] * 3), form(world, text=""), form(world, text="https://evil.example"),
            form(world, at=time.time() - 5), form(world, channel_id=99),
        ]
        for f in refused:
            assert (await f).startswith("Not saved")
        assert (await form(world, user=member(staff=False))) == "Only moderators can do this."
        world.allowed = discord.Permissions(view_channel=True)
        assert (await form(world)).startswith("Not saved")
        world.allowed = discord.Permissions.all()
        post, = world.store.posts()
        assert (await form(world, text="new", post=post, images=[PNG, PNG])).startswith("Scheduled")
        post, = world.store.posts()
        assert post.text == "new" and len(world.s.files.load(post.folder)) == 2 and len(world.folders()) == 1
        world.s.remove(post)
        assert (await form(world, text="late", post=post)).startswith("Not saved") and world.folders() == []
    asyncio.run(go())


def test_list_and_time_forms_are_valid(world):
    async def go():
        post = world.add(text="")
        assert schedule.PostList(world.s, [post], world.guild).to_components()
        assert schedule.PostActions(world.s, post).to_components()
        TimeForm(world.s, post, "Europe/London").to_dict()
        assert world.store.post(post.id, 6) is None  # another server can't reach it
    asyncio.run(go())
