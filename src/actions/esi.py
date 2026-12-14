import aiohttp
import json
import logging
import os
from datetime import datetime, timezone, timedelta
from discord import Interaction
from json import JSONDecodeError
from preston import Preston

import health
from messaging import send_background_message
from models import Character, delete_character, delete_user

# Configure the logger
logger = logging.getLogger('discord.timer.warnings')

# Characters whose token is rejected while their user can not be reached on discord are deleted after this many tries
ABANDON_AFTER_ATTEMPTS = int(os.getenv("ABANDON_AFTER_ATTEMPTS", "100"))

sent_warnings = {}


class TokenRejected(Exception):
    """The SSO no longer accepts the refresh token of a character (revoked, expired, character transferred, ...)."""
    failures = 1  # How many times in a row the token was rejected, set by authenticate_character


class SSOUnavailable(aiohttp.ClientConnectionError):
    """The SSO answered with an error that is not about the token (404 / 5xx), e.g. during downtime.
    A ClientConnectionError, so it is treated like any other outage."""


def describe_exception(error: BaseException) -> str:
    """Short one line description of an exception for log messages, e.g. 'ServerTimeoutError: Connection timeout'."""
    text = str(error)
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


# Access tokens are valid for ~20 minutes. They are kept in memory between polling cycles, so the SSO is only
# asked for a new one once the old one ran out instead of for every request.
# key -> (refresh_token, access_token, access_expiration)
ACCESS_TOKEN_MARGIN = 60  # Seconds, don't start requests with a token that is about to expire
access_token_cache: dict[str, tuple[str, str, float]] = {}


async def refresh_preston(preston: Preston, refresh_token: str, cache_key: str | None = None) -> Preston:
    """Get an authenticated preston for a refresh token, only contacting the SSO if no cached access token is valid.

    Only call this right before making a request with the token, so tokens that are never used are never refreshed.

    Preston would otherwise refresh lazily on the first request, which made a rejected token indistinguishable
    from an error of the endpoint that was called. Refreshing here surfaces it as TokenRejected.
    Outages (aiohttp.ClientConnectionError) and other errors are passed through, they are not the user's fault.

    The returned preston has its own HTTP session: close it with `await authed_preston.close()` (or `async with`)
    once done, otherwise the session is only closed whenever the garbage collector gets to it.
    """
    try:
        authed_preston = await preston.authenticate_from_token(refresh_token)
    except Exception as e:
        raise TokenRejected(str(e)) from e  # Malformed / legacy token

    cached = access_token_cache.get(cache_key) if cache_key else None
    if cached and cached[0] == refresh_token:  # A new refresh token (e.g. after /auth) invalidates the cache
        authed_preston.access_token, authed_preston.access_expiration = cached[1], cached[2]

    try:
        try:
            await authed_preston._try_refresh_access_token()  # No-op while the access token is still valid
        except aiohttp.ClientResponseError as e:
            access_token_cache.pop(cache_key, None)
            if e.status in [400, 401]:
                raise TokenRejected(f"SSO rejected the refresh token: {e.status} {e.message}") from e
            if e.status == 404 or e.status >= 500:
                raise SSOUnavailable(f"SSO answered {e.status} {e.message}") from e
            raise
    except BaseException:
        await authed_preston.close()  # The caller never gets this preston, so it has to be closed here
        raise

    if cache_key and authed_preston.access_token:
        if not cached or cached[1] != authed_preston.access_token:  # Freshly refreshed, keep a safety margin
            authed_preston.access_expiration -= ACCESS_TOKEN_MARGIN
        access_token_cache[cache_key] = (
            authed_preston.refresh_token, authed_preston.access_token, authed_preston.access_expiration
        )
    return authed_preston


async def authenticate_character(preston: Preston, character: Character) -> Preston:
    """Get an authenticated preston for a character and keep track of whether its token still works.
    Only call this right before making requests for the character."""
    try:
        authed_preston = await refresh_preston(preston, character.token, cache_key=str(character.character_id))
    except TokenRejected as e:
        e.failures = health.record_esi_failure(character, str(e))
        raise
    health.record_esi_success(character)
    return authed_preston


def warning_due(log_text: str) -> bool:
    """Whether a background warning would actually be sent now, or is still muted from the last time."""
    return sent_warnings.get(log_text, 0) <= datetime.now(tz=timezone.utc).timestamp()


async def send_background_warning(bot, user, warning: tuple[str, str], quiet: bool = False):
    """Send a warning message to a user from a background process, making sure
    not to repeat the warning to many times and spamming the user"""

    warning_text, log_text = warning

    if not warning_due(log_text):
        logger.debug(f"Received warning {log_text}, waiting for next window at {sent_warnings[log_text]}")
        return True
    else:
        if await send_background_message(bot, user, warning_text, quiet=quiet):
            sent_warnings[log_text] = (datetime.now(tz=timezone.utc) + timedelta(days=1)).timestamp()
            return True
        else:
            return False


async def send_foreground_warning(interaction: Interaction, warning: tuple[str, str]):
    """Send an immediate warning to a foreground interaction."""
    warning_text, log_text = warning
    await interaction.followup.send(warning_text)


