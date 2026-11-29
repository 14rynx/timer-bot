import asyncio
from types import SimpleNamespace

import aiohttp
import discord

import messaging
from fakes import FakeBot, http_error, unknown_channel, dms_closed, missing_permissions
from models import User, UserHealth


def make_user(user_id="100"):
    return User.create(user_id=user_id, callback_channel_id="555")


def user_health(user_id="100"):
    return UserHealth.get(UserHealth.user_id == user_id)


def send(bot, user):
    return asyncio.run(messaging.send_background_message(bot, user, "hi", quiet=True))


def test_callback_channel_works():
    user = make_user()
    bot = FakeBot()
    assert send(bot, user)
    assert bot.callback.sent == ["hi"]
    assert user_health().discord_status == "ok"


def test_unreachable_on_both_channels_is_counted():
    user = make_user()
    bot = FakeBot(channel_error=unknown_channel(), dm_error=dms_closed())
    assert not send(bot, user)
    assert not send(bot, user)

    health = user_health()
    assert health.discord_status == "unreachable"
    assert health.discord_failures == 2
    assert health.discord_failing_since is not None
    assert "10003" in health.discord_last_error and "50007" in health.discord_last_error


def test_discord_outage_is_not_counted():
    user = make_user()
    outage = http_error(discord.DiscordServerError, 503, 0, "Service Unavailable")
    assert not send(FakeBot(channel_error=outage), user)
    assert not send(FakeBot(channel_error=aiohttp.ClientConnectionError()), user)
    assert UserHealth.get_or_none(UserHealth.user_id == "100") is None


def test_missing_send_permission_falls_back_to_dm():
    user = make_user()
    bot = FakeBot(send_error=missing_permissions())
    assert send(bot, user)

    assert len(bot.dm.sent) == 2  # Warning about the broken callback channel + the message
    health = user_health()
    assert health.discord_status == "dm_fallback"
    assert health.discord_failures == 0
    assert "50013" in health.discord_last_error


def test_recovery_resets_failures():
    user = make_user()
    send(FakeBot(channel_error=unknown_channel(), dm_error=dms_closed()), user)
    assert send(FakeBot(), user)

    health = user_health()
    assert (health.discord_status, health.discord_failures, health.discord_failing_since) == ("ok", 0, None)


class Permissions:
    def __init__(self, allowed):
        self.view_channel = self.send_messages = allowed


class GuildChannel:
    def __init__(self, allowed):
        self.guild, self.allowed = SimpleNamespace(me=object()), allowed

    def permissions_for(self, _member):
        return Permissions(self.allowed)


class ProbeBot:
    def __init__(self, result):
        self.result = result

    async def fetch_channel(self, _channel_id):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def check(result):
    user, _ = User.get_or_create(user_id="100", defaults={"callback_channel_id": "555"})
    return asyncio.run(messaging.check_callback_channel(ProbeBot(result), user))


def test_check_callback_channel_ok():
    assert check(GuildChannel(True)) == (True, None)


def test_check_callback_channel_missing_permissions():
    works, problem = check(GuildChannel(False))
    assert works is False and "permission" in problem


def test_check_callback_channel_deleted():
    works, problem = check(unknown_channel())
    assert works is False and "10003" in problem


def test_check_callback_channel_unknown():
    assert check(SimpleNamespace(guild=None)) == (None, None)  # DM channel, can not tell without sending
    assert check(aiohttp.ClientConnectionError()) == (None, None)  # Our connection, not the user's problem
