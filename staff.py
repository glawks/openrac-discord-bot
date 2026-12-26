"""The moderators' commands: answering, editing answers, missed questions and progress updates."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from checks import MAX_ANSWER, MAX_QUESTION, MAX_TRIGGERS, answer_problems
from faq import Entry, Faq
from store import Edit
from updates import baseline

if TYPE_CHECKING:
    from bot import FaqBot

MAX_ADDED = 75  # extra answers per server
log = logging.getLogger("openrac-bot.staff")


Done = Callable[[discord.Interaction, Entry], Awaitable[None]]  # what a form does once it has saved


class NotStaff(app_commands.CheckFailure):
    pass


def is_staff(user: discord.abc.User) -> bool:
    """Manage Messages across the server. Having it in one channel only, or in one's own thread, isn't enough."""
    return isinstance(user, discord.Member) and user.guild_permissions.manage_messages


def staff_only(interaction: discord.Interaction) -> bool:
    # Discord already hides these commands from others. This check holds even if that is misconfigured.
    if not is_staff(interaction.user):
        raise NotStaff
    return True


def edit_of(entry: Entry, **changes) -> Edit:
    """An edit that keeps an answer as it is, apart from the changes given."""
    same = {"question": entry.question, "answer": entry.answer, "link": entry.link, "triggers": entry.triggers_text,
            "progress": entry.progress, "removed": False}
    return Edit(entry.id, **{**same, **changes})


def save_answer(bot: FaqBot, interaction: discord.Interaction, edit: Edit) -> Entry | None:
    """Stores a change to an answer and returns the answer as it now is (None when removed)."""
    bot.store.add_edit(interaction.guild_id, edit, interaction.user.id)
    bot.forget_faq(interaction.guild_id)
    log.info("answer %s %s by user %s in server %s", edit.entry_id, "removed" if edit.removed else "saved",
             interaction.user.id, interaction.guild_id)
    return bot.faq_for(interaction.guild_id).by_id.get(edit.entry_id)


def undo_answer(bot: FaqBot, interaction: discord.Interaction, entry_id: str) -> bool:
    undone = bot.store.undo_edit(interaction.guild_id, entry_id, interaction.user.id)
    bot.forget_faq(interaction.guild_id)
    if undone is None:
        return False
    log.info("answer %s undone by user %s in server %s", entry_id, interaction.user.id, interaction.guild_id)
    return True


async def set_updates_channel(bot: FaqBot, interaction: discord.Interaction, channel: discord.TextChannel) -> str:
    """Sends progress updates to a channel, if both the moderator and the bot may post there. Returns what to say."""
    # Don't let someone post through the bot where they can't post themselves.
    theirs, mine = channel.permissions_for(interaction.user), channel.permissions_for(interaction.guild.me)
    if not (theirs.view_channel and theirs.send_messages):
        return "You can only choose a channel you can post in yourself."
    if not (mine.view_channel and mine.send_messages and mine.embed_links):
        return f"I can't post in {channel.mention}. I need View Channel, Send Messages and Embed Links there."
    projects, fresh = await bot.progress.get()
    # Start from today's numbers. If the site is down, the first check fills them in.
    bot.store.set_updates(interaction.guild_id, channel.id, baseline(projects) if projects and fresh else None)
    log.info("updates set to channel %s by user %s", channel.id, interaction.user.id)
    return f"I'll post in {channel.mention} when a game passes a milestone, and at most once a day for smaller gains."


class StaffView(discord.ui.View):
    """Buttons and menus check again, because a moderator can lose the role while one is open."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_staff(interaction.user):
            return True
        await interaction.response.send_message("Only moderators can do this.", ephemeral=True)
        return False

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        log.error("a button or menu failed", exc_info=error)
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        try:
            await send("Something went wrong. The bot's log has the details.", ephemeral=True)
        except discord.HTTPException:
            pass


class AnswerPicker(StaffView):
    """Choose which answer to post under someone's message. Shown only to the moderator."""

    def __init__(self, bot: FaqBot, faq: Faq, target: discord.Message):
        super().__init__(timeout=180)
        self.bot, self.faq, self.target = bot, faq, target
        guess = faq.match(target.content)
        entries = sorted(faq.entries, key=lambda e: e is not guess)
        # A menu holds 25 options and a message holds 5 menus.
        for i in range(0, min(len(entries), 125), 25):
            menu = discord.ui.Select(
                placeholder="Which answer should I post?" if i == 0 else "More answers",
                options=[
                    discord.SelectOption(label=e.question[:100], value=e.id, description="Best match" if e is guess else None)
                    for e in entries[i:i + 25]
                ],
            )
            menu.callback = self._callback(menu)
            self.add_item(menu)

    def _callback(self, menu: discord.ui.Select):
        async def picked(interaction: discord.Interaction) -> None:
            await self.post(interaction, self.faq.by_id[menu.values[0]])
        return picked

    async def post(self, interaction: discord.Interaction, entry: Entry) -> None:
        from bot import answer_view

        await interaction.response.defer()
        embed = await self.bot.answer_embed(entry, self.target.content, interaction.guild)
        try:
            await self.target.reply(embed=embed, view=answer_view(entry, self.target.author.id), mention_author=True)
            text = "Posted."
        except discord.Forbidden:
            text = "I'm not allowed to post in this channel. I need View Channel, Send Messages, Embed Links and Read Message History."
        except discord.HTTPException:
            log.exception("could not post an answer")
            text = "Discord didn't accept that. The message may have been deleted."
        await interaction.edit_original_response(content=text, view=None)
        self.stop()


