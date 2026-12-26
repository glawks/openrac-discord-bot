"""OpenRAC's FAQ bot for Discord. See README.md."""

from __future__ import annotations

import logging
import os
import re
import time
from collections import deque
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

import crash
import guide
import panel
import pins
import schedule
import staff
from checks import clean_question, on_topic
from faq import GAME_TITLES, GAMES, Entry, Faq, find_game, is_question, parse_triggers
from progress import START_STATUSES, ProgressClient, render, select, status_line, status_list
from store import Store
from tickets import TicketIndex
from updates import news

HERE = Path(__file__).parent
GOLD = 0xFFB443
MENTION_LIMIT, MENTION_SECONDS = 4, 60  # how often one person can get a reply by mentioning the bot
SITE = "https://openrac.dev"
COOLDOWN_SECONDS = 600  # the same answer is given at most this often per channel, unprompted
log = logging.getLogger("openrac-bot")


class RemoveButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"faq:remove:(?P<asker>\d+)"
):
    """Lets the person who asked, or a moderator, delete an answer. Works after a restart too."""

    def __init__(self, asker: int, label: str = "Not what I asked"):
        super().__init__(discord.ui.Button(
            label=label, style=discord.ButtonStyle.secondary, custom_id=f"faq:remove:{asker}"
        ))
        self.asker = asker

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["asker"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.asker and not interaction.permissions.manage_messages:
            await interaction.response.send_message("Only the person who asked or a moderator can remove this.", ephemeral=True)
            return
        await interaction.response.defer()
        await interaction.delete_original_response()


def link_channels(text: str, guild: discord.Guild | None) -> str:
    """Turns {#name} into a clickable channel, or plain #name when the server has no such channel."""
    def link(match: re.Match[str]) -> str:
        name = match[1]
        channels = guild.channels if guild else []
        # Servers often decorate names ("🎫-open-ticket"), so accept an ending when nothing matches exactly.
        found = discord.utils.get(channels, name=name) or next((c for c in channels if c.name.endswith(name)), None)
        return f"<#{found.id}>" if found else f"#{name}"

    return re.sub(r"\{#([^}\s]+)\}", link, text)


class Limit:
    """Lets one person do something a few times within a short while."""

    def __init__(self, times: int, seconds: float):
        self._times, self._seconds = times, seconds
        self._users: dict[int, deque[float]] = {}

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        self._users = {u: t for u, t in self._users.items() if now - t[-1] < self._seconds}
        times = self._users.setdefault(user_id, deque(maxlen=self._times))
        if len(times) == self._times and now - times[0] < self._seconds:
            return False
        times.append(now)
        return True


def answer_view(entry: Entry, asker: int) -> discord.ui.View:
    """The buttons under an answer. The one about bugs also offers the guided help."""
    view = discord.ui.View(timeout=None)
    if entry.id == "report-bug":
        view.add_item(guide.HelpButton())
    view.add_item(RemoveButton(asker))
    return view


class FaqBot(discord.Client):
    def __init__(self, faq: Faq, store: Store, folder: Path):
        intents = discord.Intents(guilds=True, guild_messages=True, message_content=True)
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=False, replied_user=True))
        self.builtin, self.store = faq, store
        self._faqs: dict[int, Faq] = {}
        self.mention_limit, self.help_limit = Limit(MENTION_LIMIT, MENTION_SECONDS), Limit(guide.ASKS, guide.SECONDS)
        self.crash_limit = Limit(crash.REPLIES, crash.SECONDS)
        self.problems = guide.load_problems(HERE / "help.toml")
        self.tickets = TicketIndex(store)
        self.tree = app_commands.CommandTree(self)
        self.progress: ProgressClient | None = None
        self._http: aiohttp.ClientSession | None = None
        self._last_answer: dict[tuple[int, str], float] = {}
        add_commands(self)
        staff.add_commands(self)
        self.scheduler = schedule.Scheduler(self, folder)
        schedule.add_commands(self, self.scheduler)
        panel.add_commands(self)
        pins.add_commands(self)
        guide.add_commands(self)

    async def setup_hook(self) -> None:
        self._http = aiohttp.ClientSession(headers={"User-Agent": "openrac-discord-bot"})
        self.progress = ProgressClient(self._http)
        self.add_dynamic_items(RemoveButton, guide.HelpButton, crash.CrashButton)
        await self.tree.sync()
        self.post_updates.start()
        self.scheduler.start()

    async def close(self) -> None:
        self.post_updates.cancel()
        self.scheduler.loop.cancel()
        if self._http:
            await self._http.close()
        await super().close()
        self.store.close()

    def faq_for(self, guild_id: int) -> Faq:
        """The built-in answers with this server's own edits on top."""
        if guild_id not in self._faqs:
            edits = {e.entry_id: e for e in self.store.edits(guild_id)}
            edited = {
                i: Entry(i, e.question, e.answer, e.link, e.progress, parse_triggers(e.triggers.splitlines()))
                for i, e in edits.items() if not e.removed
            }
            # Added answers go first, so they win when a built-in one fits a message equally well.
            added = [entry for i, entry in edited.items() if i not in self.builtin.by_id]
            kept = [edited.get(e.id, e) for e in self.builtin.entries if e.id in edited or e.id not in edits]
            self._faqs[guild_id] = Faq(added + kept)
        return self._faqs[guild_id]

    def forget_faq(self, guild_id: int) -> None:
        self._faqs.pop(guild_id, None)

    def note_missed(self, guild_id: int, text: str) -> None:
        if cleaned := clean_question(text):
            self.store.add_missed(guild_id, *cleaned)

    @tasks.loop(minutes=15)
    async def post_updates(self) -> None:
        try:
            self.store.expire_missed()
            projects, fresh = await self.progress.get()
            if not projects or not fresh:
                return
            for guild_id, channel_id, seen, posted in self.store.updates():
                lines, after = news(projects, seen, time.time() - posted, self.statuses(guild_id))
                channel = self.get_channel(channel_id)
                if lines and channel is not None:
                    embed = discord.Embed(
                        title="Decompilation progress", url=f"{SITE}/#progress", description="\n".join(lines), colour=GOLD
                    )
                    embed.set_footer(text="Code decompiled, not how playable a game is · openrac.dev")
                    try:
                        await channel.send(embed=embed)
                    except discord.HTTPException as e:
                        log.warning("could not post progress in channel %s: %s", channel_id, e)
                        continue
                    self.store.save_seen(guild_id, after, time.time())
                elif not lines and after != seen:
                    self.store.save_seen(guild_id, after, posted)
        except Exception:
            log.exception("progress updates failed; trying again in 15 minutes")

    @post_updates.before_loop
    async def _wait_for_channels(self) -> None:
        await self.wait_until_ready()

    async def on_ready(self) -> None:
        log.info("signed in as %s, in %d server(s)", self.user, len(self.guilds))

    def statuses(self, guild_id: int | None) -> dict[str, str]:
        """Whether each game can be played, as this server's moderators have it."""
        return START_STATUSES | (self.store.game_statuses(guild_id) if guild_id else {})

    def answer_text(self, entry: Entry, guild: discord.Guild | None) -> str:
        text = link_channels(entry.answer, guild)
        return text.replace("{games}", status_list(self.statuses(guild.id if guild else None)))

    async def progress_text(self, game: str | None, guild_id: int | None, bars: bool = False, status: bool = True) -> str:
        """Decomp numbers under each game's status. `status` is off when the answer already opened with it."""
        projects, fresh = await self.progress.get()
        statuses = self.statuses(guild_id)
        if projects is None:
            known = "" if not status else (status_line(game, statuses) if game else status_list(statuses)) + "\n"
            return f"{known}-# I can't reach openrac.dev right now. The decomp numbers are at <{SITE}/#progress>."
        text = render(select(projects, game), statuses if status else {}, bars)
        return text if fresh else f"{text}\n-# openrac.dev isn't answering, so these are the last numbers I saw."

    async def answer_embed(self, entry: Entry, asked: str = "", guild: discord.Guild | None = None) -> discord.Embed:
        game, guild_id = find_game(asked), guild.id if guild else None
        statuses = self.statuses(guild_id)
        if entry.id == "eta" and game and statuses[game] == "ready":
            entry = self.faq_for(guild_id).by_id.get("playable", entry)  # there is nothing to wait for
        text = self.answer_text(entry, guild)
        if game and (entry.progress or "{games}" in entry.answer):
            text = f"{status_line(game, statuses)}\n\n{text}"
        if entry.progress:
            text += "\n\n" + await self.progress_text(game, guild_id, status=not game)
        embed = discord.Embed(title=entry.question, url=entry.link, description=text, colour=GOLD)
        return embed.set_footer(text="OpenRAC FAQ · openrac.dev")

    def _cooled_down(self, channel_id: int, entry: Entry) -> bool:
        now = time.monotonic()
        self._last_answer = {k: t for k, t in self._last_answer.items() if now - t < COOLDOWN_SECONDS}
        if (channel_id, entry.id) in self._last_answer:
            return False
        self._last_answer[channel_id, entry.id] = now
        return True

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        # A thread or forum post follows its parent channel's setting.
        ids = {message.channel.id, getattr(message.channel, "parent_id", None)}
        mentioned = self.user in message.mentions
        if (mentioned or ids & self.store.crash_channels) and (report := await crash.read(message)):
            if self.crash_limit.allow(message.author.id):
                try:
                    await crash.answer(self, message, report)
                except discord.HTTPException as e:
                    log.warning("could not answer a crash report in channel %s: %s", message.channel.id, e)
            return
        if not mentioned:
            # A reply is part of a conversation between people, so stay out of it.
            if not ids & self.store.auto_channels or message.reference is not None:
                return
        elif not self.mention_limit.allow(message.author.id):
            return
        faq = self.faq_for(message.guild.id)
        entry = faq.match(message.content) if mentioned else faq.auto_match(message.content)
        if entry is None and is_question(message.content) and (mentioned or on_topic(message.content)):
            self.note_missed(message.guild.id, message.content)
        try:
            if entry is None:
                if mentioned:
                    await message.reply("I don't have an answer for that. Type `/faq` to see what I know.", mention_author=False)
                return
            if not mentioned and not self._cooled_down(message.channel.id, entry):
                return
            embed = await self.answer_embed(entry, message.content, message.guild)
            await message.reply(embed=embed, view=answer_view(entry, message.author.id), mention_author=False)
        except discord.HTTPException as e:
            log.warning("could not answer in channel %s: %s", message.channel.id, e)


