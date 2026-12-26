"""/panel: everything a moderator can set, with buttons and menus. Only the person who opened it sees it."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands

import pins
from checks import MAX_TRIGGER_COUNT, trigger_problems
from faq import GAME_TITLES, Entry, Trigger, parse_triggers, write_triggers
from guide import help_message
from progress import STATUSES, status_list
from schedule import PostForm, PostList
from staff import (
    AnswerForm, RetryView, StaffView, edit_of, is_staff, save_answer, set_updates_channel, staff_only, undo_answer,
)

if TYPE_CHECKING:
    from bot import FaqBot

GOLD = 0xFFB443
PER_PAGE = 25
MAX_WORD_GROUPS = 5  # what one Discord form can hold
TEXT_CHANNELS = [discord.ChannelType.text, discord.ChannelType.news]
ANY_GAME = "any game"
log = logging.getLogger("openrac-bot.panel")


def show_trigger(trigger: Trigger) -> str:
    return " + ".join(show_words(group) for group in trigger)


def show_words(group: tuple[str, ...]) -> str:
    return ", ".join(ANY_GAME if w == "GAME" else w for w in group)


def read_words(text: str) -> tuple[str, ...]:
    """'how, where' as a group of words. A phrase keeps its spaces so the caller can refuse it."""
    words = (" ".join(w.split()) for w in text.split(","))
    return tuple("GAME" if w.lower() in (ANY_GAME, "game") else w.lower() for w in words if w)


def cut(text: str, limit: int = 100) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def button(label: str, action, style=discord.ButtonStyle.secondary, row: int | None = None, disabled: bool = False) -> discord.ui.Button:
    b = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
    b.callback = action
    return b


def menu(placeholder: str, options: list[discord.SelectOption], action, row: int | None = None) -> discord.ui.Select:
    m = discord.ui.Select(placeholder=placeholder, options=options, row=row)

    async def picked(interaction: discord.Interaction) -> None:
        await action(interaction, m.values[0])
    m.callback = picked
    return m


class Page(StaffView):
    """One screen. Moving to another replaces it in the same message."""

    title = "Bot panel"

    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(timeout=840)  # Discord stops accepting changes to a private message after 15 minutes
        self.bot, self.guild_id, self.note = bot, guild_id, note
        self.last: discord.Interaction | None = None

    @property
    def faq(self):
        return self.bot.faq_for(self.guild_id)

    def text(self) -> str:
        return ""

    def embed(self) -> discord.Embed:
        text = (f"{self.note}\n\n" if self.note else "") + self.text()
        return discord.Embed(title=cut(self.title, 256), description=text[:4096], colour=GOLD)

    async def go(self, interaction: discord.Interaction, page: Page) -> None:
        page.last = interaction
        self.stop()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=None, embed=page.embed(), view=page)
        else:
            await interaction.response.edit_message(content=None, embed=page.embed(), view=page)

    def back(self, label: str, page) -> None:
        async def action(interaction: discord.Interaction) -> None:
            await self.go(interaction, page())
        self.add_item(button(label, action, row=4))

    def home(self) -> None:
        self.back("Back", lambda: Home(self.bot, self.guild_id))

    async def on_timeout(self) -> None:
        if self.last:
            try:
                await self.last.edit_original_response(content="This panel closed. Use `/panel` to open it again.", embed=None, view=None)
            except discord.HTTPException:
                pass


class Home(Page):
    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(bot, guild_id, note)
        for label, page in (
            ("Answers", Answers), ("Auto-answer channels", Channels), ("Missed questions", Missed),
            ("Scheduled posts", Scheduled), ("Progress updates", Updates), ("Thread pins", PinForums), ("Guided help", Help), ("Crash reports", CrashChannels), ("Game status", GameStatus),
        ):
            self.add_item(button(label, self._open(page), discord.ButtonStyle.primary))

    def _open(self, page: type[Page]):
        async def action(interaction: discord.Interaction) -> None:
            await self.go(interaction, page(self.bot, self.guild_id))
        return action

    def text(self) -> str:
        store = self.bot.store
        guild = self.bot.get_guild(self.guild_id)
        auto, forums, tickets, crashes = (
            [i for i in ids if guild and guild.get_channel_or_thread(i)]
            for ids in (store.auto_channels, store.pin_forums, store.ticket_places, store.crash_channels)
        )
        channel = next((c for g, c, _, _ in store.updates() if g == self.guild_id), None)
        posts = store.posts(guild_id=self.guild_id)
        held = sum(bool(p.held) for p in posts)
        return "\n".join((
            f"**Answers:** {len(self.faq.entries)}",
            f"**Games ready to play:** {sum(s == 'ready' for s in self.bot.statuses(self.guild_id).values())}",
            f"**Auto-answer channels:** {len(auto) or 'none'}",
            f"**Missed questions:** {len(store.missed(self.guild_id, 1000)) or 'none'}",
            f"**Scheduled posts:** {len(posts) or 'none'}" + (f", {held} on hold ⚠️" if held else ""),
            f"**Progress updates:** {f'<#{channel}>' if channel else 'off'}",
            f"**Forums with thread pins:** {len(forums) or 'none'}",
            f"**Guided help looks for tickets in:** {len(tickets) or 'nowhere yet'}",
            f"**Channels where I answer crash reports:** {len(crashes) or 'none'}",
        ))


# Answers


class Answers(Page):
    title = "Answers"

    def __init__(self, bot: FaqBot, guild_id: int, note: str = "", page: int = 0, query: str = ""):
        super().__init__(bot, guild_id, note)
        self.query = query
        self.found = self.faq.search(query) if query else self.faq.entries
        last = max(0, (len(self.found) - 1) // PER_PAGE)
        self.page = page = min(page, last)
        if shown := self.found[page * PER_PAGE:(page + 1) * PER_PAGE]:
            self.add_item(menu("Open an answer…", [
                discord.SelectOption(label=cut(e.question), value=e.id, description=f"{len(e.triggers)} triggers" if e.triggers else "Only through /faq")
                for e in shown
            ], self.open, row=0))
        self.add_item(button("Add an answer", self.add, discord.ButtonStyle.success, row=1))
        self.add_item(button("Search", self.search, row=1))
        self.add_item(button("Try a message", self.try_message, row=1))
        self.add_item(button("Recent changes", self.changes, row=1, disabled=not bot.store.edits(guild_id)))
        if last:
            self.add_item(button("◀", self.turn(-1), row=2, disabled=page == 0))
            self.add_item(button("▶", self.turn(1), row=2, disabled=page == last))
        self.home()

    def text(self) -> str:
        if self.query:
            return f"{len(self.found)} found for “{discord.utils.escape_markdown(self.query)}”. Search for nothing to see them all."
        return "Open an answer to change its text or what triggers it.\n**Try a message** shows which answer the bot would give."

    async def open(self, interaction: discord.Interaction, entry_id: str) -> None:
        await self.go(interaction, open_answer(self.bot, self.guild_id, entry_id))

    async def add(self, interaction: discord.Interaction) -> None:
        async def done(i: discord.Interaction, entry: Entry) -> None:
            await self.go(i, Answer(self.bot, self.guild_id, entry, "Saved. Add a trigger to let the bot give this answer by itself."))
        await interaction.response.send_modal(AnswerForm(self.bot, done=done))

    async def search(self, interaction: discord.Interaction) -> None:
        async def done(i: discord.Interaction, text: str) -> None:
            await self.go(i, Answers(self.bot, self.guild_id, query=text))
        await interaction.response.send_modal(Ask("Search answers", "Words to look for", self.query, done, required=False))

    async def try_message(self, interaction: discord.Interaction) -> None:
        async def done(i: discord.Interaction, text: str) -> None:
            await self.go(i, Tried(self.bot, self.guild_id, text))
        await interaction.response.send_modal(Ask("Try a message", "What would a member write?", "", done))

    async def changes(self, interaction: discord.Interaction) -> None:
        await self.go(interaction, Changes(self.bot, self.guild_id))

    def turn(self, by: int):
        async def action(interaction: discord.Interaction) -> None:
            await self.go(interaction, Answers(self.bot, self.guild_id, page=self.page + by, query=self.query))
        return action


def open_answer(bot: FaqBot, guild_id: int, entry_id: str, note: str = "") -> Page:
    """The page of an answer as it is now, or the list when someone else has removed it."""
    entry = bot.faq_for(guild_id).by_id.get(entry_id)
    return Answer(bot, guild_id, entry, note) if entry else Answers(bot, guild_id, "That answer is no longer there.")


class Answer(Page):
    def __init__(self, bot: FaqBot, guild_id: int, entry: Entry, note: str = ""):
        super().__init__(bot, guild_id, note)
        self.entry, self.title = entry, entry.question
        if entry.triggers:
            self.add_item(menu("Change or remove a trigger…", [
                discord.SelectOption(label=cut(show_trigger(t)), value=str(i)) for i, t in enumerate(entry.triggers[:PER_PAGE])
            ], self.open_trigger, row=0))
        self.add_item(button("Edit answer", self.edit, discord.ButtonStyle.primary, row=1))
        self.add_item(button("Add a trigger", self.add_trigger, discord.ButtonStyle.success, row=1, disabled=len(entry.triggers) >= MAX_TRIGGER_COUNT))
        self.add_item(button(f"Live progress: {'on' if entry.progress else 'off'}", self.toggle_progress, row=1))
        self.add_item(button("Undo last change", self.undo, row=2, disabled=entry.id not in {e.entry_id for e in bot.store.edits(guild_id)}))
        self.add_item(button("Remove answer", self.remove, discord.ButtonStyle.danger, row=2))
        self.back("Back to answers", lambda: Answers(bot, guild_id))

    def text(self) -> str:
        e = self.entry
        triggers = "\n".join(f"{i}. {discord.utils.escape_markdown(show_trigger(t))}" for i, t in enumerate(e.triggers, 1))
        return (
            f"{cut(e.answer, 2000)}\n" + (f"\n**Title link:** {e.link}" if e.link else "")
            + "\n**Triggers**\n" + (cut(triggers, 1400) if triggers else "None, so the bot only gives this answer through `/faq`.")
        )

    async def show(self, interaction: discord.Interaction, note: str) -> None:
        await self.go(interaction, open_answer(self.bot, self.guild_id, self.entry.id, note))

    async def edit(self, interaction: discord.Interaction) -> None:
        async def done(i: discord.Interaction, entry: Entry) -> None:
            await self.go(i, Answer(self.bot, self.guild_id, entry, "Saved."))
        await interaction.response.send_modal(AnswerForm(self.bot, self.faq.by_id.get(self.entry.id, self.entry), done=done))

    async def add_trigger(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TriggerForm(self, None))

    async def open_trigger(self, interaction: discord.Interaction, index: str) -> None:
        await self.go(interaction, TriggerPage(self, self.entry.triggers[int(index)]))

    async def toggle_progress(self, interaction: discord.Interaction) -> None:
        if now := self.faq.by_id.get(self.entry.id):
            save_answer(self.bot, interaction, edit_of(now, progress=not self.entry.progress))
        await self.show(interaction, "Live decomp numbers are now shown under this answer." if not self.entry.progress else "Live decomp numbers are off for this answer.")

    async def undo(self, interaction: discord.Interaction) -> None:
        undone = undo_answer(self.bot, interaction, self.entry.id)
        await self.show(interaction, "Took back the last change." if undone else "There was nothing to undo.")

    async def remove(self, interaction: discord.Interaction) -> None:
        if now := self.faq.by_id.get(self.entry.id):
            save_answer(self.bot, interaction, edit_of(now, removed=True))
        await self.go(interaction, Answers(self.bot, self.guild_id, "Removed. **Recent changes** can bring it back."))


class TriggerPage(Page):
    title = "Trigger"

    def __init__(self, parent: Answer, trigger: Trigger):
        super().__init__(parent.bot, parent.guild_id)
        self.parent, self.trigger = parent, trigger
        self.add_item(button("Change", self.change, discord.ButtonStyle.primary))
        self.add_item(button("Remove", self.remove, discord.ButtonStyle.danger))
        self.back("Back to the answer", lambda: open_answer(parent.bot, parent.guild_id, parent.entry.id))

    def text(self) -> str:
        words = "\n".join(f"- {discord.utils.escape_markdown(show_words(g).replace(', ', ' or '))}" for g in self.trigger)
        return f"For **{discord.utils.escape_markdown(self.parent.entry.question)}**.\n\nThe question must have all of these, in any order:\n{words}"

    async def change(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TriggerForm(self.parent, self.trigger))

    async def remove(self, interaction: discord.Interaction) -> None:
        if now := self.faq.by_id.get(self.parent.entry.id):
            save_answer(self.bot, interaction, edit_of(now, triggers=write_triggers(t for t in now.triggers if t != self.trigger)))
        await self.go(interaction, open_answer(self.bot, self.guild_id, self.parent.entry.id, "Trigger removed."))


class TriggerForm(discord.ui.Modal):
    """A box for each word that must be there; commas between words that mean the same."""

    def __init__(self, parent: Answer, old: Trigger | None, typed: list[str] | None = None):
        super().__init__(title="Change a trigger" if old else "Add a trigger", timeout=1800)
        self.parent, self.old = parent, old
        typed = typed or [show_words(g) for g in old or ()]
        self.boxes = []
        for i in range(MAX_WORD_GROUPS):
            box = discord.ui.TextInput(
                label="The question has one of these words" if i == 0 else "And one of these (optional)",
                placeholder=("how, where", "screenshot*, photo*", "any game", None, None)[i],
                default=(typed[i] if i < len(typed) else "") or None, required=i == 0, max_length=400,
            )
            self.boxes.append(box)
            self.add_item(box)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_staff(interaction.user):
            await interaction.response.send_message("Only moderators can do this.", ephemeral=True)
            return
        parent, typed = self.parent, [b.value for b in self.boxes]
        groups = tuple(g for g in map(read_words, typed) if g)
        entry = parent.faq.by_id.get(parent.entry.id)
        problems, triggers = [], []
        if entry is None:
            problems.append("That answer has been removed.")
        elif not groups:
            problems.append("Write at least one word.")
        elif phrase := next((w for g in groups for w in g if " " in w), None):
            problems.append(f"\"{phrase[:40]}\" is more than one word. Put each word in its own box, or a comma between them if either will do.")
        else:
            new = write_triggers([groups])
            # Replace it where it stands; if it is gone or new, add it at the end.
            triggers = [groups if t == self.old else t for t in entry.triggers]
            if groups not in triggers:
                triggers.append(groups)
            problems += trigger_problems(new) or trigger_problems(write_triggers(triggers))
        if problems:
            view = RetryView(lambda: TriggerForm(parent, self.old, typed))
            await interaction.response.send_message("Not saved.\n" + "\n".join(f"- {p}" for p in problems), view=view, ephemeral=True)
            return
        # Read back what will be stored, so the page shows exactly what the bot will use.
        text = write_triggers(dict.fromkeys(parse_triggers(write_triggers(triggers).splitlines())))
        saved = save_answer(parent.bot, interaction, edit_of(entry, triggers=text))
        await parent.go(interaction, Answer(parent.bot, parent.guild_id, saved, "Trigger saved."))


class Ask(discord.ui.Modal):
    """A form with one box."""

    def __init__(self, title: str, label: str, default: str, done, required: bool = True):
        super().__init__(title=title, timeout=600)
        self.done = done
        self.box = discord.ui.TextInput(label=label, default=default or None, required=required, max_length=300)
        self.add_item(self.box)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_staff(interaction.user):
            await interaction.response.send_message("Only moderators can do this.", ephemeral=True)
            return
        await self.done(interaction, self.box.value.strip())


class Tried(Page):
    title = "Try a message"

    def __init__(self, bot: FaqBot, guild_id: int, message: str):
        super().__init__(bot, guild_id)
        self.message = message
        self.entry, self.trigger = self.faq.explain(message)
        if self.entry:
            self.add_item(button("Open this answer", self.open, discord.ButtonStyle.primary))
        self.back("Back to answers", lambda: Answers(bot, guild_id))

    def text(self) -> str:
        quoted = f"> {discord.utils.escape_markdown(self.message)}\n\n"
        if self.entry is None:
            return quoted + "The bot has no answer for this. Add a trigger to the answer that fits."
        found = f"**{discord.utils.escape_markdown(self.entry.question)}**, because of this trigger:\n{discord.utils.escape_markdown(show_trigger(self.trigger))}"
        if self.faq.auto_match(self.message):
            return quoted + "In an auto-answer channel, the bot would answer with " + found
        return quoted + "This doesn't look like a question, so the bot would only answer if someone mentioned it. It would use " + found

    async def open(self, interaction: discord.Interaction) -> None:
        await self.go(interaction, open_answer(self.bot, self.guild_id, self.entry.id))


class Changes(Page):
    title = "Recent changes"

    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(bot, guild_id, note)
        self.edits = bot.store.edits(guild_id)[:PER_PAGE]
        if self.edits:
            self.add_item(menu("Undo the last change to…", [
                discord.SelectOption(label=cut(("Removed: " if e.removed else "") + e.question), value=e.entry_id) for e in self.edits
            ], self.undo))
        self.back("Back to answers", lambda: Answers(bot, guild_id))

    def text(self) -> str:
        if not self.edits:
            return "All the answers are as the bot came with them."
        return "Newest first. Undoing takes back one change at a time, down to the answer the bot came with. An answer you added goes away once all its changes are undone."

    async def undo(self, interaction: discord.Interaction, entry_id: str) -> None:
        undone = undo_answer(self.bot, interaction, entry_id)
        await self.go(interaction, Changes(self.bot, self.guild_id, "Took back the last change." if undone else "There was nothing to undo."))


# Everything else


class Channels(Page):
    title = "Auto-answer channels"
    about = "In these channels the bot answers common questions without being asked."
    types = [*TEXT_CHANNELS, discord.ChannelType.forum]

    def current(self) -> set[int]:
        return self.bot.store.auto_channels

    def set(self, channel_id: int, on: bool) -> None:
        self.bot.store.set_auto(channel_id, on)

    def warning(self, channel, me: discord.Member) -> str:
        return ""

    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(bot, guild_id, note)
        guild = bot.get_guild(guild_id)
        found = [guild.get_channel_or_thread(i) for i in sorted(self.current())] if guild else []
        self.on = [c for c in found if c]
        self.shown = [c for c in self.on if c.type in self.types][:25]
        self.pick = discord.ui.ChannelSelect(
            placeholder="Choose channels…", channel_types=self.types, min_values=0, max_values=25,
            default_values=[discord.SelectDefaultValue(id=c.id, type=discord.SelectDefaultValueType.channel) for c in self.shown],
        )
        self.pick.callback = self.save
        self.add_item(self.pick)
        self.home()

    def text(self) -> str:
        listed = ", ".join(f"<#{c.id}>" for c in self.on) or "none"
        return f"{self.about}\n\n**On in:** {listed}"

    async def save(self, interaction: discord.Interaction) -> None:
        chosen, before = {c.id for c in self.pick.values}, {c.id for c in self.shown}
        notes = []
        # Only touch what this menu showed, so threads and other servers keep their setting.
        for channel_id in chosen ^ before:
            channel = interaction.guild.get_channel(channel_id)
            if channel is None or not channel.permissions_for(interaction.user).view_channel:
                notes.append("I left out a channel you can't see.")
                continue
            self.set(channel_id, channel_id in chosen)
            if channel_id in chosen:
                notes.append(self.warning(channel, interaction.guild.me))
        await self.go(interaction, type(self)(self.bot, self.guild_id, "\n".join(filter(None, dict.fromkeys(notes))) or "Saved."))


class PinForums(Channels):
    title = "Thread pins"
    about = (
        "In these forums, whoever started a thread can pin messages in it, and unpin what they pinned. They need no "
        f"permission for it: they right-click or hold a message, then Apps > **{pins.NAME}**."
    )
    types = [discord.ChannelType.forum]

    def current(self) -> set[int]:
        return self.bot.store.pin_forums

    def set(self, channel_id: int, on: bool) -> None:
        self.bot.store.set_pin_forum(channel_id, on)

    def warning(self, channel, me: discord.Member) -> str:
        mine = channel.permissions_for(me)
        if mine.view_channel and mine.pin_messages and mine.read_message_history:
            return ""
        return f"⚠️ Saved, but I can't pin in {channel.mention} yet. Give me View Channel, Pin Messages and Read Message History there."


class Help(Channels):
    title = "Guided help"
    about = (
        "`/help` asks someone what's wrong, suggests fixes, shows similar tickets, and prepares a summary for a new one.\n\n"
        "Choose where your tickets are: a forum, a channel whose threads are tickets, or a category whose channels are "
        "tickets. The bot only shows someone tickets they can already open."
    )
    types = [discord.ChannelType.forum, discord.ChannelType.text, discord.ChannelType.category]

    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(bot, guild_id, note)
        self.where = discord.ui.ChannelSelect(placeholder="Post a Get help button in…", channel_types=TEXT_CHANNELS, row=1)
        self.where.callback = self.post_button
        self.add_item(self.where)

    def current(self) -> set[int]:
        return self.bot.store.ticket_places

    def set(self, channel_id: int, on: bool) -> None:
        self.bot.store.set_ticket_place(channel_id, on)
        self.bot.tickets.forget(self.guild_id)

    def warning(self, channel, me: discord.Member) -> str:
        mine = channel.permissions_for(me)
        if mine.view_channel and mine.read_message_history:
            return ""
        return f"⚠️ Saved, but I can't read {channel.mention} yet. Give me View Channel and Read Message History there."

    async def post_button(self, interaction: discord.Interaction) -> None:
        channel = interaction.guild.get_channel(self.where.values[0].id)
        theirs = channel.permissions_for(interaction.user) if channel else discord.Permissions.none()
        if not (theirs.view_channel and theirs.send_messages):
            note = "You can only choose a channel you can post in yourself."
        else:
            await interaction.response.defer()
            embed, view = help_message()
            try:
                await channel.send(embed=embed, view=view)
                note = f"Posted in {channel.mention}. You can pin it there. To take it down, delete the message."
            except discord.HTTPException:
                note = f"I can't post in {channel.mention}. I need View Channel, Send Messages and Embed Links there."
        await self.go(interaction, Help(self.bot, self.guild_id, note))


class CrashChannels(Channels):
    title = "Crash reports"
    about = (
        "When someone pastes the launcher's report (“OpenRAC: … stopped”) in these channels, the bot replies with things to "
        "try and matching tickets, and a button that prepares a ticket.\n\nMatching tickets come from the places chosen "
        "under **Guided help**. To add a known fix, add an answer whose trigger is a word from the report, such as a mod's name."
    )

    def current(self) -> set[int]:
        return self.bot.store.crash_channels

    def set(self, channel_id: int, on: bool) -> None:
        self.bot.store.set_crash_channel(channel_id, on)

    def warning(self, channel, me: discord.Member) -> str:
        mine = channel.permissions_for(me)
        if mine.view_channel and mine.send_messages and mine.embed_links and mine.read_message_history:
            return ""
        return f"⚠️ Saved, but I can't answer in {channel.mention} yet. Give me View Channel, Send Messages, Embed Links and Read Message History there."


class Missed(Page):
    title = "Missed questions"

    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(bot, guild_id, note)
        self.missed = bot.store.missed(guild_id)
        if self.missed:
            self.add_item(menu("Write an answer for…", [
                discord.SelectOption(label=cut(text), value=str(i)) for i, (_, text, _) in enumerate(self.missed)
            ], self.write))
            self.add_item(button("Clear the whole list", self.clear, discord.ButtonStyle.danger))
        self.home()

    def text(self) -> str:
        if not self.missed:
            return "None in the last 30 days."
        lines = "\n".join(f"{count}× {discord.utils.escape_markdown(text)}" for _, text, count in self.missed)
        return f"Most asked first. Kept for 30 days, without names.\n\n{lines}"

    async def write(self, interaction: discord.Interaction, index: str) -> None:
        async def done(i: discord.Interaction, entry: Entry) -> None:
            await self.go(i, Answer(self.bot, self.guild_id, entry, "Saved. Add a trigger to let the bot give this answer by itself."))
        key, text, _ = self.missed[int(index)]
        await interaction.response.send_modal(AnswerForm(self.bot, draft=(text, "", "", ""), missed_key=key, done=done))

    async def clear(self, interaction: discord.Interaction) -> None:
        self.bot.store.clear_missed(self.guild_id)
        await self.go(interaction, Missed(self.bot, self.guild_id, "Cleared."))


class Scheduled(Page):
    title = "Scheduled posts"

    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(bot, guild_id, note)
        self.posts = bot.store.posts(guild_id=guild_id)
        guild = bot.get_guild(guild_id)
        if self.posts and guild:
            self.add_item(menu("Look at a post, or change it…", PostList.options(self.posts, guild), self.open))
        self.add_item(button("New post", self.new, discord.ButtonStyle.success))
        self.add_item(button("Refresh", self.refresh))
        self.home()

    def text(self) -> str:
        return PostList.lines(self.posts) if self.posts else "Nothing is scheduled."

    async def open(self, interaction: discord.Interaction, post_id: str) -> None:
        self.last = interaction
        await PostList.open(self.bot.scheduler, interaction, int(post_id))

    async def new(self, interaction: discord.Interaction) -> None:
        zone = self.bot.store.timezone(self.guild_id)
        await interaction.response.send_modal(PostForm(self.bot.scheduler, plan=("", zone)))

    async def refresh(self, interaction: discord.Interaction) -> None:
        await self.go(interaction, Scheduled(self.bot, self.guild_id))


class GameStatus(Page):
    title = "Game status"

    def __init__(self, bot: FaqBot, guild_id: int, note: str = "", game: str | None = None):
        super().__init__(bot, guild_id, note)
        self.game, self.now = game, bot.statuses(guild_id)
        self.add_item(menu("Choose a game…", [
            discord.SelectOption(label=GAME_TITLES[g], value=g, description=STATUSES[s], default=g == game) for g, s in self.now.items()
        ], self.choose, row=0))
        if game:
            for status, label in STATUSES.items():
                self.add_item(button(label, self._set(status), discord.ButtonStyle.primary, row=1, disabled=self.now[game] == status))
        self.home()

    def text(self) -> str:
        about = "The bot shows this wherever it talks about a game's progress, and in the answer about which games are playable."
        chosen = f"\n\nSet **{GAME_TITLES[self.game]}** to:" if self.game else ""
        return f"{about}\n\n{status_list(self.now)}{chosen}"

    async def choose(self, interaction: discord.Interaction, game: str) -> None:
        await self.go(interaction, GameStatus(self.bot, self.guild_id, game=game))

    def _set(self, status: str):
        async def action(interaction: discord.Interaction) -> None:
            self.bot.store.set_game_status(self.guild_id, self.game, status)
            log.info("user %s set %s to %s in server %s", interaction.user.id, self.game, status, self.guild_id)
            await self.go(interaction, GameStatus(self.bot, self.guild_id, f"Saved. {GAME_TITLES[self.game]}: {STATUSES[status]}"))
        return action


class Updates(Page):
    title = "Progress updates"

    def __init__(self, bot: FaqBot, guild_id: int, note: str = ""):
        super().__init__(bot, guild_id, note)
        self.channel = next((c for g, c, _, _ in bot.store.updates() if g == guild_id), None)
        self.pick = discord.ui.ChannelSelect(placeholder="Post them in…", channel_types=TEXT_CHANNELS)
        self.pick.callback = self.save
        self.add_item(self.pick)
        self.add_item(button("Turn off", self.off, discord.ButtonStyle.danger, disabled=self.channel is None))
        self.home()

    def text(self) -> str:
        where = f"<#{self.channel}>" if self.channel else "off"
        return f"The bot can post when a game's decomp numbers on openrac.dev move.\n\n**Now:** {where}"

    async def save(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        channel = interaction.guild.get_channel(self.pick.values[0].id)
        note = await set_updates_channel(self.bot, interaction, channel) if channel else "I can't see that channel."
        await self.go(interaction, Updates(self.bot, self.guild_id, note))

    async def off(self, interaction: discord.Interaction) -> None:
        self.bot.store.set_updates(self.guild_id, None)
        await self.go(interaction, Updates(self.bot, self.guild_id, "Progress updates are off."))


def add_commands(bot: FaqBot) -> None:
    @bot.tree.command(name="panel", description="Change the bot's answers and settings")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    @app_commands.check(staff_only)
    async def panel_command(interaction: discord.Interaction) -> None:
        page = Home(bot, interaction.guild_id)
        page.last = interaction
        await interaction.response.send_message(embed=page.embed(), view=page, ephemeral=True)
