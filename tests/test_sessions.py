"""Every authenticated preston opens its own HTTP session, which has to be closed once it is no longer needed.
Otherwise aiohttp logs "Unclosed client session" whenever the garbage collector gets to it."""
import asyncio
from types import SimpleNamespace

import aiohttp
import pytest

import relay
from actions import esi
from fakes import FakeBot, FakePreston
from models import User, Character


def sso_error(status):
    request = SimpleNamespace(real_url="https://login.eveonline.com/v2/oauth/token")
    return aiohttp.ClientResponseError(request, (), status=status, message="Bad Request")


@pytest.fixture(autouse=True)
def no_downtime(monkeypatch):
    monkeypatch.setattr(relay, "is_server_downtime_now", lambda extended=False: False)


def make_characters(count):
    for i in range(count):
        user, _ = User.get_or_create(user_id=str(200 + i), defaults={"callback_channel_id": "1"})
        # One corporation each, multiples of 12 so all of them run in phase 0
        Character.create(character_id=str(9000 + i), corporation_id=str(12 * (i + 1)), user=user, token="a" * 24)


class ESIPreston(FakePreston):
    """Hands out authenticated prestons whose ESI requests answer with `result` (or raise it)."""

    def __init__(self, result, **kwargs):
        super().__init__(**kwargs)
        self.result = result

    async def authenticate_from_token(self, refresh_token):
        authed = await super().authenticate_from_token(refresh_token)

        async def get_op(*_args, **_kwargs):
            if isinstance(self.result, BaseException):
                raise self.result
            return self.result

        authed.get_op = get_op
        return authed


def run(loop, preston):
    relay.notification_phase = relay.status_phase = -1  # Next run is phase 0
    asyncio.run(loop.coro(asyncio.Lock(), preston, FakeBot()))


@pytest.mark.parametrize("loop", [relay.notification_pings, relay.status_pings])
@pytest.mark.parametrize("result", [[], aiohttp.ServerTimeoutError("Connection timeout"), RuntimeError("boom")])
def test_polling_closes_every_session(loop, result):
    make_characters(3)
    preston = ESIPreston(result)

    run(loop, preston)

    assert len(preston.created) == 3
    assert preston.unclosed == []


def test_rejected_token_closes_session():
    make_characters(1)
    preston = FakePreston(error=sso_error(400))

    run(relay.notification_pings, preston)

    assert len(preston.created) == 1 and preston.unclosed == []


@pytest.mark.parametrize("error", [sso_error(400), sso_error(503), aiohttp.ClientConnectionError()])
def test_refresh_preston_closes_session_it_does_not_return(error):
    preston = FakePreston(error=error)
    with pytest.raises(Exception):
        asyncio.run(esi.refresh_preston(preston, "t" * 24))
    assert len(preston.created) == 1 and preston.unclosed == []
