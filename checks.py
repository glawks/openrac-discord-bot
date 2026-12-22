"""Checks on text that moderators write, and cleaning of text that members write."""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from faq import normalise, parse_triggers

MAX_QUESTION, MAX_ANSWER, MAX_TRIGGERS = 200, 2000, 4000
MAX_TRIGGER_COUNT = 25  # what one Discord menu can show
# The bot speaks for the project, so a hijacked moderator account must not be able to make it hand out
# scam links. ALLOWED_LINK_DOMAINS adds more, separated by commas. Subdomains are included.
LINK_DOMAINS = ("openrac.dev", "github.com", "discord.com", "bytematch.dev", "youtube.com", "youtu.be")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s<>)\]]*", re.I)
_INVITE = re.compile(r"discord(?:app)?\.(?:gg|com/invite)\b", re.I)
_COMMON = frozenset(
    "a an and any anyone are at be can could did do does for from get got had has have how i in is it me my no not of "
    "on or should so that the there they this to was we what whats when where which who why will with yes you your".split()
)
# Words that make an unanswered question worth keeping when nobody asked the bot directly.
_TOPIC = re.compile(
    r"GAME|openrac|decomp\w*|recomp\w*|port|ports|ported|launcher|mods?|modding|isos?|roms?|dis[ck]s?|emulat\w*|pcsx2|"
    r"install\w*|download\w*|crash\w*|bugs?|saves?|textures?|multiplayer|controllers?|fps|matching|matched|ghidra"
)


def link_domains() -> tuple[str, ...]:
    extra = os.environ.get("ALLOWED_LINK_DOMAINS", "")
    return LINK_DOMAINS + tuple(d.strip().lower().lstrip(".") for d in extra.split(",") if d.strip(" ."))


def _link_ok(url: str) -> bool:
    if not url.lower().startswith("https://") or "\\" in url:
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return False
    if "@" in parts.netloc or not re.fullmatch(r"[a-z0-9.-]+", host):
        return False
    return any(host == d or host.endswith("." + d) for d in link_domains())


def link_problem(text: str) -> str | None:
    bad = [u for u in _URL.findall(text) if not _link_ok(u)]
    if bad or _INVITE.search(text) or re.search(r"\]\((?!\s*<?https://)", text, re.I):
        return "Links must start with https:// and go to: " + ", ".join(link_domains()) + ". Server invites aren't allowed."
    return None


def answer_problems(question: str, answer: str, link: str | None, triggers: str) -> list[str]:
    """Why an answer can't be saved, in words for the moderator. Empty when it is fine."""
    problems = []
    if not question or len(question) > MAX_QUESTION or "\n" in question:
        problems.append(f"The question must be one line of at most {MAX_QUESTION} characters.")
    if not answer or len(answer) > MAX_ANSWER:
        problems.append(f"The answer must have between 1 and {MAX_ANSWER} characters.")
    if link and not re.fullmatch(r"https://\S+", link):
        problems.append("The title link must be one address starting with https://.")
    text = "\n".join(filter(None, (question, answer, link)))
    if problem := link_problem(text):
        problems.append(problem)
    problems += trigger_problems(triggers)
    return problems


def trigger_problems(text: str) -> list[str]:
    problems = []
    if len(text) > MAX_TRIGGERS or len(text.splitlines()) > MAX_TRIGGER_COUNT:
        return [f"An answer can have at most {MAX_TRIGGER_COUNT} triggers."]
    for trigger in parse_triggers(text.splitlines()):
        for group in trigger:
            for word in group:
                if word != "GAME" and not re.fullmatch(r"[\w%-]+|[\w%-]{3,}\*", word):
                    problems.append(f"\"{word[:30]}\" isn't a word I can listen for. Use only letters and numbers, and * only after 3 or more letters.")
        if len(trigger) == 1 and any(w in _COMMON or w == "GAME" for w in trigger[0]):
            problems.append(f"\"{'|'.join(trigger[0])[:30]}\" alone would match almost everything. Ask for another word along with it.")
    return problems[:3]


def clean_question(text: str) -> tuple[str, str] | None:
    """A member's question without links, mentions, addresses or numbers, and a key that groups similar ones."""
    text = re.sub(r"https?://\S+|<[^>]*>|\S+@\S+|\d[\d\s().-]{5,}\d", " ", text)
    text = re.sub(r"\s+", " ", text).strip()[:150]
    words = {w for w in normalise(text)[0] if w not in _COMMON}
    return (" ".join(sorted(words)), text) if words else None


def on_topic(text: str) -> bool:
    return any(_TOPIC.fullmatch(w) for w in normalise(text)[0])
