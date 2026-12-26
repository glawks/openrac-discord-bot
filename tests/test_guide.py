import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import guide
import tickets
from checks import link_problem
from faq import GAME_TITLES
from guide import HelpForm, Report, ResultView, load_problems, result
from panel import Help
from staff import is_staff
from test_bot import ROOT, make_bot
from test_panel import Clicks
from test_schedule import World
from tickets import Ticket, TicketIndex, games_in, similar, stem, systems_in

PROBLEMS = load_problems(ROOT / "help.toml")
BOT_CARD = "Thanks for your feedback! Please describe the issue, your platform and attach your diagnostic logs."
# title, what the person wrote
CORPUS = [
    ("Game crashes on Novalis", "Playing rac1 PAL on windows 11, every time I land on Novalis the game closes"),
    ("Black screen after intro", "rac1 on my android phone, the intro movie plays then black screen but I hear music"),
    ("Going Commando stuttering", "rac2 stutters really bad on steam deck when there are many enemies"),
    ("controller not detected", "My DualSense isn't picked up over bluetooth on linux"),
    ("ISO not recognised", "launcher says it doesn't know my NTSC greatest hits iso of going commando"),
    ("Missing textures on Kerwan", "Buildings are white on Kerwan with enhanced graphics on, windows"),
    ("Save gone after update", "my rac1 save disappeared after updating to 1.2.0"),
    ("Crash when opening pause menu", "going commando closes when I open the pause menu, windows 10"),
    ("Mod won't load", "Randomizer mod says it needs a newer interface"),
    ("Can't connect to the hub", "UYA online says connection lost when logging in"),
    ("No sound", "rac1 has no audio on macOS with bluetooth headphones"),
    ("Swingshot misses target", "On Blarg station the swingshot doesn't attach, rac1"),
]


def corpus(channel=None):
    return [Ticket(i, title, f"https://discord.com/channels/5/{i}", "", channel).read(f"{BOT_CARD}\n{text}") for i, (title, text) in enumerate(CORPUS, 1)]


@pytest.mark.parametrize("text, problem, game, system, best", [
    ("it crashed as soon as i landed on novalis", "crash", "rac1", "windows", 1),
    ("after the intro video the screen is just black", "graphics", "rac1", "android", 2),
    ("lots of stutter with many enemies on screen", "slow", "gc", "deck", 3),
    ("ps5 dualsense controller does nothing", "controls", "rac1", "linux", 4),
    ("my greatest hits disc isnt recognized", "setup", "gc", "windows", 5),
    ("white buildings in kerwan", "graphics", "rac1", "windows", 6),
    ("my saves are gone since the update", "saves", "rac1", "windows", 7),
    ("closes itself every time i pause", "crash", "gc", "windows", 8),
    ("cannot connect to online, connection lost", "online", "uya", "windows", 10),
    ("there is no sound at all", "other", "rac1", "macos", 11),
])
def test_finds_the_similar_ticket(text, problem, game, system, best):
    found = similar(corpus(), text, PROBLEMS[problem].words, game, system)
    assert found and found[0].id == best, [t.title for t in found]


@pytest.mark.parametrize("text, problem, game", [
    ("the photo mode camera is upside down", "graphics", "rac1"),
    ("skill point for the hoverboard race never unlocks", "other", "rac1"),
    ("subtitles are in french and I cannot change them", "other", "gc"),
    ("please help me with this issue", "other", "rac1"),
])
def test_finds_nothing_when_nothing_fits(text, problem, game):
    assert similar(corpus(), text, PROBLEMS[problem].words, game, "windows") == []


def test_reading_words():
    assert stem("crashes") == stem("crashing") == stem("crashed") == stem("crash")
    assert stem("textures") == stem("texture") and stem("saves") == stem("save")
    assert games_in("rac1 and Going Commando") == {"rac1", "gc"} and games_in("I love Ratchet") == set()
    assert systems_in("Steam Deck") == {"deck"} and systems_in("my MacBook") == {"macos"} and systems_in("win11") == {"windows"}
    assert similar([], "crash on novalis") == []


# Reading tickets from Discord


def messages(*texts):
    async def history(limit, oldest_first):
        assert oldest_first
        for t in texts[:limit]:
            yield SimpleNamespace(content=t, embeds=[], attachments=[])
    return MagicMock(side_effect=history)


