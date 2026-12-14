"""Persistent bookkeeping of whether users can be reached on discord and whether their ESI tokens still work.

Counters are stored in the database so they survive restarts. Only failures that are caused by the user's setup
are counted (rejected tokens, missing channels / permissions); outages on CCP's or discord's side are not.
"""
import functools
import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta, UTC

from peewee import fn

from models import UserHealth, CharacterHealth, Character, User

logger = logging.getLogger('discord.timer.health')

# Successful attempts are only written to the database this often unless the state changed, to keep writes low.
SUCCESS_WRITE_INTERVAL = timedelta(minutes=5)

# If more than this fraction of all users / characters fail at the same time, the problem is most likely on our
# side (e.g. a wrong CCP secret or discord token) or an outage, so nobody gets mailed or deleted because of it.
MASS_FAILURE_FRACTION = float(os.getenv("MASS_FAILURE_FRACTION", "0.5"))
MASS_FAILURE_MIN_POPULATION = 10

ERROR_TEXT_LIMIT = 500


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def isoformat(timestamp: datetime | None) -> str | None:
    return timestamp.isoformat() + "Z" if timestamp else None


def never_raise(default=None):
    """Bookkeeping must never break message delivery or ESI polling."""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                logger.error(f"{func.__name__}() failed: {e}", exc_info=True)
                return default

        return wrapper

    return decorator


def _user_health(user_id) -> UserHealth:
    health, _ = UserHealth.get_or_create(user_id=str(user_id))
    return health


def _character_health(character) -> CharacterHealth:
    health, _ = CharacterHealth.get_or_create(
        character_id=str(character.character_id),
        defaults={"user_id": str(character.user_id)},
    )
    return health


# Discord

@never_raise()
def record_discord_success(user, via_dm: bool = False, error: str | None = None):
    """A message reached the user. via_dm: only through the DM fallback because the callback channel is broken."""
    health = _user_health(user.user_id)
    now = utcnow()
    status = "dm_fallback" if via_dm else "ok"
    changed = health.discord_status != status or health.discord_failures > 0

    if not changed and health.discord_last_success and now - health.discord_last_success < SUCCESS_WRITE_INTERVAL:
        return

    if health.discord_status == "unreachable":
        logger.info(f"{user} is reachable on discord again ({status}) after {health.discord_failures} failed attempts.")

    health.discord_status = status
    health.discord_failures = 0
    health.discord_failing_since = None
    health.discord_last_success = now
    health.eve_mails_this_incident = 0
    if via_dm and error:
        health.discord_last_error = error[:ERROR_TEXT_LIMIT]
    health.save()

    if changed:
        CharacterHealth.update(abandon_attempts=0).where(CharacterHealth.user_id == str(user.user_id)).execute()


@never_raise(default=1)
def record_discord_failure(user, error: str) -> int:
    """Neither the callback channel nor a DM reached the user. Returns the number of failures in a row, so callers
    can log the first one prominently and the repetitions quietly."""
    health = _user_health(user.user_id)
    now = utcnow()
    health.discord_status = "unreachable"
    health.discord_failures += 1
    health.discord_failing_since = health.discord_failing_since or now
    health.discord_last_failure = now
    health.discord_last_error = error[:ERROR_TEXT_LIMIT]
    health.save()
    return health.discord_failures


@never_raise(default=False)
def is_discord_unreachable(user_id) -> bool:
    health = UserHealth.get_or_none(UserHealth.user_id == str(user_id))
    return health is not None and health.discord_status == "unreachable"


# ESI

@never_raise()
def record_esi_success(character, force: bool = False):
    """The refresh token of a character was accepted."""
    health = _character_health(character)
    now = utcnow()
    changed = health.esi_failures > 0 or health.abandon_attempts > 0

    if (not changed and not force and health.esi_last_success
            and now - health.esi_last_success < SUCCESS_WRITE_INTERVAL):
        return

    if health.esi_failures > 0:
        logger.info(f"Token of {character} works again after {health.esi_failures} failed attempts.")

    health.user_id = str(character.user_id)
    health.esi_failures = 0
    health.esi_failing_since = None
    health.esi_last_success = now
    health.abandon_attempts = 0
    health.save()


@never_raise(default=1)
def record_esi_failure(character, error: str) -> int:
    """The refresh token of a character was rejected by the SSO. Returns the number of failures in a row."""
    health = _character_health(character)
    now = utcnow()
    health.user_id = str(character.user_id)
    health.esi_failures += 1
    health.esi_failing_since = health.esi_failing_since or now
    health.esi_last_failure = now
    health.esi_last_error = error[:ERROR_TEXT_LIMIT]
    health.save()
    return health.esi_failures


@never_raise(default=0)
def increment_abandon_attempts(character) -> int:
    health = _character_health(character)
    health.abandon_attempts += 1
    health.save()
    return health.abandon_attempts


