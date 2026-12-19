"""Typed runtime configuration loaded from environment variables (prefix ``TEMPO_``).

Secrets are typed ``SecretStr`` so they never appear in ``repr`` or logs.
"""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AnyHttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tempo.const import DOCKER_SECRETS_DIR


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TEMPO_",
        extra="ignore",
        hide_input_in_errors=True,
        # Docker/Swarm secrets (file ``/run/secrets/tempo_api_token``) take effect when mounted.
        secrets_dir=DOCKER_SECRETS_DIR if DOCKER_SECRETS_DIR.is_dir() else None,
    )

    api_token: SecretStr | None = None
    """Former shared service token (Docker secret ``tempo_api_token``): it opens the whole API.
    Optional and meant to be removed: every client has its own token below (issue #33); without
    it, only those tokens are accepted (ARCHITECTURE.md §2)."""

    ha_token: SecretStr | None = None
    """Token of the Home Assistant integration (Docker secret ``tempo_ha_token``): the API."""
    coachbox_token: SecretStr | None = None
    """Token of coachbox (``tempo_coachbox_token``): only the elements of its source."""
    moodlebox_token: SecretStr | None = None
    """Token of moodlebox (``tempo_moodlebox_token``): only the elements of its source, the
    Moodle deadlines as tasks."""
    claude_token: SecretStr | None = None
    """Token of Claude (``tempo_claude_token``): only ``/mcp`` (``api/mcp.py``), nothing of the
    REST API."""

    lia_token: SecretStr | None = None
    """Token of Lia (``tempo_lia_token``): only ``/mcp``, where Lia is served the conversation's
    turn (``api/lia.py``); nothing of the REST API."""

    calendar_token: SecretStr | None = None
    """Secret path segment of the read-only iCalendar feeds ``/calendar/<token>/planning.ics``
    and ``/calendar/<token>/trajets.ics`` (Docker secret ``tempo_calendar_token``), generated
    apart from the client tokens: calendar apps cannot send a header, so the URL itself is the
    credential. Unset: no feed."""

    database_url: SecretStr | None = None
    """SQLAlchemy URL of PostgreSQL (e.g. from the Docker secret ``tempo_database_url``)."""

    motis_url: str | None = None
    """MOTIS base URL: lets the assistant search journeys and re-plan synchronously."""
    rt_relay_url: AnyHttpUrl | None = None
    """Internal GTFS-RT relay base URL, used only by the authenticated diagnostics."""

    timezone: str = "Europe/Brussels"
    """IANA timezone used to interpret local wall-clock planning rules."""

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone: {value!r}") from exc
        return value

    def service_tokens(self) -> dict[str, SecretStr]:
        """The tokens set, by the client they name (``api``: the former shared one, if set)."""
        tokens = {"api": self.api_token, "ha": self.ha_token}
        tokens |= {"coachbox": self.coachbox_token, "claude": self.claude_token}
        tokens |= {"lia": self.lia_token, "moodlebox": self.moodlebox_token}
        return {client: token for client, token in tokens.items() if token is not None}

    @model_validator(mode="after")
    def _tokens_differ(self) -> "Settings":
        # A token names its client; the calendar URL is shared and must never open the API.
        values = [token.get_secret_value() for token in self.service_tokens().values()]
        if self.calendar_token is not None:
            values.append(self.calendar_token.get_secret_value())
        if len(set(values)) != len(values):
            raise ValueError("every token (api, services, calendar) must differ from the others")
        return self