def thread(i, name, text, parent, private=False, locked=False, tags=()):
    t = MagicMock(spec=discord.Thread, id=i, parent_id=parent, jump_url=f"https://discord.com/channels/5/{i}", locked=locked, last_message_id=i)
    t.name, t.history, t.is_private = name, messages(text), lambda: private
    t.applied_tags = [SimpleNamespace(name=n) for n in tags]
    return t


class Server:
    """A forum, a channel with threads and a category, with a member who may see what `hidden` leaves out."""

    def __init__(self, tmp_path):
        self.bot, self.hidden = make_bot(tmp_path), set()
        self.forum, self.text, self.category = (self.place(k, i) for k, i in ((discord.ForumChannel, 20), (discord.TextChannel, 21), (discord.CategoryChannel, 22)))
        self.active = [
            thread(1, "Crash on Novalis", "it closes when I land", 20, tags=["Confirmed"]),
            thread(2, "Crash on Novalis private", "it closes when I land", 21, private=True), thread(3, "Crash on Novalis elsewhere", "closes", 99),
        ]
        self.old = {20: [thread(4, "Novalis crash", "crash after landing", 20, locked=True)], 21: []}
        self.room, start = self.place(discord.TextChannel, 30), self.place(discord.TextChannel, 31)
        self.room.name, self.room.history = "ticket-novalis-crash", messages("novalis crash on landing")
        start.name = "🎫-open-ticket"
        self.category.text_channels = [self.room, start]
        channels = {20: self.forum, 21: self.text, 22: self.category}
        self.guild = SimpleNamespace(id=5, channels=[], get_channel=channels.get, active_threads=AsyncMock(side_effect=lambda: list(self.active)))
        for i in channels:
            self.bot.store.set_ticket_place(i, True)
        self.member = MagicMock(spec=discord.Member, id=7, guild=self.guild)

    def place(self, kind, i):
        c = MagicMock(spec=kind, id=i, jump_url=f"https://discord.com/channels/5/{i}", last_message_id=i)
        c.name = f"place-{i}"
        c.permissions_for = lambda m: discord.Permissions.none() if i in self.hidden else discord.Permissions.all()

        async def archived(limit):
            for t in self.old[i]:
                yield t
        if kind is not discord.CategoryChannel:
            c.archived_threads = archived
        return c

    async def find(self, text="crash when landing on novalis"):
        return {t.id: t for t in await self.bot.tickets.find(self.member, text, "crash", None, None)}


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_reads_every_layout_but_nothing_private(server):
    async def go():
        found = await server.find()
        assert set(found) == {1, 4, 30}
        assert found[1].note == "Confirmed" and found[4].note == "closed"
    asyncio.run(go())


def test_never_shows_what_the_person_cannot_open(server):
    async def go():
        server.hidden = {20}
        assert set(await server.find()) == {30}
        server.hidden = {20, 30}
        assert await server.find() == {}
        server.hidden = set()                                                  # it is checked per person, not remembered
        assert set(await server.find()) == {1, 4, 30}
    asyncio.run(go())


def test_keeps_up_with_changes(server):
    async def go():
        blank = thread(6, "New ticket", BOT_CARD, 20)                           # its author hasn't typed yet
        server.active.append(blank)
        await server.find()
        reads = server.active[0].history.call_count
        blank.history, blank.last_message_id = messages(BOT_CARD, "swingshot breaks on blarg"), 99
        server.active.pop(0)
        server.bot.tickets._read_at.clear()
        assert 6 in await server.find("swingshot broke on blarg") and reads == 1
        assert 1 not in await server.find()
        assert server.old[20][0].history.call_count == 1                        # unchanged tickets aren't read again
    asyncio.run(go())


def test_slow_or_broken_discord_does_not_block_help(server, monkeypatch):
    async def go():
        real = asyncio.wait
        monkeypatch.setattr(tickets.asyncio, "wait", lambda tasks, timeout: real(tasks, timeout=0.05))

        async def slow():
            await asyncio.sleep(0.2)
            return list(server.active)
        server.guild.active_threads.side_effect = slow
        assert await server.find() == {}
        await asyncio.sleep(0.4)
        assert set(await server.find()) == {1, 4, 30}
        server.bot.tickets.forget(5)
        server.guild.active_threads.side_effect = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "x")
        assert await server.find() == {}
    asyncio.run(go())


