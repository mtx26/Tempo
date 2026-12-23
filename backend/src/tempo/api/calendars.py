"""The calendars of Home Assistant pushed by its integration (issue #25, ``PUT /v1/calendars``):
the user ticks them once in its options, a calendar of courses gives classes, another one fixed
commitments that take time.

A technical push of the integration, like the zones: never an operation of the catalogue nor of
a model. Each calendar is reconciled (``sync.ics_repository``) under its entity as feed, and
its changes are told to the user. A calendar Home Assistant could not read comes
``available: false`` and keeps its events; one no longer pushed (unticked) loses those it had
over the read.
"""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request
from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from tempo.api.location import SessionDep
from tempo.const import ICS_MARGIN
from tempo.planning.service import lock_replan, read_until
from tempo.sync.ics import IcsImport, from_events
from tempo.sync.ics_repository import HA_FEED, active_feeds, sync_feed

router = APIRouter(prefix="/v1")


def _moment(value: Any) -> Any:
    """A date stays a date (an all-day event): parsed as a datetime, it would become midnight."""
    if isinstance(value, str):
        return date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    return value


Moment = Annotated[datetime | date, BeforeValidator(_moment)]


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str | None
    recurrence_id: str | None
    start: Moment
    """A date for an all-day event."""
    end: Moment
    summary: str
    location: str | None


class CalendarIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_id: str = Field(pattern=r"^calendar\.[a-z0-9_]{1,200}$")
    name: str = Field(min_length=1)
    role: Literal["class", "busy"]
    """Courses (classes) or fixed commitments."""
    available: bool
    """False when Home Assistant could not read it: its events are kept, never emptied."""
    events: list[EventIn]


class CalendarsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    read_from: AwareDatetime
    read_to: AwareDatetime
    """What Home Assistant read; its last ``ICS_MARGIN`` only pairs a moved event."""
    calendars: list[CalendarIn]
    """Every calendar ticked in the integration's options."""

    @model_validator(mode="after")
    def _read(self) -> "CalendarsIn":
        if self.read_to - ICS_MARGIN <= self.read_from:
            raise ValueError("read_to must be more than the margin after read_from")
        return self


KINDS = {"class": "class", "busy": "personal"}


@router.put("/calendars")
def push_calendars(body: CalendarsIn, request: Request, session: SessionDep) -> dict[str, Any]:
    lock_replan(session)  # the fixed activities are inputs of the planner
    now, tz = request.app.state.clock(), request.app.state.timezone
    read = (body.read_from, body.read_to)
    window = (body.read_from, body.read_to - ICS_MARGIN)  # the margin pairs a moved event
    until = read_until(session, now, tz)
    told: dict[str, Any] = {}
    for calendar in body.calendars:
        feed = calendar.entity_id
        told[feed] = None
        if calendar.available:
            label, kind = f"Agenda « {calendar.name} »", KINDS[calendar.role]
            events = from_events([e.model_dump() for e in calendar.events], tz)
            run = sync_feed(
                session, feed, label, events, window, now=now, tz=tz, until=until, kind=kind
            )
            counts = ("added", "removed", "changed", "restored")
            told[feed] = {"status": run.status, **{k: getattr(run, k) for k in counts}}
    unticked = {f for f in active_feeds(session, read) if f.startswith(HA_FEED)} - set(told)
    for feed in sorted(unticked):  # its events leave Tempo
        label, empty = f"Agenda « {feed} »", IcsImport([])
        sync_feed(session, feed, label, empty, read, now=now, tz=tz, until=until, emptied=True)
    return told
