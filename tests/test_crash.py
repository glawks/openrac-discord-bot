import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import crash
from bot import FaqBot
from checks import trigger_problems
from crash import CrashButton, advice, matching, parse, reply
from panel import CrashChannels
from store import Edit
from test_bot import make_bot, message
from test_guide import BOT_CARD, Server
from test_panel import Clicks
from test_schedule import World
from tickets import Ticket

LOG = """[warning] frame recorder: 42 of 84 commands dropped (chain 005b8000, recording 15306, 404 tags; frame 17798, level 9, vendor)
[info] bolts 308558
[info] [mod rac2-model-swap-framework] Cosmetics Station open: looks 17
[info] [mod rac2-model-swap-framework] drawing look 99
[info] level program 9 for level 7's functions: 3495 functions and 6359 global addresses relocated
[info]   for openrac-rac2-ntsc2.exe+0xc21137
[info] sound: bank 22 loaded, 7 sounds"""
# As the launcher copies it, and as it looks after a trip through Discord.
STOP = f"""**OpenRAC: Ratchet & Clank: Going Commando stopped**

- What happened: it ended with exit code -1073740791, without a crash report
- Launcher: 1.2.1-dev.1040688

The game's last lines:
```
{LOG}
```"""
PASTED = f"""OpenRAC: Ratchet & Clank: Going Commando stopped

1. 
   * What happened: it ended with exit code -1073740791, without a crash report
   * Launcher: 1.2.1-dev.1040688
The game's last lines:

{LOG}"""
CRASH = """**OpenRAC: the game stopped unexpectedly**

- What happened: access (SIGBUS) at game address 0x0F000000, which is not mapped
- Where: Kerwan (level 3)
- Game state: level 3, game mode 0, frame 3000
- When: 2026-10-17 20:08:29 -0600
- Program: openrac-rac1-pal, OpenRAC 0.7.1, commit ceffee00
- OpenRAC: 0.7.1, commit ceffee00; launcher 0.7.1
- Game: rac1-pal: Ratchet & Clank (PAL), disc SCES_509.16
- System: macOS 27.0, 48.0 GB of memory

```
2 Ratchet & Clank (PAL) 0x0000000104f1b3c0 openrac_game_vsync + 832
3 Ratchet & Clank (PAL) 0x0000000104f82c48 func_001E99D8 + 596
4 Ratchet & Clank (PAL) 0x0000000104f82d00 func_00200000 + 12
```

(The full report and log: "Save report" in the launcher makes a .zip to attach.)
"""
SESSION = """**OpenRAC: a game session's log**

- Session: 2026-10-17 18:00:00 -0600
- Last place: the title or the menus
- Ended in a crash: no
- Launcher: 1.2.0
"""
CLOSED = STOP.replace("it ended with exit code -1073740791", "it was closed (by you, or by the system)")


@pytest.mark.parametrize("text", [STOP, PASTED, f"> {PASTED}"])
def test_reads_a_stop(text):
    r = parse(text)
    assert (r.kind, r.game, r.code, r.system, r.version) == ("code", "gc", -1073740791, "windows", "1.2.1-dev.1040688")
    assert r.code_text == "-1073740791 (0xC0000409)" and r.mods == ("rac2-model-swap-framework",) and r.program == "openrac-rac2-ntsc2"
    assert r.own == "" and r.frames == ()                                       # the .exe+0x lines are not a trace


def test_reads_the_other_texts():
    r = parse("it died when i jumped off the train\n" + CRASH)
    assert (r.kind, r.game, r.system, r.version, r.place) == ("crash", "rac1", "macos", "0.7.1", "Kerwan (level 3)")
    assert r.frames == ("openrac_game_vsync", "func_001E99D8", "func_00200000") and r.own == "it died when i jumped off the train"
    assert parse(CLOSED).kind == "closed" and parse(SESSION).kind == "log"
    assert parse(STOP.replace("Ratchet & Clank: Going Commando", "Ratchet & Clank").replace("openrac-rac2", "x")).game == "rac1"


