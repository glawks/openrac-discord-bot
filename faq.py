"""The FAQ: loads faq.toml and finds the entry that answers a message."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

# How people name each game, by the id openrac.dev/progress.json gives it. Longest name wins.
GAMES: dict[str, tuple[str, ...]] = {
    "rac1": ("rac1", "rac 1", "r&c1", "r&c 1", "ratchet 1", "first game"),
    "gc": ("gc", "rac2", "rac 2", "r&c2", "r&c 2", "ratchet 2", "going commando", "locked and loaded"),
    "uya": ("uya", "rac3", "rac 3", "r&c3", "r&c 3", "ratchet 3", "up your arsenal"),
    "deadlocked": ("deadlocked", "dl", "rac4", "rac 4", "ratchet 4", "gladiator"),
    "gm": ("going mobile",),
    "sm": ("size matters",),
    "sac": ("secret agent clank", "sac"),
}
GAME_TITLES = {
    "rac1": "Ratchet & Clank", "gc": "Going Commando", "uya": "Up Your Arsenal", "deadlocked": "Deadlocked",
    "gm": "Going Mobile", "sm": "Size Matters", "sac": "Secret Agent Clank",
}
_NAMES = sorted(((n, g) for g, names in GAMES.items() for n in names), key=lambda x: -len(x[0]))

_QUESTION_START = {
    "what", "whats", "when", "whens", "where", "wheres", "why", "how", "hows", "who", "which", "is", "are",
    "can", "could", "do", "does", "did", "will", "should", "has", "have", "any", "anyone", "eta",
}
_FILLER = {"hi", "hey", "hello", "yo", "so", "ok", "okay", "sorry", "guys", "and", "but", "also", "btw", "um", "just"}
MAX_AUTO_LENGTH = 300

# Groups that must all be found in a message; any one word of a group will do.
Trigger = tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Entry:
    id: str
    question: str
    answer: str
    link: str | None
    progress: bool
    triggers: tuple[Trigger, ...]

    @property
    def triggers_text(self) -> str:
        return write_triggers(self.triggers)


def normalise(text: str) -> tuple[list[str], str | None]:
    """The message's words, with a game's name replaced by GAME, and which game it was."""
    text = re.sub(r"https?://\S+|<[@#:][^>]*>", " ", text.lower())
    text = re.sub(r"['’`]", "", text)
    game = None
    for name, game_id in _NAMES:
        text, n = re.subn(rf"(?<![\w&]){re.escape(name)}(?!\w)", " GAME ", text)
        if n and game is None:
            game = game_id
    return re.findall(r"[\w%-]+", text), game


def parse_triggers(lines: Iterable[str]) -> tuple[Trigger, ...]:
    """One trigger per line: words that must all be there, with | between choices."""
    parsed = (tuple(tuple(w if w == "GAME" else w.lower() for w in t.split("|")) for t in line.split()) for line in lines)
    return tuple(t for t in parsed if t)


def write_triggers(triggers: Iterable[Trigger]) -> str:
    return "\n".join(" ".join("|".join(group) for group in trigger) for trigger in triggers)


def find_game(text: str) -> str | None:
    return normalise(text)[1]


def is_question(text: str) -> bool:
    if "?" in re.sub(r"https?://\S+", "", text):
        return True
    words = [w for w in normalise(text)[0] if w not in _FILLER]
    return bool(words) and words[0] in _QUESTION_START


class Faq:
    def __init__(self, entries: list[Entry]):
        self.entries = entries
        self.by_id = {e.id: e for e in entries}

    @classmethod
    def load(cls, path: Path) -> Faq:
        raw = tomllib.loads(path.read_text(encoding="utf-8")).get("faq", [])
        if not raw:
            raise ValueError(f"{path} has no [[faq]] entries")
        entries = []
        for item in raw:
            unknown = set(item) - {"id", "question", "answer", "link", "progress", "triggers"}
            if unknown:
                raise ValueError(f"FAQ entry {item.get('id')!r}: unknown keys {sorted(unknown)}")
            entries.append(Entry(
                id=item["id"], question=item["question"], answer=item["answer"].strip(),
                link=item.get("link"), progress=item.get("progress", False), triggers=parse_triggers(item.get("triggers", [])),
            ))
        if len({e.id for e in entries}) != len(entries):
            raise ValueError("two FAQ entries share an id")
        return cls(entries)

    def match(self, text: str, also: Iterable[str] = ()) -> Entry | None:
        """The entry whose most specific trigger fits; the earlier entry wins a tie. `also` holds more words, used as they are."""
        return self.explain(text, also)[0]

    def explain(self, text: str, also: Iterable[str] = ()) -> tuple[Entry | None, Trigger | None]:
        """The entry that fits, and the trigger that found it."""
        words = [*normalise(text)[0], *also]
        best, best_trigger, best_size = None, None, 0
        for entry in self.entries:
            for trigger in entry.triggers:
                if len(trigger) > best_size and all(
                    any(fnmatchcase(w, option) for w in words for option in group) for group in trigger
                ):
                    best, best_trigger, best_size = entry, trigger, len(trigger)
        return best, best_trigger

    def auto_match(self, text: str) -> Entry | None:
        """Like match, but only for a short message that asks something."""
        if len(text) > MAX_AUTO_LENGTH or not is_question(text):
            return None
        return self.match(text)

    def search(self, query: str) -> list[Entry]:
        """Entries for a search box: those holding every typed word, best guess first."""
        q = query.lower().split()
        hits = [e for e in self.entries if all(w in f"{e.id} {e.question} {e.answer}".lower() for w in q)]
        guess = self.match(query) if q else None
        if guess:
            hits = [guess] + [e for e in hits if e is not guess]
        return hits
