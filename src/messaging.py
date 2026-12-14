import asyncio
import logging

import aiohttp
import discord

import health

logger = logging.getLogger('discord.timer.utils')

# Problems on discord's side or with our connection. These say nothing about the user's setup and are not counted.
TRANSIENT_ERRORS = (discord.DiscordServerError, aiohttp.ClientError, asyncio.TimeoutError)

# Problems with the destination the user configured (deleted channel, bot kicked, missing permissions, DMs closed).
DELIVERY_ERRORS = (discord.Forbidden, discord.NotFound, discord.HTTPException, discord.InvalidData, ValueError)


def describe_error(error: Exception) -> str:
    if isinstance(error, discord.HTTPException):
        return f"{error.status} {error.text or type(error).__name__} (code {error.code})"
    return f"{type(error).__name__}: {error}"


def dm_fallback_warning(user) -> str:
    return (
        "### WARNING\n"
        f"<@{user.user_id}>, timer-bot could not reach you through your callback channel but only through DMs. "
        f"Please use `/callback` to set up a callback channel in a server and ensure you are on a server with timer-bot. "
        f"Otherwise you might eventually no longer be reachable."
    )


async def check_callback_channel(bot, user) -> tuple[bool | None, str | None]:
    """Check whether timer-bot can post in the callback channel of a user without sending anything.
    Returns (True, None) if it works, (False, problem) if it is broken and (None, None) if it can not be told."""
    try:
        channel = await bot.fetch_channel(int(user.callback_channel_id))
    except TRANSIENT_ERRORS:
        return None, None
    except Exception as e:
        return False, describe_error(e)

    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None)
    if me is None:
        return None, None  # DM channel or uncached guild, only an actual message can tell

    permissions = channel.permissions_for(me)
    can_send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
    if permissions.view_channel and can_send:
        return True, None
    return False, "timer-bot is missing the View Channel or Send Messages permission"


def can_post_in_interaction_channel(interaction) -> bool:
    """Whether timer-bot can post in the channel a slash command was used in. Slash commands work in channels
    timer-bot can not see, so this has to be checked before using the channel for callbacks.
    Uses the permissions discord sends along with every interaction, so no request is needed."""
    channel = interaction.channel
    if getattr(channel, "guild", None) is None:
        return True  # DM with timer-bot
    permissions = interaction.app_permissions
    can_send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
    return permissions.view_channel and can_send


async def send_background_message(bot, user, message, identifier="<no identifier>", quiet=False):
    """Wrapper to send a message to a user, automatically handles not being able to reach user and fallback options.
    Returns true if successful
    """

    # Try the callback channel first
    try:
        channel = await bot.fetch_channel(int(user.callback_channel_id))
        await channel.send(message)
    except TRANSIENT_ERRORS as e:
        logger.warning(f"Sending message to {user} failed on discord's side ({describe_error(e)}), not counted.")
        return False
    except Exception as e:
        callback_error = e
        if not isinstance(e, DELIVERY_ERRORS):
            logger.warning(f"Sending message to {user} failed with an unexpected exception: {e}", exc_info=True)
    else:
        health.record_discord_success(user)
        return True

    # Fall back to DMs, this also covers channels that exist but where timer-bot is not allowed to write
    try:
        discord_user = await bot.fetch_user(int(user.user_id))
        dm_channel = await discord_user.create_dm()
        await dm_channel.send(dm_fallback_warning(user))
        await dm_channel.send(message)
    except TRANSIENT_ERRORS as e:
        logger.warning(f"Sending DM to {user} failed on discord's side ({describe_error(e)}), not counted.")
        return False
    except Exception as e:
        if not isinstance(e, DELIVERY_ERRORS):
            logger.warning(f"Sending DM to {user} failed with an unexpected exception: {e}", exc_info=True)
        error = f"callback channel: {describe_error(callback_error)}; DM: {describe_error(e)}"
        failures = health.record_discord_failure(user, error)
        if not quiet:
            # Only the user becoming unreachable is news, the repetitions are visible in the health report
            level = logging.INFO if failures <= 1 else logging.DEBUG
            logger.log(
                level,
                f"Sending message to {user} failed ({failures}x in a row, identifier: {identifier}): {error}."
            )
            logger.debug(f"Undelivered message to {user}: {message!r}")
        return False
    else:
        health.record_discord_success(user, via_dm=True, error=f"callback channel: {describe_error(callback_error)}")
        return True
