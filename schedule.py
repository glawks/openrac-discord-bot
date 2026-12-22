"""Scheduled posts: a text and screenshots that stay private until their time comes."""

from __future__ import annotations

import io
import logging
import re
import secrets
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from checks import link_problem
from staff import StaffView, is_staff, staff_only
from store import Post

if TYPE_CHECKING:
    from bot import FaqBot

MAX_IMAGES, MAX_TEXT, MAX_WAITING = 10, 2000, 25
MAX_TOTAL = 25 * 1024 * 1024  # bytes in one post
LATE_SECONDS = 3600  # a post later than this (the bot was off) waits for a moderator instead of going out
MAX_AHEAD = timedelta(days=366)
WHEN_HELP = "Write the time as `2026-12-25 18:30`, or as a delay such as `2h` or `3d`."
ZONES = sorted(available_timezones())
log = logging.getLogger("openrac-bot.schedule")


class Problem(Exception):
    """Something the moderator can fix; the text is shown to them."""


def parse_when(text: str, zone: str, now: datetime) -> float:
    """The moment meant by '2026-12-25 18:30' in a time zone, or by a delay such as '2h'."""
    text = text.strip()
    if delay := re.fullmatch(r"(?:in )?(\d{1,5}) ?(m|min|h|d)", text, re.I):
        unit = {"m": "minutes", "h": "hours", "d": "days"}[delay[2][0].lower()]
        moment = now + timedelta(**{unit: int(delay[1])})
    else:
        try:
            local = datetime.strptime(re.sub(r"[T ]+", " ", text), "%Y-%m-%d %H:%M")
        except ValueError:
            raise Problem(WHEN_HELP) from None
        try:
            moment = local.replace(tzinfo=ZoneInfo(zone))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise Problem("I don't know that time zone. Pick one from the list, such as Europe/London.") from None
        back = datetime.fromtimestamp(moment.timestamp(), moment.tzinfo).replace(tzinfo=None)
        if back != local:
            raise Problem("The clocks change then, so that time doesn't exist. Pick another one.")
    ahead = moment.timestamp() - now.timestamp()
    if ahead < 30:
        raise Problem("That time has already passed.")
    if ahead > MAX_AHEAD.total_seconds():
        raise Problem("That is more than a year away.")
    return moment.timestamp()


def image_type(data: bytes) -> str | None:
    """The file extension from the bytes themselves, since a file's name proves nothing."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


class Files:
    """The waiting screenshots, in a folder only the bot's own user can open."""

    def __init__(self, folder: Path):
        self._root = folder / "scheduled"
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def save(self, images: list[bytes]) -> str:
        token = secrets.token_hex(16)
        folder = self._root / token
        folder.mkdir(mode=0o700)
        for i, data in enumerate(images, 1):
            # The original names are dropped: they can hold a person's name or give the reveal away.
            (folder / f"{i:02}.{image_type(data)}").write_bytes(data)
        return token

    def load(self, token: str) -> list[bytes]:
        return [p.read_bytes() for p in sorted((self._root / token).iterdir())]

    def delete(self, token: str) -> None:
        shutil.rmtree(self._root / token, ignore_errors=True)

    def sweep(self, keep: set[str]) -> None:
        for folder in self._root.iterdir():
            if folder.name not in keep:
                shutil.rmtree(folder, ignore_errors=True)


def as_files(images: list[bytes]) -> list[discord.File]:
    return [discord.File(io.BytesIO(data), f"screenshot-{i}.{image_type(data)}") for i, data in enumerate(images, 1)]


def can_post(channel: discord.abc.GuildChannel, member: discord.Member) -> bool:
    allowed = channel.permissions_for(member)
    return allowed.view_channel and allowed.send_messages and allowed.attach_files


