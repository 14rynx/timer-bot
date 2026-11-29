import asyncio
from datetime import timedelta

import pytest

import health
import mailer
from actions.esi import TokenRejected
from models import User, Character, UserHealth


@pytest.fixture
def sent(monkeypatch):
    """Capture mails instead of sending them."""
    mails = []

    async def fake_send(_preston, recipients, subject, body):
        mails.append({"recipients": recipients, "subject": subject, "body": body})

    monkeypatch.setattr(mailer, "send_eve_mail", fake_send)
    monkeypatch.setattr(mailer, "MAIL_SPACING_SECONDS", 0)
    return mails


@pytest.fixture
def unreachable_user():
    """A user that can not be reached on discord for 13 hours, with one working and one broken character."""
    user = User.create(user_id="400", callback_channel_id="1")
    working = Character.create(character_id="7001", corporation_id="1", user=user, token="c" * 24)
    broken = Character.create(character_id="7002", corporation_id="1", user=user, token="d" * 24)
    health.record_esi_success(working)
    health.record_esi_failure(broken, "rejected")
    for _ in range(2):
        health.record_discord_failure(user, "callback channel: 404 Unknown Channel; DM: 403 <b>closed</b>")
    set_health(discord_failing_since=health.utcnow() - timedelta(hours=13))
    return user


def set_health(**fields):
    UserHealth.update(**fields).where(UserHealth.user_id == "400").execute()


def user_health():
    return UserHealth.get(UserHealth.user_id == "400")


def run_pings():
    asyncio.run(mailer.eve_mail_pings.coro(None))


def test_nothing_sent_without_mailer(sent, unreachable_user):
    run_pings()
    assert sent == []


def test_mail_goes_to_working_characters(sent, unreachable_user):
    mailer.set_mailer(123, "Mailer", "e" * 24)
    run_pings()

    assert len(sent) == 1
    assert sent[0]["recipients"] == ["7001"]
    assert "&lt;b&gt;closed&lt;/b&gt;" in sent[0]["body"]  # Error text is escaped
    assert user_health().eve_mails_this_incident == 1


def test_not_sent_too_early(sent, unreachable_user):
    mailer.set_mailer(123, "Mailer", "e" * 24)
    set_health(discord_failing_since=health.utcnow() - timedelta(hours=1))
    run_pings()
    assert sent == []


def test_interval_and_maximum_per_incident(sent, unreachable_user):
    mailer.set_mailer(123, "Mailer", "e" * 24)
    run_pings()
    run_pings()
    assert len(sent) == 1, "interval respected"

    for _ in range(5):
        set_health(eve_mail_last_attempt=health.utcnow() - timedelta(hours=100))
        run_pings()
    assert len(sent) == mailer.EVE_MAIL_MAX_PER_INCIDENT

    health.record_discord_success(unreachable_user)
    assert user_health().eve_mails_this_incident == 0


def test_rejected_mailer_token_is_not_held_against_user(monkeypatch, unreachable_user):
    mailer.set_mailer(123, "Mailer", "e" * 24)

    async def rejected(*_args):
        raise TokenRejected("revoked")

    monkeypatch.setattr(mailer, "send_eve_mail", rejected)
    run_pings()

    assert user_health().eve_mail_last_attempt is None
    assert "revoked" in mailer.get_mailer().last_error


def test_abandoned_user_is_not_mailed(sent, unreachable_user):
    mailer.set_mailer(123, "Mailer", "e" * 24)
    health.record_esi_failure(Character.get(Character.character_id == "7001"), "rejected")
    run_pings()
    assert sent == []


def test_setup_state_is_single_use():
    state = mailer.create_setup_state()
    assert mailer.consume_setup_state(state)
    assert not mailer.consume_setup_state(state)
    assert not mailer.consume_setup_state(None)
