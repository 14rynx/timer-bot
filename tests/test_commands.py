"""Slash command bugs found in the production log."""
import asyncio
from types import SimpleNamespace

import discord
from discord import app_commands

import main
from actions import esi
from models import User


class FakeResponse:
    def __init__(self, log):
        self.log, self.done = log, False

    def is_done(self):
        return self.done

    async def send_message(self, message, **_kwargs):
        self.done = True
        self.log.append(("response", message))


class FakeFollowup:
    def __init__(self, response, log):
        self.response, self.log = response, log

    async def send(self, message, **_kwargs):
        if not self.response.done:
            # What discord answers to a followup without a response before it
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"),
                                   {"code": 10015, "message": "Unknown Webhook"})
        self.log.append(("followup", message))


def fake_interaction(channel, command=None):
    log = []
    response = FakeResponse(log)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=100, name="tester"),
        channel=channel,
        command=command,
        response=response,
        followup=FakeFollowup(response, log),
    )
    return interaction, log


def dm_channel(channel_id=555):
    channel = object.__new__(discord.DMChannel)
    channel.id = channel_id
    return channel


def test_callback_in_dm_responds_before_warning():
    User.create(user_id="100", callback_channel_id="1")
    interaction, log = fake_interaction(dm_channel())

    asyncio.run(main.callback.callback(interaction, None))

    assert [kind for kind, _ in log] == ["response", "followup"]
    assert User.get(User.user_id == "100").callback_channel_id == "555"


def test_updated_channel_warning_works_for_dm_channels():
    user = User.create(user_id="100", callback_channel_id="1")
    text, _ = asyncio.run(esi.updated_channel_warning(user, dm_channel()))
    assert "this DM channel" in text

    text, _ = asyncio.run(esi.updated_channel_warning(user, SimpleNamespace(mention="<#42>")))
    assert "<#42>" in text


def test_invisible_channel_gets_an_answer():
    interaction, log = fake_interaction(dm_channel(), command=SimpleNamespace(name="callback"))
    value = SimpleNamespace(mention="<#77>")
    error = app_commands.TransformerError(value, discord.AppCommandOptionType.channel,
                                          SimpleNamespace(_error_display_name="TextChannel"))

    asyncio.run(main.on_app_command_error(interaction, error))

    assert len(log) == 1 and log[0][0] == "response"
    assert "<#77>" in log[0][1] and "View Channel" in log[0][1]
