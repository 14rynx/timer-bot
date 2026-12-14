"""EVE mails to users that can not be reached on discord anymore while their ESI tokens still work.

The hoster sets up a mailer character with the admin-only /mailer command. Mails are sent from that character to
the user's characters, so the users' own tokens do not need any additional scope.
"""
import asyncio
import html
import logging
import os
import secrets
import time
from datetime import timedelta

import aiohttp
from discord.ext import tasks
from preston import Preston

import health
from actions.esi import refresh_preston, TokenRejected
from models import MailerCharacter, User, UserHealth, db

logger = logging.getLogger('discord.timer.mailer')

MAIL_SCOPE = "esi-mail.send_mail.v1"

# Discord has to be unreachable for this long (and at least twice) before the first mail
EVE_MAIL_AFTER_HOURS = float(os.getenv("EVE_MAIL_AFTER_HOURS", "12"))
# Minimum time between two mails (or failed attempts) to the same user
EVE_MAIL_INTERVAL_HOURS = float(os.getenv("EVE_MAIL_INTERVAL_HOURS", "72"))
# Stop mailing after this many mails until the user was reachable on discord again
EVE_MAIL_MAX_PER_INCIDENT = int(os.getenv("EVE_MAIL_MAX_PER_INCIDENT", "3"))
# ISK the mailer is willing to pay for recipients with a CSPA charge
EVE_MAIL_APPROVED_COST = int(os.getenv("EVE_MAIL_APPROVED_COST", "0"))
# Optional contact info of the hoster appended to every mail
EVE_MAIL_CONTACT = os.getenv("EVE_MAIL_CONTACT", "")

# ESI rejects mails that are sent too fast ("MailStopSpamming"), so space them out
MAIL_SPACING_SECONDS = 30
MAILS_PER_RUN = 20

SETUP_STATE_PREFIX = "mailer-"
SETUP_STATE_TTL = 30 * 60
_setup_states: dict[str, float] = {}


def create_setup_state() -> str:
    """Create a one-time OAuth state for setting up the mailer character, valid for 30 minutes."""
    now = time.time()
    for state, expires in list(_setup_states.items()):
        if expires < now:
            del _setup_states[state]
    state = SETUP_STATE_PREFIX + secrets.token_urlsafe(60)
    _setup_states[state] = now + SETUP_STATE_TTL
    return state


def consume_setup_state(state: str | None) -> bool:
    expires = _setup_states.pop(state, None) if state else None
    return expires is not None and expires >= time.time()


def get_mailer() -> MailerCharacter | None:
    return MailerCharacter.select().first()


def set_mailer(character_id, character_name: str, token: str):
    with db.atomic():
        MailerCharacter.delete().execute()
        MailerCharacter.create(character_id=str(character_id), character_name=character_name, token=token)


def remove_mailer():
    MailerCharacter.delete().execute()


async def store_mailer_token(preston: Preston):
    """refresh_token_callback for the mail preston."""
    MailerCharacter.update(token=preston.refresh_token).execute()


def has_mail_scope(character_data: dict) -> bool:
    scopes = character_data.get("scopes", [])
    if isinstance(scopes, str):  # A single scope is not sent as a list in the JWT
        scopes = [scopes]
    return MAIL_SCOPE in scopes


async def send_eve_mail(mail_preston: Preston, recipient_ids: list[int], subject: str, body: str):
    mailer = get_mailer()
    if mailer is None:
        raise RuntimeError("No mailer character set up.")

    async with await refresh_preston(mail_preston, mailer.token, cache_key="mailer") as authed_preston:
        return await authed_preston.post_op(
            "PostCharactersCharacterIdMail",
            path_data={"character_id": mailer.character_id},
            post_data={
                "approved_cost": EVE_MAIL_APPROVED_COST,
                "recipients": [{"recipient_id": int(r), "recipient_type": "character"} for r in recipient_ids[:50]],
                "subject": subject[:1000],
                "body": body[:10000],
            },
        )