@pytest.mark.parametrize("text", [
    "OpenRAC: is it any good?", "my game stopped, what happened?", "OpenRAC: Going Commando stopped", "What happened: nothing", LOG, "",
    "OpenRAC: the game stopped unexpectedly and I'm sad\n- What happened: no idea",
])
def test_leaves_ordinary_chat_alone(text):
    assert parse(text) is None


def test_does_not_claim_a_cause():
    tips = "\n".join(advice(parse(STOP)))
    assert "doesn't say what went wrong" in tips and "doesn't mean one caused it" in tips and "development build" in tips
    assert "not that it crashed" in "\n".join(advice(parse(CLOSED)))
    assert "Check now" in "\n".join(advice(parse(SESSION)))


def ticket(i, title, text):
    return Ticket(i, title, f"https://discord.com/channels/5/{i}", "", None).read(f"{BOT_CARD}\n{text}")


def test_matches_by_trace_words_and_code():
    tickets = [
        ticket(1, "Crash on Kerwan", CRASH), ticket(2, "Other crash", CRASH.replace("func_001E99D8", "func_1").replace("func_00200000", "func_2")),
        ticket(3, "GC stopped", STOP), ticket(4, "Rac1 stopped", STOP.replace("Going Commando", "x").replace("rac2", "rac1").replace("Ratchet & Clank: x", "rac1")),
        ticket(5, "Crash buying cosmetics from the vendor", "going commando closes when I buy cosmetics"), ticket(6, "No sound", "rac2 is silent"),
    ]
    found = lambda text: {h.split(" (")[0]: [t.id for t in ts] for h, ts in matching(tickets, parse(text))}
    assert found(CRASH)["Tickets with a similar crash trace"] == [1]            # the main loop alone isn't a match
    assert found(STOP) == {"Tickets with the same exit code": [3]}
    assert found("closed when buying cosmetics at the vendor\n" + STOP) == {"Tickets that look similar": [5], "Tickets with the same exit code": [3]}


def test_hostile_reports(tmp_path):
    async def go():
        bot, guild = make_bot(tmp_path), SimpleNamespace(id=5, channels=[])
        nasty = CRASH.replace("access (SIGBUS)", "[free](https://evil.example) @everyone <@1> ``` **x**" + "y" * 500).replace("Kerwan", "`<#1>` https://evil.example")
        nasty = nasty.replace("launcher 0.7.1", "launcher 1`[x](https://evil.example)") + "[mod <@1>`https://evil.example] [mod " + "z" * 90 + "]"
        r = parse("```@everyone```\n" + nasty)
        shown = str(reply(bot, guild, r, []).to_dict())
        assert not any(bad in shown for bad in ("evil.example)", "://", "@everyone", "<@", "<#"))
        summary = r.summary("https://discord.com/channels/5/1/2")
        assert "`" not in summary and len(summary) <= 1500
        for t in (STOP, CRASH, CLOSED, SESSION, STOP + "\n[mod a" * 9000, "OpenRAC: " * 9000, CRASH + "1 " * 30000):
            if r := parse(t):
                embed = reply(bot, guild, r, [ticket(i, "x" * 200, t[:9000]) for i in range(9)])
                assert all(0 < len(f.value) <= 1024 for f in embed.fields) and len(embed) < 6000
    asyncio.run(go())


def test_when_it_replies(tmp_path, monkeypatch):
    async def go():
        bot, me = make_bot(tmp_path), object()
        monkeypatch.setattr(FaqBot, "user", property(lambda self: me))

        async def replies(msg):
            await bot.on_message(msg)
            return msg.reply.await_count
        assert await replies(message(STOP)) == 0                                # off until a moderator picks the channel
        bot.store.set_crash_channel(1, True)
        assert await replies(message(STOP, bot=True)) == 0
        assert await replies(message("is this an emulator?")) == 0
        assert await replies(message(STOP)) == 1
        sent = message("", channel=9, parent=1)
        sent.attachments = [SimpleNamespace(filename="message.txt", size=3000, read=AsyncMock(return_value=STOP.encode()))]
        assert await replies(sent) == 1
        big = message("")
        big.attachments = [SimpleNamespace(filename="message.txt", size=10**7, read=AsyncMock())]
        assert await replies(big) == 0 and big.attachments[0].read.await_count == 0
        assert await replies(message(STOP, channel=2, mentions=[me])) == 1
        assert await replies(message(STOP)) == 0                                # the same person, over and over
        assert bot.store.missed(5, 10) == []
    asyncio.run(go())


