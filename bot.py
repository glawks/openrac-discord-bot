"""OpenRAC's FAQ bot for Discord. See README.md."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

import aiohttp
import discord
from discord import app_commands

from faq import GAMES, Entry, Faq, find_game
from progress import ProgressClient, render, select

HERE = Path(__file__).parent
GOLD = 0xFFB443
SITE = "https://openrac.dev"
COOLDOWN_SECONDS = 600  # the same answer is given at most this often per channel, unprompted
GAME_TITLES = {
    "rac1": "Ratchet & Clank", "gc": "Going Commando", "uya": "Up Your Arsenal", "deadlocked": "Deadlocked",
    "gm": "Going Mobile", "sm": "Size Matters", "sac": "Secret Agent Clank",
}
log = logging.getLogger("openrac-bot")


class AutoChannels:
    """The channels where the bot answers without being asked, kept in a small JSON file."""

    def __init__(self, path: Path):
        self._path = path
        self.ids: set[int] = set(json.loads(path.read_text())) if path.exists() else set()

    def set(self, channel_id: int, on: bool) -> None:
        ids = self.ids | {channel_id} if on else self.ids - {channel_id}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(ids)))
        tmp.replace(self._path)
        self.ids = ids


class RemoveButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"faq:remove:(?P<asker>\d+)"
):
    """Lets the person who asked, or a moderator, delete an answer. Works after a restart too."""

    def __init__(self, asker: int):
        super().__init__(discord.ui.Button(
            label="Not what I asked", style=discord.ButtonStyle.secondary, custom_id=f"faq:remove:{asker}"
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


def remove_view(asker: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(RemoveButton(asker))
    return view


class AnswerPicker(discord.ui.View):
    """Shown only to the moderator: choose which answer to post under someone's message."""

    def __init__(self, bot: FaqBot, target: discord.Message):
        super().__init__(timeout=180)
        self.bot, self.target = bot, target
        guess = bot.faq.match(target.content)
        # Discord allows 25 options; put the best guess first.
        entries = sorted(bot.faq.entries, key=lambda e: e is not guess)[:25]
        self.pick.options = [
            discord.SelectOption(label=e.question[:100], value=e.id, description="Best match" if e is guess else None)
            for e in entries
        ]

    @discord.ui.select(placeholder="Which answer should I post?")
    async def pick(self, interaction: discord.Interaction, select_: discord.ui.Select) -> None:
        await interaction.response.defer()
        entry = self.bot.faq.by_id[select_.values[0]]
        embed = await self.bot.answer_embed(entry, self.target.content, interaction.guild)
        try:
            await self.target.reply(embed=embed, view=remove_view(self.target.author.id), mention_author=True)
            text = "Posted."
        except discord.Forbidden:
            text = "I'm not allowed to post in this channel. I need View Channel, Send Messages, Embed Links and Read Message History."
        except discord.HTTPException:
            log.exception("could not post an answer")
            text = "Discord didn't accept that. The message may have been deleted."
        await interaction.edit_original_response(content=text, view=None)
        self.stop()


