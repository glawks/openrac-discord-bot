import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import panel
from faq import parse_triggers
from panel import Answer, Answers, Changes, Channels, Home, Missed, Scheduled, TriggerForm, TriggerPage, Tried, Updates
from schedule import PostForm
from store import Edit
from test_bot import FAQ
from test_schedule import PNG, World, upload
from test_staff import LINK_TRICKS, member


class Clicks:
    """Presses buttons and fills in forms the way a moderator would, checking each screen is one Discord accepts."""

    def __init__(self, world, user=None):
        self.w, self.user, self.page, self.modal, self.said = world, user or world.author, Home(world.bot, 5), None, None
        self.check()

    def interaction(self):
        done = {"v": False}

        async def show(content=None, embed=None, view=None):
            done["v"], self.page = True, view
            self.check()

        async def modal(m):
            m.to_dict()
            assert 1 <= len(m.children) <= 5
            self.modal = m

        async def say(content=None, **kw):
            assert kw.get("ephemeral")
            self.said, self.retry = content, kw.get("view")

        async def defer(**kw):
            done["v"] = True

        return SimpleNamespace(
            user=self.user, guild_id=5, guild=self.w.guild,
            response=SimpleNamespace(edit_message=show, send_modal=modal, send_message=say, defer=defer, is_done=lambda: done["v"]),
            edit_original_response=show, followup=SimpleNamespace(send=say),
        )

    def check(self):
        e = self.page.embed()
        assert e.description and len(e.description) <= 4096 and len(e.title) <= 256
        rows = self.page.to_components()
        assert len(rows) <= 5
        for row in rows:
            for c in row["components"]:
                if c["type"] == 3:
                    assert 1 <= len(c["options"]) <= 25 and all(1 <= len(o["label"]) <= 100 for o in c["options"])
                    assert len({o["value"] for o in c["options"]}) == len(c["options"])

    async def press(self, label):
        item = next(b for b in self.page.children if isinstance(b, discord.ui.Button) and b.label.startswith(label))
        assert not item.disabled
        await self.run(item)

    async def run(self, item):
        i = self.interaction()
        if await self.page.interaction_check(i):
            await item.callback(i)

    async def choose(self, value, kind=discord.ui.Select):
        item = next(m for m in self.page.children if type(m) is kind)
        item._values = value if isinstance(value, list) else [value]
        await self.run(item)

    async def fill(self, *values):
        for box, value in zip(self.modal.children, values + ("",) * 5):
            box._value = value
        self.said = None
        await self.modal.on_submit(self.interaction())


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_add_an_answer_with_triggers_then_change_and_undo(world):
    async def go():
        c = Clicks(world)
        ask = lambda text: world.bot.faq_for(5).auto_match(text)
        await c.press("Answers")
        await c.press("Add an answer")
        await c.fill("How do I take photos?", "Use **photo mode**.", "")
        assert isinstance(c.page, Answer) and ask("how do I take a photo?") is None
        await c.press("Add a trigger")
        await c.fill("How, where", "photo*, screenshot*")
        assert "how, where + photo\\*, screenshot\\*" in c.page.embed().description
        assert ask("where are the photos?").question == "How do I take photos?"
        await c.choose("0")
        assert isinstance(c.page, TriggerPage)
        await c.press("Change")
        await c.fill("when", "photo*", "any game")
        assert ask("where are the photos?") is None and ask("when does UYA get photos?").answer == "Use **photo mode**."
        await c.press("Edit answer")
        await c.fill("Photos?", "New text", "https://openrac.dev")
        entry = ask("when does UYA get photos?")
        assert (entry.question, entry.answer) == ("Photos?", "New text")      # and the trigger survived the edit
        await c.press("Undo last change")
        assert ask("when does UYA get photos?").answer == "Use **photo mode**."
        await c.choose("0")
        await c.press("Remove")
        assert ask("when does UYA get photos?").id == "eta"                    # the built-in answer takes over
        await c.press("Remove answer")
        assert "How do I take photos?" not in [e.question for e in world.bot.faq_for(5).entries]
        await c.press("Recent changes")
        await c.choose(world.store.edits(5)[0].entry_id)
        assert "How do I take photos?" in [e.question for e in world.bot.faq_for(5).entries]
        assert world.bot.faq_for(6).entries == FAQ.entries
    asyncio.run(go())