# The form and what follows


def report(**changes):
    return Report(**{"game": "rac1", "system": "windows", "problem": PROBLEMS["crash"], "details": "it crashes on novalis", "version": "1.2.0", **changes})


def test_the_whole_way_through(server):
    async def go():
        form = HelpForm(server.bot)
        form.to_dict()
        form.game._values, form.system._values, form.problem._values = ["rac1"], ["android"], ["crash"]
        form.details._value, form.version._value = "it crashes when landing on novalis", "1.2.0"
        i = SimpleNamespace(user=server.member, guild=server.guild, response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        await form.on_submit(i)
        sent = i.followup.send.await_args.kwargs
        assert sent["ephemeral"]
        fields = {f.name: f.value for f in sent["embed"].fields}
        assert "OpenGL ES" in fields["Try this first"].splitlines()[0]
        assert "https://discord.com/channels/5/1" in fields["Tickets that look similar"]
        view = sent["view"]
        for press in (view.add, view.new):
            click = SimpleNamespace(guild=SimpleNamespace(channels=[SimpleNamespace(id=9, name="open-ticket")]), response=SimpleNamespace(send_message=AsyncMock()))
            await press.callback(click)
            text = click.response.send_message.await_args.args[0]
            assert "System: Android" in text and "Save report" in text and click.response.send_message.await_args.kwargs["ephemeral"]
        assert "<#9>" in text
    asyncio.run(go())


def test_without_similar_tickets(tmp_path):
    async def go():
        bot = make_bot(tmp_path)
        view = ResultView(bot, report(), [])
        assert [b.label for b in view.children] == ["Still need help"]
        for p in PROBLEMS.values():
            for system in guide.SYSTEMS:
                embed = result(bot, SimpleNamespace(id=5, channels=[]), report(problem=p, system=system, details="where can i get an iso"), [])
                assert all(0 < len(f.value) <= 1024 for f in embed.fields) and len(embed) < 6000
                assert sum(len(t) + 4 for t in p.tips_for(system)) <= 1024
            assert not link_problem("\n".join(t for s in guide.SYSTEMS for t in p.tips_for(s)))
    asyncio.run(go())


def test_member_text_cannot_break_out(tmp_path):
    async def go():
        bot = make_bot(tmp_path)
        assert "```" not in report(details="```\n@everyone [x](https://evil.example)").summary(GAME_TITLES)
        nasty = [Ticket(i, "](https://evil.example) [free " + "x" * 200, "https://discord.com/channels/5/1", "n" * 200, None) for i in range(4)]
        value = result(bot, SimpleNamespace(id=5, channels=[]), report(), nasty).fields[-1].value
        assert "](https://evil" not in value and len(value) <= 1024
        long = report(details="x" * 800, version="v" * 40)
        i = SimpleNamespace(guild=None, response=SimpleNamespace(send_message=AsyncMock()))
        await ResultView(bot, long, nasty).add.callback(i)
        assert len(i.response.send_message.await_args.args[0]) <= 2000
    asyncio.run(go())


def test_the_form_opens_only_so_often(tmp_path):
    async def go():
        bot = make_bot(tmp_path)
        i = SimpleNamespace(client=bot, user=SimpleNamespace(id=7), response=SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock()))
        for _ in range(guide.ASKS + 2):
            await guide.HelpButton().callback(i)
        assert i.response.send_modal.await_count == guide.ASKS and i.response.send_message.await_count == 2
    asyncio.run(go())


def test_panel_page(tmp_path, monkeypatch):
    async def go():
        world = World(tmp_path, monkeypatch)
        world.allowed = discord.Permissions.all()
        c, place = Clicks(world), SimpleNamespace(id=3)
        await c.press("Guided help")
        assert isinstance(c.page, Help) and is_staff(c.user)
        c.page.pick._values = [place]
        await c.run(c.page.pick)
        assert world.store.ticket_places == {3}
        world.channel.send = AsyncMock()
        c.page.where._values = [place]
        await c.run(c.page.where)
        assert "Posted in" in c.page.note and world.channel.send.await_args.kwargs["view"].children[0].custom_id == "help:start"
        world.allowed = discord.Permissions.none()
        c.page.where._values = [place]
        await c.run(c.page.where)
        assert "post in yourself" in c.page.note and world.channel.send.await_count == 1
    asyncio.run(go())
