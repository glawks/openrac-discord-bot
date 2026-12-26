import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import checks
from progress import Project
from staff import AnswerForm, NotStaff, StaffView, is_staff, staff_only
from store import MISSED_DAYS, MISSED_MAX, Edit, Store
from test_bot import FAQ, make_bot, message
from updates import news

LINK_TRICKS = [
    "[openrac.dev](https://evil.example)", "https://openrac.dev.evil.example", "https://evilopenrac.dev", "http://openrac.dev",
    "https://openrac.dev@evil.example", "https://openrac.dev\\@evil.example", "discord.gg/abc", "https://discord.com/invite/abc",
    "[x](javascript://openrac.dev)", "[x](//evil.example)", "steam://run/1", "HTTPS://EVIL.example", "https://оpenrac.dev",
]


def member(staff=True, user_id=7):
    m = MagicMock(spec=discord.Member)
    m.id = user_id
    m.guild_permissions = discord.Permissions(manage_messages=staff)
    return m


def interaction(user, guild_id=5):
    return SimpleNamespace(
        user=user, guild_id=guild_id, guild=SimpleNamespace(id=guild_id, channels=[]),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
    )


@pytest.mark.parametrize("text", LINK_TRICKS)
def test_bad_links_are_refused(text):
    assert checks.answer_problems("Q", f"see {text}", None, "")


def test_good_answers_pass():
    assert not checks.answer_problems("Q", "See <https://git.openrac.dev/x> or [mods](https://openrac.dev/mods), {#help}", "https://openrac.dev", "photo mode")
    for e in FAQ.entries:
        assert not checks.answer_problems(e.question, e.answer, e.link, e.triggers_text), e.id


@pytest.mark.parametrize("words", ["is", "what|photo", "GAME", "a*", "*", "ph(oto", "\n".join(["photo mode"] * 31)])
def test_greedy_or_broken_words_are_refused(words):
    assert checks.trigger_problems(words)


def test_missed_questions_hold_nothing_personal(tmp_path):
    key, text = checks.clean_question("hey <@123456789> my mail is me@x.com, +44 7700 900123, https://x.com/me how do photo modes work?")
    for private in ("123456789", "me@x.com", "7700", "x.com"):
        assert private not in text and private not in key
    assert checks.clean_question("<@123> ??") is None
    store = Store(tmp_path)
    for _ in range(3):
        store.add_missed(1, *checks.clean_question("how do I use photo mode?"))
    store.add_missed(1, *checks.clean_question("photo mode how use?"))
    assert [(c) for _, _, c in store.missed(1)] == [4]
    assert store.missed(2) == []
    for i in range(MISSED_MAX + 20):
        store.add_missed(1, f"k{i}", "x")
    rows = store.missed(1, 1000)
    assert len(rows) == MISSED_MAX and rows[0][2] == 4 and any(k == f"k{MISSED_MAX + 19}" for k, _, _ in rows)
    store._db.execute("UPDATE missed SET last = ?", (time.time() - (MISSED_DAYS + 1) * 86400,))
    assert store.missed(1) == []


def test_what_counts_as_missed(tmp_path, monkeypatch):
    async def go():
        bot = make_bot(tmp_path)
        me = object()
        monkeypatch.setattr(type(bot), "user", property(lambda self: me))
        bot.store.set_auto(1, True)
        await bot.on_message(message("how was your weekend?"))          # small talk is never kept
        await bot.on_message(message("does the launcher have a dark theme?", channel=2))  # not switched on
        assert bot.store.missed(5) == []
        await bot.on_message(message("does the launcher have a dark theme?"))
        await bot.on_message(message("who drew the logo?", channel=2, mentions=[me]))
        assert len(bot.store.missed(5)) == 2
        spam = [message("tell me a joke", channel=2, mentions=[me]) for _ in range(10)]
        for m in spam:
            await bot.on_message(m)
        assert sum(m.reply.await_count for m in spam) == 3              # one was used above
    asyncio.run(go())


