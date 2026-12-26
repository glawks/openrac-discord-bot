"""Answers reports people paste from the launcher ("OpenRAC: Going Commando stopped") in chat.

Whatever is in a report can be typed by anyone, so nothing is repeated in chat before it has been
cut down to a few known shapes. The report itself isn't stored: the button reads the message again.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import aiohttp
import discord

from faq import GAME_TITLES, Entry, Faq
from guide import GOLD, tickets_field
from tickets import Ticket, attached_text, exit_codes, frames_in, similar, visible_to

if TYPE_CHECKING:
    from bot import FaqBot

REPLIES, SECONDS = 3, 600  # how often one person's reports get a reply
PROGRAMS = {"rac1": "rac1", "rac2": "gc", "rac3": "uya", "rac4": "deadlocked"}
# What Windows itself means by a code. None of these names the cause.
CODES = {
    0xC0000409: "Windows uses it when a program stops itself after an internal error",
    0xC0000005: "the program used memory it shouldn't have",
    0xC0000135: "a file the program needs (a DLL) is missing",
    0xC000001D: "the processor doesn't support an instruction the program used",
}
# The launcher's three texts: launcher/src/lib/reports.ts and launcher/core/src/reports.rs in OpenRAC.
_HEADER = re.compile(r"^[\s>*]*OpenRAC: (?:(?P<title>[^\n*]{1,60}) stopped|the game stopped unexpectedly|a game session's log)[\s*]*$", re.M)
_FIELD = re.compile(
    r"^[\s>]*(?:[-*•]|\d+\.)?\s*(What happened|Where|Last place|Game state|When|Program|OpenRAC|Launcher|Game|System|Graphics|Session|Ended in a crash): (.+)$", re.M
)
_BOILERPLATE = re.compile(r"^\W*(The game's last lines:|The last warnings and errors:|\(The full report and log:|\[(info|debug|warning|error)\]|\d+\s.* 0x[0-9a-fA-F]{8,}|\(none\))")
_MOD = re.compile(r"\[mod ([\w.-]{1,40})\]")
_FAILED = (discord.HTTPException, aiohttp.ClientError, TimeoutError)
log = logging.getLogger("openrac-bot.crash")


def plain(text: str, limit: int = 90) -> str:
    """Only letters, digits and a little punctuation: no links, mentions or formatting."""
    return " ".join(re.sub(r"[^\w ().,'&+-]", " ", text).replace("_", " ").split())[:limit]


@dataclass(frozen=True)
class CrashReport:
    kind: str  # "code" (it ended, with no crash report), "closed", "crash" or "log"
    game: str | None
    program: str
    system: str | None
    system_text: str
    version: str
    reason: str
    place: str
    code: int | None
    mods: tuple[str, ...]
    frames: tuple[str, ...]
    own: str  # what the person wrote around the report

    @property
    def code_text(self) -> str:
        if self.code is None:
            return ""
        return f"{self.code} (0x{self.code & 0xFFFFFFFF:08X})" if self.code < 0 else str(self.code)

    def facts(self) -> list[tuple[str, str]]:
        found = (
            ("Game", GAME_TITLES.get(self.game, "")), ("Launcher", self.version), ("What happened", self.reason), ("Exit code", self.code_text), ("Where", self.place),
            ("System", self.system_text), ("Mods in the log", ", ".join(self.mods)),
        )
        return [(name, value) for name, value in found if value]

    def summary(self, url: str) -> str:
        lines = [f"{name}: {value}" for name, value in self.facts()]
        if self.program:
            lines.append(f"Program: {self.program}")
        if self.frames:
            lines.append("Top of the trace: " + ", ".join(self.frames[:4]))
        lines += [f"Full report: {url}", f"What I was doing: {self.own or '(add this)'}"]
        return "\n".join(lines).replace("`", "'")[:1500]


def parse(text: str) -> CrashReport | None:
    """Reads one of the launcher's texts, whether its Markdown survived the paste or not."""
    header = _HEADER.search(text)
    if not header:
        return None
    fields: dict[str, str] = {}
    for name, value in _FIELD.findall(text):
        fields.setdefault(name, value.strip())
    if not fields.keys() & {"What happened", "Ended in a crash"}:
        return None
    happened = fields.get("What happened", "")
    code = None
    if "a game session's log" in header[0]:
        kind = "log"
        reason = "the game crashed" if fields.get("Ended in a crash") == "yes" else ""
    elif header["title"] is None:
        kind, reason = "crash", plain(happened)
    elif codes := exit_codes(happened):
        kind, code = "code", codes[0]
        reason = "it ended without a crash report"
    else:
        kind, reason = "closed", "the game was closed"
    program = m[0] if (m := re.search(r"openrac-rac\d(?:-[a-z0-9]{1,12}){0,2}", text)) else ""
    title = f"{header['title'] or ''} {fields.get('Game', '')}".lower()
    game = PROGRAMS.get(program[8:12]) or next((g for g, name in GAME_TITLES.items() if g != "rac1" and name.lower() in title), None)
    if not game and "ratchet & clank" in title:
        game = "rac1"
    system_text = plain(fields.get("System", ""), 60)
    system = next((s for s, word in (("windows", "windows"), ("macos", "macos"), ("android", "android"), ("linux", "linux")) if word in system_text.lower()), None)
    if not system and (re.search(r"openrac-[\w-]+\.exe", text) or (code or 0) < 0):
        system, system_text = "windows", "Windows"
    version = re.search(r"launcher (\d[\w.+-]{0,39})", fields.get("OpenRAC", "")) or re.match(r"(\d[\w.+-]{0,39})", fields.get("Launcher", ""))
    own = [
        line.strip() for line in text.replace("```", "\n").splitlines()
        if re.search(r"[^\W\d_]", line) and not (_HEADER.match(line) or _FIELD.match(line) or _BOILERPLATE.match(line))
    ]
    return CrashReport(
        kind, game, program, system, system_text, version[1] if version else "", reason,
        plain(fields.get("Where") or fields.get("Last place") or "", 60), code,
        tuple(dict.fromkeys(_MOD.findall(text)))[:5], frames_in(text), " ".join(own)[:400],
    )


