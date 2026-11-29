"""Test setup: runs the bot code against a throwaway SQLite database with fake discord / ESI objects.

The modules in src/ create the database connection on import, so the environment has to be prepared before
anything from src/ is imported.
"""
import os
import sys
import tempfile

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")

# Never touch a real database, even if the environment of the developer has one configured
for variable in ["DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_PORT"]:
    os.environ.pop(variable, None)
os.environ.update(
    CCP_CLIENT_ID="test-client-id",
    CCP_SECRET_KEY="test-secret",
    CCP_REDIRECT_URI="http://localhost/callback/",
    ADMIN="1",
)

WORK_DIR = tempfile.mkdtemp(prefix="timer-bot-tests-")
os.makedirs(os.path.join(WORK_DIR, "data"))
sys.path.insert(0, SRC)

# models.py uses the relative path data/bot.sqlite, so import from the temporary directory and then pin the
# database to an absolute path, so pytest can keep working from the original directory
_original_dir = os.getcwd()
os.chdir(WORK_DIR)
try:
    from models import db  # noqa: E402

    db.init(os.path.join(WORK_DIR, "data", "bot.sqlite"))
    import main  # noqa: E402  (creates the tables and builds the prestons and the bot without running it)
finally:
    os.chdir(_original_dir)

from actions import esi  # noqa: E402
from models import User, Character, Challenge, UserHealth, CharacterHealth, MailerCharacter  # noqa: E402


@pytest.fixture(autouse=True)
def clean_state():
    """Every test starts with an empty database and empty in-memory caches."""
    for model in [CharacterHealth, UserHealth, MailerCharacter, Challenge, Character, User]:
        model.delete().execute()
    esi.sent_warnings.clear()
    esi.access_token_cache.clear()
    yield
    if not db.is_closed():
        db.close()