def test_edits_undo_and_stay_in_their_server(tmp_path):
    async def go():
        bot = make_bot(tmp_path)

        def save(guild, entry_id, answer, removed=False):
            bot.store.add_edit(guild, Edit(entry_id, "Photo mode?", answer, None, "photo mode", False, removed), 7)
            bot.forget_faq(guild)

        save(1, "added-1", "one")
        save(1, "added-1", "two")
        save(1, "emulator", "", removed=True)
        assert bot.faq_for(1).auto_match("is there a photo mode?").answer == "two"
        assert "emulator" not in bot.faq_for(1).by_id
        assert "added-1" not in bot.faq_for(2).by_id and "emulator" in bot.faq_for(2).by_id
        for expected in ("one", None):
            bot.store.undo_edit(1, "added-1", 7)
            bot.forget_faq(1)
            entry = bot.faq_for(1).by_id.get("added-1")
            assert (entry.answer if entry else None) == expected
        assert bot.store.undo_edit(1, "added-1", 7) is None
        bot.store.undo_edit(1, "emulator", 7)
        bot.forget_faq(1)
        assert bot.faq_for(1).entries == FAQ.entries
    asyncio.run(go())


def test_only_staff(tmp_path):
    async def go():
        bot = make_bot(tmp_path)
        assert not is_staff(MagicMock(spec=discord.User))
        with pytest.raises(NotStaff):
            staff_only(interaction(member(staff=False)))
        for command in bot.tree.walk_commands():
            if command.qualified_name not in ("faq", "progress", "help") and not hasattr(command, "commands"):
                assert staff_only in command.checks, command.qualified_name
        menus = {m.name: m for m in bot.tree.get_commands(type=discord.AppCommandType.message)}
        assert staff_only in menus.pop("Answer from FAQ").checks
        assert list(menus) == ["Pin or unpin"]  # open to everyone; test_pins.py covers who may use it
        for item in bot.tree.get_commands():
            assert item.guild_only
            if item.name not in ("faq", "progress", "help", "Pin or unpin"):
                assert item.default_permissions == discord.Permissions(manage_messages=True)
        # Losing the role while a form or menu is open
        form = AnswerForm(bot, draft=("Q", "A", "", ""))
        i = interaction(member(staff=False))
        await form.on_submit(i)
        assert bot.store.edits(5) == []
        assert not await StaffView().interaction_check(interaction(member(staff=False)))
    asyncio.run(go())


def test_the_form_saves_and_refuses(tmp_path):
    async def go():
        bot = make_bot(tmp_path)

        async def submit(answer):
            form = AnswerForm(bot, draft=("Is there a photo mode?", answer, "", "photo mode"))
            for item in form.children:
                item._value = item.default or ""
            form.to_dict()
            i = interaction(member())
            await form.on_submit(i)
            return i.response.send_message.await_args

        assert (await submit("[free](https://evil.example)")).args[0].startswith("Not saved")
        assert bot.store.edits(5) == []
        assert (await submit("Yes.")).args[0].startswith("Saved")
        assert bot.faq_for(5).auto_match("is there a photo mode?").answer == "Yes."
        for entry in FAQ.entries:
            AnswerForm(bot, entry).to_dict()
    asyncio.run(go())


def test_old_channel_list_is_kept(tmp_path):
    (tmp_path / "auto_channels.json").write_text(json.dumps([11, 12]))
    Store(tmp_path).close()
    assert Store(tmp_path).auto_channels == {11, 12}


def project(percent, id="a", snapshot=False):
    return Project(id, id.upper(), None, int(percent * 100), 10_000, None, snapshot)


def test_progress_news():
    day = 86400
    assert news([project(30)], {}, day, {}) == ([], {"a": 30})                     # first sight is not news
    assert news([project(30.2)], {"a": 30}, day, {})[0] == []                      # too small
    lines, after = news([project(31)], {"a": 30}, day, {})
    assert len(lines) == 1 and after == {"a": 31}
    assert news([project(31)], {"a": 30}, 60, {}) == ([], {"a": 30})               # wait for the day to pass
    assert "past 50%" in news([project(51)], {"a": 49.9}, 60, {})[0][0]            # a milestone doesn't wait
    assert "In development" in news([project(100)], {"a": 99.99}, 60, {"a": "dev"})[0][0]
    assert "fully decompiled" in news([project(100)], {"a": 99.99}, 60, {})[0][0]
    assert news([project(20)], {"a": 30}, day, {}) == ([], {"a": 30})              # a recount downwards
    assert news([project(90, snapshot=True)], {"a": 30}, day, {}) == ([], {"a": 30})
