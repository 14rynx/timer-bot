"""Slash command bugs found in the production log."""
import asyncio
from types import SimpleNamespace

import discord
from discord import app_commands

import main
from actions import esi
from fakes import FakeBot, http_error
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


def missing_access():
    return http_error(discord.Forbidden, 403, 50001, "Missing Access")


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


# Broken callback channels during commands

def guild_channel(channel_id=777):
    return SimpleNamespace(id=channel_id, guild=object(), mention=f"<#{channel_id}>")


def permissions(allowed):
    return SimpleNamespace(view_channel=allowed, send_messages=allowed, send_messages_in_threads=allowed)


def deferred_interaction(channel, allowed):
    interaction, log = fake_interaction(channel)
    interaction.response.done = True  # /info and /characters defer first
    interaction.app_permissions = permissions(allowed)
    return interaction, log


def test_broken_channel_is_not_replaced_by_another_unreachable_one():
    User.create(user_id="100", callback_channel_id="1")
    interaction, log = deferred_interaction(guild_channel(), allowed=False)

    asyncio.run(main.update_channel_if_broken(interaction, FakeBot(channel_error=missing_access())))

    assert User.get(User.user_id == "100").callback_channel_id == "1"
    assert len(log) == 1 and "can not post in this channel either" in log[0][1]


def test_broken_channel_is_replaced_by_current_channel():
    User.create(user_id="100", callback_channel_id="1")
    interaction, log = deferred_interaction(guild_channel(), allowed=True)

    asyncio.run(main.update_channel_if_broken(interaction, FakeBot(channel_error=missing_access())))

    assert User.get(User.user_id == "100").callback_channel_id == "777"
    assert len(log) == 1 and "<#777> is now used instead" in log[0][1]


def test_working_channel_is_left_alone():
    User.create(user_id="100", callback_channel_id="1")
    interaction, log = deferred_interaction(guild_channel(), allowed=True)
    bot = FakeBot()
    bot.callback.guild = SimpleNamespace(me=object())
    bot.callback.permissions_for = lambda _member: permissions(True)

    asyncio.run(main.update_channel_if_broken(interaction, bot))

    assert User.get(User.user_id == "100").callback_channel_id == "1"
    assert log == []
