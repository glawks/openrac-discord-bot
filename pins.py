"""Lets people pin messages in forum threads they started, without giving them Discord's pin permission."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import app_commands

if TYPE_CHECKING:
    from bot import FaqBot

NAME = "Pin or unpin"
log = logging.getLogger("openrac-bot.pins")


async def toggle_pin(bot: FaqBot, interaction: discord.Interaction, message: discord.Message) -> str:
    """Pins or unpins a message if this person may. Returns what to tell them."""
    try:
        # Ask Discord rather than trust what came with the click: this decides who owns the thread.
        thread = await interaction.guild.fetch_channel(interaction.channel_id)
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
        return "I can't see this thread. A moderator needs to give me access to it."
    if not isinstance(thread, discord.Thread) or thread.parent_id not in bot.store.pin_forums:
        return "This only works in the forums that moderators have turned it on for."
    if thread.owner_id != interaction.user.id:
        return "Only the person who started this thread can pin messages in it."
    if thread.locked:
        return "This thread is locked, so only moderators can change its pins."
    if message.is_system():
        return "Discord doesn't allow pinning that kind of message."
    reason = f"Asked by {interaction.user} ({interaction.user.id}), who started the thread"
    try:
        # The menu's copy of the message can be out of date.
        message = await thread.fetch_message(message.id)
        if not message.pinned:
            await message.pin(reason=reason)
            bot.store.add_pin(message.id, interaction.user.id)
            log.info("user %s pinned message %s in thread %s", interaction.user.id, message.id, thread.id)
            return "Pinned. Use the same menu on it to unpin it."
        if bot.store.pinned_by(message.id) != interaction.user.id:
            # It may be a moderator's notice.
            return "Someone else pinned that message, so a moderator has to unpin it."
        await message.unpin(reason=reason)
        bot.store.forget_pin(message.id)
        log.info("user %s unpinned message %s in thread %s", interaction.user.id, message.id, thread.id)
        return "Unpinned."
    except discord.Forbidden:
        return "I'm not allowed to do that here. A moderator needs to give me the Pin Messages and Read Message History permissions."
    except discord.NotFound:
        return "That message was deleted."
    except discord.HTTPException as e:
        log.warning("could not change a pin in thread %s: %s", thread.id, e)
        return "Discord didn't accept that. The thread may have too many pins already."


def add_commands(bot: FaqBot) -> None:
    # Everyone sees this one; toggle_pin decides who may use it.
    @bot.tree.context_menu(name=NAME)
    @app_commands.guild_only()
    @app_commands.checks.cooldown(5, 60)
    async def pin_menu(interaction: discord.Interaction, message: discord.Message) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(await toggle_pin(bot, interaction, message), ephemeral=True)