async def esi_permission_warning(character: Character, preston: Preston):
    """Send a warning to users to fix ESI permissions."""
    try:
        character_name = (await preston.get_op(
            'GetCharactersCharacterId',
            character_id=character.character_id
        )).get("name")
    except (aiohttp.ClientError, ValueError, KeyError, AttributeError, JSONDecodeError):
        character_name = None

    if character_name:
        warning_text = (
            "### WARNING\n"
            f"<@{character.user.user_id}>, the following character does not have permissions to fetch data from ESI: {character_name}\n"
            f"- If you to not intend to use this character anymore, remove him with `/revoke {character_name}`.\n"
            "- Otherwise re-authenticate with `/auth`."
        )
    else:
        warning_text = (
            "### WARNING\n"
            f"<@{character.user.user_id}>, your characters do not have permissions to fetch data from ESI.\n"
            "- If you to not intend to use this bot anymore, remove your characters with `/revoke`.\n"
            "- Otherwise re-authenticate with `/auth`."
        )

    log_text = f"esi_permission_warning for {character}"

    return warning_text, log_text


async def structure_permission_warning(character: Character, authed_preston: Preston):
    """A warning to users to fix in corporation permissions."""

    character_name = (await authed_preston.whoami()).get("character_name")

    warning_text = (
        "### WARNING\n"
        f"<@{character.user.user_id}>, The following character does not have permissions to see structure info: {character_name}\n"
        f"- If you to not intend to use this character, remove him with `/revoke {character_name}`.\n"
        "- Otherwise, fix your corp permissions in-game. To do that, go to \"Corporation\" -> \"Administration\" -> "
        "\"Role Management\" -> \"Station Services\" and add the \"Station Manager\" role, then check them with `/info`."
    )

    log_text = f"structure_permission_warning for {character}"

    return warning_text, log_text


NPC_CORPORATIONS = range(1_000_000, 2_000_000)


def is_npc_corporation(corporation_id) -> bool:
    try:
        return int(corporation_id) in NPC_CORPORATIONS
    except (TypeError, ValueError):
        return False


async def structure_npc_corp_warning(character: Character, authed_preston: Preston):
    """A warning to users whose character is in an NPC corporation, which has no structures to watch."""
    character_name = (await authed_preston.whoami()).get("character_name")

    warning_text = (
        "### WARNING\n"
        f"<@{character.user.user_id}>, the following character is in an NPC corporation and can thus not see "
        f"any structure info: {character_name}.\n"
        f"- If you to not intend to use this character, remove him with `/revoke {character_name}`.\n"
        "- If the character left your corporation, re-join it in-game, timer-bot picks up the change by itself."
    )

    log_text = f"structure_npc_corp_warning for {character}"

    return warning_text, log_text


async def structure_other_warning(character: Character, authed_preston: Preston, error_value: str):
    character_name = (await authed_preston.whoami()).get("character_name")

    warning_text = (
        "### WARNING\n"
        f"<@{character.user.user_id}>, the following character does not have permissions to see structure info: {character_name}\n"
        f"This is due to the following error: {error_value}\n"
        "There are no specific instructions to fix this error, so you have to try for yourself.\n"
        f"- In case you no longer need structure pings, you can remove the character with `/revoke {character_name}`.\n"
        "- Otherwise you can check if your permissions are correct with `/info`."
    )

    log_text = f"structure_other_warning for {character}"

    return warning_text, log_text


async def channel_warning(user):
    """A warning that the channel might not be reachable anymore"""
    warning_text = (
        "### WARNING\n"
        f"<@{user.user_id}>, the channel you are using for timer-bot callbacks is a private channel which the bot might eventually no longer "
        "be able to reach. Please use a channel in a server as your callback location."
    )

    log_text = f"channel_warning for {user}"
    return warning_text, log_text


async def updated_channel_warning(user, channel):
    """A warning that the channel might not be reachable anymore"""
    # DM channels have no mention
    location = f"the channel {channel.mention}" if hasattr(channel, "mention") else "this DM channel"
    warning_text = (
        "### WARNING\n"
        f"<@{user.user_id}>, the channel you were using for timer-bot callbacks was no longer reachable, "
        f"so {location} is now used instead. Use /callback to set up a different channel."
    )

    log_text = f"updated_channel_warning for {user}"
    return warning_text, log_text


async def unfixable_channel_warning(user, problem: str):
    """The callback channel is broken and the channel the user is in can not be used instead either."""
    warning_text = (
        "### WARNING\n"
        f"<@{user.user_id}>, timer-bot can no longer post in your callback channel ({problem}), "
        "and it can not post in this channel either, so you will not get any notifications. "
        "Give timer-bot the \"View Channel\" and \"Send Messages\" permissions in a channel and use `/callback` "
        "there, then check it with `/dryrun`."
    )

    log_text = f"unfixable_channel_warning for {user}"
    return warning_text, log_text