class AnswerForm(discord.ui.Modal):
    """Writes a new answer, or changes one."""

    def __init__(self, bot: FaqBot, entry: Entry | None = None, draft: tuple[str, str, str, str] | None = None,
                 missed_key: str | None = None, done: Done | None = None):
        super().__init__(title="Change an answer" if entry else "Add an answer", timeout=1800)
        # With `done` the form belongs to the panel, which has its own page for the triggers.
        self.bot, self.entry, self.missed_key, self.done = bot, entry, missed_key, done
        if draft is None:
            draft = (entry.question, entry.answer, entry.link or "", entry.triggers_text) if entry else ("", "", "", "")
        self.question = discord.ui.TextInput(label="Question", default=draft[0] or None, max_length=MAX_QUESTION)
        self.answer = discord.ui.TextInput(
            label="Answer", default=draft[1] or None, max_length=MAX_ANSWER, style=discord.TextStyle.paragraph,
            placeholder="Discord formatting works. {#channel-name} links to a channel.",
        )
        self.link = discord.ui.TextInput(label="Link behind the title (optional)", default=draft[2] or None, max_length=300, required=False)
        self.triggers = discord.ui.TextInput(
            label="Words to listen for, one set per line", default=draft[3] or None, max_length=MAX_TRIGGERS,
            style=discord.TextStyle.paragraph, required=False,
            placeholder="photo mode\nhow|where screenshot|screenshots",
        )
        for item in (self.question, self.answer, self.link) + (() if done else (self.triggers,)):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_staff(interaction.user):
            await interaction.response.send_message("Only moderators can do this.", ephemeral=True)
            return
        question, answer, link, triggers = (
            i.value.strip().replace("\r\n", "\n") for i in (self.question, self.answer, self.link, self.triggers)
        )
        if self.done:
            # Someone may have changed the triggers while this form was open.
            now = self.bot.faq_for(interaction.guild_id).by_id.get(self.entry.id) if self.entry else None
            triggers = now.triggers_text if now else self.entry.triggers_text if self.entry else ""
        draft = (question, answer, link, triggers)
        problems = answer_problems(question, answer, link or None, triggers)
        faq = self.bot.faq_for(interaction.guild_id)
        if self.entry is None and sum(e.id not in self.bot.builtin.by_id for e in faq.entries) >= MAX_ADDED:
            problems.append(f"This server already has {MAX_ADDED} added answers. Remove one first.")
        if problems:
            view = RetryView(lambda: AnswerForm(self.bot, self.entry, draft, self.missed_key, self.done))
            await interaction.response.send_message("Not saved.\n" + "\n".join(f"- {p}" for p in problems), view=view, ephemeral=True)
            return
        entry_id = self.entry.id if self.entry else f"added-{secrets.token_hex(4)}"
        progress = self.entry.progress if self.entry else False
        saved = save_answer(self.bot, interaction, Edit(entry_id, question, answer, link or None, triggers, progress, False))
        if self.missed_key:
            self.bot.store.clear_missed(interaction.guild_id, self.missed_key)
        if self.done:
            await self.done(interaction, saved)
            return
        embed = await self._preview(saved, interaction)
        await interaction.response.send_message(
            "Saved. This is how it looks. `/answer undo` takes the change back.", embed=embed, ephemeral=True
        )

    async def _preview(self, entry: Entry, interaction: discord.Interaction) -> discord.Embed:
        # Leave the live numbers out: Discord wants a reply to a form within 3 seconds.
        plain = Entry(entry.id, entry.question, entry.answer, entry.link, False, entry.triggers)
        return await self.bot.answer_embed(plain, "", interaction.guild)


