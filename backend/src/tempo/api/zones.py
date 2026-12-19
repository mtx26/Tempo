"""The zones of Home Assistant pushed by its integration: the only source of the known places'
names, coordinates and radius (issue #34, ``PUT /v1/zones``).

A technical push of the integration, like the phone position: never an operation of the
catalogue nor of a model. Each zone chosen in the integration's options is linked to one place
(``place.zone``): the place already linked, else the place whose identifier is the zone's
(``zone.chez_papa`` -> ``chez_papa``), else the place its name or an alias names, else the place
at its very coordinates, else a new place. The zone's name, coordinates and radius are written
on it (a former name becomes an alias, so the conversation keeps finding it); its MOTIS stop,
aliases and accesses stay Tempo's. A zone no longer chosen leaves its place, unlinked. A change
asks for a new plan (``place``): the journeys follow the zone.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.api.location import SessionDep
from tempo.db.models import PlaceAliasRow, PlaceRow, column_length
from tempo.db.store import audit, place_directory, request_replan
from tempo.planning.service import lock_replan
from tempo.transport.places import normalise

router = APIRouter(prefix="/v1")


class ZoneIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_id: str = Field(pattern=r"^zone\.[a-z0-9_]{1,200}$")
    name: str = Field(min_length=1, max_length=column_length(PlaceRow.name))
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    radius_m: float = Field(gt=0)


class ZonesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    zones: list[ZoneIn]
    """Every zone chosen in the integration's options (an empty list unlinks them all)."""


@router.put("/zones")
def push_zones(body: ZonesIn, session: SessionDep) -> dict[str, Any]:
    lock_replan(session)  # the places are inputs of the planner
    now = datetime.now(UTC)
    changed = sync_zones(session, body.zones)
    if changed:
        request_replan(session, now, "place")
    for place_id in changed:
        audit(session, "home_assistant", "update", "place", place_id, source="zone")
    return {"changed": changed}


def sync_zones(session: Session, zones: list[ZoneIn]) -> list[str]:
    """Link and update the places of ``zones``; the identifiers of the places changed."""
    rows = session.scalars(select(PlaceRow).where(PlaceRow.zone.is_not(None)))
    linked = {row.zone: row for row in rows}
    chosen = {zone.entity_id for zone in zones}
    changed: list[str] = []
    for row in [row for zone, row in linked.items() if zone not in chosen]:
        row.zone = row.radius_m = None  # no longer chosen: the place stays, unlinked
        changed.append(row.id)
    session.flush()
    for zone in zones:
        row = linked.get(zone.entity_id) or _place_of(session, zone)
        before = (row.name, row.latitude, row.longitude, row.radius_m, row.zone)
        if row.name and row.name != zone.name:
            _keep_name(session, row)
        row.name, row.latitude, row.longitude = zone.name, zone.latitude, zone.longitude
        row.radius_m, row.zone = zone.radius_m, zone.entity_id
        session.add(row)
        session.flush()
        if before != (row.name, row.latitude, row.longitude, row.radius_m, row.zone):
            changed.append(row.id)
    return changed


def _place_of(session: Session, zone: ZoneIn) -> PlaceRow:
    """The place a newly chosen zone is: never one linked to another zone."""
    free = [row for row in session.scalars(select(PlaceRow)) if row.zone is None]
    by_id = {row.id: row for row in free}
    key = zone.entity_id.removeprefix("zone.")
    if key in by_id:
        return by_id[key]
    named = place_directory(session).resolve(zone.name)
    if named is not None and named.id in by_id:
        return by_id[named.id]
    spot = (round(zone.latitude, 6), round(zone.longitude, 6))
    for row in free:
        if (round(row.latitude, 6), round(row.longitude, 6)) == spot:
            return row
    taken = set(session.scalars(select(PlaceRow.id)))
    base = key[: column_length(PlaceRow.id) - 4]
    new, n = base, 1
    while new in taken:  # the identifier of a place linked to another zone
        n += 1
        new = f"{base}_{n}"
    return PlaceRow(id=new, name="")


def _keep_name(session: Session, row: PlaceRow) -> None:
    """The place's former name stays an alias: the conversation keeps finding it."""
    alias = normalise(row.name)
    if session.get(PlaceAliasRow, alias) is None:
        session.add(PlaceAliasRow(alias=alias, place_id=row.id))
