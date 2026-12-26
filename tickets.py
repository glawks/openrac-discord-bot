"""Finds existing tickets like a new problem.

It reads the places moderators choose: forum posts, threads under a channel, or channels in a
category. Ticket text is only ever held in memory.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field

import aiohttp
import discord

from checks import COMMON
from faq import GAMES, normalise

REFRESH_SECONDS = 600
MAX_TICKETS = 300  # per server, newest first
MAX_TEXT = 8000  # characters read from one ticket
MAX_FILE = 64 * 1024  # bytes; a bigger text file is left alone
FIRST_MESSAGES = 5  # a ticket bot may post before the person does
MIN_SCORE = 0.3
SYSTEMS = {
    "windows": r"windows|win ?1[01]", "linux": r"linux|ubuntu|debian|fedora|arch|appimage", "deck": r"steam ?deck|steamos",
    "macos": r"mac|macos|macbook|osx|apple silicon", "android": r"android|phone|tablet|apk|adreno|mali",
}
_GAMES = {
    game: re.compile("|".join(rf"(?<![\w&]){re.escape(n)}(?!\w)" for n in names)) for game, names in GAMES.items()
}
_SYSTEMS = {s: re.compile(rf"\b(?:{p})\b") for s, p in SYSTEMS.items()}
_FAILED = (discord.HTTPException, aiohttp.ClientError, TimeoutError)
log = logging.getLogger("openrac-bot.tickets")


def exit_codes(text: str) -> list[int]:
    return [int(c) for c in re.findall(r"exit code (-?\d{1,10})\b", text)]


def frames_in(text: str) -> tuple[str, ...]:
    """The functions in a crash report's backtrace, newest first: '2  game  0x0000000104f1b3c0 func_001E99D8 + 832'."""
    found = re.findall(r"^\W*\d+\s.{0,80}?0x[0-9a-fA-F]{8,16} ([\w.]{3,60}) \+ \d+", text, re.M)
    return tuple(dict.fromkeys(found))[:12]


def stem(word: str) -> str:
    """Folds 'crashes', 'crashing' and 'crashed' into one word. Rough, but the same on both sides."""
    for end in ("ing", "ed", "es", "s"):
        if word.endswith(end) and len(word) - len(end) >= 4:
            return word[: -len(end)]
    return word.removesuffix("e") if len(word) > 4 else word


def words_of(text: str) -> set[str]:
    # Long mixes of letters and digits are addresses and hashes from logs.
    return {stem(w) for w in normalise(text)[0] if w not in COMMON and w != "GAME" and len(w) > 1 and not re.search(r"\d.*\d.*\d.*\d", w)}


def games_in(text: str) -> set[str]:
    return {g for g, names in _GAMES.items() if names.search(text.lower())}


def systems_in(text: str) -> set[str]:
    return {s for s, names in _SYSTEMS.items() if names.search(text.lower())}


@dataclass
class Ticket:
    id: int
    title: str
    url: str
    note: str  # its tags, or that it is closed
    channel: object  # the channel whose permissions decide who may see it
    last_message: int | None = None  # its newest message, to notice when a short ticket grows
    full: bool = False  # the first messages have all been read, so there is nothing more to read
    text: str = ""
    title_words: set[str] = field(default_factory=set)
    words: set[str] = field(default_factory=set)
    games: set[str] = field(default_factory=set)
    systems: set[str] = field(default_factory=set)
    codes: set[int] = field(default_factory=set)
    frames: set[str] = field(default_factory=set)

    def read(self, text: str) -> Ticket:
        self.text = text[:MAX_TEXT]
        self.codes, self.frames = set(exit_codes(self.text)), set(frames_in(self.text))
        # A pasted log is mostly the same words in every ticket.
        said = re.sub(r"^\W*\[(info|debug|warning|error)\].*$", "", self.text, flags=re.M)
        everything = f"{self.title}\n{said}"
        self.title_words, self.words = words_of(self.title), words_of(everything)
        self.games, self.systems = games_in(everything), systems_in(everything)
        return self


def similar(tickets: list[Ticket], text: str, extra: str = "", game: str | None = None, system: str | None = None, limit: int = 4) -> list[Ticket]:
    """The tickets most like a description, best first. Rare words count more than common ones."""
    wanted = words_of(text)
    hints = words_of(extra) - wanted
    seen_in = Counter(w for t in tickets for w in t.words)

    def weight(word: str) -> float:
        n = max(seen_in[word], 1)
        return math.log(1 + (len(tickets) - n + 0.5) / (n + 0.5))

    # The kind of problem helps a little; the person's own words decide.
    weights = {w: weight(w) for w in wanted} | {w: weight(w) * 0.3 for w in hints}
    total = sum(weights.values())
    if not wanted or not total:
        return []
    scored = []
    for t in tickets:
        if not wanted & t.words:
            continue
        score = sum(v * (1.3 if w in t.title_words else 1) for w, v in weights.items() if w in t.words) / total
        if game and t.games:
            score *= 1.2 if game in t.games else 0.4
        if system and t.systems:
            family = {"linux", "deck"} if system in ("linux", "deck") else {system}
            score *= 1.1 if family & t.systems else 0.8
        if score >= MIN_SCORE:
            scored.append((score, t.id, t))
    return [t for _, _, t in sorted(scored, key=lambda s: s[:2], reverse=True)[:limit]]