class RetryView(StaffView):
    """Opens the form again with what was typed, so nothing is lost."""

    def __init__(self, form: Callable[[], discord.ui.Modal]):
        super().__init__(timeout=1800)
        self.form = form

    @discord.ui.button(label="Fix it", style=discord.ButtonStyle.primary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(self.form())


class MissedView(StaffView):
    def __init__(self, bot: FaqBot, missed: list[tuple[str, str, int]]):
        super().__init__(timeout=600)
        self.bot, self.missed = bot, missed
        self.pick.options = [discord.SelectOption(label=text[:100], value=str(i)) for i, (_, text, _) in enumerate(missed)]

    @discord.ui.select(placeholder="Write an answer for…")
    async def pick(self, interaction: discord.Interaction, menu: discord.ui.Select) -> None:
        key, text, _ = self.missed[int(menu.values[0])]
        await interaction.response.send_modal(AnswerForm(self.bot, draft=(text, "", "", ""), missed_key=key))

    @discord.ui.button(label="Clear the whole list", style=discord.ButtonStyle.danger)
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.bot.store.clear_missed(interaction.guild_id)
        await interaction.response.edit_message(content="Cleared.", embed=None, view=None)


def add_commands(bot: FaqBot) -> None:
    tree = bot.tree

    @tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, NotStaff):
            text = "Only moderators can use this. It needs Manage Messages for the whole server."
        elif isinstance(error, app_commands.CommandOnCooldown):
            text = f"That's a lot at once. Try again in {error.retry_after:.0f} seconds."
        else:
            log.error("command failed", exc_info=error)
            text = "Something went wrong. The bot's log has the details."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass

    @tree.context_menu(name="Answer from FAQ")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    @app_commands.check(staff_only)
    async def answer_menu(interaction: discord.Interaction, message: discord.Message) -> None:
        view = AnswerPicker(bot, bot.faq_for(interaction.guild_id), message)
        await interaction.response.send_message(view=view, ephemeral=True)

    @tree.command(name="autoanswer", description="Turn unprompted FAQ answers on or off in this channel")
    @app_commands.describe(on="True: answer common questions here without being asked")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    @app_commands.check(staff_only)
    async def autoanswer(interaction: discord.Interaction, on: bool) -> None:
        bot.store.set_auto(interaction.channel_id, on)
        text = "I'll answer common questions in this channel." if on else "I'll stay quiet here unless someone asks me."
        await interaction.response.send_message(text, ephemeral=True)

    @tree.command(name="missed", description="Questions the bot couldn't answer")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    @app_commands.check(staff_only)
    async def missed_command(interaction: discord.Interaction) -> None:
        missed = bot.store.missed(interaction.guild_id)
        if not missed:
            await interaction.response.send_message("No missed questions in the last 30 days.", ephemeral=True)
            return
        lines = [f"{count}× {discord.utils.escape_markdown(text)}" for _, text, count in missed]
        embed = discord.Embed(title="Questions I couldn't answer", description="\n".join(lines)[:4096])
        embed.set_footer(text="Most asked first. Kept for 30 days, without names.")
        await interaction.response.send_message(embed=embed, view=MissedView(bot, missed), ephemeral=True)

    @tree.command(name="updates", description="Choose where decomp progress updates are posted")
    @app_commands.describe(channel="Leave empty to turn the updates off")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    @app_commands.check(staff_only)
    async def updates_command(interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        if channel is None:
            bot.store.set_updates(interaction.guild_id, None)
            await interaction.response.send_message("Progress updates are off.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await set_updates_channel(bot, interaction, channel), ephemeral=True)

    answer = app_commands.Group(
        name="answer", description="Add or change the bot's answers", guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    def find(interaction: discord.Interaction, question: str) -> Entry | None:
        return bot.faq_for(interaction.guild_id).by_id.get(question)

    async def choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not is_staff(interaction.user):
            return []
        found = bot.faq_for(interaction.guild_id).search(current)
        return [app_commands.Choice(name=e.question[:100], value=e.id) for e in found[:25]]

    async def undo_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not is_staff(interaction.user):
            return []
        edits = [e for e in bot.store.edits(interaction.guild_id) if current.lower() in e.question.lower()]
        return [
            app_commands.Choice(name=(("Removed: " if e.removed else "") + e.question)[:100], value=e.entry_id) for e in edits[:25]
        ]

    not_found = "Pick a question from the list that appears as you type."

    @answer.command(name="add", description="Add an answer")
    @app_commands.check(staff_only)
    async def add(interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AnswerForm(bot))

    @answer.command(name="edit", description="Change an answer")
    @app_commands.check(staff_only)
    @app_commands.autocomplete(question=choices)
    async def edit(interaction: discord.Interaction, question: str) -> None:
        if entry := find(interaction, question):
            await interaction.response.send_modal(AnswerForm(bot, entry))
        else:
            await interaction.response.send_message(not_found, ephemeral=True)

    @answer.command(name="remove", description="Stop giving an answer")
    @app_commands.check(staff_only)
    @app_commands.autocomplete(question=choices)
    async def remove(interaction: discord.Interaction, question: str) -> None:
        entry = find(interaction, question)
        if entry is None:
            await interaction.response.send_message(not_found, ephemeral=True)
            return
        save_answer(bot, interaction, edit_of(entry, removed=True))
        await interaction.response.send_message("Removed. `/answer undo` brings it back.", ephemeral=True)

    @answer.command(name="undo", description="Take back the last change to an answer")
    @app_commands.check(staff_only)
    @app_commands.autocomplete(question=undo_choices)
    async def undo(interaction: discord.Interaction, question: str) -> None:
        text = "Took back the last change to that answer." if undo_answer(bot, interaction, question) else not_found
        await interaction.response.send_message(text, ephemeral=True)

    tree.add_command(answer)
