"""Small stand-ins for discord.py and preston objects."""
import time
from types import SimpleNamespace

import discord


def http_error(cls, status: int, code: int, text: str):
    """Build a discord.HTTPException subclass the way discord.py would raise it."""
    return cls(SimpleNamespace(status=status, reason=text), {"code": code, "message": text})


def unknown_channel():
    return http_error(discord.NotFound, 404, 10003, "Unknown Channel")


def dms_closed():
    return http_error(discord.Forbidden, 403, 50007, "Cannot send messages to this user")


def missing_permissions():
    return http_error(discord.Forbidden, 403, 50013, "Missing Permissions")


class FakeChannel:
    def __init__(self, error=None):
        self.error, self.sent = error, []

    async def send(self, message):
        if self.error:
            raise self.error
        self.sent.append(message)


class FakeBot:
    """channel_error: raised when fetching the callback channel, send_error: when posting in it,
    dm_error: when posting a DM."""

    def __init__(self, channel_error=None, send_error=None, dm_error=None):
        self.channel_error = channel_error
        self.callback = FakeChannel(send_error)
        self.dm = FakeChannel(dm_error)

    async def fetch_channel(self, _channel_id):
        if self.channel_error:
            raise self.channel_error
        return self.callback

    async def fetch_user(self, _user_id):
        return SimpleNamespace(create_dm=self._create_dm)

    async def _create_dm(self):
        return self.dm


class FakeAuthedPreston:
    """Mimics the token handling of an authenticated preston: refreshes only without a valid access token."""

    def __init__(self, parent, refresh_token):
        self.parent, self.refresh_token = parent, refresh_token
        self.access_token, self.access_expiration = None, None
        self.closed = False
        parent.created.append(self)

    async def close(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self.close()

    async def _try_refresh_access_token(self):
        if self.access_token and time.time() <= self.access_expiration:
            return
        self.parent.refreshes += 1
        if self.parent.error:
            raise self.parent.error
        self.access_token = f"access-{self.parent.refreshes}"
        self.access_expiration = time.time() + 1199
        if self.parent.rotate:
            self.refresh_token = f"rotated-{self.parent.refreshes}".ljust(24, "x")


class FakePreston:
    """Counts how often the SSO would have been asked for a new access token."""

    def __init__(self, error=None, rotate=False):
        self.error, self.rotate, self.refreshes = error, rotate, 0
        self.created = []  # Every authenticated preston handed out, to check their sessions get closed

    @property
    def unclosed(self):
        return [p for p in self.created if not p.closed]

    async def authenticate_from_token(self, refresh_token):
        return FakeAuthedPreston(self, refresh_token)
