import aiohttp
import asyncio
import discord
import functools
import json
import logging
import os
import secrets
from discord import Interaction, app_commands
from discord.ext import commands
from io import BytesIO
from preston import Preston

import mailer
from actions.esi import esi_permission_warning, channel_warning, handle_structure_error, updated_channel_warning
from actions.esi import send_foreground_warning, authenticate_character, TokenRejected, unfixable_channel_warning
from actions.esi import describe_exception
from actions.structure import structure_info_text
from mailer import eve_mail_pings
from messaging import send_background_message, check_callback_channel, can_post_in_interaction_channel
from models import User, Challenge, Character, initialize_database, delete_character, delete_user
from relay import notification_pings, status_pings, no_auth_pings, cleanup_old_notifications, discord_probes
from webserver import webserver

# Configure logging. The handler goes on the root logger, so output of other libraries (e.g. asyncio's "Unclosed
# client session") gets a timestamp and level too instead of being printed bare by logging.lastResort.
# LOG_LEVEL controls timer-bot's own loggers, LIB_LOG_LEVEL everything else (discord.py, aiohttp, asyncio, ...).
def _level(variable: str, default: str) -> int:
    return getattr(logging, os.getenv(variable, default).upper(), getattr(logging, default))


discord.utils.setup_logging(level=_level("LIB_LOG_LEVEL", "WARNING"), root=True)
logger = logging.getLogger('discord.timer')
logger.setLevel(_level("LOG_LEVEL", "INFO"))

# Initialize the database
initialize_database()


# Setup ESI connection
async def refresh_token_callback(preston):
    character_data = await preston.whoami()
    if "character_id" in character_data:
        character = Character.get(character_id=character_data.get("character_id"))
        character.token = preston.refresh_token
        character.save()


esi_config = dict(
    user_agent="Structure timer discord bot by <larynx.austrene@gmail.com>",
    client_id=os.environ["CCP_CLIENT_ID"],
    client_secret=os.environ["CCP_SECRET_KEY"],
    callback_url=os.environ["CCP_REDIRECT_URI"],
    timeout=6,
)

base_preston = Preston(
    scope="esi-corporations.read_structures.v1 esi-characters.read_notifications.v1 esi-universe.read_structures.v1",
    refresh_token_callback=refresh_token_callback,
    **esi_config,
)

# Separate preston for the hoster's mailer character, which needs a different scope and stores its token elsewhere
mail_preston = Preston(
    scope=mailer.MAIL_SCOPE,
    refresh_token_callback=mailer.store_mailer_token,
    **esi_config,
)

# Setup Discord
intent = discord.Intents.default()
# timer-bot does not use voice, so don't warn about the missing voice libraries on every start
discord.VoiceClient.warn_nacl = False
discord.VoiceClient.warn_dave = False
# Only slash commands are used. A text prefix like "!" would need the privileged message content intent and
# discord.py warns about it on every start, mentioning the bot works without it.
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intent)


async def log_statistics():
    """Log the number of users and their characters on bot startup, the details only at debug level."""
    try:
        users = characters_total = users_without_characters = 0
        for user in User.select():
            character_ids = [character.character_id for character in user.characters.select()]
            users += 1
            characters_total += len(character_ids)
            users_without_characters += not character_ids
            logger.debug(
                f"User ID: {user.user_id}, Linked Channel: {user.callback_channel_id}, "
                f"Character IDs: {', '.join(character_ids) or 'No characters'}"
            )
        logger.info(
            f"{users} users with {characters_total} characters, {users_without_characters} users without characters."
        )

    except Exception as e:
        logger.error(f"log_statistics() error while logging users and characters: {e}", exc_info=True)


