"""/help: a short form, known fixes, similar tickets, and a summary ready for a new one."""

from __future__ import annotations

import logging
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from faq import GAME_TITLES

if TYPE_CHECKING:
    from bot import FaqBot
    from tickets import Ticket

GOLD = 0xFFB443
SYSTEMS = {"windows": "Windows", "linux": "Linux", "deck": "Steam Deck", "macos": "macOS", "android": "Android"}
ASKS, SECONDS = 4, 60  # how often one person can open the form
log = logging.getLogger("openrac-bot.guide")


@dataclass(frozen=True)
class Problem:
    id: str
    label: str
    words: str
    tips: tuple[str, ...]
    more: dict[str, tuple[str, ...]]  # extra tips by system

    def tips_for(self, system: str) -> tuple[str, ...]:
        # Those for one system are the most likely to help, so they come first.
        return self.more.get(system, ()) + self.tips


def load_problems(path: Path) -> dict[str, Problem]:
    problems = {}
    for item in tomllib.loads(path.read_text(encoding="utf-8"))["problem"]:
        unknown = set(item) - {"id", "label", "words", "tips", *SYSTEMS}
        if unknown or item["id"] in problems:
            raise ValueError(f"{path.name}: problem {item['id']!r} is repeated or has unknown keys {sorted(unknown)}")
        more = {s: tuple(item[s]) for s in SYSTEMS if s in item}
        problems[item["id"]] = Problem(item["id"], item["label"], item["words"], tuple(item["tips"]), more)
    return problems


@dataclass(frozen=True)
class Report:
    game: str
    system: str
    problem: Problem
    details: str
    version: str

    def summary(self, titles: dict[str, str]) -> str:
        """Plain text to copy into a ticket. Shown in a code block, so it must not be able to close it."""
        lines = [
            f"Game: {titles.get(self.game, 'The launcher, or not sure')}",
            f"System: {SYSTEMS[self.system]}",
            f"Problem: {self.problem.label}",
            *([f"Launcher version: {self.version}"] if self.version else []),
            f"What happens: {self.details}",
        ]
        return "\n".join(lines).replace("`", "'")


def options(choices: dict[str, str]) -> list[discord.SelectOption]:
    return [discord.SelectOption(label=label, value=value) for value, label in choices.items()]


class HelpForm(discord.ui.Modal, title="Get help"):
    def __init__(self, bot: FaqBot):
        super().__init__(timeout=1800)
        self.bot = bot
        games = {g: t for g, t in GAME_TITLES.items() if g != "gm"} | {"none": "The launcher, or not sure"}
        self.game = discord.ui.Select(options=options(games))
        self.system = discord.ui.Select(options=options(SYSTEMS))
        self.problem = discord.ui.Select(options=options({p.id: p.label for p in bot.problems.values()}))
        self.details = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, min_length=10, max_length=800,
            placeholder="It closes by itself when I land on Novalis. It started after the last update.",
        )
        self.version = discord.ui.TextInput(required=False, max_length=40, placeholder="1.2.0")
        for text, item in (
            ("Which game?", self.game), ("What do you play on?", self.system), ("What kind of problem is it?", self.problem),
            ("What happens, and when?", self.details), ("Launcher version, if you know it", self.version),
        ):
            self.add_item(discord.ui.Label(text=text, component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        report = Report(
            self.game.values[0], self.system.values[0], self.bot.problems[self.problem.values[0]],
            self.details.value.strip(), " ".join(self.version.value.split()),
        )
        game = report.game if report.game in GAME_TITLES else None
        tickets = []
        if self.bot.store.ticket_places:
            tickets = await self.bot.tickets.find(interaction.user, report.details, report.problem.words, game, report.system)
        await interaction.followup.send(
            embed=result(self.bot, interaction.guild, report, tickets), view=ResultView(self.bot, report, tickets), ephemeral=True
        )


def tickets_field(tickets: list[Ticket]) -> str:
    lines = []
    for t in tickets:
        title = discord.utils.escape_markdown(re.sub(r"[\[\]\n]", " ", t.title))[:90]
        lines.append(f"- [{title}]({t.url})" + (f" ({discord.utils.escape_markdown(t.note)[:60]})" if t.note else ""))
    return "\n".join(lines)[:850]


def result(bot: FaqBot, guild: discord.Guild, report: Report, tickets: list[Ticket]) -> discord.Embed:
    from bot import link_channels

    embed = discord.Embed(title="Before you open a ticket", colour=GOLD)
    tips = "\n".join(f"{i}. {tip}" for i, tip in enumerate(report.problem.tips_for(report.system), 1))
    embed.add_field(name="Try this first", value=tips[:1024], inline=False)
    # Moderators can add answers in Discord, so this is also how they add a fix of their own.
    if entry := bot.faq_for(guild.id).match(report.details):
        if entry.id != "report-bug":
            answer = link_channels(entry.answer, guild)
            short = answer if len(answer) <= 700 else f"Type `/faq` and pick “{entry.question}”."
            embed.add_field(name=entry.question[:256], value=short, inline=False)
    if tickets:
        embed.add_field(
            name="Tickets that look similar",
            value=tickets_field(tickets) + "\n\nIs one of them your problem? Add your details there instead of opening a new one.", inline=False,
        )
    return embed


class ResultView(discord.ui.View):
    def __init__(self, bot: FaqBot, report: Report, tickets: list[Ticket]):
        super().__init__(timeout=840)
        self.bot, self.report = bot, report
        self.new.label = "None of these, open a new ticket" if tickets else "Still need help"
        if not tickets:
            self.remove_item(self.add)

    async def _show(self, interaction: discord.Interaction, text: str) -> None:
        from bot import link_channels

        crash = "\nIf the game crashed, attach the crash report too: on the game's page in the launcher, choose **Save report**." if self.report.problem.id == "crash" else ""
        summary = self.report.summary(GAME_TITLES)
        await interaction.response.send_message(
            f"{link_channels(text, interaction.guild)}\n```\n{summary}\n```{crash}", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="One of these is my problem", style=discord.ButtonStyle.primary)
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, "Open that ticket from the links above, paste this in, and add anything that's different for you.")

    @discord.ui.button(label="Still need help")
    async def new(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._show(interaction, "Open a ticket in {#open-ticket} and paste this in.")


class HelpButton(discord.ui.DynamicItem[discord.ui.Button], template=r"help:start"):
    """Opens the form. Moderators can post it in a channel, and it keeps working after a restart."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Get help", style=discord.ButtonStyle.primary, custom_id="help:start"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        await open_form(interaction)


async def open_form(interaction: discord.Interaction) -> None:
    bot: FaqBot = interaction.client
    if not bot.help_limit.allow(interaction.user.id):
        await interaction.response.send_message("That's a lot at once. Try again in a minute.", ephemeral=True)
        return
    await interaction.response.send_modal(HelpForm(bot))


def help_message() -> tuple[discord.Embed, discord.ui.View]:
    embed = discord.Embed(
        title="Something not working?", colour=GOLD,
        description="Press **Get help** and answer a few questions. I'll suggest fixes and look for tickets like yours, and only you will see it.",
    )
    view = discord.ui.View(timeout=None)
    view.add_item(HelpButton())
    return embed, view


def add_commands(bot: FaqBot) -> None:
    @bot.tree.command(name="help", description="Something not working? Get known fixes and find similar tickets")
    @app_commands.guild_only()
    async def help_command(interaction: discord.Interaction) -> None:
        await open_form(interaction)
