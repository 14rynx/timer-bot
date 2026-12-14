"""The log levels: problems of the bot / outages must stand out, known per-user states must not flood the log."""
import asyncio
import logging
from types import SimpleNamespace

import aiohttp
import pytest

import messaging
import relay
from actions import esi
from fakes import FakeBot, FakePreston, unknown_channel, dms_closed
from models import User, Character


def sso_error(status, message="Bad Request"):
    request = SimpleNamespace(real_url="https://login.eveonline.com/v2/oauth/token")
    return aiohttp.ClientResponseError(request, (), status=status, message=message)


def make_character(character_id="9001", user_id="200", corporation_id="12"):  # Multiple of 12: phase 0
    user, _ = User.get_or_create(user_id=user_id, defaults={"callback_channel_id": "1"})
    return Character.create(character_id=character_id, corporation_id=corporation_id, user=user, token="a" * 24)


def records(caplog, level):
    return [r for r in caplog.records if r.levelno == level and r.name.startswith("discord.timer")]


@pytest.fixture
def no_downtime(monkeypatch):
    monkeypatch.setattr(relay, "is_server_downtime_now", lambda extended=False: False)


# Polling runs

def run_notification_pings(preston):
    relay.notification_phase = -1  # Next run is phase 0, which contains the first character of every corporation
    asyncio.run(relay.notification_pings.coro(asyncio.Lock(), preston, FakeBot()))


def test_connection_errors_are_summarized_per_run(caplog, no_downtime):
    caplog.set_level(logging.DEBUG, logger="discord.timer")
    make_character("9001")
    make_character("9002", user_id="201", corporation_id="24")

    run_notification_pings(FakePreston(error=aiohttp.ServerTimeoutError("Connection timeout")))

    warnings = records(caplog, logging.WARNING)
    assert len(warnings) == 1, "one summary line instead of one warning per character"
    assert "2 connection errors" in warnings[0].message
    assert "ServerTimeoutError: Connection timeout x2" in warnings[0].message

    single = [r for r in records(caplog, logging.DEBUG) if "connection error for" in r.message]
    assert len(single) == 2 and "ServerTimeoutError" in single[0].message


def test_successful_run_is_quiet(caplog, no_downtime):
    caplog.set_level(logging.INFO)
    make_character()

    async def no_notifications(*_args, **_kwargs):
        return []

    class Preston(FakePreston):
        async def authenticate_from_token(self, refresh_token):
            authed = await super().authenticate_from_token(refresh_token)
            authed.get_op = no_notifications
            return authed

    run_notification_pings(Preston())
    assert not [r for r in caplog.records if r.name.startswith("discord.timer")]


def test_slow_run_warns_that_the_loop_falls_behind(caplog):
    stats = relay.RunStats("status_pings", 0, interval=301)
    stats.started -= 1000
    stats.log()
    assert "falling behind" in records(caplog, logging.WARNING)[0].message


def test_downtime_is_logged_once(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG, logger="discord.timer")
    monkeypatch.setattr(relay, "is_server_downtime_now", lambda extended=False: True)
    monkeypatch.setattr(relay, "downtime_logged_on", None)

    for _ in range(3):
        run_notification_pings(FakePreston())

    downtime = [r for r in caplog.records if "ESI is probably down" in r.message]
    assert [r.levelno for r in downtime] == [logging.INFO, logging.DEBUG, logging.DEBUG]


# ESI tokens

def test_sso_outage_is_not_a_rejected_token():
    for status in [404, 502]:
        with pytest.raises(esi.SSOUnavailable):
            asyncio.run(esi.refresh_preston(FakePreston(error=sso_error(status, "Not Found")), "t" * 24))
    assert issubclass(esi.SSOUnavailable, aiohttp.ClientConnectionError)


async def no_character_name(*_args, **_kwargs):
    raise aiohttp.ClientConnectionError()


def reject_token(character):
    try:
        asyncio.run(esi.authenticate_character(FakePreston(error=sso_error(400)), character))
    except esi.TokenRejected as e:
        preston = SimpleNamespace(get_op=no_character_name)
        asyncio.run(esi.handle_auth_error(character, FakeBot(), character.user, preston, e))


def test_only_first_token_rejection_is_info(caplog):
    caplog.set_level(logging.DEBUG, logger="discord.timer")
    character = make_character()

    for _ in range(3):
        reject_token(character)

    rejected = [r for r in caplog.records if "was rejected" in r.message]
    assert [r.levelno for r in rejected] == [logging.INFO, logging.DEBUG, logging.DEBUG]


# Discord

def test_failed_message_is_one_line_without_the_message(caplog):
    caplog.set_level(logging.INFO)
    user = User.create(user_id="100", callback_channel_id="555")
    bot = FakeBot(channel_error=unknown_channel(), dm_error=dms_closed())

    for _ in range(2):
        asyncio.run(messaging.send_background_message(bot, user, "### Secret\nmulti line", identifier="x"))

    failed = records(caplog, logging.INFO)
    assert len(failed) == 1, "only the first failure in a row is info"
    assert "\n" not in failed[0].message and "Secret" not in failed[0].message
