import logging
from datetime import datetime, timezone, timedelta
import os

import dateutil.parser
from aiohttp import web
from discord.ext import tasks
from preston import Preston

import health as reachability
import mailer
from models import User, Character, Challenge, Notification, db, Structure, UserHealth, CharacterHealth
from actions.notification import is_structure_notification

# Configure the logger
logger = logging.getLogger('discord.timer.callback')


@tasks.loop(count=1)
async def webserver(bot, preston: Preston, mail_preston: Preston):
    routes = web.RouteTableDef()

    @routes.get('/')
    async def hello(request):
        return web.Response(text="Timer Bot Callback Server (https://github.com/14rynx/timer-bot)")

    @routes.get('/health')
    async def health(request):
        """Health check endpoint that verifies database connectivity."""
        health_status = {
            "status": "healthy",
            "database": "unknown",
            "timestamp": None
        }
        
        try:
            # Test database connection with a simple query
            if db.is_closed():
                db.connect()
            
            # Try to execute a simple query to test the connection
            structure_count = Structure.select().count()

            corporation_count = (
                Character
                .select(Character.corporation_id)
                .distinct()
                .count()
            )

            health_status.update({
                "status": "healthy",
                "database": "connected",
                "timestamp": datetime.utcnow().isoformat() + "Z",
                "counts": {
                    "structures": structure_count,
                    "corporations": corporation_count,
                    "users_discord_unreachable": UserHealth.select().where(
                        UserHealth.discord_status == "unreachable").count(),
                    "characters_esi_failing": CharacterHealth.select().where(
                        CharacterHealth.esi_failures > 0).count(),
                },
                "eve_mail_enabled": mailer.get_mailer() is not None,
            })
            
            logger.debug("Health check passed")
            return web.json_response(health_status, status=200)
            
        except Exception as e:
            health_status.update({
                "status": "unhealthy",
                "database": "disconnected",
                "error": str(e),
                "timestamp": datetime.utcnow().isoformat() + "Z"
            })
            
            logger.warning(f"Health check failed: {e}")
            return web.json_response(health_status, status=503)

    @routes.get('/callback/')
    async def callback(request):
        # Get the code and state from the login process
        code = request.query.get('code')
        state = request.query.get('state')

        if mailer.consume_setup_state(state):
            return await mailer_callback(code)

        # Verify the state and get the user ID
        challenge = Challenge.get_or_none(Challenge.state == state)
        if not challenge:
            logger.warning("Failed to verify challenge")
            return web.Response(text="Authentication failed: State mismatch", status=403)

        # Authenticate using the code
        try:
            authed_preston = await preston.authenticate(code)
        except Exception as e:
            # A user's login failed (e.g. reused or expired code), not a problem of the bot
            logger.warning(f"Failed to verify token of a new login: {type(e).__name__}: {e}")
            return web.Response(text="Authentication failed!", status=403)

        try:
            # Get character data
            character_data = await authed_preston.whoami()
            character_id = character_data.get("character_id")
            character_name = character_data.get("character_name")
            if not character_id:
                return web.Response(text="Authentication failed: Could not verify the character, try again.", status=502)

            try:
                # Try fast affiliation API
                corporation_id = (await preston.post_op(
                    'PostCharactersAffiliation',
                    path_data={},
                    post_data=[character_id]
                ))[0].get("corporation_id")
            except Exception as e:
                # Fall back to slow character API
                corporation_id = (await preston.get_op(
                    'GetCharactersCharacterId',
                    character_id=character_id
                )).get("corporation_id")

            # Create / Update user and store refresh_token
            user = User.get_or_none(user_id=challenge.user.user_id)

            if not user:
                return web.Response(text=f"Error: User does not exist!", status=400)

            # Look up by character only, so a character that was linked to a different discord user moves over
            character, created = Character.get_or_create(
                character_id=character_id,
                defaults={"user": user, "token": authed_preston.refresh_token, "corporation_id": corporation_id}
            )
            if not created and character.user_id != user.user_id:
                logger.info(f"Moving {character} to {user}.")
            character.user = user
            character.corporation_id = corporation_id
            character.token = authed_preston.refresh_token
            character.save()
            reachability.record_esi_success(character, force=True)

            # Mark old notifications as skipped
            notifications = await authed_preston.get_op(
                "GetCharactersCharacterIdNotifications",
                character_id=character_id,
            )

            for notification in notifications:
                if is_structure_notification(notification):
                    timestamp = dateutil.parser.isoparse(notification.get("timestamp"))

                    if timestamp < datetime.now(timezone.utc) - timedelta(days=1):
                        continue

                    notification, created = Notification.get_or_create(
                        notification_id=str(notification.get("notification_id")),
                        timestamp=timestamp
                    )
                    notification.sent = True
                    notification.save()

            logger.info(f"Added character {character}.")
            if created:
                return web.Response(text=f"Successfully authenticated {character_name}!")
            else:
                return web.Response(text=f"Successfully re-authenticated {character_name}!")
        finally:
            await authed_preston.close()  # Every authenticated preston has its own HTTP session

    @routes.get('/unreachable')
    async def unreachable(request):
        """Users which currently have a problem: what is down (discord / eve), since when and when it last worked.
        Only reads the database so it stays fast."""
        try:
            return web.json_response(reachability.problem_report())
        except Exception as e:
            logger.error(f"/unreachable failed: {e}", exc_info=True)
            return web.json_response({"error": "could not build report"}, status=503)

    async def mailer_callback(code):
        """Second half of /mailer setup: store the character that sends EVE mails."""
        try:
            authed_preston = await mail_preston.authenticate(code)
        except Exception as e:
            logger.warning(f"Failed to verify mailer token: {e}")
            return web.Response(text="Authentication failed!", status=403)

        try:
            character_data = await authed_preston.whoami()
            if not character_data.get("character_id"):
                return web.Response(text="Authentication failed: Could not verify the character, try again.", status=502)
            if not mailer.has_mail_scope(character_data):
                return web.Response(
                    text=f"The token is missing the {mailer.MAIL_SCOPE} scope. "
                         f"Add it to your application on developers.eveonline.com and run /mailer setup again.",
                    status=400,
                )

            mailer.set_mailer(character_data["character_id"], character_data.get("character_name"),
                              authed_preston.refresh_token)
            logger.info(f"Set up {character_data.get('character_name')} as mailer character.")
            return web.Response(text=f"{character_data.get('character_name')} will now send EVE mails to unreachable users.")
        finally:
            await authed_preston.close()  # Every authenticated preston has its own HTTP session

    app = web.Application()
    app.add_routes(routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, port=int(os.getenv('CALLBACK_PORT', '80')))
    await site.start()