def test_builtin_answers_can_change_too(world):
    async def go():
        c = Clicks(world)
        for e in FAQ.entries:                                                  # every page opens
            c.page = Answers(world.bot, 5)
            await c.choose(e.id)
            assert isinstance(c.page, Answer)
            for i in range(len(e.triggers)):
                TriggerForm(c.page, e.triggers[i]).to_dict()
        await c.press("Live progress")
        assert world.bot.faq_for(5).by_id[FAQ.entries[-1].id].progress
    asyncio.run(go())


def test_bad_input_is_refused_and_can_be_fixed(world):
    async def go():
        c = Clicks(world)
        await c.press("Answers")
        await c.press("Add an answer")
        for trick in LINK_TRICKS:
            await c.fill("Q", f"see {trick}", "")
            assert c.said.startswith("Not saved"), trick
        assert world.store.edits(5) == []
        form = c.retry.form()
        assert form.answer.default == f"see {LINK_TRICKS[-1]}"
        await c.fill("Q", "fine", "")
        await c.press("Add a trigger")
        for boxes in (["is"], ["photo mode"], ["*"], ["any game"], [" , "], ["a|b"], ["ph(o"]):
            await c.fill(*boxes)
            assert c.said and c.said.startswith("Not saved"), boxes
        assert c.retry.form().boxes[0].default == "ph(o"
        for n in range(25):
            await c.fill(f"word{n}")
        assert c.said is None and next(b for b in c.page.children if getattr(b, "label", "") == "Add a trigger").disabled
        await c.fill("word26")
        assert "at most 25" in c.said
    asyncio.run(go())


def test_try_a_message(world):
    def text(message):
        return Tried(world.bot, 5, message).embed().description

    async def go():
        assert "would answer with **Is this an emulator" in text("is this an emulator?")
        assert "only answer if someone mentioned it" in text("my iso not recognised")
        assert "no answer" in text("nice weather")
    asyncio.run(go())


def test_search_and_pages(world):
    async def go():
        for i in range(40):
            world.store.add_edit(5, Edit(f"added-{i}", f"Extra {i}", "x", None, "", False, False), 7)
        world.bot.forget_faq(5)
        c = Clicks(world)
        await c.press("Answers")
        seen = set()
        while True:
            seen |= {o.value for o in c.page.children[0].options}
            if next(b for b in c.page.children if getattr(b, "label", "") == "▶").disabled:
                break
            await c.press("▶")
        assert seen == set(world.bot.faq_for(5).by_id)
        await c.press("Search")
        await c.fill("steam deck")
        assert c.page.children[0].options[0].value == "platforms"
        await c.press("Search")
        await c.fill("zzzz")
        assert c.page.found == []
    asyncio.run(go())


def test_settings_pages(world):
    async def go():
        c = Clicks(world)
        world.bot.progress = SimpleNamespace(get=AsyncMock(return_value=(None, False)))
        world.guild.me = member()
        world.allowed = discord.Permissions.all()
        world.store.set_auto(999, True)                                        # another server's channel
        channel = SimpleNamespace(id=3)
        await c.press("Auto-answer channels")
        assert "none" in c.page.embed().description
        await c.choose([channel], discord.ui.ChannelSelect)
        assert world.store.auto_channels == {3, 999}
        await c.choose([], discord.ui.ChannelSelect)
        assert world.store.auto_channels == {999}
        world.allowed = discord.Permissions.none()
        await c.choose([channel], discord.ui.ChannelSelect)
        assert world.store.auto_channels == {999}
        await c.press("Back")
        await c.press("Progress updates")
        await c.choose([channel], discord.ui.ChannelSelect)
        assert world.store.updates() == [] and "post in yourself" in c.page.note
        world.allowed = discord.Permissions.all()
        await c.choose([channel], discord.ui.ChannelSelect)
        assert world.store.updates()[0][:2] == (5, 3)
        await c.press("Turn off")
        assert world.store.updates() == []
        world.store.add_missed(5, "k", "how do photos work?")
        await c.press("Back")
        await c.press("Missed questions")
        await c.choose("0")
        await c.fill("How do photos work?", "Well.", "")
        assert isinstance(c.page, Answer) and world.store.missed(5) == []
        world.store.add_missed(5, "k", "x")
        c.page = Missed(world.bot, 5)
        await c.press("Clear")
        assert world.store.missed(5) == []
    asyncio.run(go())


