import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from aiohttp import web, ClientSession

import progress
from progress import START_STATUSES
from bot import FaqBot, answer_view, link_channels, load_env
from faq import GAME_TITLES, Faq
from staff import AnswerPicker
from store import Store

ROOT = Path(__file__).parent.parent
FAQ = Faq.load(ROOT / "faq.toml")
SAMPLE = json.loads((Path(__file__).parent / "progress.sample.json").read_text())


@pytest.mark.parametrize("text, expected", [
    ("whats the difference between a decomp and a static recomp?", "decomp-vs-recomp"),
    ("Is this a recomp or a decomp", "decomp-vs-recomp"),
    ("what is a decomp?", "decomp-vs-recomp"),
    ("is this a static recompilation?", "decomp-vs-recomp"),
    ("how far along is UYA?", "progress"),
    ("what's the progress on deadlocked", "progress"),
    ("is the going commando decomp finished?", "progress"),
    ("what does matched mean?", "percent"),
    ("hey guys, which games are playable?", "playable"),
    ("can i play up your arsenal yet?", "playable"),
    ("is deadlocked playable", "playable"),
    ("why isn't UYA playable if the decomp is 100%?", "decompiled-not-playable"),
    ("when will deadlocked be ready?", "eta"),
    ("any ETA on rac 3", "eta"),
    ("when is the rac3 port coming out?", "eta"),
    ("how do I install this?", "install"),
    ("where do i download the launcher", "install"),
    ("where can I get the ISO?", "game-files"),
    ("anyone have a rom?", "game-files"),
    ("do i need my own copy?", "game-files"),
    ("does the PAL version work?", "disc-versions"),
    ("why is my iso not recognised", "disc-versions"),
    ("does it work on steam deck?", "platforms"),
    ("will there be an ios version?", "platforms"),
    ("is this an emulator?", "emulator"),
    ("why use this instead of pcsx2?", "emulator"),
    ("are there any mods?", "mods"),
    ("windows defender says its a virus??", "antivirus"),
    ("is it safe to download?", "antivirus"),
    ("game keeps crashing, any help?", "report-bug"),
    ("how do i report a bug", "report-bug"),
    ("where do i open a ticket?", "report-bug"),
    ("can i import my pcsx2 save?", "saves"),
    ("is there multiplayer?", "multiplayer"),
    ("how can I contribute?", "contribute"),
    ("will tools of destruction get a port?", "other-games"),
    ("is this legal?", "official"),
    ("what is openrac", "what-is-openrac"),
    ("is the source code public?", "what-is-openrac"),
    ("does it support 60fps?", "features"),
    ("does it work with a ps5 controller?", "features"),
    ("why not just do a static recomp?", "decomp-vs-recomp"),
    ("when uya?", "eta"),
    ("any news on the deadlocked port?", "eta"),
    ("why does it say windows protected your pc", "antivirus"),
    ("i want to help, where do i start?", "contribute"),
    ("are you going to do ps3 games", "other-games"),
    ("will there be a crack in time port?", "other-games"),
])
def test_questions_get_the_right_answer(text, expected):
    entry = FAQ.auto_match(text)
    assert entry and entry.id == expected


@pytest.mark.parametrize("text", [
    "I love going commando",
    "just finished the decomp of that function, nice progress",
    "what's everyone's favourite weapon?",
    "is anyone around tonight?",
    "how was your weekend?",
    "what did you think of the movie?",
    "lol what",
    "which planet is the best?",
    "how do I beat the final boss in rac1?",
    "where is the gold bolt on novalis?",
    "can someone review my pull request?",
    "is it just me or is the music great?",
    "is the mod team around?",
    "is this channel for mods?",
    "does anyone know how to beat drek",
    "where can I get the ryno in rac1?",
    "what version of the launcher is everyone on?",
    "how do i run the build script for rac3?",
    "why does this function not match",
    "can someone help me with this puzzle?",
    "https://example.com/?q=what is a decomp",
    "how far along is uya? " + "x" * 300,
])
def test_chat_is_left_alone(text):
    assert FAQ.auto_match(text) is None


def test_progress_numbers():
    projects = progress.parse(SAMPLE)
    assert [p.name for p in progress.select(projects, "rac1")] == ["Ratchet & Clank (PAL)", "Ratchet & Clank (NTSC-U)"]
    assert [p.id for p in progress.select(projects, "uya")] == ["uya"]
    text = progress.render(progress.select(projects, "deadlocked"), START_STATUSES)
    assert "38.24%" in text and text.index("In development") < text.index("38.24%")
    assert all(progress.game_of(p) in START_STATUSES for p in projects) and set(START_STATUSES) == set(GAME_TITLES)
    nearly = progress.Project("x", "X", None, 999_999, 1_000_000, None, False)
    assert "99.99%" in progress.render([nearly], {}) and "░" in progress.render([nearly], {}, bars=True)
    empty = progress.Project("x", "X", None, None, None, None, False)
    assert "No decomp numbers" in progress.render([empty], {})


