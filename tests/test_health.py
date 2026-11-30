import json
from datetime import timedelta

import health
from models import User, Character, CharacterHealth


def make_user(user_id, characters=()):
    user = User.create(user_id=user_id, callback_channel_id="1")
    created = [Character.create(character_id=c, corporation_id="1", user=user, token="a" * 24) for c in characters]
    return user, created


def report_entry(user_id):
    return next(u for u in health.problem_report()["users"] if u["user_id"] == user_id)


def test_abandoned_user_in_report():
    user, characters = make_user("200", ["9001", "9002"])
    for character in characters:
        health.record_esi_failure(character, "rejected")
    health.record_discord_failure(user, "callback channel: 404; DM: 403")

    entry = report_entry("200")
    assert entry["state"] == "abandoned"
    assert "down" not in entry and "attempts" not in entry
    assert entry["discord"]["status"] == "unreachable"
    assert entry["discord"]["failed_attempts"] == 1
    assert entry["eve"]["characters"] == 2 and entry["eve"]["characters_failing"] == 2


def test_report_states():
    discord_down, characters = make_user("1", ["101"])
    health.record_esi_success(characters[0])
    health.record_discord_failure(discord_down, "x")

    _, characters = make_user("2", ["201", "202"])
    health.record_esi_success(characters[0])
    health.record_esi_failure(characters[1], "x")

    callback_broken, _ = make_user("3")
    health.record_discord_success(callback_broken, via_dm=True, error="callback channel: 404")

    fine, characters = make_user("4", ["401"])
    health.record_discord_success(fine)
    health.record_esi_success(characters[0])

    report = health.problem_report()
    states = {u["user_id"]: u["state"] for u in report["users"]}
    assert states == {"1": "discord_down", "2": "eve_partial", "3": "callback_channel_broken"}
    assert report["problematic"] == 3
    assert report["total_users"] == 4
    assert "count" not in report
    assert report["summary"]["discord_down"] == 1


def test_report_shows_latest_eve_error_until_recovery():
    _, (first, second) = make_user("200", ["9001", "9002"])
    health.record_esi_failure(second, "older error")
    health.record_esi_failure(first, "newer error")
    older = health.utcnow() - timedelta(hours=1)
    CharacterHealth.update(esi_last_failure=older).where(CharacterHealth.character_id == "9002").execute()
    assert report_entry("200")["eve"]["last_error"] == "newer error"

    health.record_esi_success(first)  # Errors of working characters are no longer shown
    eve = report_entry("200")["eve"]
    assert (eve["status"], eve["last_error"]) == ("partial", "older error")


def test_eve_error_is_none_when_only_discord_is_down():
    user, (character,) = make_user("200", ["9001"])
    health.record_esi_success(character)
    health.record_discord_failure(user, "x")
    eve = report_entry("200")["eve"]
    assert (eve["status"], eve["last_error"]) == ("ok", None)


def test_report_does_not_expose_character_ids():
    user, characters = make_user("200", ["90012345"])
    health.record_esi_failure(characters[0], "rejected")
    assert "90012345" not in json.dumps(health.problem_report())


def test_mass_failure_guard():
    users = [make_user(f"3{i:02}")[0] for i in range(12)]
    for user in users:
        health.record_discord_failure(user, "x")
    assert health.discord_mass_failure()

    for user in users[:8]:
        health.record_discord_success(user)
    assert not health.discord_mass_failure()


def test_small_installations_are_not_guarded():
    user, _ = make_user("1")
    health.record_discord_failure(user, "x")
    assert not health.discord_mass_failure()


def test_cleanup_orphans():
    users = [make_user(f"3{i:02}", [f"8{i:02}"]) for i in range(3)]
    for user, characters in users:
        health.record_discord_failure(user, "x")
        health.record_esi_success(characters[0])
    User.delete().where(User.user_id == "300").execute()
    Character.delete().where(Character.character_id == "800").execute()

    assert health.cleanup_orphans() == 2
