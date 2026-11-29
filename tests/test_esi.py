import asyncio
import time
from types import SimpleNamespace

import aiohttp
import pytest

import health
from actions import esi
from fakes import FakeBot, FakePreston, unknown_channel, dms_closed
from models import User, Character, Challenge, CharacterHealth, UserHealth


def sso_error(status):
    request = SimpleNamespace(real_url="https://login.eveonline.com/v2/oauth/token")
    return aiohttp.ClientResponseError(request, (), status=status, message="Bad Request")


def make_character(character_id="9001", user_id="200"):
    user, _ = User.get_or_create(user_id=user_id, defaults={"callback_channel_id": "1"})
    return Character.create(character_id=character_id, corporation_id="1", user=user, token="a" * 24)


# Token refreshing

@pytest.mark.parametrize("status", [400, 401])
def test_rejected_token_raises_token_rejected(status):
    with pytest.raises(esi.TokenRejected):
        asyncio.run(esi.refresh_preston(FakePreston(error=sso_error(status)), "t" * 24))


def test_sso_outage_is_passed_through():
    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(esi.refresh_preston(FakePreston(error=aiohttp.ClientConnectionError()), "t" * 24))


def test_access_token_is_reused_until_it_expires():
    preston = FakePreston()
    character = make_character()

    for _ in range(3):
        asyncio.run(esi.authenticate_character(preston, character))
    assert preston.refreshes == 1

    refresh_token, access_token, expiration = esi.access_token_cache["9001"]
    assert expiration < time.time() + 1199 - esi.ACCESS_TOKEN_MARGIN + 1  # Safety margin applied once

    esi.access_token_cache["9001"] = (refresh_token, access_token, time.time() - 1)  # Expired
    asyncio.run(esi.authenticate_character(preston, character))
    assert preston.refreshes == 2


def test_unused_character_is_never_refreshed():
    preston = FakePreston()
    make_character("9001")
    used = make_character("9002")

    asyncio.run(esi.authenticate_character(preston, used))
    assert preston.refreshes == 1
    assert "9001" not in esi.access_token_cache


def test_new_refresh_token_invalidates_cached_access_token():
    preston = FakePreston()
    character = make_character()
    asyncio.run(esi.authenticate_character(preston, character))

    character.token = "b" * 24  # e.g. the user ran /auth again
    asyncio.run(esi.authenticate_character(preston, character))
    assert preston.refreshes == 2


def test_rotated_refresh_token_keeps_cache_valid():
    preston = FakePreston(rotate=True)
    character = make_character()
    asyncio.run(esi.authenticate_character(preston, character))

    character.token = esi.access_token_cache["9001"][0]  # What refresh_token_callback stored in the database
    asyncio.run(esi.authenticate_character(preston, character))
    assert preston.refreshes == 1


def test_rejected_token_is_recorded_and_clears_cache():
    character = make_character()
    asyncio.run(esi.authenticate_character(FakePreston(), character))
    esi.access_token_cache["9001"] = ("a" * 24, "old", time.time() - 1)

    with pytest.raises(esi.TokenRejected):
        asyncio.run(esi.authenticate_character(FakePreston(error=sso_error(400)), character))

    assert "9001" not in esi.access_token_cache
    record = CharacterHealth.get(CharacterHealth.character_id == "9001")
    assert record.esi_failures == 1 and record.esi_failing_since is not None


# Abandoned setups

async def no_character_name(*_args, **_kwargs):
    raise aiohttp.ClientConnectionError()


def handle_auth_error(character, times):
    bot = FakeBot(channel_error=unknown_channel(), dm_error=dms_closed())
    preston = SimpleNamespace(get_op=no_character_name)
    for _ in range(times):
        esi.sent_warnings.clear()
        asyncio.run(esi.handle_auth_error(character, bot, character.user, preston, esi.TokenRejected("x")))


def test_abandoned_characters_and_user_get_deleted(monkeypatch):
    monkeypatch.setattr(esi, "ABANDON_AFTER_ATTEMPTS", 3)
    first, second = make_character("9001"), make_character("9002")
    Challenge.create(user=first.user, state="abc")

    handle_auth_error(first, 2)
    assert CharacterHealth.get(CharacterHealth.character_id == "9001").abandon_attempts == 2

    handle_auth_error(first, 1)
    assert Character.get_or_none(Character.character_id == "9001") is None
    assert User.get_or_none(User.user_id == "200") is not None, "user still has a character"

    handle_auth_error(second, 3)
    assert User.get_or_none(User.user_id == "200") is None
    assert Challenge.select().count() == 0
    assert UserHealth.select().count() == 0 and CharacterHealth.select().count() == 0


def test_reachable_on_discord_again_resets_abandon_attempts(monkeypatch):
    monkeypatch.setattr(esi, "ABANDON_AFTER_ATTEMPTS", 3)
    character = make_character()

    handle_auth_error(character, 2)
    health.record_discord_success(character.user)
    assert CharacterHealth.get(CharacterHealth.character_id == "9001").abandon_attempts == 0

    handle_auth_error(character, 2)
    assert Character.get_or_none(Character.character_id == "9001") is not None
