"""What the bot remembers, in one SQLite file. Everything is kept per server, so no server can change another's."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

MISSED_DAYS = 30
MISSED_MAX = 200  # per server

SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_channels (channel_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS pin_forums (channel_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS ticket_places (channel_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS crash_channels (channel_id INTEGER PRIMARY KEY);
-- Pins made through the bot, so people can only unpin their own.
CREATE TABLE IF NOT EXISTS pins (message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL);
-- Every edit is a new row and stays, so there is a record of who changed what. The newest row that
-- wasn't undone is the current answer.
CREATE TABLE IF NOT EXISTS edits (
    n INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, entry_id TEXT NOT NULL,
    question TEXT NOT NULL, answer TEXT NOT NULL, link TEXT, triggers TEXT NOT NULL,
    progress INTEGER NOT NULL, removed INTEGER NOT NULL, editor_id INTEGER NOT NULL, at REAL NOT NULL,
    undone_by INTEGER
);
CREATE INDEX IF NOT EXISTS edits_by_entry ON edits (guild_id, entry_id, n);
-- No column for who asked, on purpose.
CREATE TABLE IF NOT EXISTS missed (
    guild_id INTEGER NOT NULL, key TEXT NOT NULL, text TEXT NOT NULL, count INTEGER NOT NULL, last REAL NOT NULL,
    PRIMARY KEY (guild_id, key)
);
CREATE TABLE IF NOT EXISTS updates (
    guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, seen TEXT NOT NULL, posted REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL, at REAL NOT NULL, text TEXT NOT NULL, folder TEXT NOT NULL,
    posting INTEGER NOT NULL DEFAULT 0, held TEXT
);
CREATE TABLE IF NOT EXISTS game_status (
    guild_id INTEGER NOT NULL, game TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY (guild_id, game)
);
CREATE TABLE IF NOT EXISTS timezones (guild_id INTEGER PRIMARY KEY, zone TEXT NOT NULL);
"""


@dataclass(frozen=True)
class Edit:
    entry_id: str
    question: str
    answer: str
    link: str | None
    triggers: str
    progress: bool
    removed: bool


@dataclass(frozen=True)
class Post:
    id: int
    guild_id: int
    channel_id: int
    author_id: int
    at: float
    text: str
    folder: str
    held: str | None  # why it waits for a moderator instead of the clock


