"""Worker process: ``python -m tempo.worker`` (one replica).

Runs without Home Assistant or any LLM. Without a MOTIS URL, routing is an explicit outage;
without an iCal URL (saved from Home Assistant, ``PUT /v1/ics``), the timetable is not
synchronised. Nothing is invented.
"""

import signal
import threading
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx2
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from tempo.const import (
    DEPARTURE_INTERVAL_MINUTES,
    DOCKER_SECRETS_DIR,
    ICS_INTERVAL_MINUTES,
    ICS_URL_SETTING,
    TICK_SECONDS,
)
from tempo.db.store import get_setting
from tempo.transport.motis import MotisClient
from tempo.transport.routing import PlanPage, PlanRequest, RoutingProvider, RoutingUnavailableError
from tempo.worker.jobs import (
    PROFILES_JOB,
    conversation_retention_job,
    fetch_ics,
    ics_sync,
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
    ics_interval_minutes: int = ICS_INTERVAL_MINUTES
    departure_interval_minutes: int = DEPARTURE_INTERVAL_MINUTES


class NoRouting:
    """Used when no MOTIS is configured: every query is an explicit outage, never a guess."""

    def plan(self, request: PlanRequest) -> PlanPage:
        raise RoutingUnavailableError("no routing service configured (TEMPO_MOTIS_URL)")


def tick(
    sessions: sessionmaker[Session],
    http: httpx2.Client,
    routing: RoutingProvider,
    tz: ZoneInfo,
    now: datetime,
    due_ics: bool,
    due_departure: bool,
    previous_ics_url: str | None,
) -> str | None:
    """One scheduling round; each job records its own outcome in ``job_run``. Returns the iCal
    URL saved from Home Assistant: one that differs from the previous round's is synchronised at
    once, without waiting for ``due_ics``."""
    ics_url = previous_ics_url
    with suppress(SQLAlchemyError), sessions() as session:  # outage: recorded by the jobs below
        ics_url = get_setting(session, ICS_URL_SETTING)
    if ics_url is not None and (due_ics or ics_url != previous_ics_url):
        url = ics_url
        run_job(
            sessions, "ics_sync", lambda: ics_sync(sessions, fetch_ics(http, url), now, tz, url=url)
        )
    if due_ics:
        run_job(sessions, "series", lambda: series_job(sessions, now))
    if isinstance(routing, MotisClient):
        run_job(
            sessions,
            "refresh_travel",
            lambda: refresh_travel(sessions, routing.refresh_itinerary, now),
        )
    run_job(
        sessions, "replan", lambda: replan_job(sessions, routing, now, tz), records_success=True
    )
    run_job(sessions, "reminders", lambda: reminders_job(sessions, now, tz))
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
    return ics_url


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
    last_ics = last_departure = datetime.min.replace(tzinfo=UTC)
    ics_url: str | None = None
    with httpx2.Client(timeout=60.0, headers={"User-Agent": "tempo-worker"}) as http:
        while not stop.is_set():
            now = datetime.now(UTC)
            due_ics = now - last_ics >= timedelta(minutes=settings.ics_interval_minutes)
            due_departure = now - last_departure >= timedelta(
                minutes=settings.departure_interval_minutes
            )
            ics_url = tick(sessions, http, routing, tz, now, due_ics, due_departure, ics_url)
            last_ics = now if due_ics else last_ics
            last_departure = now if due_departure else last_departure
            HEARTBEAT.touch()
            stop.wait(TICK_SECONDS)
    engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    main()
