"""Live decompilation progress from openrac.dev/progress.json."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import aiohttp

URL = "https://openrac.dev/progress.json"
CACHE_SECONDS = 300  # the site rebuilds the file at most this often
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


def select(projects: list[Project], game: str | None) -> list[Project]:
    """One game's projects (rac1 has two: PAL and NTSC-U), or all of them."""
    if game is None:
        return projects
    return [p for p in projects if p.id == game or (game == "rac1" and p.id == "rac1us")] or projects


def bar(percent: float, width: int = 12) -> str:
    filled = int(percent / 100 * width)
    return "█" * filled + "░" * (width - filled)


def render(projects: list[Project]) -> str:
    lines = []
    for p in projects:
        name = f"[{p.name}]({p.repository})" if p.repository else p.name
        if p.percent is None:
            lines.append(f"**{name}**\nNo numbers published")
            continue
        detail = f"`{bar(p.percent)}` **{p.percent:.2f}%** of code"
        if p.functions:
            detail += f" · {p.functions[0]:,} of {p.functions[1]:,} functions"
        if p.snapshot:
            detail += " · last known"
        lines.append(f"**{name}**\n{detail}")
    return "\n".join(lines)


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