def unreachable_mail(user_health: UserHealth) -> tuple[str, str]:
    since = user_health.discord_failing_since.strftime("%Y-%m-%d %H:%M") if user_health.discord_failing_since else "?"
    error = html.escape(user_health.discord_last_error or "unknown")
    contact = f"<br><br>Questions? Contact {html.escape(EVE_MAIL_CONTACT)}" if EVE_MAIL_CONTACT else ""

    subject = "Timer-Bot can not reach you on Discord"
    body = (
        "Hello,<br><br>"
        "your characters are still linked to timer-bot, but timer-bot has not been able to deliver Discord "
        f"messages to you since {since} EVE time.<br>"
        f"Last error: {error}<br><br>"
        "<b>You will NOT receive pings about attacks, reinforcement timers or low fuel until this is fixed.</b>"
        "<br><br>"
        "To fix it:<br>"
        "- Make sure timer-bot is still on your Discord server and may view and write in your callback channel.<br>"
        "- Run /callback in a server channel where timer-bot can write, then test it with /dryrun.<br>"
        "- If you no longer use timer-bot, run /revoke or remove its access under "
        "community.eveonline.com/support/third-party-applications<br><br>"
        "This is an automated message, replies are not read."
        f"{contact}"
    )
    return subject, body


def due_users() -> list[UserHealth]:
    now = health.utcnow()
    return list(UserHealth.select().where(
        (UserHealth.discord_status == "unreachable") &
        (UserHealth.discord_failures >= 2) &
        (UserHealth.discord_failing_since <= now - timedelta(hours=EVE_MAIL_AFTER_HOURS)) &
        (UserHealth.eve_mails_this_incident < EVE_MAIL_MAX_PER_INCIDENT) &
        (UserHealth.eve_mail_last_attempt.is_null() |
         (UserHealth.eve_mail_last_attempt <= now - timedelta(hours=EVE_MAIL_INTERVAL_HOURS)))
    ).order_by(UserHealth.discord_failing_since))


@tasks.loop(hours=1)
async def eve_mail_pings(mail_preston: Preston):
    """Periodically send EVE mails to users who can not be reached on discord but still have working tokens.
    Users with neither working (abandoned setups) are not mailed, they get cleaned up instead."""
    try:
        if get_mailer() is None:
            return

        if health.discord_mass_failure():
            logger.warning("eve_mail_pings() skipped: too many users unreachable at once, probably a discord outage.")
            return

        sent = 0
        for user_health in due_users():
            if sent >= MAILS_PER_RUN:
                break

            user = User.get_or_none(User.user_id == user_health.user_id)
            if user is None:
                continue

            recipients = sorted(health.working_character_ids(user.user_id))
            if not recipients:
                continue  # Both sides down, abandoned setup

            subject, body = unreachable_mail(user_health)
            now = health.utcnow()
            try:
                await send_eve_mail(mail_preston, recipients, subject, body)
            except TokenRejected as e:
                logger.error(f"eve_mail_pings() mailer token was rejected, use /mailer setup again: {e}")
                MailerCharacter.update(last_error=f"Token rejected: {e}"[:500]).execute()
                return  # Do not record an attempt for the user, it was not their fault
            except aiohttp.ClientConnectionError as e:
                logger.warning(f"eve_mail_pings() ESI not reachable, trying again later: {e}")
                return
            except aiohttp.ClientResponseError as e:
                logger.warning(f"eve_mail_pings() could not mail {user}: {e.status} {e.message}")
                updates = {
                    UserHealth.eve_mail_last_attempt: now,
                    UserHealth.eve_mail_last_error: f"{e.status} {e.message}"[:500],
                }
            else:
                logger.info(f"eve_mail_pings() sent EVE mail to {user} ({len(recipients)} characters).")
                updates = {
                    UserHealth.eve_mail_last_attempt: now,
                    UserHealth.eve_mail_last_sent: now,
                    UserHealth.eve_mail_last_error: None,
                    UserHealth.eve_mails_this_incident: UserHealth.eve_mails_this_incident + 1,
                }
                MailerCharacter.update(last_error=None).execute()
                sent += 1

            # Targeted update, the row may have changed while waiting for ESI
            UserHealth.update(updates).where(UserHealth.user_id == user_health.user_id).execute()

            await asyncio.sleep(MAIL_SPACING_SECONDS)

    except Exception as e:
        logger.error(f"eve_mail_pings() unhandled exception: {e}", exc_info=True)