def test_schedule_from_the_panel(world):
    async def go():
        c = Clicks(world)
        await c.press("Scheduled posts")
        await c.press("New post")

        async def submit(form, when, zone, channel=3):
            form.channel._values = [SimpleNamespace(id=channel)] if channel else []
            form.when._value, form.zone._value, form.text._value, form.upload._values = when, zone, "Reveal", [upload(PNG)]
            i = c.interaction()
            i.followup.send = AsyncMock()
            await form.on_submit(i)
            return i.followup.send.await_args_list[0]

        assert isinstance(c.modal, PostForm)
        for when, zone, channel in (("soon", "UTC", 3), ("2h", "Nowhere", 3), ("2h", "UTC", 99), ("2h", "UTC", None)):
            said = await submit(PostForm(world.s, plan=("", "UTC")), when, zone, channel)
            assert said.args[0].startswith("Not saved")
        assert world.store.posts() == [] and world.folders() == []
        said = await submit(PostForm(world.s, plan=("", "UTC")), "soon", "Europe/London")
        retry = said.kwargs["view"].form
        again = PostForm(world.s, **retry)
        again.to_dict()
        assert again.when.default == "soon" and again.kept == [PNG]
        assert (await submit(again, "2h", "Europe/London")).args[0].startswith("Scheduled")
        assert world.store.timezone(5) == "Europe/London" and world.store.posts()[0].at > time.time() + 7100
        await c.press("Refresh")
        await c.choose(str(world.store.posts()[0].id))
        assert c.said == "Reveal"
    asyncio.run(go())


def test_someone_who_lost_the_role_can_do_nothing(world):
    async def go():
        c = Clicks(world, member(staff=False))
        for page in (Home, Answers, Channels, Missed, Scheduled, Updates, Changes):
            c.page = page(world.bot, 5)
            for item in list(c.page.children):
                before, c.modal = c.page, None
                await c.run(item)
                assert c.page is before and c.modal is None and c.said == "Only moderators can do this."
        answer = Answer(world.bot, 5, FAQ.entries[0])
        c.modal = TriggerForm(answer, None)
        await c.fill("photo")
        assert c.said == "Only moderators can do this." and world.store.edits(5) == []
        c.modal = panel.Ask("t", "l", "", AsyncMock())
        await c.fill("x")
        c.modal.done.assert_not_awaited()
    asyncio.run(go())


def test_two_moderators_at_once(world):
    async def go():
        a, b = Clicks(world), Clicks(world)
        for c in (a, b):
            c.page = Answers(world.bot, 5)
            await c.choose("emulator")
            await c.press("Add a trigger")
        await a.fill("alpha")
        await b.fill("bravo")                                                 # b's page is older than a's change
        kept = world.bot.faq_for(5).by_id["emulator"].triggers
        assert parse_triggers(["alpha"])[0] in kept and parse_triggers(["bravo"])[0] in kept
        await a.press("Remove answer")
        await b.press("Edit answer")
        await b.press("Add a trigger")
        await b.fill("charlie")
        assert "has been removed" in b.said
    asyncio.run(go())


def test_game_status(world):
    async def go():
        c = Clicks(world)
        await c.press("Game status")
        await c.page.choose(c.interaction(), "uya")
        await c.press("🟢 Ready to play")
        assert world.bot.statuses(5)["uya"] == "ready" and "Up Your Arsenal: 🟢 Ready to play" in c.page.note
        assert "Ready to play:** Ratchet & Clank, Going Commando, Up Your Arsenal" in c.page.text()
    asyncio.run(go())