def test_game_status_leads(tmp_path):
    async def go():
        bot, guild = make_bot(tmp_path), SimpleNamespace(id=5, channels=[])
        bot.progress = SimpleNamespace(get=AsyncMock(return_value=(progress.parse(SAMPLE), True)))

        async def ask(text):
            return await bot.answer_embed(FAQ.auto_match(text), text, guild)
        said = await ask("when can I play rac4?")
        assert said.description.startswith("🟡 **Deadlocked is in development.** It isn't ready to play yet.")
        assert "-# Decomp: 38.24%" in said.description and "█" not in said.description
        assert (await ask("can i play up your arsenal yet?")).description.startswith("🟡 **Up Your Arsenal is in dev")
        assert (await ask("when is going commando coming out?")).title == FAQ.by_id["playable"].question
        listed = (await ask("which games are playable?")).description
        assert "Ready to play:** Ratchet & Clank, Going Commando\n" in listed and "In development:** Up Your Arsenal, Deadlocked\n" in listed
        assert "{" not in listed and "%" not in listed

        bot.store.set_game_status(5, "deadlocked", "ready")
        assert (await ask("is deadlocked playable?")).description.startswith("🟢 **Deadlocked is ready to play.**")
        assert "Ready to play" in await bot.progress_text("deadlocked", 5)
        assert "In development" in await bot.progress_text("deadlocked", 6)     # another server keeps its own
        assert len(await bot.progress_text(None, 5, bars=True)) < 4096
        bot.progress.get.return_value = (None, False)
        assert "is in development" in await bot.progress_text("uya", 5) and "Not playable yet" in await bot.progress_text(None, 5)
        assert (await ask("when is rac3 coming out?")).description.count("in development") == 1
    run(go())


def test_channel_links():
    def guild(*names):
        return SimpleNamespace(channels=[SimpleNamespace(id=i, name=n) for i, n in enumerate(names, 1)])
    text = FAQ.by_id["report-bug"].answer
    assert "<#2>" in link_channels(text, guild("general", "open-ticket"))
    assert "<#1>" in link_channels(text, guild("🎫-open-ticket"))
    assert "#open-ticket" in link_channels(text, guild("general")) and "{" not in link_channels(text, None)


def test_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("KEPT", "shell")
    monkeypatch.setenv("DISCORD_TOKEN", "")
    monkeypatch.delenv("DISCORD_TOKEN")
    (tmp_path / ".env").write_text('# note=1\nDISCORD_TOKEN="a=b"\nKEPT=file\n', encoding="utf-8-sig")
    load_env(tmp_path / ".env")
    import os
    assert os.environ["DISCORD_TOKEN"] == "a=b" and os.environ["KEPT"] == "shell"


def make_bot(tmp_path):
    return FaqBot(FAQ, Store(tmp_path), tmp_path)


def run(coro):
    return asyncio.run(coro)


def test_every_answer_fits_discords_limits(tmp_path):
    async def go():
        bot = make_bot(tmp_path)
        bot.progress = SimpleNamespace(get=AsyncMock(return_value=(progress.parse(SAMPLE), True)))
        for entry in FAQ.entries:
            embed = await bot.answer_embed(entry)
            assert len(embed.title) <= 256 and len(embed.description) <= 4096
        for command in bot.tree.get_commands() + bot.tree.get_commands(type=discord.AppCommandType.message):
            command.to_dict(bot.tree)
    run(go())


def test_progress_client_caches_and_survives_an_outage():
    async def go():
        state = {"calls": 0, "up": True}

        async def handler(request):
            state["calls"] += 1
            return web.json_response(SAMPLE) if state["up"] else web.Response(status=503)

        app = web.Application()
        app.router.add_get("/progress.json", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        async with ClientSession() as session:
            client = progress.ProgressClient(session, f"http://127.0.0.1:{port}/progress.json")
            projects, fresh = await client.get()
            assert fresh and len(projects) == len(SAMPLE["projects"])
            await client.get()
            assert state["calls"] == 1
            state["up"] = False
            client._tried = float("-inf")
            projects, fresh = await client.get()
            assert projects and not fresh and state["calls"] == 2
        await runner.cleanup()
    run(go())


def message(content, channel=1, parent=None, reference=None, mentions=(), bot=False):
    return SimpleNamespace(
        content=content, author=SimpleNamespace(id=7, bot=bot), guild=SimpleNamespace(id=5, channels=[]), reference=reference,
        channel=SimpleNamespace(id=channel, parent_id=parent), mentions=list(mentions), reply=AsyncMock(), attachments=[],
    )


def test_when_the_bot_speaks(tmp_path, monkeypatch):
    async def go():
        bot = make_bot(tmp_path)
        me = object()
        monkeypatch.setattr(FaqBot, "user", property(lambda self: me))
        bot.store.set_auto(1, True)

        async def replies(msg):
            await bot.on_message(msg)
            return msg.reply.await_count

        q = "is this an emulator?"
        assert await replies(message(q, channel=2)) == 0            # channel not switched on
        assert await replies(message(q, bot=True)) == 0
        assert await replies(message(q, reference=object())) == 0   # people talking to each other
        assert await replies(message(q)) == 1
        assert await replies(message(q)) == 0                       # cooldown
        assert await replies(message(q, channel=9, parent=1)) == 1  # a thread in a switched-on channel
        assert await replies(message(q, channel=2, mentions=[me])) == 1
        assert await replies(message("tell me a joke", channel=2, mentions=[me])) == 1
        assert Store(tmp_path).auto_channels == {1}
        bot.store.set_auto(1, False)
        assert await replies(message("is this official?")) == 0
    run(go())


def test_moderator_picker_and_remove_button(tmp_path):
    async def go():
        bot = make_bot(tmp_path)
        picker = AnswerPicker(bot, FAQ, message("where can I get the iso"))
        assert picker.children[0].options[0].value == "game-files"
        assert sum(len(m.options) for m in picker.children) == len(FAQ.entries)
        assert [b.custom_id for b in answer_view(FAQ.by_id["emulator"], 42).children] == ["faq:remove:42"]
        assert [b.custom_id for b in answer_view(FAQ.by_id["report-bug"], 42).children] == ["help:start", "faq:remove:42"]
    run(go())