def command_error_handler(func):
    """Decorator for handling bot command logging and exceptions."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        interaction, *arguments = args
        logger.info(f"{interaction.user.name} used /{func.__name__} {arguments} {kwargs}")

        try:
            return await func(*args, **kwargs)
        except Exception as e:
            logger.error(f"Error in /{func.__name__} command: {e}", exc_info=True)
            return None

    return wrapper


@bot.tree.error
async def on_app_command_error(interaction: Interaction, error: app_commands.AppCommandError):
    """Errors that happen before a command runs (e.g. converting its arguments), so command_error_handler can not
    catch them. Without this, discord.py only logs them and the user gets no answer at all."""
    command = interaction.command.name if interaction.command else "unknown"

    if isinstance(error, app_commands.TransformerError) and error.type == discord.AppCommandOptionType.channel:
        # discord.py can only resolve channels timer-bot can see, so this is a permission problem of the user's server
        logger.info(f"{interaction.user.name} used /{command} with a channel timer-bot can not see: {error.value}")
        message = (
            f"timer-bot can not see the channel {getattr(error.value, 'mention', error.value)}. Give timer-bot the "
            "\"View Channel\" and \"Send Messages\" permissions there, or use a different channel."
        )
    else:
        logger.error(f"Error in /{command} command before it ran: {error}", exc_info=error)
        message = "Something went wrong with this command, please try again later."

    try:
        # noinspection PyUnresolvedReferences
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException as e:
        logger.info(f"Could not tell {interaction.user.name} about the error in /{command}: {e}")


def is_admin(interaction: Interaction) -> bool:
    return int(interaction.user.id) == int(os.environ["ADMIN"])


background_tasks_started = False


@bot.event
async def on_ready():
    # on_ready is called again after every reconnect, but the background tasks must only be started once
    global background_tasks_started
    if background_tasks_started:
        logger.info(f"on_ready() reconnected as {bot.user}.")
        return
    background_tasks_started = True

    # Setup Lock for actions
    action_lock = asyncio.Lock()

    # Start background tasks
    notification_pings.start(action_lock, base_preston, bot)
    status_pings.start(action_lock, base_preston, bot)
    cleanup_old_notifications.start(action_lock)
    discord_probes.start(bot)
    eve_mail_pings.start(mail_preston)
    webserver.start(bot, base_preston, mail_preston)

    logger.info(f"on_ready() logged in as {bot.user} (ID: {bot.user.id})")
    try:
        synced = await bot.tree.sync()
        logger.info(f"on_ready() synced {len(synced)} slash commands.")
    except Exception as e:
        logger.error(f"on_ready() failed to sync slash commands: {e}", exc_info=True)

    await log_statistics()

    await asyncio.sleep(60 * 60 * 5)  # Wait 5 hours
    no_auth_pings.start(action_lock, bot)


@bot.tree.command(name="auth", description="Sends you an authorization link for characters.")
@command_error_handler
async def auth(interaction: Interaction):
    secret_state = secrets.token_urlsafe(60)

    user, created = User.get_or_create(
        user_id=str(interaction.user.id),
        defaults={"callback_channel_id": str(interaction.channel.id)},
    )
    Challenge.delete().where(Challenge.user == user).execute()
    Challenge.create(user=user, state=secret_state)

    full_link = base_preston.get_authorize_url(secret_state)
    # noinspection PyUnresolvedReferences
    await interaction.response.send_message(
        f"Use this [authentication link]({full_link}) to authorize your characters.", ephemeral=True
    )


@bot.tree.command(name="callback", description="Sets the channel where you want to be notified if something happens.")
@app_commands.describe(
    channel="Discord Channel where you want to receive structure information, of not given uses the current one.",
)
@command_error_handler
async def callback(interaction: Interaction, channel: discord.TextChannel | None = None):
    """Sets the channel where you want to be notified if something happens.

    Optionally, mention a channel (e.g. #alerts) to set it as the callback.
    """
    user = User.get_or_none(user_id=str(interaction.user.id))
    if user is None:
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(
            "You are not a registered user. Use `/auth` to authorize some characters first."
        )
        return

    target_channel = channel or interaction.channel
    user.callback_channel_id = str(target_channel.id)
    user.save()

    if isinstance(target_channel, discord.DMChannel):
        # The response has to come first, followups only work after an interaction was responded to
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(f"Set this DM-channel as callback for notifications.")
        await send_foreground_warning(interaction, await channel_warning(user))
    else:
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(f"Set {target_channel.mention} as callback for notifications.")


async def update_channel_if_broken(interaction, bot):
    """If the callback channel of the user is broken, use the channel the user is in right now instead,
    but only if timer-bot can actually post there."""
    user = User.get_or_none(user_id=str(interaction.user.id))
    if user is None:
        return

    works, problem = await check_callback_channel(bot, user)
    if works is not False:
        return  # Works, or can not be told without sending a message (DM channel, discord outage)

    if not can_post_in_interaction_channel(interaction):
        logger.info(
            f"update_channel_if_broken() could not fix the channel for {user}: broken by {problem}, "
            f"and timer-bot can not post in the current channel either."
        )
        await send_foreground_warning(interaction, await unfixable_channel_warning(user, problem))
        return

    logger.info(f"update_channel_if_broken() fixed channel for {user}, broken by {problem}")
    target_channel = interaction.channel
    user.callback_channel_id = str(target_channel.id)
    user.save()

    await send_foreground_warning(interaction, await updated_channel_warning(user, target_channel))

    if isinstance(target_channel, discord.DMChannel):
        await send_foreground_warning(interaction, await channel_warning(user))


@bot.tree.command(name="characters", description="Shows all authorized characters")
@command_error_handler
async def characters(interaction: Interaction):
    # noinspection PyUnresolvedReferences
    await interaction.response.defer(ephemeral=True)
    """Displays your currently authorized characters."""

    await update_channel_if_broken(interaction, bot)

    character_names = []
    user = User.get_or_none(User.user_id == str(interaction.user.id))
    if user:
        for character in user.characters:
            try:
                authed_preston = await authenticate_character(base_preston, character)
            except TokenRejected:
                await send_foreground_warning(
                    interaction,
                    await esi_permission_warning(character, base_preston)
                )
                continue

            async with authed_preston:  # Closes its HTTP session
                character_data = await authed_preston.whoami()
            character_names.append(f"- {character_data.get('character_name', 'Unknown')}")

    if not character_names:
        await interaction.followup.send("You have no authorized characters!", ephemeral=True)
        return

    for i in range(0, len(character_names), 50):
        character_names_body = "\n".join(character_names[i:i + 50])

        if i == 0:
            start_text = "You have the following character(s) authenticated:"
        else:
            start_text = ""

        await interaction.followup.send(f"{start_text}\n{character_names_body}", ephemeral=True)


@bot.tree.command(
    name="revoke",
    description="Revokes ESI access for your characters."
)
@app_commands.describe(
    character_name="Name of the character to revoke, revoke all if empty."
)
@command_error_handler
async def revoke(interaction: Interaction, character_name: str | None = None):
    # noinspection PyUnresolvedReferences
    await interaction.response.defer(ephemeral=True)
    user = User.get_or_none(User.user_id == str(interaction.user.id))

    if not user:
        await interaction.followup.send(
            f"You did not have any authorized characters in the first place.",
            ephemeral=True
        )
        return

    if character_name is None:
        delete_user(user)

        await interaction.followup.send(f"Successfully revoked access to all your characters.", ephemeral=True)
        return

    try:
        character_id = int(character_name)
    except ValueError:
        try:
            result = await base_preston.post_op(
                'PostUniverseIds',
                path_data={},
                post_data=[character_name]
            )
            character_id = int(max(result.get("characters"), key=lambda x: x.get("id")).get("id"))
        except (ValueError, KeyError, TypeError, aiohttp.ClientError):
            await  interaction.followup.send(
                f"Args `{character_name}` could not be parsed or looked up.",
                ephemeral=True
            )
            return

    character = user.characters.select().where(Character.character_id == str(character_id)).first()
    if character:
        delete_character(character)
        await interaction.followup.send(f"Successfully removed {character_name}.", ephemeral=True)
    else:
        await interaction.followup.send(
            f"You have no character named {character_name} linked.",
            ephemeral=True
        )


@bot.tree.command(
    name="info",
    description="Returns the status of all structures linked."
)
@command_error_handler
async def info(interaction: Interaction):
    # noinspection PyUnresolvedReferences
    await interaction.response.defer()

    await update_channel_if_broken(interaction, bot)

    structures_info = {}

    user = User.get_or_none(User.user_id == str(interaction.user.id))
    if user:
        for character in user.characters:
            try:
                authed_preston = await authenticate_character(base_preston, character)
            except TokenRejected:
                await send_foreground_warning(interaction, await esi_permission_warning(character, base_preston))
                continue
            except aiohttp.ClientConnectionError as e:
                logger.warning(f"/info could not reach the EVE SSO for {character}: {describe_exception(e)}")
                await interaction.followup.send("Could not reach EVE Online, try again later.")
                return

            async with authed_preston:  # Closes its HTTP session, also on the returns below
                try:
                    structure_response = await authed_preston.get_op(
                        "GetCorporationsCorporationIdStructures",
                        corporation_id=character.corporation_id,
                    )
                except (ConnectionError, aiohttp.ClientConnectionError) as e:
                    logger.warning(f"/info got a network error for {character}: {describe_exception(e)}")
                    await interaction.followup.send("Network error with /info command, try again later")
                    return
                except aiohttp.ClientResponseError as exp:
                    await handle_structure_error(character, authed_preston, exp, interaction=interaction)
                    return
                except Exception as e:
                    await interaction.followup.send(f"Got an unfamiliar error in /info command: {e}.")
                    logger.error(f"/info got an unfamiliar error with {character}: {e}.", exc_info=True)
                    return
                else:
                    for structure in structure_response:
                        structure_id = structure.get("structure_id")
                        structures_info[structure_id] = structure_info_text(structure)

    if not structures_info:
        await interaction.followup.send("No structures found!\n")

    structures_list = list(map(str, structures_info.values()))
    for i in range(0, len(structures_list), 10):
        chunk = structures_list[i:i + 10]
        await interaction.followup.send("\n" + "".join(chunk))


@bot.tree.command(
    name="action",
    description="Sends a text to all user for a call to action. Admin only."
)
@app_commands.describe(
    text="Call to action text to sed to all users."
)
@command_error_handler
async def action(interaction: Interaction, text: str):
    """Admin only: send a message to all users concerning the bot."""
    if not is_admin(interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message("You are not authorized to perform this action.")
        return

    # noinspection PyUnresolvedReferences
    await interaction.response.send_message("Sending action text...")

    used_channels = set()
    user_count = 0
    for user in User.select():
        try:
            if await send_background_message(bot, user, text):
                used_channels.add(user.callback_channel_id)
        except discord.errors.Forbidden:
            await interaction.followup.send(f"Could not reach user {user}.")
            logger.info(f"/action could not reach user {user}.")
        user_count += 1

    await interaction.followup.send(f"Sent action text to {user_count} users. The message looks like the following:")
    await interaction.followup.send(text)


@bot.tree.command(
    name="debug",
    description="Admin only: Look at ESI response for a character."
)
@app_commands.describe(
    character_id="The EVE character ID to debug."
)
@command_error_handler
async def debug(interaction: Interaction, character_id: int):
    if not is_admin(interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message("You are not authorized to perform this action.", ephemeral=True)
        return

    # noinspection PyUnresolvedReferences
    await interaction.response.defer(ephemeral=True)

    character = Character.get_or_none(Character.character_id == character_id)
    if not character:
        await interaction.followup.send("Character not found in the database.", ephemeral=True)
        return

    authed_preston = None
    try:
        authed_preston = await base_preston.authenticate_from_token(character.token)
        character_data = await authed_preston.whoami()
        character_name = character_data.get("character_name", "Unknown")

        structure_response = await authed_preston.get_op(
            "GetCorporationsCorporationIdStructures",
            corporation_id=character.corporation_id,
        )

        notification_response = await authed_preston.get_op(
            "GetCharactersCharacterIdNotifications",
            character_id=character.character_id
        )

        structure_bytes = BytesIO(json.dumps(structure_response, indent=2).encode('utf-8'))
        notification_bytes = BytesIO(json.dumps(notification_response, indent=2).encode('utf-8'))

        await interaction.user.send(
            content=f"Raw ESI data for **{character_name}** (`{character_id}`):",
            files=[
                discord.File(structure_bytes, filename=f"character_{character_id}_structures.json"),
                discord.File(notification_bytes, filename=f"character_{character_id}_notifications.json")
            ]
        )

    except aiohttp.ClientResponseError as exp:
        await interaction.followup.send(f"HTTPError: {exp.status} - {exp.message}", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Unhandled exception: {e}", ephemeral=True)
    finally:
        if authed_preston is not None:
            await authed_preston.close()  # Every authenticated preston has its own HTTP session


@bot.tree.command(
    name="mailer",
    description="Admin only: Set up the character that sends EVE mails to users unreachable on discord."
)
@app_commands.describe(action="setup: get an authorization link, status: show the current mailer, remove: stop mailing")
@app_commands.choices(action=[
    app_commands.Choice(name="setup", value="setup"),
    app_commands.Choice(name="status", value="status"),
    app_commands.Choice(name="remove", value="remove"),
])
@command_error_handler
async def mailer_command(interaction: Interaction, action: app_commands.Choice[str] | None = None):
    if not is_admin(interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message("You are not authorized to perform this action.", ephemeral=True)
        return

    action = action.value if action else "status"

    if action == "setup":
        link = mail_preston.get_authorize_url(mailer.create_setup_state())
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(
            f"Log in with the character that should send EVE mails using this [authorization link]({link}). "
            f"The link is valid for 30 minutes. Your application on developers.eveonline.com needs the "
            f"`{mailer.MAIL_SCOPE}` scope.",
            ephemeral=True,
        )
        return

    if action == "remove":
        mailer.remove_mailer()
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(
            "Removed the mailer character, no more EVE mails will be sent.", ephemeral=True
        )
        return

    # noinspection PyUnresolvedReferences
    await interaction.response.defer(ephemeral=True)
    mailer_character = mailer.get_mailer()
    if mailer_character is None:
        await interaction.followup.send("No mailer character set up, use `/mailer setup`.", ephemeral=True)
        return

    # The token is deliberately not refreshed here, it is only used when a mail actually has to be sent
    last_error = f"\nLast error: {mailer_character.last_error}" if mailer_character.last_error else ""
    await interaction.followup.send(
        f"Mailer character: **{mailer_character.character_name}** (`{mailer_character.character_id}`)\n"
        f"Set up: {mailer_character.created_at:%Y-%m-%d %H:%M} EVE time\n"
        f"Users due for an EVE mail right now: {len(mailer.due_users())}"
        f"{last_error}",
        ephemeral=True,
    )


@bot.tree.command(
    name="dryrun",
    description="Send you a message in just the way a notification would work for testing purposes."
)
@command_error_handler
async def dryrun(interaction: Interaction):
    user = User.get_or_none(user_id=interaction.user.id)

    if user is not None:
        success = await send_background_message(
            bot,
            user,
            "Dry Run: You would receive callback notifications like this.",
            "dryrun",
            quiet=True
        )
        if success:
            await interaction.response.send_message(
                f"Sent you a dry run message", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"Failed to send you a dry run message, try setting up a channel where the bot can write and use /callback there",
                ephemeral=True
            )
    else:
        await interaction.response.send_message(
            f"You are not a registered user, try the /auth command", ephemeral=True
        )


if __name__ == "__main__":
    bot.run(os.environ["DISCORD_TOKEN"], log_handler=None)  # Logging is already set up above