class Store:
    def __init__(self, folder: Path):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._db = sqlite3.connect(folder / "bot.db", isolation_level=None)
        self._db.execute("PRAGMA secure_delete = ON")  # overwrite deleted text in the file
        self._db.executescript(SCHEMA)
        old = folder / "auto_channels.json"  # the first version's file
        if old.exists():
            for channel_id in json.loads(old.read_text()):
                self.set_auto(channel_id, True)
            old.unlink()
        self.auto_channels = self._channels("auto_channels")
        self.pin_forums = self._channels("pin_forums")
        self.ticket_places = self._channels("ticket_places")
        self.crash_channels = self._channels("crash_channels")

    def close(self) -> None:
        self._db.close()

    # Channels where something is switched on. A channel's ID is unique across Discord.

    def _channels(self, table: str) -> set[int]:
        return {row[0] for row in self._db.execute(f"SELECT channel_id FROM {table}")}

    def _set_channel(self, table: str, channel_id: int, on: bool) -> set[int]:
        sql = f"INSERT OR IGNORE INTO {table} VALUES (?)" if on else f"DELETE FROM {table} WHERE channel_id = ?"
        self._db.execute(sql, (channel_id,))
        return self._channels(table)

    def set_auto(self, channel_id: int, on: bool) -> None:
        """Unprompted answers."""
        self.auto_channels = self._set_channel("auto_channels", channel_id, on)

    def set_pin_forum(self, channel_id: int, on: bool) -> None:
        """Forums where people may pin in their own threads."""
        self.pin_forums = self._set_channel("pin_forums", channel_id, on)

    def set_ticket_place(self, channel_id: int, on: bool) -> None:
        """Forums, channels with threads, or categories that hold tickets."""
        self.ticket_places = self._set_channel("ticket_places", channel_id, on)

    def set_crash_channel(self, channel_id: int, on: bool) -> None:
        """Where the bot replies to pasted crash reports."""
        self.crash_channels = self._set_channel("crash_channels", channel_id, on)

    def add_pin(self, message_id: int, user_id: int) -> None:
        self._db.execute("INSERT OR REPLACE INTO pins VALUES (?, ?)", (message_id, user_id))

    def pinned_by(self, message_id: int) -> int | None:
        row = self._db.execute("SELECT user_id FROM pins WHERE message_id = ?", (message_id,)).fetchone()
        return row[0] if row else None

    def forget_pin(self, message_id: int) -> None:
        self._db.execute("DELETE FROM pins WHERE message_id = ?", (message_id,))

    # Edited answers

    def edits(self, guild_id: int) -> list[Edit]:
        """The current edit of every entry this server changed, newest first."""
        rows = self._db.execute(
            "SELECT entry_id, question, answer, link, triggers, progress, removed FROM edits WHERE n IN "
            "(SELECT MAX(n) FROM edits WHERE guild_id = ? AND undone_by IS NULL GROUP BY entry_id) ORDER BY n DESC",
            (guild_id,),
        )
        return [Edit(*r[:5], bool(r[5]), bool(r[6])) for r in rows]

    def add_edit(self, guild_id: int, edit: Edit, editor_id: int) -> None:
        self._db.execute(
            "INSERT INTO edits (guild_id, entry_id, question, answer, link, triggers, progress, removed, editor_id, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, edit.entry_id, edit.question, edit.answer, edit.link, edit.triggers, edit.progress,
             edit.removed, editor_id, time.time()),
        )

    def undo_edit(self, guild_id: int, entry_id: str, editor_id: int) -> str | None:
        """Takes back the newest edit of an entry. Returns the question it had, or None if there was no edit."""
        row = self._db.execute(
            "SELECT n, question FROM edits WHERE guild_id = ? AND entry_id = ? AND undone_by IS NULL ORDER BY n DESC LIMIT 1",
            (guild_id, entry_id),
        ).fetchone()
        if row is None:
            return None
        self._db.execute("UPDATE edits SET undone_by = ? WHERE n = ?", (editor_id, row[0]))
        return row[1]

    # Missed questions

    def add_missed(self, guild_id: int, key: str, text: str) -> None:
        now = time.time()
        self._db.execute(
            "INSERT INTO missed VALUES (?, ?, ?, 1, ?) ON CONFLICT DO UPDATE SET count = count + 1, last = excluded.last",
            (guild_id, key, text, now),
        )
        self.expire_missed()
        # Full: drop the rarest and oldest, but never the one just asked.
        self._db.execute(
            "DELETE FROM missed WHERE guild_id = ?1 AND key != ?2 AND key NOT IN "
            "(SELECT key FROM missed WHERE guild_id = ?1 AND key != ?2 ORDER BY count DESC, last DESC LIMIT ?3)",
            (guild_id, key, MISSED_MAX - 1),
        )

    def expire_missed(self) -> None:
        self._db.execute("DELETE FROM missed WHERE last < ?", (time.time() - MISSED_DAYS * 86400,))

    def missed(self, guild_id: int, limit: int = 25) -> list[tuple[str, str, int]]:
        """(key, text, times asked), most asked first."""
        self.expire_missed()
        return self._db.execute(
            "SELECT key, text, count FROM missed WHERE guild_id = ? ORDER BY count DESC, last DESC LIMIT ?", (guild_id, limit)
        ).fetchall()

    def clear_missed(self, guild_id: int, key: str | None = None) -> None:
        self._db.execute("DELETE FROM missed WHERE guild_id = ?1 AND (?2 IS NULL OR key = ?2)", (guild_id, key))

    # Progress updates

    def set_updates(self, guild_id: int, channel_id: int | None, seen: dict[str, float] | None = None) -> None:
        if channel_id is None:
            self._db.execute("DELETE FROM updates WHERE guild_id = ?", (guild_id,))
        else:
            self._db.execute(
                "INSERT OR REPLACE INTO updates VALUES (?, ?, ?, ?)", (guild_id, channel_id, json.dumps(seen or {}), 0.0)
            )

    def updates(self) -> list[tuple[int, int, dict[str, float], float]]:
        """(server, channel, percentages already announced, when a post was last made)."""
        return [(g, c, json.loads(s), t) for g, c, s, t in self._db.execute("SELECT guild_id, channel_id, seen, posted FROM updates")]

    def save_seen(self, guild_id: int, seen: dict[str, float], posted: float) -> None:
        self._db.execute("UPDATE updates SET seen = ?, posted = ? WHERE guild_id = ?", (json.dumps(seen), posted, guild_id))

    # Scheduled posts

    _POST = "SELECT id, guild_id, channel_id, author_id, at, text, folder, held FROM posts "

    def add_post(self, guild_id: int, channel_id: int, author_id: int, at: float, text: str, folder: str) -> Post:
        n = self._db.execute(
            "INSERT INTO posts (guild_id, channel_id, author_id, at, text, folder) VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, author_id, at, text, folder),
        ).lastrowid
        return self.post(n, guild_id)

    def post(self, post_id: int, guild_id: int) -> Post | None:
        row = self._db.execute(self._POST + "WHERE id = ? AND guild_id = ? AND NOT posting", (post_id, guild_id)).fetchone()
        return Post(*row) if row else None

    def posts(self, guild_id: int | None = None, due: float | None = None) -> list[Post]:
        """Every post, one server's, or those whose time has come and that nothing holds back."""
        sql, args = self._POST + "WHERE 1", []
        if guild_id is not None:
            sql, args = sql + " AND guild_id = ?", [guild_id]
        if due is not None:
            sql, args = sql + " AND at <= ? AND held IS NULL AND NOT posting", args + [due]
        return [Post(*row) for row in self._db.execute(sql + " ORDER BY at", args)]

    def change_post(self, post_id: int, author_id: int, *, at: float | None = None, text: str | None = None,
                    folder: str | None = None) -> Post | None:
        """Changes a waiting post and makes the person who changed it answer for it. None if it is gone."""
        done = self._db.execute(
            "UPDATE posts SET author_id = ?, held = NULL, at = COALESCE(?, at), text = COALESCE(?, text), "
            "folder = COALESCE(?, folder) WHERE id = ? AND NOT posting RETURNING guild_id",
            (author_id, at, text, folder, post_id),
        ).fetchall()
        return self.post(post_id, done[0][0]) if done else None

    def claim(self, post_id: int) -> bool:
        """Marks a post as being sent, so it can't be sent twice."""
        return self._db.execute("UPDATE posts SET posting = 1 WHERE id = ? AND NOT posting", (post_id,)).rowcount == 1

    def hold(self, post_id: int, reason: str) -> None:
        self._db.execute("UPDATE posts SET posting = 0, held = ? WHERE id = ?", (reason, post_id))

    def hold_unfinished(self, reason: str) -> None:
        self._db.execute("UPDATE posts SET posting = 0, held = ? WHERE posting", (reason,))

    def delete_post(self, post_id: int) -> None:
        self._db.execute("DELETE FROM posts WHERE id = ?", (post_id,))

    def game_statuses(self, guild_id: int) -> dict[str, str]:
        """Only the ones a moderator has set."""
        return dict(self._db.execute("SELECT game, status FROM game_status WHERE guild_id = ?", (guild_id,)))

    def set_game_status(self, guild_id: int, game: str, status: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO game_status VALUES (?, ?, ?)", (guild_id, game, status))

    def timezone(self, guild_id: int) -> str:
        row = self._db.execute("SELECT zone FROM timezones WHERE guild_id = ?", (guild_id,)).fetchone()
        return row[0] if row else "UTC"

    def set_timezone(self, guild_id: int, zone: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO timezones VALUES (?, ?)", (guild_id, zone))