class FaqBot(discord.Client):
    def __init__(self, faq: Faq, channels: AutoChannels):
        intents = discord.Intents(guilds=True, guild_messages=True, message_content=True)
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=False, replied_user=True))
        self.faq, self.channels = faq, channels
        self.tree = app_commands.CommandTree(self)
        self.progress: ProgressClient | None = None
        self._http: aiohttp.ClientSession | None = None
        self._last_answer: dict[tuple[int, str], float] = {}
        add_commands(self)

    async def setup_hook(self) -> None:
        self._http = aiohttp.ClientSession(headers={"User-Agent": "openrac-discord-bot"})
        self.progress = ProgressClient(self._http)
        self.add_dynamic_items(RemoveButton)
        await self.tree.sync()

    async def close(self) -> None:
        if self._http:
            await self._http.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("signed in as %s, in %d server(s)", self.user, len(self.guilds))

    async def progress_text(self, game: str | None) -> str:
        projects, fresh = await self.progress.get()
        if projects is None:
            return f"I can't reach openrac.dev right now. The numbers are at <{SITE}/#progress>."
        text = render(select(projects, game))
        return text if fresh else f"{text}\n-# openrac.dev isn't answering, so these are the last numbers I saw."

    async def answer_embed(self, entry: Entry, asked: str = "", guild: discord.Guild | None = None) -> discord.Embed:
        text = link_channels(entry.answer, guild)
        if entry.progress:
            text += "\n\n" + await self.progress_text(find_game(asked))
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
        if not mentioned:
            # A reply is part of a conversation between people, so stay out of it.
            if not ids & self.channels.ids or message.reference is not None:
                return
        entry = self.faq.match(message.content) if mentioned else self.faq.auto_match(message.content)
        try:
            if entry is None:
                if mentioned:
                    await message.reply("I don't have an answer for that. Type `/faq` to see what I know.", mention_author=False)
                return
            if not mentioned and not self._cooled_down(message.channel.id, entry):
                return
            embed = await self.answer_embed(entry, message.content, message.guild)
            await message.reply(embed=embed, view=remove_view(message.author.id), mention_author=False)
        except discord.HTTPException as e:
            log.warning("could not answer in channel %s: %s", message.channel.id, e)


def add_commands(bot: FaqBot) -> None:
    tree = bot.tree

    @tree.command(name="faq", description="Answer a common question about OpenRAC")
    @app_commands.describe(question="Pick a question, or type a few words to search")
    @app_commands.guild_only()
    async def faq_command(interaction: discord.Interaction, question: str) -> None:
        entry = bot.faq.by_id.get(question) or next(iter(bot.faq.search(question)), None)
        if entry is None:
            await interaction.response.send_message("I don't have an answer for that. Try fewer words.", ephemeral=True)
            return
        await interaction.response.defer()
        await interaction.followup.send(embed=await bot.answer_embed(entry, question, interaction.guild))

    @faq_command.autocomplete("question")
    async def faq_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=e.question[:100], value=e.id) for e in bot.faq.search(current)[:25]]

    @tree.command(name="progress", description="Live decompilation progress from openrac.dev")
    @app_commands.describe(game="Leave empty for every game")
    @app_commands.choices(game=[app_commands.Choice(name=GAME_TITLES[g], value=g) for g in GAMES])
    @app_commands.guild_only()
    async def progress_command(interaction: discord.Interaction, game: str | None = None) -> None:
        await interaction.response.defer()
        embed = discord.Embed(
            title="Decompilation progress", url=f"{SITE}/#progress", description=await bot.progress_text(game), colour=GOLD
        )
        embed.set_footer(text="Code decompiled, not how playable a game is · openrac.dev")
        await interaction.followup.send(embed=embed)

    @tree.command(name="autoanswer", description="Turn unprompted FAQ answers on or off in this channel")
    @app_commands.describe(on="True: answer common questions here without being asked")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def autoanswer_command(interaction: discord.Interaction, on: bool) -> None:
        bot.channels.set(interaction.channel_id, on)
        text = "I'll answer common questions in this channel." if on else "I'll stay quiet here unless someone asks me."
        await interaction.response.send_message(text, ephemeral=True)

    @tree.context_menu(name="Answer from FAQ")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def answer_menu(interaction: discord.Interaction, message: discord.Message) -> None:
        await interaction.response.send_message(view=AnswerPicker(bot, message), ephemeral=True)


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
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("No token found. Put DISCORD_TOKEN=your-token in a file named .env next to bot.py (see README.md).")
    data = Path(os.environ.get("DATA_DIR", HERE / "data"))
    bot = FaqBot(Faq.load(HERE / "faq.toml"), AutoChannels(data / "auto_channels.json"))
    bot.run(token, root_logger=True)


if __name__ == "__main__":
    main()
