"""Worker process: ``python -m tempo.worker`` (one replica).

Runs without Home Assistant or any LLM. Without a MOTIS URL, routing is an explicit outage.
It reads no calendar: the classes come from the calendars Home Assistant pushes to the API
(``api.calendars``). Nothing is invented.
"""

import signal
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.const import (
    DEPARTURE_INTERVAL_MINUTES,
    DOCKER_SECRETS_DIR,
    SERIES_INTERVAL_MINUTES,
    TICK_SECONDS,
)
from tempo.transport.motis import MotisClient
from tempo.transport.routing import PlanPage, PlanRequest, RoutingProvider, RoutingUnavailableError
from tempo.worker.jobs import (
    PROFILES_JOB,
    conversation_retention_job,
    reminders_job,
    replan_job,
    retention_due,
    retention_job,
    run_job,
    series_job,
    travel_profile_job,
    travel_profiles_due,
)
from tempo.worker.trip_tracking import departure_job, refresh_travel

HEARTBEAT = Path("/tmp/tempo-worker.alive")  # noqa: S108 - tmpfs of the read-only container
"""Touched after every round: the container health check fails when it gets old."""


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TEMPO_",
        extra="ignore",
        hide_input_in_errors=True,
        secrets_dir=DOCKER_SECRETS_DIR if DOCKER_SECRETS_DIR.is_dir() else None,
    )

    database_url: SecretStr
    motis_url: str | None = None
    timezone: str = "Europe/Brussels"
    departure_interval_minutes: int = DEPARTURE_INTERVAL_MINUTES


class NoRouting:
    """Used when no MOTIS is configured: every query is an explicit outage, never a guess."""

    def plan(self, request: PlanRequest) -> PlanPage:
        raise RoutingUnavailableError("no routing service configured (TEMPO_MOTIS_URL)")


def tick(
    sessions: sessionmaker[Session],
    routing: RoutingProvider,
    tz: ZoneInfo,
    now: datetime,
    due_series: bool,
    due_departure: bool,
) -> None:
    """One scheduling round; each job records its own outcome in ``job_run``."""
    if due_series:
        run_job(sessions, "series", lambda: series_job(sessions, now))
    # Before what may be slow, and the re-plan, which closes what ended during an outage, its
    # reminders with it.
    run_job(sessions, "reminders", lambda: reminders_job(sessions, now, tz))
    if isinstance(routing, MotisClient):
        run_job(
            sessions,
            "refresh_travel",
            lambda: refresh_travel(sessions, routing.refresh_itinerary, now),
        )
    run_job(
        sessions, "replan", lambda: replan_job(sessions, routing, now, tz), records_success=True
    )
    if due_departure:
        vehicles = routing.vehicles if isinstance(routing, MotisClient) else None
        run_job(
            sessions,
            "departure_check",
            lambda: departure_job(sessions, routing, now, tz, vehicles),
        )
    run_job(
        sessions,
        "retention",
        lambda: retention_job(sessions, now),
        due=lambda: retention_due(sessions, now, tz),
    )
    run_job(
        sessions,
        "conversation_retention",
        lambda: conversation_retention_job(sessions, now),
        due=lambda: retention_due(sessions, now, tz, "conversation_retention"),
    )
    if isinstance(routing, MotisClient):
        # Last: building profiles never delays the other jobs; the next re-plan reads them.
        run_job(
            sessions,
            PROFILES_JOB,
            lambda: travel_profile_job(sessions, routing, routing.timetable, now, tz),
            due=lambda: travel_profiles_due(sessions, now),
        )


def main() -> None:  # pragma: no cover - process loop, jobs are tested individually
    from tempo.logs import configure_logging

    configure_logging()
    settings = WorkerSettings()
    tz = ZoneInfo(settings.timezone)
    engine = create_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
    sessions = sessionmaker(engine, expire_on_commit=False)
    routing: RoutingProvider = (
        MotisClient(settings.motis_url) if settings.motis_url else NoRouting()
    )
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    last_series = last_departure = datetime.min.replace(tzinfo=UTC)
    while not stop.is_set():
        now = datetime.now(UTC)
        due_series = now - last_series >= timedelta(minutes=SERIES_INTERVAL_MINUTES)
        due_departure = now - last_departure >= timedelta(
            minutes=settings.departure_interval_minutes
        )
        tick(sessions, routing, tz, now, due_series, due_departure)
        last_series = now if due_series else last_series
        last_departure = now if due_departure else last_departure
        HEARTBEAT.touch()
        stop.wait(TICK_SECONDS)
    engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    main()