class Scheduler:
    def __init__(self, bot: FaqBot, folder: Path):
        self.bot, self.store, self.files = bot, bot.store, Files(folder)

    def start(self) -> None:
        # A post caught halfway by a crash may already be out, so a person has to look.
        self.store.hold_unfinished("The bot stopped while posting this. Check the channel before posting it again.")
        self.files.sweep({p.folder for p in self.store.posts()})
        self.loop.start()

    @tasks.loop(seconds=15)
    async def loop(self) -> None:
        for post in self.store.posts(due=time.time()):
            try:
                await self.publish_due(post)
            except Exception:
                log.exception("scheduled post %s failed", post.id)

    @loop.before_loop
    async def _ready(self) -> None:
        await self.bot.wait_until_ready()

    async def publish_due(self, post: Post) -> None:
        guild = self.bot.get_guild(post.guild_id)
        if guild is None or guild.unavailable:
            return  # Discord hasn't sent us the server; look again on the next round
        reason = None
        if time.time() - post.at > LATE_SECONDS:
            reason = "The bot was offline at the planned time."
        else:
            try:
                author = await guild.fetch_member(post.author_id)
            except discord.NotFound:
                author = None
            except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
                return
            # Someone who lost the role (or a hijacked account that was dealt with) must not still speak through the bot.
            if author is None or not is_staff(author):
                reason = "The person who scheduled it is no longer a moderator."
            elif (channel := guild.get_channel(post.channel_id)) and not can_post(channel, author):
                reason = "The person who scheduled it can no longer post in that channel."
        if reason:
            await self.hold(post, reason)
        else:
            await self.publish(post)

    async def publish(self, post: Post) -> str | None:
        """Posts it now. Returns why not, if it didn't go out."""
        if not self.store.claim(post.id):
            return "Someone else is already posting it."
        channel = self.bot.get_channel(post.channel_id)
        reason = None
        if channel is None:
            reason = "The channel is gone, or I can't see it."
        else:
            try:
                await channel.send(
                    post.text or None, files=as_files(self.files.load(post.folder)), allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.Forbidden:
                reason = "I'm not allowed to post there. I need View Channel, Send Messages and Attach Files."
            except discord.HTTPException as e:
                log.warning("scheduled post %s was refused: %s", post.id, e.status)
                reason = "Discord didn't accept it."
            except (aiohttp.ClientError, TimeoutError):
                reason = "The connection dropped while posting. Check the channel before posting it again."
            except OSError:
                log.exception("scheduled post %s: could not read its screenshots", post.id)
                reason = "I couldn't read its screenshots."
        if reason:
            await self.hold(post, reason)
            return reason
        self.remove(post)
        log.info("scheduled post %s went out", post.id)
        return None

    async def hold(self, post: Post, reason: str) -> None:
        self.store.hold(post.id, reason)
        log.warning("scheduled post %s is on hold: %s", post.id, reason)
        try:
            user = await self.bot.fetch_user(post.author_id)
            # Nothing of the post itself: a former moderator may be the one reading this.
            await user.send(f"A post you scheduled with me didn't go out. {reason} A moderator can post or delete it with `/schedule list`.")
        except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
            pass  # their messages are closed; /schedule list shows it

    def remove(self, post: Post) -> None:
        self.store.delete_post(post.id)
        self.files.delete(post.folder)


async def read_images(attachments: list[discord.Attachment], limit: int) -> list[bytes]:
    if any(a.size > limit for a in attachments):
        raise Problem(f"Each screenshot can be at most {limit // 1024 // 1024} MB.")
    if sum(a.size for a in attachments) > MAX_TOTAL:
        raise Problem(f"All screenshots together can be at most {MAX_TOTAL // 1024 // 1024} MB.")
    try:
        images = [await a.read() for a in attachments]
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
        raise Problem("I couldn't download the screenshots from Discord. Please try again.") from None
    if any(image_type(data) is None for data in images):
        raise Problem("Screenshots must be PNG, JPEG, WebP or GIF.")
    return images


class PostForm(discord.ui.Modal):
    """The text and screenshots of a new post, or new ones for a waiting post."""

    def __init__(self, scheduler: Scheduler, *, channel_id: int | None = None, at: float = 0, post: Post | None = None,
                 text: str = "", images: list[bytes] | None = None, plan: tuple[str, str] | None = None):
        super().__init__(title="Change a scheduled post" if post else "Schedule a post", timeout=1800)
        self.scheduler, self.channel_id, self.at, self.post = scheduler, channel_id, at, post
        self.kept = images or []
        # From the panel, the form also asks where and when: `plan` is the time and time zone to start with.
        self.plan = plan
        if plan:
            chosen = [discord.SelectDefaultValue(id=channel_id, type=discord.SelectDefaultValueType.channel)] if channel_id else []
            self.channel = discord.ui.ChannelSelect(
                channel_types=[discord.ChannelType.text, discord.ChannelType.news], default_values=chosen, required=True
            )
            self.when = discord.ui.TextInput(default=plan[0] or None, max_length=30, placeholder="2026-12-25 18:30, or 2h")
            self.zone = discord.ui.TextInput(default=plan[1], max_length=50, placeholder="Europe/London")
            self.add_item(discord.ui.Label(text="Channel", component=self.channel))
            self.add_item(discord.ui.Label(text="Time", description="A date and time, or a delay such as 2h or 3d.", component=self.when))
            self.add_item(discord.ui.Label(text="Time zone", component=self.zone))
        self.text = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=MAX_TEXT, required=False, default=text or None
        )
        self.upload = discord.ui.FileUpload(required=False, min_values=0, max_values=MAX_IMAGES)
        self.add_item(discord.ui.Label(text="Text", description="It pings nobody.", component=self.text))
        self.add_item(discord.ui.Label(
            text="Screenshots", component=self.upload,
            description=f"Leave empty to keep the {len(self.kept)} you added." if self.kept else f"Up to {MAX_IMAGES}. Only moderators can see them until then.",
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_staff(interaction.user):
            await interaction.response.send_message("Only moderators can do this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        text, images = self.text.value.strip(), self.kept
        if self.plan:
            self.plan = (self.when.value.strip(), self.zone.value.strip())
            self.channel_id = self.channel.values[0].id if self.channel.values else self.channel_id
        try:
            if self.upload.values:
                images = await read_images(self.upload.values, interaction.guild.filesize_limit)
            if not text and not images:
                raise Problem("Add some text or at least one screenshot.")
            if problem := link_problem(text):
                raise Problem(problem)
            if self.plan:
                when, zone = self.plan
                if zone not in ZONES:
                    raise Problem("I don't know that time zone. Write it like Europe/London or America/New_York.")
                self.at = parse_when(when, zone, discord.utils.utcnow())
                self.scheduler.store.set_timezone(interaction.guild_id, zone)
            post = self.save(interaction, text, images)
        except Problem as e:
            form = {"channel_id": self.channel_id, "at": self.at, "post": self.post, "text": text, "images": images,
                    "plan": self.plan}
            await interaction.followup.send(f"Not saved. {e}", view=RetryPost(self.scheduler, form), ephemeral=True)
            return
        await interaction.followup.send(
            f"Scheduled for <t:{int(post.at)}:F> (<t:{int(post.at)}:R>) in <#{post.channel_id}>. This is how it will look. "
            "To change or cancel it, use `/schedule list`.",
            ephemeral=True,
        )
        await interaction.followup.send(post.text or None, files=as_files(images), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    def save(self, interaction: discord.Interaction, text: str, images: list[bytes]) -> Post:
        store, files = self.scheduler.store, self.scheduler.files
        channel = interaction.guild.get_channel(self.channel_id)
        if channel is None or not can_post(channel, interaction.user):
            raise Problem("You can only schedule posts for a channel you can post in yourself.")
        if not can_post(channel, interaction.guild.me):
            raise Problem(f"I can't post in {channel.mention}. I need View Channel, Send Messages and Attach Files there.")
        if self.at <= time.time():
            raise Problem(
                "Its planned time has passed. Use Change time first." if self.post
                else "The planned time passed while the form was open. Start again with a later one."
            )
        if self.post is None and len(store.posts(guild_id=interaction.guild_id)) >= MAX_WAITING:
            raise Problem(f"{MAX_WAITING} posts are already waiting. Cancel one first.")
        folder = files.save(images)
        if self.post is None:
            return store.add_post(interaction.guild_id, self.channel_id, interaction.user.id, self.at, text, folder)
        changed = store.change_post(self.post.id, interaction.user.id, text=text, folder=folder)
        if changed is None:
            files.delete(folder)
            raise Problem("That post has already gone out or was cancelled.")
        files.delete(self.post.folder)
        return changed


class RetryPost(StaffView):
    def __init__(self, scheduler: Scheduler, form: dict):
        super().__init__(timeout=1800)
        self.scheduler, self.form = scheduler, form

    @discord.ui.button(label="Fix it", style=discord.ButtonStyle.primary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(PostForm(self.scheduler, **self.form))


class TimeForm(discord.ui.Modal, title="Change the time"):
    def __init__(self, scheduler: Scheduler, post: Post, zone: str):
        super().__init__(timeout=600)
        self.scheduler, self.post, self.zone = scheduler, post, zone
        self.when = discord.ui.TextInput(max_length=30, placeholder="2026-12-25 18:30, or 2h")
        self.add_item(discord.ui.Label(text="New time", description=f"Time zone: {zone}", component=self.when))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_staff(interaction.user):
            await interaction.response.send_message("Only moderators can do this.", ephemeral=True)
            return
        try:
            at = parse_when(self.when.value, self.zone, discord.utils.utcnow())
        except Problem as e:
            await interaction.response.send_message(f"Not changed. {e}", ephemeral=True)
            return
        channel = interaction.guild.get_channel(self.post.channel_id)
        if channel is None or not can_post(channel, interaction.user):
            text = "You can only schedule posts for a channel you can post in yourself."
        elif self.scheduler.store.change_post(self.post.id, interaction.user.id, at=at):
            text = f"It will go out <t:{int(at)}:F> (<t:{int(at)}:R>)."
        else:
            text = "That post has already gone out or was cancelled."
        await interaction.response.send_message(text, ephemeral=True)


class PostList(StaffView):
    def __init__(self, scheduler: Scheduler, posts: list[Post], guild: discord.Guild):
        super().__init__(timeout=600)
        self.scheduler = scheduler
        self.pick.options = self.options(posts, guild)

    @staticmethod
    def options(posts: list[Post], guild: discord.Guild) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=(post.text.splitlines()[0] if post.text else "Screenshots only")[:100], value=str(post.id),
                description=f"#{getattr(guild.get_channel(post.channel_id), 'name', 'deleted channel')}"[:100],
            )
            for post in posts[:25]
        ]

    @staticmethod
    def lines(posts: list[Post]) -> str:
        return "\n".join(
            (f"⚠️ On hold: {p.held}" if p.held else f"<t:{int(p.at)}:F>") + f" · <#{p.channel_id}> · by <@{p.author_id}>" for p in posts
        )

    @discord.ui.select(placeholder="Look at a post, or change it…")
    async def pick(self, interaction: discord.Interaction, menu: discord.ui.Select) -> None:
        await self.open(self.scheduler, interaction, int(menu.values[0]))

    @staticmethod
    async def open(scheduler: Scheduler, interaction: discord.Interaction, post_id: int) -> None:
        post = scheduler.store.post(post_id, interaction.guild_id)
        if post is None:
            await interaction.response.send_message("That post has already gone out or was cancelled.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(
            post.text or None, files=as_files(scheduler.files.load(post.folder)), view=PostActions(scheduler, post),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )


class PostActions(StaffView):
    def __init__(self, scheduler: Scheduler, post: Post):
        super().__init__(timeout=600)
        self.scheduler, self.post_id = scheduler, post.id

    async def current(self, interaction: discord.Interaction) -> Post | None:
        post = self.scheduler.store.post(self.post_id, interaction.guild_id)
        if post is None:
            await interaction.response.send_message("That post has already gone out or was cancelled.", ephemeral=True)
        return post

    @discord.ui.button(label="Change text or screenshots")
    async def change(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if post := await self.current(interaction):
            images = self.scheduler.files.load(post.folder)
            await interaction.response.send_modal(
                PostForm(self.scheduler, channel_id=post.channel_id, at=post.at, post=post, text=post.text, images=images)
            )

    @discord.ui.button(label="Change time")
    async def time(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if post := await self.current(interaction):
            await interaction.response.send_modal(TimeForm(self.scheduler, post, self.scheduler.store.timezone(post.guild_id)))

    @discord.ui.button(label="Post now", style=discord.ButtonStyle.primary)
    async def now(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        post = await self.current(interaction)
        if post is None:
            return
        channel = interaction.guild.get_channel(post.channel_id)
        if channel is not None and not can_post(channel, interaction.user):
            await interaction.response.send_message("You can't post in that channel yourself.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        problem = await self.scheduler.publish(post)
        await interaction.followup.send(f"It didn't go out. {problem}" if problem else "Posted.", ephemeral=True)

    @discord.ui.button(label="Cancel the post", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if post := await self.current(interaction):
            self.scheduler.remove(post)
            log.info("scheduled post %s cancelled by user %s", post.id, interaction.user.id)
            await interaction.response.send_message("Cancelled, and its screenshots are deleted.", ephemeral=True)


def add_commands(bot: FaqBot, scheduler: Scheduler) -> None:
    group = app_commands.Group(
        name="schedule", description="Schedule posts with screenshots", guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    async def zone_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        typed = current.lower().replace(" ", "_")
        return [app_commands.Choice(name=z, value=z) for z in ZONES if typed in z.lower()][:25]

    @group.command(name="post", description="Write a post now and have it go out later")
    @app_commands.describe(
        channel="Where it goes", when="2026-12-25 18:30, or a delay such as 2h or 3d",
        timezone="Your time zone, such as Europe/London. Remembered for next time",
    )
    @app_commands.check(staff_only)
    @app_commands.autocomplete(timezone=zone_choices)
    async def post_command(interaction: discord.Interaction, channel: discord.TextChannel, when: str, timezone: str | None = None) -> None:
        zone = timezone or bot.store.timezone(interaction.guild_id)
        try:
            if zone not in ZONES:
                raise Problem("I don't know that time zone. Pick one from the list, such as Europe/London.")
            at = parse_when(when, zone, discord.utils.utcnow())
            if not can_post(channel, interaction.user):
                raise Problem("You can only schedule posts for a channel you can post in yourself.")
            if not can_post(channel, interaction.guild.me):
                raise Problem(f"I can't post in {channel.mention}. I need View Channel, Send Messages and Attach Files there.")
        except Problem as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        if timezone:
            bot.store.set_timezone(interaction.guild_id, zone)
        await interaction.response.send_modal(PostForm(scheduler, channel_id=channel.id, at=at))

    @group.command(name="list", description="See, change or cancel scheduled posts")
    @app_commands.check(staff_only)
    async def list_command(interaction: discord.Interaction) -> None:
        posts = bot.store.posts(guild_id=interaction.guild_id)
        if not posts:
            await interaction.response.send_message("Nothing is scheduled.", ephemeral=True)
            return
        await interaction.response.send_message(PostList.lines(posts)[:2000], view=PostList(scheduler, posts, interaction.guild), ephemeral=True)

    bot.tree.add_command(group)