@never_raise()
def reset_abandon_attempts(character):
    CharacterHealth.update(abandon_attempts=0).where(
        CharacterHealth.character_id == str(character.character_id)
    ).execute()


@never_raise(default=frozenset())
def working_character_ids(user_id) -> set[str]:
    """Characters of a user whose token was accepted recently and has not failed since."""
    threshold = utcnow() - timedelta(days=2)
    return {
        health.character_id for health in CharacterHealth.select().where(
            (CharacterHealth.user_id == str(user_id)) &
            (CharacterHealth.esi_failures == 0) &
            (CharacterHealth.esi_last_success >= threshold)
        )
    }


# Safety guards

def _fraction_exceeded(failing: int, total: int) -> bool:
    return total >= MASS_FAILURE_MIN_POPULATION and failing / total > MASS_FAILURE_FRACTION


@never_raise(default=True)
def esi_mass_failure() -> bool:
    failing = CharacterHealth.select().where(CharacterHealth.esi_failures > 0).count()
    return _fraction_exceeded(failing, Character.select().count())


@never_raise(default=True)
def discord_mass_failure() -> bool:
    failing = UserHealth.select().where(UserHealth.discord_status == "unreachable").count()
    return _fraction_exceeded(failing, User.select().count())


# Maintenance

@never_raise(default=0)
def cleanup_orphans() -> int:
    """Remove tracking data of users / characters that no longer exist."""
    deleted = UserHealth.delete().where(UserHealth.user_id.not_in(User.select(User.user_id))).execute()
    deleted += CharacterHealth.delete().where(
        CharacterHealth.character_id.not_in(Character.select(Character.character_id))
    ).execute()
    return deleted


# Reporting

def _user_state(discord_status: str, characters_total: int, characters_failing: int) -> str:
    discord_down = discord_status == "unreachable"
    eve_down = characters_total > 0 and characters_failing == characters_total

    if discord_down and eve_down:
        return "abandoned"
    if discord_down:
        return "discord_down"
    if eve_down:
        return "eve_down"
    if characters_failing > 0:
        return "eve_partial"
    if discord_status == "dm_fallback":
        return "callback_channel_broken"
    return "ok"


STATE_ORDER = ["abandoned", "discord_down", "eve_down", "eve_partial", "callback_channel_broken"]


def problem_report() -> dict:
    """All users which currently have a problem on the discord or the ESI side. Only uses the database.

    The report is public, so it only contains discord user ids and aggregated character info, never which EVE
    characters belong to which discord user.
    """
    user_healths = {health.user_id: health for health in UserHealth.select()}

    character_healths = defaultdict(list)
    for health in CharacterHealth.select():
        character_healths[health.user_id].append(health)

    character_counts = {
        str(user_id): count for user_id, count in
        Character.select(Character.user, fn.COUNT(Character.character_id)).group_by(Character.user).tuples()
    }

    users = []
    for user_id in set(user_healths) | set(character_healths):
        user_health = user_healths.get(user_id)
        characters = character_healths.get(user_id, [])
        failing = [c for c in characters if c.esi_failures > 0]
        characters_total = character_counts.get(user_id, 0)
        discord_status = user_health.discord_status if user_health else "unknown"

        state = _user_state(discord_status, characters_total, len(failing))
        if state == "ok":
            continue

        latest_failure = max(failing, key=lambda c: c.esi_last_failure or datetime.min, default=None)
        last_esi_success = [c.esi_last_success for c in characters if c.esi_last_success]
        users.append({
            "user_id": user_id,
            "state": state,
            "discord": {
                "status": discord_status,
                "failed_attempts": user_health.discord_failures if user_health else 0,
                "failing_since": isoformat(user_health.discord_failing_since) if user_health else None,
                "last_reached": isoformat(user_health.discord_last_success) if user_health else None,
                "last_error": user_health.discord_last_error if user_health and discord_status != "ok" else None,
            },
            "eve": {
                "status": "ok" if not failing else "down" if len(failing) == characters_total else "partial",
                "characters": characters_total,
                "characters_failing": len(failing),
                "failed_attempts": max((c.esi_failures for c in failing), default=0),
                "failing_since": isoformat(min((c.esi_failing_since for c in failing if c.esi_failing_since),
                                               default=None)),
                "last_reached": isoformat(max(last_esi_success, default=None)),
                "last_error": latest_failure.esi_last_error if latest_failure else None,
            },
            "eve_mail": {
                "last_sent": isoformat(user_health.eve_mail_last_sent) if user_health else None,
                "sent_this_incident": user_health.eve_mails_this_incident if user_health else 0,
            },
        })

    users.sort(key=lambda u: (STATE_ORDER.index(u["state"]), u["user_id"]))

    summary = {state: 0 for state in STATE_ORDER}
    for user in users:
        summary[user["state"]] += 1

    return {
        "generated_at": isoformat(utcnow()),
        "total_users": User.select().count(),
        "problematic": len(users),
        "summary": summary,
        "users": users,
    }
