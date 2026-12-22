"""Read-only iCalendar feeds of the published plan, for a phone calendar subscription
(issues #28 and #38): Tempo publishes only what it creates, each item in one feed.

- ``GET /calendar/<token>/planning.ics`` (« Planning Tempo »): the activities and their
  sessions (study, tasks, races, outings, fixed activities), without the journeys and the
  trainings; an imported class is never published again (filtered by its provenance,
  ``source`` ``ical``, never by its title or type): Tempo still uses it to plan.
- ``GET /calendar/<token>/entrainements.ics`` (« Entraînements Tempo »): the trainings, their
  instructions as description.
- ``GET /calendar/<token>/trajets.ics`` (« Trajets Tempo »): one event per journey, from the
  departure to the arrival, titled by its lines, with its steps and stops (``describe_travel``)
  and a link (``RELATED-TO``) to the activity it serves.

From 14 days ago to 60 days ahead, times in UTC (right after midnight and across a change of
time); identifiers stable when the plan is computed again (an activity, a session and a
journey keep their row). A day without journey gives a valid feed without event. Nothing can
be changed through them (the conversation stays the only business interface).
- ``GET /calendar/<token>/<feed>.webcal``: a redirection to the feed in ``webcal:``, where a
  phone offers to subscribe in one tap (the options of Home Assistant link to it: its markdown
  keeps only https links).

Calendar apps cannot send an Authorization header, so the URL carries a dedicated secret
(``calendar_token``), compared in constant time; a wrong token gets 404 (the feed's existence
is not revealed).
"""

import hmac
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from icalendar import Calendar, Event

from tempo.api.location import SessionDep
from tempo.const import CALENDAR_FUTURE, CALENDAR_PAST
from tempo.db.models import ICAL
from tempo.planning.views import schedule_items
from tempo.transport.itinerary import describe_travel

REFRESH = "PT15M"
CALENDARS = {
    "planning": "Planning Tempo",
    "trajets": "Trajets Tempo",
    "entrainements": "Entraînements Tempo",
}
"""The feeds by path name, with their calendar name."""


def feed_of(item: dict[str, Any]) -> str | None:
    """The one feed of an item; None for an imported event (its provenance), in no feed."""
    if item.get("source") == ICAL:
        return None
    return {"travel": "trajets", "training": "entrainements"}.get(item["type"], "planning")


def calendar_router(token: bytes, tz: ZoneInfo) -> APIRouter:
    router = APIRouter()

    def check(presented: str, name: str) -> None:
        if not hmac.compare_digest(presented.encode(), token) or name not in CALENDARS:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")

    @router.get("/calendar/{presented}/{name}.webcal", include_in_schema=False)
    def subscribe(presented: str, name: str, request: Request) -> RedirectResponse:
        """One tap on the phone (user's request of 21/12): Home Assistant links only in https,
        this sends to the feed in ``webcal:``, where the phone offers to subscribe."""
        check(presented, name)
        feed_url = request.url.replace(
            scheme="webcal", path=request.url.path[: -len("webcal")] + "ics"
        )
        return RedirectResponse(str(feed_url), status.HTTP_302_FOUND)

    @router.get("/calendar/{presented}/{name}.ics", include_in_schema=False)
    def feed(presented: str, name: str, request: Request, session: SessionDep) -> Response:
        check(presented, name)
        clock: Callable[[], datetime] = request.app.state.clock
        now = clock()
        items = schedule_items(
            session, now - CALENDAR_PAST, now + CALENDAR_FUTURE, tz=tz, as_of=now
        )
        chosen = [i for i in items if feed_of(i) == name]
        return Response(
            content=to_ical(chosen, now, tz, CALENDARS[name], related=items),
            media_type="text/calendar; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    return router


def to_ical(
    items: list[dict[str, Any]],
    now: datetime,
    tz: ZoneInfo,
    name: str = "Tempo",
    *,
    related: Sequence[dict[str, Any]] = (),
) -> bytes:
    """``items`` as a calendar named ``name``; a journey is linked to the item of ``related``
    it serves (``RELATED-TO``: its UID, whichever feed publishes it)."""
    calendar = Calendar()
    calendar.add("prodid", "-//Tempo//Planning//FR")
    calendar.add("version", "2.0")
    calendar.add("calscale", "GREGORIAN")
    calendar.add("x-wr-calname", name)
    calendar.add("refresh-interval;value=duration", REFRESH)
    calendar.add("x-published-ttl", REFRESH)
    stamp = now.astimezone(UTC)
    for item in items:
        event = Event()
        event.add("uid", f"{item['id']}@tempo")
        event.add("dtstamp", stamp)
        event.add("summary", _title(item))
        start, end = datetime.fromisoformat(item["start"]), datetime.fromisoformat(item["end"])
        if item.get("all_day"):
            first: date = start.date()
            event.add("dtstart", first)
            event.add("dtend", max(end.date(), first + timedelta(days=1)))
        else:
            event.add("dtstart", start.astimezone(UTC))
            event.add("dtend", end.astimezone(UTC))
        if item.get("location"):
            event.add("location", item["location"])
        description = _description(item, tz)
        if description:
            event.add("description", description)
        event.add("categories", [item["type"]])
        if item.get("busy") is False:
            event.add("transp", "TRANSPARENT")
        if item["type"] == "travel" and (target := _served(item, related)) is not None:
            event.add("related-to", f"{target}@tempo")
        calendar.add_component(event)
    payload: bytes = calendar.to_ical()
    return payload


def _served(journey: dict[str, Any], items: Sequence[dict[str, Any]]) -> str | None:
    """The id of the item a journey serves: its ``activity_ref``, else (a session of an
    activity of one block, named by its activity) that activity's session nearest the journey."""
    ref = journey.get("activity_ref")
    if not ref:
        return None
    ids = {i["id"] for i in items}
    if ref in ids:
        return str(ref)
    activity = str(ref).removeprefix("activity:")
    sessions = [i for i in items if i.get("activity_id") == activity]
    start = datetime.fromisoformat(journey["start"])
    nearest = min(
        sessions,
        key=lambda i: abs(datetime.fromisoformat(i["start"]) - start),
        default=None,
    )
    return None if nearest is None else str(nearest["id"])


def _description(item: dict[str, Any], tz: ZoneInfo) -> str:
    if item["type"] == "travel":
        return describe_travel(item, tz)
    notes: str = item.get("notes") or ""
    return notes


NOT_RIDDEN = frozenset({"WALK", "ACCESS"})


def _title(item: dict[str, Any]) -> str:
    """A routed journey is titled by the lines to take only (e.g. ``E110 → 18``)."""
    if item["type"] != "travel" or not item.get("legs") or item.get("status") == "impossible":
        return str(item["title"])
    lines = [
        str(leg.get("line") or leg["mode"])
        for leg in item.get("legs") or []
        if leg["mode"] not in NOT_RIDDEN
    ]
    return " → ".join(lines) if lines else "À pied"