def test_public_reply_names_only_what_the_channel_can_open(tmp_path):
    async def go():
        s = Server(tmp_path)
        s.active[0].history = s.room.history = None
        from test_guide import messages
        s.active[0].history, s.room.history = messages(STOP), messages(STOP)
        everyone = MagicMock(spec=discord.Role, permissions=discord.Permissions.none())
        staff = MagicMock(spec=discord.Role, permissions=discord.Permissions.all())
        s.guild.roles = [everyone, staff]
        s.member.id = 7
        # The person can open the category's ticket, but others in the channel can't.
        s.room.permissions_for = lambda who: discord.Permissions.none() if who is everyone else discord.Permissions.all()
        msg = message(STOP)
        msg.author, msg.guild = s.member, s.guild
        msg.channel = SimpleNamespace(id=1, permissions_for=lambda who: discord.Permissions.all())
        await crash.answer(s.bot, msg, parse(STOP))
        sent = msg.reply.await_args.kwargs
        text = str(sent["embed"].to_dict())
        assert "/channels/5/1)" in text and "/channels/5/30)" not in text
        assert [b.custom_id for b in sent["view"].children] == ["crash:ticket", "faq:remove:7"]

        msg.jump_url = "https://discord.com/channels/5/1/2"
        press = SimpleNamespace(
            client=s.bot, user=s.member, guild=s.guild, message=SimpleNamespace(reference=SimpleNamespace(message_id=2)),
            channel=SimpleNamespace(fetch_message=AsyncMock(return_value=msg)),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
        )
        await CrashButton().callback(press)
        got = press.followup.send.await_args
        assert got.kwargs["ephemeral"] and "/channels/5/30)" in str(got.kwargs["embeds"][0].to_dict())
        assert "0xC0000409" in got.args[0] and "1.2.1-dev.1040688" in got.args[0] and msg.jump_url in got.args[0] and len(got.args[0]) <= 2000
        press.channel.fetch_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="x"), "x")
        await CrashButton().callback(press)
        assert "Paste it again" in press.followup.send.await_args.args[0]
    asyncio.run(go())


def test_moderators_can_add_a_known_fix(tmp_path):
    async def go():
        bot, guild = make_bot(tmp_path), SimpleNamespace(id=5, channels=[])
        assert crash.known_fix(bot, guild, parse(STOP)) is None
        for trigger in ("rac2-model-swap-framework", "swap without report", "0xc0000409", "-1073740791"):
            assert not trigger_problems(trigger)
            bot.store.add_edit(5, Edit("swap", "Model swap crash", "Update the mod.", None, trigger, False, False), 1)
            bot.forget_faq(5)
            assert (fix := crash.known_fix(bot, guild, parse(STOP))) and fix.id == "swap", trigger
        assert "Update the mod." in str(reply(bot, guild, parse(STOP), []).to_dict())
        assert crash.known_fix(bot, guild, parse(CRASH)) is None
    asyncio.run(go())


def test_panel_page(tmp_path, monkeypatch):
    async def go():
        world = World(tmp_path, monkeypatch)
        c = Clicks(world)
        await c.press("Crash reports")
        assert isinstance(c.page, CrashChannels)
        c.page.pick._values = [SimpleNamespace(id=3)]
        await c.run(c.page.pick)
        assert world.store.crash_channels == {3} and "Embed Links" in c.page.note
    asyncio.run(go())
