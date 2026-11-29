import os
from datetime import datetime, UTC
from peewee import *
from playhouse.pool import PooledPostgresqlDatabase


# Initialize the database based on environment variables
def get_database():
    """Get database instance based on environment configuration.
    
    If DB_HOST is set, uses PostgreSQL. Otherwise defaults to SQLite.
    """
    db_host = os.getenv('DB_HOST')

    if db_host:
        # Use PostgreSQL when DB_HOST is specified
        return PooledPostgresqlDatabase(
            os.getenv('DB_NAME', 'timer_bot'),
            user=os.getenv('DB_USER', 'postgres'),
            password=os.getenv('DB_PASSWORD', ''),
            host=db_host,
            port=int(os.getenv('DB_PORT', '5432')),
            max_connections=20,  # Maximum number of connections in the pool
            stale_timeout=300,  # Seconds a connection can remain unused before being closed
            timeout=30,  # Seconds to wait for a connection from the pool
            autoconnect=True,  # Automatically connect when needed
            autocommit=True  # Automatically commit transactions
        )
    else:
        # Default to SQLite in data/ directory
        return SqliteDatabase('data/bot.sqlite')


db = get_database()


class BaseModel(Model):
    class Meta:
        database = db


class User(BaseModel):
    user_id = CharField(primary_key=True)
    callback_channel_id = CharField()

    def __repr__(self):
        return f"User(user_id={self.user_id}, callback_channel_id={self.callback_channel_id})"

    def __str__(self):
        return f"User {self.user_id}"


class Character(BaseModel):
    character_id = CharField(primary_key=True)
    corporation_id = CharField()
    user = ForeignKeyField(User, backref='characters')
    token = TextField()

    def __repr__(self):
        return f"Character(character_id={self.character_id}, corporation_id{self.corporation_id}, user_id={self.user.user_id}, token={self.token})"

    def __str__(self):
        return f"Character(character_id={self.character_id}, corporation_id={self.corporation_id} user={self.user})"


class Challenge(BaseModel):
    user = ForeignKeyField(User, backref='challenges')
    state = CharField()


class Notification(BaseModel):
    notification_id = CharField()
    timestamp = DateTimeField()
    sent = BooleanField(default=False)

    class Meta:
        primary_key = CompositeKey('notification_id', 'timestamp')


class Structure(BaseModel):
    structure_id = CharField(primary_key=True)
    last_state = CharField()
    last_fuel_warning = IntegerField()


class Migration(BaseModel):
    name = CharField(unique=True)
    applied_at = DateTimeField(default=lambda: datetime.now(UTC))


# Reachability tracking. These are separate tables keyed by plain ids (no foreign keys) so that they can be
# added to existing installations without a migration and never block deleting a user or character.
# All timestamps are naive UTC.

class UserHealth(BaseModel):
    """Whether a user can be reached on discord."""
    user_id = CharField(primary_key=True)
    # ok: callback channel works, dm_fallback: only DMs work, unreachable: nothing works, unknown: not tried yet
    discord_status = CharField(default="unknown")
    discord_failures = IntegerField(default=0)  # Consecutive failed delivery attempts
    discord_failing_since = DateTimeField(null=True)
    discord_last_success = DateTimeField(null=True)
    discord_last_failure = DateTimeField(null=True)
    discord_last_error = TextField(null=True)
    eve_mail_last_attempt = DateTimeField(null=True)
    eve_mail_last_sent = DateTimeField(null=True)
    eve_mail_last_error = TextField(null=True)
    eve_mails_this_incident = IntegerField(default=0)  # Reset once the user is reachable on discord again


class CharacterHealth(BaseModel):
    """Whether the ESI token of a character still works."""
    character_id = CharField(primary_key=True)
    user_id = CharField(index=True)
    esi_failures = IntegerField(default=0)  # Consecutive rejected token refreshes
    esi_failing_since = DateTimeField(null=True)
    esi_last_success = DateTimeField(null=True)
    esi_last_failure = DateTimeField(null=True)
    esi_last_error = TextField(null=True)
    abandon_attempts = IntegerField(default=0)  # Consecutive attempts where both ESI and discord were down


class MailerCharacter(BaseModel):
    """The character the hoster set up to send EVE mails to users that can not be reached on discord."""
    character_id = CharField(primary_key=True)
    character_name = CharField()
    token = TextField()
    created_at = DateTimeField(default=lambda: datetime.now(UTC).replace(tzinfo=None))
    last_error = TextField(null=True)


def delete_character(character):
    """Delete a character together with its tracking data."""
    with db.atomic():
        CharacterHealth.delete().where(CharacterHealth.character_id == str(character.character_id)).execute()
        character.delete_instance()


def delete_user(user):
    """Delete a user with all characters, pending challenges and tracking data."""
    with db.atomic():
        for character in list(user.characters):
            delete_character(character)
        Challenge.delete().where(Challenge.user == user).execute()
        UserHealth.delete().where(UserHealth.user_id == str(user.user_id)).execute()
        user.delete_instance()


def initialize_database():
    with db:
        db.create_tables([
            User, Character, Challenge, Notification, Structure, Migration,
            UserHealth, CharacterHealth, MailerCharacter,
        ])