async def callback_broken_warning(user, problem: str):
    """A warning that the callback channel was found to be broken by a background check."""
    warning_text = (
        "### WARNING\n"
        f"<@{user.user_id}>, timer-bot can no longer post in your callback channel ({problem}). "
        "Use `/callback` in a server channel where timer-bot can write, then check it with `/dryrun`."
    )

    log_text = f"callback_broken_warning for {user}"
    return warning_text, log_text


def get_error_text(exception: aiohttp.ClientResponseError):
    if hasattr(exception, 'message') and exception.message:
        try:
            response_content = json.loads(exception.message)
            return response_content.get("error", "")
        except (ValueError, TypeError):
            return exception.message
    elif hasattr(exception, 'status'):
        return f"HTTP {exception.status}"
    else:
        return ""


async def handle_auth_error(character, bot, user, preston, exception: TokenRejected):
    """The token of a character got rejected: Warn the user and delete the character once the setup is abandoned,
    meaning the user can not be reached on discord either."""
    # Only the first rejection is news, the following ones are visible in the health report / at debug level
    level = logging.INFO if exception.failures <= 1 else logging.DEBUG
    logger.log(level, f"Token of {character} was rejected ({exception.failures}x in a row): {exception}")

    await send_background_warning(bot, user, await esi_permission_warning(character, preston))

    # Use the recorded discord state instead of the result of the warning, as warnings are only sent once a day
    if not health.is_discord_unreachable(user.user_id):
        health.reset_abandon_attempts(character)
        return

    attempts = health.increment_abandon_attempts(character)
    if attempts < ABANDON_AFTER_ATTEMPTS:
        logger.debug(f"{character} is unreachable on ESI and discord ({attempts}/{ABANDON_AFTER_ATTEMPTS} attempts).")
        return

    if health.esi_mass_failure() or health.discord_mass_failure():
        logger.error(
            f"{character} looks abandoned, but too many users are failing at once, so this is probably a "
            f"configuration problem or an outage. Not deleting anything."
        )
        return

    # Intended housekeeping, not an error of the bot
    logger.info(
        f"{character} can not be reached on either side (ESI & Discord) after {attempts} attempts and will be deleted."
    )
    delete_character(character)

    if not user.characters.exists():
        logger.info(f"{user} has no characters left and can not be reached on discord, deleting the user as well.")
        delete_user(user)


async def handle_structure_error(character, authed_preston, exception: aiohttp.ClientResponseError,
                                 bot=None, user=None, interaction=None):
    error_text = get_error_text(exception)
    log_message = (
        f"Structure fetch for {character} encountered ClientResponseError: "
        f"status={getattr(exception, 'status', None)}, message={error_text}"
    )
    # Known problems of the user's setup are logged when the user gets warned about them (at most once a day),
    # the repetitions in between only at debug level. Unknown errors are always worth a look.
    level = logging.DEBUG

    async def warn(warning_text):
        nonlocal level
        if warning_due(warning_text[1]):
            level = logging.INFO
        if interaction is not None:
            await send_foreground_warning(interaction, warning_text)
        if bot is not None and user is not None:
            await send_background_warning(bot, user, warning_text)

    if error_text == "Character does not have required role(s)":
        await warn(await structure_permission_warning(character, authed_preston))

    elif error_text in ["Character is not in the corporation", "Forbidden"]:
        try:
            # Try fast affiliation API
            new_corporation = (await authed_preston.post_op(
                'PostCharactersAffiliation',
                path_data={},
                post_data=[character.character_id]
            ))[0].get("corporation_id")
        except Exception as e:
            # Fall back to slow character API
            new_corporation = (await authed_preston.get_op(
                'GetCharactersCharacterId',
                character_id=character.character_id
            )).get("corporation_id")

        # ESI returns the id as a number, the database stores it as a string
        if str(character.corporation_id) == str(new_corporation):
            # Still in the same corporation, so the character just can not see its structures. ESI only tells why
            # in the response body, which aiohttp does not keep ("Forbidden" is the HTTP reason), so tell from
            # the corporation: NPC corporations have no structures, otherwise the character is missing the role.
            if is_npc_corporation(new_corporation):
                log_message += " -> character is in an NPC corporation."
                await warn(await structure_npc_corp_warning(character, authed_preston))
            else:
                log_message += " -> character is missing the Station Manager role."
                await warn(await structure_permission_warning(character, authed_preston))
        else:
            old_corporation = character.corporation_id
            character.corporation_id = str(new_corporation)
            character.save()
            level = logging.INFO
            log_message += f" -> corporation changed from {old_corporation} to {new_corporation}, updated."
            if interaction is not None:
                await interaction.followup.send(
                    f"Your character’s corporation ID `{old_corporation}` changed to `{new_corporation}`, which is now updated. Please retry the last command."
                )

    else:
        await warn(await structure_other_warning(character, authed_preston, error_text))
        level = logging.WARNING  # Unknown errors are always worth a look

    logger.log(level, log_message)


async def handle_notification_error(character, exception: aiohttp.ClientResponseError):
    logger.warning(
        f"Notification fetch for {character} encountered ClientResponseError: status={getattr(exception, 'status', None)}, message={get_error_text(exception)}"
    )