async def read(message: discord.Message) -> CrashReport | None:
    # Discord turns a paste over 2,000 characters into an attached text file.
    if found := parse(message.content):
        return found
    if text := await attached_text(message):
        return parse(f"{message.content}\n{text}")
    return None


def advice(report: CrashReport) -> list[str]:
    tips = []
    if report.kind == "code":
        meaning = CODES.get(report.code & 0xFFFFFFFF)
        tips.append(f"The exit code is `{report.code_text}`" + (f": {meaning}. It" if meaning else ". It") + " doesn't say what went wrong.")
    elif report.kind == "closed":
        tips.append("The launcher says the game was closed, not that it crashed. If it closed by itself, say so in your ticket.")
    if report.mods:
        names = ", ".join(f"`{m}`" for m in report.mods)
        tips.append(f"Mods were loaded ({names}). That doesn't mean one caused it. To find out, turn off the **Mods** switch under **Play** and do the same thing again.")
    else:
        tips.append("Using mods? Turn off the **Mods** switch under **Play** and try again.")
    if "-dev" in report.version:
        tips.append(f"`{report.version}` is a development build. Check whether it also happens on the stable version, and mention that in your ticket.")
    else:
        tips.append("In the launcher's **Settings**, press **Check now** to look for an update.")
    tips.append("On the game's page, open **Logs and crash reports** and choose **Save report**. It makes a .zip to attach to a ticket.")
    return tips


def matching(tickets: list[Ticket], report: CrashReport) -> list[tuple[str, list[Ticket]]]:
    """Tickets worth a look, under a heading that says how good a match they are."""
    tickets = [t for t in tickets if not (report.game and t.games) or report.game in t.games]
    groups, seen = [], set()

    def add(heading: str, found: list[Ticket]) -> None:
        if found := [t for t in found if t.id not in seen][:3]:
            seen.update(t.id for t in found)
            groups.append((heading, found))

    top = set(report.frames[:6])
    shared = sorted(((len(top & t.frames), t.id, t) for t in tickets), key=lambda s: s[:2], reverse=True)
    # One function in common says little: the game's main loop is in every trace.
    add("Tickets with a similar crash trace", [t for n, _, t in shared if n >= 2])
    add("Tickets that look similar", similar(tickets, report.own, f"crash {report.place}", report.game, report.system))
    if report.kind == "code":
        same = sorted((t for t in tickets if report.code in t.codes), key=lambda t: t.id, reverse=True)
        add("Tickets with the same exit code (the cause can differ)", same)
    return groups


