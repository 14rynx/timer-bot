import aiohttp
import asyncio
import collections
import logging
import os
import time as monotonic_time
import zlib
from datetime import datetime, time, timedelta, UTC, date
from discord.ext import tasks

import health
from actions.esi import handle_auth_error, handle_structure_error, handle_notification_error, describe_exception
from actions.esi import authenticate_character, TokenRejected, send_background_warning, callback_broken_warning
from actions.notification import send_notification_message
from actions.structure import send_structure_message
from messaging import send_background_message, check_callback_channel
from models import Character, User, Notification

logger = logging.getLogger('discord.timer.relay')

# Scheduling
NOTIFICATION_CACHE_TIME = 600
NOTIFICATION_PHASES = 12

STATUS_CACHE_TIME = 3600
STATUS_PHASES = 12

notification_phase = -1
status_phase = -1

DISCORD_PROBE_HOURS = float(os.getenv("DISCORD_PROBE_HOURS", "6"))

# Day on which the skipped downtime was last logged, so it is logged once per downtime instead of once per run
downtime_logged_on: date | None = None


def is_server_downtime_now(extended=False):
    now_utc = datetime.now(UTC).time()
    if extended:
        return time(11, 0) <= now_utc < time(12, 0)
    return time(11, 0) <= now_utc < time(11, 10)


class RunStats:
    """Outcome of one run of a polling loop. Single characters are only logged at debug level, the run as a whole
    gets one summary line, which is a warning if ESI could not be reached or the loop can not keep up."""

    def __init__(self, name: str, phase: int, interval: float):
        self.name, self.phase, self.interval = name, phase, interval
        self.started = monotonic_time.monotonic()
        self.characters = self.ok = self.token_rejected = self.response_errors = self.unexpected = 0
        self.connection_errors = collections.Counter()

    def connection_error(self, character, exception: BaseException):
        description = describe_exception(exception)
        self.connection_errors[description] += 1
        logger.debug(f"{self.name} got a connection error for {character}, skipping: {description}")

    def log(self):
        duration = monotonic_time.monotonic() - self.started
        failed = sum(self.connection_errors.values())
        message = (
            f"{self.name} phase {self.phase}: {self.characters} characters, {self.ok} ok, "
            f"{self.token_rejected} token rejected, {self.response_errors} ESI errors, "
            f"{failed} connection errors, {self.unexpected} unexpected errors in {duration:.0f}s"
        )
        level = logging.DEBUG

        if failed:
            causes = ", ".join(f"{cause} x{count}" for cause, count in self.connection_errors.most_common(3))
            message += f" (connection errors: {causes})"
            # Connection errors around the downtime are expected
            if not is_server_downtime_now(extended=True):
                level = logging.WARNING

        if duration > self.interval:
            message += f". This is slower than the {self.interval:.0f}s interval, the loop is falling behind"
            level = logging.WARNING

        logger.log(level, message + ".")


def phase_offset(corporation_id, total_phases: int) -> int:
    """Stable per corporation shift of its phases. Without it the first character of every corporation would run
    in phase 0, and as most corporations have only one character, phase 0 would get almost all of them."""
    try:
        return int(corporation_id) % total_phases
    except (TypeError, ValueError):
        return zlib.crc32(str(corporation_id).encode()) % total_phases


async def schedule_characters(action_lock, phase, total_phases):
    """Returns a subset of characters depending on the current phase, such that in total_phases
    all characters are used exactly once, and characters in the same corp are spread as evenly as possible."""
    global downtime_logged_on

    try:
        if is_server_downtime_now():
            today = datetime.now(UTC).date()
            level = logging.INFO if downtime_logged_on != today else logging.DEBUG
            downtime_logged_on = today
            logger.log(level, "ESI is probably down (11:00–11:10 UTC). Skipping runs until then.")
            return

        async with action_lock:
            corporation_characters = collections.defaultdict(list)
            # Load the users together with the characters, so a user deleted during the run can not break logging
            for character in Character.select(Character, User).join(User):
                corporation_characters[character.corporation_id].append(character)

            # Now go through each corporation and run depending on the phase
            for corporation_id, characters in corporation_characters.items():
                offset = phase_offset(corporation_id, total_phases)
                for i, character in enumerate(characters):
                    if phase == (int(i / len(characters) * total_phases) + offset) % total_phases:
                        # Characters can get deleted while the run is going on (revoked / abandoned)
                        if not Character.select().where(Character.character_id == character.character_id).exists():
                            continue
                        logger.debug(f"Scheduling Corporation: {corporation_id} Character: {character}.")
                        yield character
    except Exception as e:
        logger.critical(f"schedule_characters got an unhandled exception: {e}.", exc_info=True)
        return


