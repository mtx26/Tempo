from pathlib import Path

import pytest
from pydantic import ValidationError

from tempo.config import Settings
from tempo.const import SERVICE_SOURCES

VALID_TOKEN = "Zq3vK8pL2mN7xR4tY9wB6cF1hJ5sD0gA"


def test_reads_token_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPO_API_TOKEN", VALID_TOKEN)
    settings = Settings()
    assert settings.api_token is not None
    assert settings.api_token.get_secret_value() == VALID_TOKEN


def test_default_timezone_is_brussels() -> None:
    assert Settings(api_token=VALID_TOKEN).timezone == "Europe/Brussels"


def test_tempo_starts_without_the_shared_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """No shared token (#33): only the dedicated tokens are accepted."""
    monkeypatch.delenv("TEMPO_API_TOKEN", raising=False)
    settings = Settings(ha_token=VALID_TOKEN)
    assert settings.api_token is None
    assert set(settings.service_tokens()) == {"ha"}


def test_the_calendar_token_must_differ_from_the_api_token() -> None:
    with pytest.raises(ValidationError):
        Settings(api_token=VALID_TOKEN, calendar_token=VALID_TOKEN)
    assert Settings(api_token=VALID_TOKEN, calendar_token=VALID_TOKEN[::-1]).calendar_token


def test_unknown_timezone_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(api_token=VALID_TOKEN, timezone="Mars/Olympus")


def test_token_is_not_leaked_in_repr() -> None:
    assert VALID_TOKEN not in repr(Settings(api_token=VALID_TOKEN))


def test_token_values_are_not_echoed_in_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEMPO_API_TOKEN", raising=False)
    with pytest.raises(ValidationError) as exc_info:
        Settings(ha_token=VALID_TOKEN, calendar_token=VALID_TOKEN)  # same token twice
    assert VALID_TOKEN not in str(exc_info.value)


def test_token_can_be_read_from_docker_secret_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TEMPO_API_TOKEN", raising=False)
    secret = tmp_path / "tempo_api_token"
    secret.write_text(VALID_TOKEN + "\n")
    settings = Settings(_secrets_dir=str(tmp_path))
    assert settings.api_token is not None
    assert settings.api_token.get_secret_value() == VALID_TOKEN


def test_moodlebox_token_is_read_from_its_docker_secret_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """moodlebox, a service like coachbox (user's decision of 19/12): its token is the secret
    ``tempo_moodlebox_token`` and names the client of source ``moodle``."""
    monkeypatch.delenv("TEMPO_MOODLEBOX_TOKEN", raising=False)
    (tmp_path / "tempo_moodlebox_token").write_text(VALID_TOKEN + "\n")
    settings = Settings(_secrets_dir=str(tmp_path))
    assert settings.moodlebox_token is not None
    assert settings.service_tokens()["moodlebox"].get_secret_value() == VALID_TOKEN
    assert SERVICE_SOURCES["moodlebox"] == "moodle"


def test_secret_not_in_json_dump() -> None:
    assert VALID_TOKEN not in Settings(api_token=VALID_TOKEN).model_dump_json()


def test_every_token_differs_from_the_others() -> None:
    """A token names its service: two services, or a service and the calendar feed, never
    share one."""
    other = VALID_TOKEN[::-1]
    with pytest.raises(ValidationError):
        Settings(api_token=VALID_TOKEN, ha_token=VALID_TOKEN)
    with pytest.raises(ValidationError):
        Settings(api_token=VALID_TOKEN, coachbox_token=other, claude_token=other)
    with pytest.raises(ValidationError):
        Settings(api_token=VALID_TOKEN, calendar_token=other, ha_token=other)
    assert Settings(api_token=VALID_TOKEN, ha_token=other).ha_token