def visible_to(ticket: Ticket, member: discord.Member | discord.Role) -> bool:
    allowed = ticket.channel.permissions_for(member)
    return allowed.view_channel and allowed.read_message_history


def message_text(message: discord.Message) -> str:
    """A message's words, including the cards that ticket bots post."""
    parts = [message.content]
    for e in message.embeds:
        parts += [e.title, e.description, *(f"{f.name} {f.value}" for f in e.fields)]
    return "\n".join(p for p in parts if p)


async def attached_text(message: discord.Message) -> str:
    """A small attached text file, such as the message.txt Discord makes of a long paste."""
    for a in message.attachments[:3]:
        if a.filename.lower().endswith(".txt") and a.size <= MAX_FILE:
            try:
                return (await a.read()).decode("utf-8", "replace")
            except _FAILED:
                return ""
    return ""


class TicketIndex:
    """What the bot has read of each server's tickets."""

    def __init__(self, store):
        self._store = store
        self._tickets: dict[int, dict[int, Ticket]] = {}
        self._read_at: dict[int, float] = {}
        self._running: dict[int, asyncio.Task] = {}

    def forget(self, guild_id: int) -> None:
        """Call when the chosen places change."""
        self._tickets.pop(guild_id, None)
        self._read_at.pop(guild_id, None)
        if task := self._running.pop(guild_id, None):
            task.cancel()

    async def find(self, member: discord.Member, text: str, extra: str, game: str | None, system: str | None) -> list[Ticket]:
        return similar(await self.readable(member), text, extra, game, system)

    async def readable(self, member: discord.Member) -> list[Ticket]:
        """Every known ticket this person can open."""
        guild = member.guild
        if time.monotonic() - self._read_at.get(guild.id, float("-inf")) > REFRESH_SECONDS:
            if guild.id not in self._running:
                self._running[guild.id] = asyncio.create_task(self._refresh(guild))
            # Nobody should wait long: use what has been read so far and let the rest carry on.
            await asyncio.wait({self._running[guild.id]}, timeout=8)
        # Check each ticket against this person, so one they can't open is never even named.
        return [t for t in self._tickets.get(guild.id, {}).values() if visible_to(t, member)]

    async def _refresh(self, guild: discord.Guild) -> None:
        try:
            known = self._tickets.setdefault(guild.id, {})
            found = await self._list(guild)
            for gone in known.keys() - {t.id for t, _ in found}:
                del known[gone]
            for ticket, channel in found:
                old = known.get(ticket.id)
                ticket.last_message = channel.last_message_id
                if old and (old.full or old.last_message == ticket.last_message):
                    ticket.full = old.full
                    known[ticket.id] = ticket.read(old.text)  # the title or tags may have changed
                    continue
                try:
                    texts = [f"{message_text(m)}\n{await attached_text(m)}" async for m in channel.history(limit=FIRST_MESSAGES, oldest_first=True)]
                except _FAILED:
                    continue
                ticket.full = len(texts) == FIRST_MESSAGES
                known[ticket.id] = ticket.read("\n".join(texts))
            self._read_at[guild.id] = time.monotonic()
        except Exception:
            log.exception("could not read the tickets of server %s", guild.id)
        finally:
            if self._running.get(guild.id) is asyncio.current_task():
                del self._running[guild.id]

    async def _list(self, guild: discord.Guild) -> list[tuple[Ticket, discord.abc.Messageable]]:
        places = [c for c in map(guild.get_channel, self._store.ticket_places) if c]
        found: dict[int, tuple[Ticket, discord.abc.Messageable]] = {}
        parents = {}
        for place in places:
            if isinstance(place, discord.CategoryChannel):
                for c in place.text_channels:
                    # The channel people open tickets from is not a ticket.
                    if not c.name.endswith("open-ticket"):
                        found[c.id] = (Ticket(c.id, c.name.replace("-", " "), c.jump_url, "", c), c)
            else:
                parents[place.id] = place
        threads = [t for t in await guild.active_threads() if t.parent_id in parents] if parents else []
        for place in parents.values():
            try:
                threads += [t async for t in place.archived_threads(limit=100)]
            except _FAILED as e:
                log.warning("could not list old tickets in channel %s: %r", place.id, e)
        for t in threads:
            if t.is_private():
                continue  # its parent's permissions don't say who may see it
            tags = [tag.name for tag in t.applied_tags]
            note = ", ".join(tags + (["closed"] if t.locked else []))
            found[t.id] = (Ticket(t.id, t.name, t.jump_url, note, parents[t.parent_id]), t)
        return [found[i] for i in sorted(found, reverse=True)[:MAX_TICKETS]]
