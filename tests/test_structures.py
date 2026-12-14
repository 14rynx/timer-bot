"""Structure fetch errors (403) and the spreading of characters over the polling phases."""
import asyncio
import collections
import logging
from types import SimpleNamespace

import aiohttp
import pytest

import relay
from actions import esi
from fakes import FakeBot
from models import User, Character


def forbidden():
    request = SimpleNamespace(real_url="https://esi.evetech.net/corporations/1/structures")
    return aiohttp.ClientResponseError(request, (), status=403, message="Forbidden")


class StructurePreston:
    """Authenticated preston of a character that is (now) in `corporation_id`."""

    def __init__(self, corporation_id: int):
        self.corporation_id = corporation_id

    async def post_op(self, *_args, **_kwargs):
        return [{"character_id": 9001, "corporation_id": self.corporation_id}]  # ESI answers with numbers

    async def whoami(self):
        return {"character_name": "Some Pilot"}


def make_character(corporation_id="98344703"):
    user = User.create(user_id="200", callback_channel_id="1")
    return Character.create(character_id="9001", corporation_id=corporation_id, user=user, token="a" * 24)


def handle(character, preston, bot):
    asyncio.run(esi.handle_structure_error(character, preston, forbidden(), bot=bot, user=character.user))


# Corporation of a character

def test_same_player_corporation_means_missing_role(caplog):
    caplog.set_level(logging.DEBUG, logger="discord.timer")
    character = make_character("98344703")
    bot = FakeBot()

    handle(character, StructurePreston(98344703), bot)
    handle(character, StructurePreston(98344703), bot)

    assert Character.get_by_id("9001").corporation_id == "98344703"
    assert len(bot.callback.sent) == 1, "warned once, then muted for a day"
    assert "Station Manager" in bot.callback.sent[0]

    logged = [r for r in caplog.records if "Structure fetch" in r.message]
    assert [r.levelno for r in logged] == [logging.INFO, logging.DEBUG]
    assert "missing the Station Manager role" in logged[0].message
    assert "corporation changed" not in logged[0].message


def test_npc_corporation_gets_its_own_warning():
    character = make_character("1000166")
    bot = FakeBot()

    handle(character, StructurePreston(1000166), bot)

    assert len(bot.callback.sent) == 1 and "NPC corporation" in bot.callback.sent[0]


def test_real_corporation_change_is_stored(caplog):
    caplog.set_level(logging.INFO, logger="discord.timer")
    character = make_character("98344703")
    bot = FakeBot()

    handle(character, StructurePreston(98000001), bot)

    assert Character.get_by_id("9001").corporation_id == "98000001"
    assert character.corporation_id == "98000001", "kept as string in memory too"
    assert bot.callback.sent == [], "the next run uses the new corporation"
    assert "changed from 98344703 to 98000001" in caplog.records[-1].message


# Phases

@pytest.fixture
def no_downtime(monkeypatch):
    monkeypatch.setattr(relay, "is_server_downtime_now", lambda extended=False: False)


def schedule(phase, phases):
    async def collect():
        return [c.character_id async for c in relay.schedule_characters(asyncio.Lock(), phase, phases)]

    return asyncio.run(collect())


def test_characters_are_spread_over_all_phases(no_downtime):
    phases = 12
    user = User.create(user_id="200", callback_channel_id="1")
    # Mostly one character per corporation, like on the real instance, plus one bigger corporation
    for i in range(48):
        Character.create(character_id=str(9000 + i), corporation_id=str(98000000 + i), user=user, token="a" * 24)
    big_corporation = [str(9100 + i) for i in range(6)]
    for character_id in big_corporation:
        Character.create(character_id=character_id, corporation_id="98999999", user=user, token="a" * 24)

    runs = [schedule(phase, phases) for phase in range(phases)]

    scheduled = collections.Counter(character_id for run in runs for character_id in run)
    assert len(scheduled) == 54 and set(scheduled.values()) == {1}, "every character exactly once per cycle"
    assert max(len(run) for run in runs) <= 8, [len(run) for run in runs]  # Was 48+ in phase 0 before

    phases_of_big_corporation = [p for p, run in enumerate(runs) if set(run) & set(big_corporation)]
    assert len(phases_of_big_corporation) == 6, "characters of one corporation stay spread out"