@tasks.loop(seconds=NOTIFICATION_CACHE_TIME // NOTIFICATION_PHASES + 1)
async def notification_pings(action_lock, preston, bot):
    """Periodically fetch notifications from ESI"""
    global notification_phase
    notification_phase = (notification_phase + 1) % NOTIFICATION_PHASES
    logger.debug(f"Running notification_pings in phase {notification_phase}.")
    stats = RunStats("notification_pings", notification_phase, notification_pings.seconds)

    async for character in schedule_characters(action_lock, notification_phase, NOTIFICATION_PHASES):
        stats.characters += 1
        authed_preston = None
        try:
            try:
                try:
                    authed_preston = await authenticate_character(preston, character)
                except TokenRejected as exp:
                    stats.token_rejected += 1
                    await handle_auth_error(character, bot, character.user, preston, exp)
                    continue
                try:
                    response = await authed_preston.get_op(
                        "GetCharactersCharacterIdNotifications",
                        character_id=character.character_id,
                    )
                except aiohttp.ClientResponseError as exp:
                    stats.response_errors += 1
                    await handle_notification_error(character, exp)
                    continue
            except aiohttp.ClientConnectionError as exp:
                stats.connection_error(character, exp)
            except Exception as e:
                stats.unexpected += 1
                logger.error(
                    f"notification_pings information gathering got an unfamiliar exception for {character}: {e}.",
                    exc_info=True
                )
            else:
                stats.ok += 1
                try:
                    for notification in reversed(response):
                        await send_notification_message(
                            notification, bot, character.user, authed_preston, identifier=str(character)
                        )
                except Exception as e:
                    stats.unexpected += 1
                    logger.error(
                        f"notification_pings information sending got an unfamiliar exception for {character}: {e}.",
                        exc_info=True)
        finally:
            # Every authenticated preston has its own HTTP session
            if authed_preston is not None:
                await authed_preston.close()

    stats.log()


@tasks.loop(seconds=STATUS_CACHE_TIME // STATUS_PHASES + 1)
async def status_pings(action_lock, preston, bot):
    """Periodically fetch structure state apu from ESI"""
    global status_phase
    status_phase = (status_phase + 1) % STATUS_PHASES
    logger.debug(f"Running status_pings in phase {status_phase}.")
    stats = RunStats("status_pings", status_phase, status_pings.seconds)

    async for character in schedule_characters(action_lock, status_phase, STATUS_PHASES):
        stats.characters += 1
        authed_preston = None
        try:
            try:
                try:
                    authed_preston = await authenticate_character(preston, character)
                except TokenRejected as exp:
                    stats.token_rejected += 1
                    await handle_auth_error(character, bot, character.user, preston, exp)
                    continue
                try:
                    response = await authed_preston.get_op(
                        "GetCorporationsCorporationIdStructures",
                        corporation_id=character.corporation_id,
                    )
                except aiohttp.ClientResponseError as exp:
                    stats.response_errors += 1
                    await handle_structure_error(character, authed_preston, exp, bot=bot, user=character.user)
                    continue
            except aiohttp.ClientConnectionError as exp:
                stats.connection_error(character, exp)
            except Exception as e:
                stats.unexpected += 1
                logger.error(
                    f"status_pings information gathering got an unfamiliar exception for {character}: {e}.", exc_info=True
                )
            else:
                stats.ok += 1
                try:
                    for structure in response:
                        await send_structure_message(structure, bot, character.user, identifier=str(character))
                except Exception as e:
                    stats.unexpected += 1
                    logger.error(f"status_pings information sending got an unfamiliar exception for {character}: {e}.",
                                 exc_info=True)
        finally:
            # Every authenticated preston has its own HTTP session
            if authed_preston is not None:
                await authed_preston.close()

    stats.log()


@tasks.loop(hours=42)
async def no_auth_pings(action_lock, bot):
    """Periodically remind users that don't have characters linked so they don't get surprised."""
    async with action_lock:
        try:
            for user in User.select():
                if not user.characters.exists():
                    warning_text = (
                        "### WARNING\n"
                        f"<@{user.user_id}>, your discord account is linked to timer-bot, but you have not authorized any characters.\n"
                        f"This means you will not get any notifications about reinforced structures or fuel"
                        f"- If you to not intend to use this bot anymore, write `/revoke` to de-register.\n"
                        f"- Otherwise add some character with `/auth`"
                    )
                    await send_background_message(bot, user, warning_text)

        except Exception as e:
            logger.error(f"Error while trying to notify users without auth: {e}", exc_info=True)


@tasks.loop(hours=1)
async def cleanup_old_notifications(action_lock):
    """Delete notifications older than 4 weeks."""
    async with action_lock:
        try:
            threshold = datetime.now(UTC) - timedelta(days=2)
            deleted = Notification.delete().where(Notification.timestamp < threshold).execute()
            logger.debug(f"cleanup_old_notifications() deleted {deleted} old notifications older than 2 days.")
            orphans = health.cleanup_orphans()
            if orphans:
                logger.info(f"cleanup_old_notifications() removed reachability data of {orphans} deleted users / characters.")
        except Exception as e:
            logger.error(f"cleanup_old_notifications() unhandled exception: {e}", exc_info=True)


@tasks.loop(hours=DISCORD_PROBE_HOURS)
async def discord_probes(bot):
    """Periodically check that every user's callback channel still works, so broken setups are noticed even when
    there is nothing to notify about. Broken channels get a warning, which falls back to DMs and records whether
    the user can be reached at all."""
    try:
        for user in list(User.select()):
            try:
                works, problem = await check_callback_channel(bot, user)
                if works is True:
                    health.record_discord_success(user)
                elif works is False:
                    await send_background_warning(bot, user, await callback_broken_warning(user, problem), quiet=True)
            except Exception as e:
                logger.error(f"discord_probes() failed for {user}: {e}", exc_info=True)
            await asyncio.sleep(0.5)  # Spread the requests out, this is not urgent
    except Exception as e:
        logger.error(f"discord_probes() unhandled exception: {e}", exc_info=True)
