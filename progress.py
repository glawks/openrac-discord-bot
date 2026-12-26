"""Live decompilation progress from openrac.dev/progress.json."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import aiohttp

from faq import GAME_TITLES

URL = "https://openrac.dev/progress.json"
CACHE_SECONDS = 300  # the site rebuilds the file at most this often
STATUSES = {"ready": "🟢 Ready to play", "dev": "🟡 In development", "no": "🔴 Not playable yet"}
# Until a moderator changes them in /panel.
START_STATUSES = {"rac1": "ready", "gc": "ready", "uya": "dev", "deadlocked": "dev", "gm": "no", "sm": "no", "sac": "no"}
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    repository: str | None
    done: int | None
    total: int | None
    functions: tuple[int, int] | None
    snapshot: bool

    @property
    def percent(self) -> float | None:
        if self.done is None or not self.total:
            return None
        value = self.done / self.total * 100
        # Never round an unfinished project up to 100%.
        return value if self.done >= self.total else min(value, 99.99)


def parse(data: dict) -> list[Project]:
    names = [p["game"] for p in data["projects"]]
    projects = []
    for p in data["projects"]:
        progress = p.get("progress") or {}
        code = progress.get("code") or {}
        functions = progress.get("functions") or {}
        counts = (functions.get("done"), functions.get("total"))
        name = p["game"]
        if names.count(name) > 1 and p.get("region"):
            name = f"{name} ({p['region']})"
        projects.append(Project(
            id=p["id"], name=name, repository=p.get("repository"),
            done=code.get("done"), total=code.get("total"),
            functions=counts if None not in counts else None,
            snapshot=bool(progress.get("snapshot")),
        ))
    if not projects:
        raise ValueError("progress.json lists no projects")
    return projects


def game_of(project: Project) -> str:
    return "rac1" if project.id == "rac1us" else project.id


def select(projects: list[Project], game: str | None) -> list[Project]:
    """One game's projects (rac1 has two: PAL and NTSC-U), or all of them."""
    if game is None:
        return projects
    return [p for p in projects if game_of(p) == game] or projects


def bar(percent: float, width: int = 12) -> str:
    filled = int(percent / 100 * width)
    return "█" * filled + "░" * (width - filled)


def render(projects: list[Project], statuses: dict[str, str], bars: bool = False) -> str:
    """Whether each game can be played, with its decomp number in small print: 100% decompiled isn't playable."""
    lines = []
    for p in projects:
        name = f"[{p.name}]({p.repository})" if p.repository else p.name
        lines.append(f"**{name}**")
        if status := statuses.get(game_of(p)):
            lines.append(STATUSES[status])
        lines.append(f"-# {numbers(p, bars)}")
    return "\n".join(lines)


def numbers(p: Project, bars: bool = False) -> str:
    if p.percent is None:
        return "No decomp numbers published"
    text = (f"`{bar(p.percent)}` " if bars else "") + f"Decomp: {p.percent:.2f}% of code"
    if p.functions:
        text += f" · {p.functions[0]:,} of {p.functions[1]:,} functions"
    return text + (" · last known" if p.snapshot else "")


def status_list(statuses: dict[str, str]) -> str:
    """The games under each status, for {games} in an answer."""
    groups = ((label, [GAME_TITLES[g] for g in GAME_TITLES if statuses.get(g) == s]) for s, label in STATUSES.items())
    return "\n".join(f"**{label}:** {', '.join(games)}" for label, games in groups if games)


def status_line(game: str, statuses: dict[str, str]) -> str:
    """Opens an answer about one game."""
    name = GAME_TITLES[game]
    return {
        "ready": f"🟢 **{name} is ready to play.** Get it at <https://openrac.dev/install>.",
        "dev": f"🟡 **{name} is in development.** It isn't ready to play yet.",
        "no": f"🔴 **{name} isn't playable yet.**",
    }[statuses[game]]


class ProgressClient:
    """Fetches progress, at most once per CACHE_SECONDS, and keeps the last good answer."""

    def __init__(self, session: aiohttp.ClientSession, url: str = URL):
        self._session, self._url = session, url
        self._projects: list[Project] | None = None
        self._tried = float("-inf")
        self._fresh = False
        self._lock = asyncio.Lock()

    async def get(self) -> tuple[list[Project] | None, bool]:
        """The projects (None if never loaded) and whether they are current."""
        async with self._lock:
            if time.monotonic() - self._tried >= (CACHE_SECONDS if self._fresh else 30):
                self._tried = time.monotonic()
                try:
                    async with self._session.get(self._url, timeout=aiohttp.ClientTimeout(total=8)) as res:
                        res.raise_for_status()
                        self._projects = parse(await res.json())
                    self._fresh = True
                except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as e:
                    self._fresh = False
                    log.warning("could not read %s: %r", self._url, e)
            return self._projects, self._fresh