def open_to_all_in(ticket: Ticket, channel, guild: discord.Guild) -> bool:
    """Whether everyone who can read a channel can also open a ticket, so its title may be shown there."""
    channel = getattr(channel, "parent", None) or channel
    readers = [r for r in guild.roles if not r.permissions.manage_messages and channel.permissions_for(r).view_channel]
    return bool(readers) and all(visible_to(ticket, r) for r in readers)


def known_fix(bot: FaqBot, guild: discord.Guild, report: CrashReport) -> Entry | None:
    """An answer that moderators wrote in Discord whose trigger fits the report."""
    written = Faq([e for e in bot.faq_for(guild.id).entries if e.id not in bot.builtin.by_id])
    # A mod's name works as a trigger whole ("rac2-model-swap-framework") or by its parts ("swap").
    names = [word for mod in report.mods for word in (mod.lower(), *mod.lower().split("-"))]
    return written.match(f"{report.own} {report.reason} {report.place} {report.code_text}", names)


def reply(bot: FaqBot, guild: discord.Guild, report: CrashReport, tickets: list[Ticket]) -> discord.Embed:
    from bot import link_channels

    title = "The game was closed" if report.kind == "closed" else "Game log" if report.kind == "log" and not report.reason else "The game stopped"
    facts = [value for name, value in report.facts() if name in ("Game", "Launcher", "Where")]
    embed = discord.Embed(title=title, description=" · ".join(facts) or None, colour=GOLD)
    if entry := known_fix(bot, guild, report):
        answer = link_channels(entry.answer, guild)
        embed.add_field(name=entry.question[:256], value=answer if len(answer) <= 900 else f"Type `/faq` and pick “{entry.question}”.", inline=False)
    embed.add_field(name="Try this", value="\n".join(f"{i}. {t}" for i, t in enumerate(advice(report), 1))[:1024], inline=False)
    for heading, found in matching(tickets, report):
        embed.add_field(name=heading, value=tickets_field(found), inline=False)
    return embed


async def answer(bot: FaqBot, message: discord.Message, report: CrashReport) -> None:
    tickets = []
    if bot.store.ticket_places:
        tickets = [t for t in await bot.tickets.readable(message.author) if open_to_all_in(t, message.channel, message.guild)]
    from bot import RemoveButton

    view = discord.ui.View(timeout=None)
    view.add_item(CrashButton())
    view.add_item(RemoveButton(message.author.id, "Remove"))
    await message.reply(embed=reply(bot, message.guild, report, tickets), view=view, mention_author=False)


class CrashButton(discord.ui.DynamicItem[discord.ui.Button], template=r"crash:ticket"):
    """Gives whoever presses it the matching tickets they can open and a summary, privately."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Prepare a ticket", style=discord.ButtonStyle.primary, custom_id="crash:ticket"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        from bot import link_channels

        bot: FaqBot = interaction.client
        if not bot.help_limit.allow(interaction.user.id):
            await interaction.response.send_message("That's a lot at once. Try again in a minute.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        source = interaction.message.reference
        try:
            message = await interaction.channel.fetch_message(source.message_id)
            report = await read(message)
        except (*_FAILED, AttributeError):
            report = None
        if report is None:
            await interaction.followup.send("I can't read that report any more. Paste it again, or use `/help`.", ephemeral=True)
            return
        groups = matching(await bot.tickets.readable(interaction.user), report) if bot.store.ticket_places else []
        embeds = []
        if groups:
            embed = discord.Embed(colour=GOLD, description="Is one of these your problem? Add your details there instead of opening a new one.")
            for heading, found in groups:
                embed.add_field(name=heading, value=tickets_field(found), inline=False)
            embeds = [embed]
        where = "Otherwise, open a ticket" if groups else "Open a ticket"
        await interaction.followup.send(
            link_channels(f"{where} in {{#open-ticket}} and paste this in. Say what you were doing, and attach the .zip from **Save report**.", interaction.guild)
            + f"\n```\n{report.summary(message.jump_url)}\n```",
            embeds=embeds, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