def add_commands(bot: FaqBot) -> None:
    tree = bot.tree

    @tree.command(name="faq", description="Answer a common question about OpenRAC")
    @app_commands.describe(question="Pick a question, or type a few words to search")
    @app_commands.guild_only()
    async def faq_command(interaction: discord.Interaction, question: str) -> None:
        faq = bot.faq_for(interaction.guild_id)
        entry = faq.by_id.get(question) or next(iter(faq.search(question)), None)
        if entry is None:
            bot.note_missed(interaction.guild_id, question)
            await interaction.response.send_message("I don't have an answer for that. Try fewer words.", ephemeral=True)
            return
        await interaction.response.defer()
        await interaction.followup.send(embed=await bot.answer_embed(entry, question, interaction.guild))

    @faq_command.autocomplete("question")
    async def faq_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=e.question[:100], value=e.id) for e in bot.faq_for(interaction.guild_id).search(current)[:25]]

    @tree.command(name="progress", description="Which games are ready to play, and live decomp progress from openrac.dev")
    @app_commands.describe(game="Leave empty for every game")
    @app_commands.choices(game=[app_commands.Choice(name=GAME_TITLES[g], value=g) for g in GAMES])
    @app_commands.guild_only()
    async def progress_command(interaction: discord.Interaction, game: str | None = None) -> None:
        await interaction.response.defer()
        embed = discord.Embed(
            title="Game status and decomp progress", url=f"{SITE}/#progress",
            description=await bot.progress_text(game, interaction.guild_id, bars=True), colour=GOLD,
        )
        embed.set_footer(text="Code decompiled, not how playable a game is · openrac.dev")
        await interaction.followup.send(embed=embed)


def load_env(path: Path) -> None:
    """Reads NAME=value lines from .env. Variables that are already set win."""
    if not path.exists():
        return
    # utf-8-sig: Windows editors may put a byte order mark at the start.
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, found, value = line.partition("=")
        if found and not name.lstrip().startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def main() -> None:
    load_env(HERE / ".env")
    token = os.environ.pop("DISCORD_TOKEN", None)  # nothing else needs to see it
    if not token:
        raise SystemExit("No token found. Put DISCORD_TOKEN=your-token in a file named .env next to bot.py (see README.md).")
    data = Path(os.environ.get("DATA_DIR", HERE / "data"))
    bot = FaqBot(Faq.load(HERE / "faq.toml"), Store(data), data)
    bot.run(token, root_logger=True)


if __name__ == "__main__":
    main()
