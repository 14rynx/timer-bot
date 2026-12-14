import asyncio
import socket

import aiohttp

import health
import main
import mailer
from models import User


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


class AuthedMailer:
    refresh_token = "f" * 24
    closed = False

    async def close(self):
        self.closed = True

    async def whoami(self):
        return {"character_id": "555", "character_name": "New Mailer", "scopes": mailer.MAIL_SCOPE}


def test_endpoints(monkeypatch):
    port = free_port()
    monkeypatch.setenv("CALLBACK_PORT", str(port))

    authed = AuthedMailer()

    async def authenticate(_code):
        return authed

    monkeypatch.setattr(main.mail_preston, "authenticate", authenticate)

    user = User.create(user_id="400", callback_channel_id="1")
    health.record_discord_failure(user, "callback channel: 404; DM: 403")

    async def scenario():
        await main.webserver.coro(None, main.base_preston, main.mail_preston)
        base = f"http://localhost:{port}"

        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/unreachable") as response:
                data = await response.json()
                assert response.status == 200
                assert data["problematic"] == 1
                assert data["total_users"] == 1
                assert data["users"][0]["user_id"] == "400"
                assert data["users"][0]["state"] == "discord_down"
                assert data["users"][0]["discord"]["failed_attempts"] == 1

            async with session.get(f"{base}/health") as response:
                data = await response.json()
                assert response.status == 200
                assert data["counts"]["users_discord_unreachable"] == 1
                assert data["eve_mail_enabled"] is False

            state = mailer.create_setup_state()
            async with session.get(f"{base}/callback/?code=x&state={state}") as response:
                assert response.status == 200, await response.text()
            assert mailer.get_mailer().character_name == "New Mailer"
            assert authed.closed, "the session of the login has to be closed"

            async with session.get(f"{base}/callback/?code=x&state={state}") as response:
                assert response.status == 403, "state is single use"

    asyncio.run(scenario())
