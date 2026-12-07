"""Data survives the migrations: a representative database at revision 0012 goes up to the head,
is read by the application, then comes back to 0012 unchanged.

``tests/fixtures/migration/rev0012.sql`` is an entirely fictional state produced by the real entry
points (catalogue operations, planner with a simulated router, worker jobs, decisions on
proposals) on an empty 0012 schema, then dumped table by table: one ``INSERT`` per line, columns
named, rows ordered by primary key, instants in UTC.

The mechanics are shared by every revision; a migration step only adds its own verifications:

- ``UPGRADE_CHECKS[revision]``: what the data must look like once ``revision`` is applied (the
  state loaded at 0012 is given, to derive the expectation from it);
- ``HEAD_READS``: how the application reads the migrated state through its habitual operations
  (identifiers of the loaded rows must come back through them);
- ``ROUND_TRIP``: what the downgrade to 0012 gives back, from what was loaded and what the head
  held; every difference with the loaded state is listed and explained there.

After downgrading to 0012, every table equals that expectation, row by row (JSON compared as
objects).
"""

import hashlib
import json
import logging
import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from tempo.application.requests import active_requests
from tempo.assistant.catalog import OpContext, run_operation
from tempo.db.migrations import alembic_config
from tempo.db.models import ActivityRow, RecurrenceSeriesRow, TravelProfileRow
from tempo.db.store import (
    access_routing,
    digest,
    place_directory,
    proposal_revision,
    replan_request,
    trip_conditions,
)
from tempo.domain.models import FixedEvent
from tempo.domain.ops import DomainError
from tempo.planning.profiles import reader
from tempo.planning.proposals import decide
from tempo.planning.service import build_input
from tempo.sync.ics import IcsImport
from tempo.sync.ics_repository import apply_ics_sync
from tempo.timeutil import Interval, end_of_day
from tempo.transport.motis import ServedTimetable
from tempo.transport.places import Coordinates, Place, PlaceDirectory
from tempo.worker.jobs import replan_due, travel_profile_job
from tests.test_itinerary import TRAIN, _ride
from tests.test_travel_profile import Network

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "migration" / "rev0012.sql"
BASE_REVISION = "0012"
TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=TZ)
"""The instant at which the application reads the migrated state (inside the simulated week)."""

Rows = list[dict[str, Any]]
Snapshot = dict[str, Rows]


# --- mechanics shared by every revision --------------------------------------------------------


@pytest.fixture
def scratch_url(database_url: str) -> Iterator[str]:
    """A dedicated database: migrations are driven up and down, never on the shared one."""
    name = f"{make_url(database_url).database}_data_{uuid.uuid4().hex[:8]}"
    admin = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
    try:
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def load_fixture(engine: Engine) -> None:
    """Run the dump statement by statement (no parameter parsing: the data holds ``%``)."""
    statements = [
        line
        for line in FIXTURE.read_text(encoding="utf-8").split("\n")
        if line.strip() and not line.startswith("--")
    ]
    raw = engine.raw_connection()
    try:
        cursor = raw.cursor()
        for statement in statements:
            cursor.execute(statement)
        raw.commit()
    finally:
        raw.close()


def application_tables(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = "
                    "'public' AND table_type = 'BASE TABLE' AND table_name <> 'alembic_version' "
                    "ORDER BY table_name"
                )
            )
        ]


def snapshot(engine: Engine) -> Snapshot:
    """Every application table, rows ordered by primary key, as plain Python values."""
    found: Snapshot = {}
    with engine.connect() as conn:
        for table in application_tables(engine):
            keys = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT a.attname FROM pg_index i JOIN pg_attribute a "
                        "ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                        "WHERE i.indisprimary AND i.indrelid = CAST(:table AS regclass) "
                        "ORDER BY a.attnum"
                    ),
                    {"table": table},
                )
            ]
            order = ", ".join(f'"{key}"::text' for key in keys)
            result = conn.execute(text(f'SELECT * FROM "{table}" ORDER BY {order}'))  # noqa: S608
            found[table] = [dict(row._mapping) for row in result]
    return found


def differences(expected: Snapshot, actual: Snapshot) -> list[str]:
    problems = []
    for table in sorted(expected.keys() | actual.keys()):
        before, after = expected.get(table), actual.get(table)
        if before is None or after is None:
            problems.append(f"{table}: table {'missing' if after is None else 'unexpected'}")
        elif len(before) != len(after):
            problems.append(f"{table}: {len(before)} rows loaded, {len(after)} found")
        else:
            for index, (row_before, row_after) in enumerate(zip(before, after, strict=True)):
                if row_before != row_after:
                    changed = sorted(
                        key
                        for key in row_before.keys() | row_after.keys()
                        if row_before.get(key) != row_after.get(key)
                    )
                    problems.append(f"{table}[{index}]: columns differ: {changed}")
                    break
    return problems


def revisions_after_base(url: str) -> list[str]:
    """Revisions above ``BASE_REVISION``, oldest first (empty while the head is the base)."""
    script = ScriptDirectory.from_config(alembic_config(url))
    found = [r.revision for r in script.walk_revisions(BASE_REVISION, "head")]
    return [r for r in reversed(found) if r != BASE_REVISION]


# --- what each migration step verifies (add one entry per new revision) -------------------------


def setting(loaded: Snapshot, key: str) -> Any:
    """The stored JSON of a setting loaded at 0012 (``{"value": ...}``)."""
    return next(row["value"] for row in loaded["app_setting"] if row["key"] == key)


TYPED_SETTINGS = (
    "stays",
    "access_overrides",
    "class_attendance",
    "declined_today",
    "replan_requested",
    "last_replan_attempt",
)


def parsed(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def dated_data_typed(engine: Engine, loaded: Snapshot) -> None:
    """0013: planned locations, temporary access points, class attendance and the re-plan
    request hold exactly the JSON entries (every field); the refusal of the day is the one the
    refused move proposals give; the JSON settings are gone, the others unchanged."""
    migrated = snapshot(engine)
    kept = [row for row in loaded["app_setting"] if row["key"] not in TYPED_SETTINGS]
    assert migrated["app_setting"] == kept
    stays = setting(loaded, "stays")["value"]
    assert stays and all(s.keys() == {"place_id", "start", "end"} for s in stays)
    assert sorted(
        (r["place_id"], r["start_at"], r["end_at"]) for r in migrated["planned_location"]
    ) == sorted((s["place_id"], parsed(s["start"]), parsed(s["end"])) for s in stays)
    accesses = setting(loaded, "access_overrides")["value"]
    fields = {"place_id", "access_place_id", "access_minutes", "start", "end"}
    assert accesses and all(a.keys() == fields for a in accesses)
    assert sorted(
        (r["place_id"], r["access_place_id"], r["access_minutes"], r["start_at"], r["end_at"])
        for r in migrated["temporary_access"]
    ) == sorted(
        (
            a["place_id"],
            a["access_place_id"],
            a["access_minutes"],
            parsed(a["start"]),
            parsed(a["end"]),
        )
        for a in accesses
    )
    attendance = setting(loaded, "class_attendance")["value"]
    assert {stated.get("absent", False) for stated in attendance.values()} == {True, False}
    assert all(
        stated.keys() <= {"absent", "arrive_at", "leave_at"} for stated in attendance.values()
    )
    assert {
        f"event:{r['event_id']}": (r["absent"], r["arrive_at"], r["leave_at"])
        for r in migrated["class_attendance"]
    } == {
        ref: (
            stated.get("absent", False),
            parsed(stated.get("arrive_at")),
            parsed(stated.get("leave_at")),
        )
        for ref, stated in attendance.items()
    }
    request, attempt = setting(loaded, "replan_requested"), setting(loaded, "last_replan_attempt")
    assert request["revision"] != attempt["revision"]  # a request the worker has not tried yet
    assert migrated["replan_state"] == [
        {
            "singleton": True,
            "revision": uuid.UUID(request["revision"]),
            "requested_at": parsed(request["value"]),
            "attempt_at": parsed(attempt["value"]),
            "attempt_revision": uuid.UUID(attempt["revision"]),
        }
    ]
    declined = setting(loaded, "declined_today")["value"]
    days = set(declined.values())
    refused = {
        p["details"]["ref"] if p["kind"] == "move_activity" else f"task:{p['details']['task_id']}"
        for p in loaded["proposal"]
        if p["status"] == "rejected"
        and p["kind"] in ("move_activity", "move_block")
        and p["decided_at"].astimezone(TZ).date().isoformat() in days
    }
    assert declined and refused == set(declined)


SESSION_FIELDS = ("task_id", "start_at", "end_at", "state", "locked")
JOURNEY_COLUMNS = ("start", "end", "origin", "destination", "status")
OBSERVATION = ("observed", "refresh_status", "refresh_attempt_at")
ANALYSE = "event:87345df2-48ae-447a-b2cd-d43ac833887b"
"""The class reached by the journey kept 'stale' in the fixture."""
STAGE = "activity:68787e98-216c-4d62-8261-a8d6cf998f47"
"""The fixed activity reached by the impossible journey of the fixture."""
OPEN_ISSUES = {  # the open issues of the fixture, by the identity the planner now keys them with
    "impossible connection Campus Exemple -> Île isolée (exemple) (2026-12-10T12:45:00+00:00)": (
        "impossible_connection",
        "Campus Exemple -> Île isolée (exemple) (2026-12-10T12:45:00+00:00)",
    ),
    "« Fractionné » : aucun créneau compatible trouvé après les recherches effectuées ; séance "
    "non placée": ("travel_clash", "Fractionné"),
    "« Fractionné » : aucun créneau libre dans sa période sans enfreindre les contraintes "
    "(trajets compris) ; à replanifier avec l'utilisateur (autre jour, période plus large ou "
    "séance plus courte)": ("unplaced", "Fractionné"),
    "« Courses du marché » : aucun créneau libre dans sa période sans enfreindre les contraintes "
    "(trajets compris) ; à replanifier avec l'utilisateur (autre jour, période plus large ou "
    "séance plus courte)": ("unplaced", "Courses du marché"),
}


def active_version_of(loaded: Snapshot) -> dict[str, Any]:
    return next(v for v in loaded["schedule_version"] if v["state"] == "active")


def carried_sessions(loaded: Snapshot) -> dict[uuid.UUID, bool]:
    """``study_block`` rows the plan may keep (a value: referenced by the work log), by the rule
    of 0014: current (active version, locked), reported (state other than planned, or a work
    log) or in force when they began (no publication between their version and their start);
    one per task, start and end besides the referenced ones, the current one first."""
    versions = {v["id"]: v for v in loaded["schedule_version"]}
    active = active_version_of(loaded)["id"]
    published = [v["created_at"] for v in versions.values() if v["state"] != "rejected"]
    logged = {w["block_id"] for w in loaded["work_log"]}
    found: dict[uuid.UUID, bool] = {}
    for block in loaded["study_block"]:
        version = versions.get(block["schedule_version_id"])
        reported = block["state"] != "planned" or block["id"] in logged
        current = block["locked"] or block["schedule_version_id"] == active
        in_force = version is not None and not any(
            version["created_at"] < at <= block["start_at"] for at in published
        )
        superseded = version is not None and version["state"] == "superseded"
        if current or (superseded and (reported or in_force)):
            found[block["id"]] = block["id"] in logged
    return found


def plan_published(engine: Engine, loaded: Snapshot) -> None:
    """0014: the plan is in ``plan_item``.

    - Study sessions keep their identifier and fields: current rows (active version, locked),
      rows of a superseded version reported or in force when they began (past sessions become
      visible), every row the work log references; a single session per task, start and end
      besides referenced ones, the current one when there is one. A row of a superseded version
      still ``planned`` becomes ``missed`` (``missed_from_replaced_versions``). The others were
      copies no reader showed: rows of a version superseded before they began, duplicates.
    - The work log references every session it referenced.
    - Each flexible activity with a planned start and a duration has its placement; the column is
      gone, every other field unchanged.
    - The journeys of the active version with every field and an anchor derived from what they
      serve; the summaries keep every other key.
    - Open issues are keyed by their identity (kind and digest of the subject)."""
    migrated = snapshot(engine)
    assert "study_block" not in migrated
    items = migrated["plan_item"]
    sessions = {i["id"]: i for i in items if i["kind"] == "study"}
    eligible = carried_sessions(loaded)
    blocks = {b["id"]: b for b in loaded["study_block"]}
    assert sessions.keys() <= eligible.keys()
    assert {i for i, referenced in eligible.items() if referenced} <= sessions.keys()
    current = {b["id"] for b in loaded["study_block"] if is_current(loaded, b)}
    for identifier, row in sessions.items():
        block = blocks[identifier]
        assert [row[k] for k in SESSION_FIELDS] == [
            carried_state(block, identifier in current) if k == "state" else block[k]
            for k in SESSION_FIELDS
        ]
        assert row["version_id"] == block["schedule_version_id"]
    key = Counter((r["task_id"], r["start_at"], r["end_at"]) for r in sessions.values())
    for identifier in eligible.keys() - sessions.keys():  # a duplicate of a kept session
        block = blocks[identifier]
        slot = (block["task_id"], block["start_at"], block["end_at"])
        twins = [r for r in sessions.values() if (r["task_id"], r["start_at"], r["end_at"]) == slot]
        assert twins
        if identifier in current:  # replaced only by a referenced or current twin
            assert any(eligible[r["id"]] or r["id"] in current for r in twins)
    for identifier, row in sessions.items():
        if not eligible[identifier]:  # not referenced: the only session at its time
            assert key[(row["task_id"], row["start_at"], row["end_at"])] == 1
    active = active_version_of(loaded)
    past = [r for r in sessions.values() if r["version_id"] != active["id"] and r["end_at"] <= NOW]
    assert {r["state"] for r in past} >= {"missed", "done", "partial"}  # history kept
    assert migrated["work_log"] == loaded["work_log"]
    assert any(w["block_id"] is not None for w in loaded["work_log"])

    placements = {i["activity_id"]: i for i in items if i["kind"] == "activity"}
    planned = {
        a["id"]: a
        for a in loaded["activity"]
        if a["planned_start_at"] is not None
        and a["scheduling"] == "flexible"
        and a["duration_minutes"] is not None
    }
    assert planned and placements.keys() == planned.keys()
    for identifier, activity in planned.items():
        start = activity["planned_start_at"]
        end = start + timedelta(minutes=activity["duration_minutes"])
        assert (placements[identifier]["start_at"], placements[identifier]["end_at"]) == (
            start,
            end,
        )
        assert placements[identifier]["version_id"] == active["id"]
    assert migrated["activity"] == [
        {k: v for k, v in a.items() if k != "planned_start_at"} for a in loaded["activity"]
    ]

    trips = sorted(
        active["summary"]["travel"], key=lambda t: (parsed(t["start"]), parsed(t["end"]))
    )
    rows = sorted(
        (i for i in items if i["kind"] == "travel"), key=lambda i: (i["start_at"], i["end_at"])
    )
    for row, trip in zip(rows, trips, strict=True):
        assert (row["start_at"], row["end_at"]) == (parsed(trip["start"]), parsed(trip["end"]))
        assert [row["origin_id"], row["destination_id"], row["state"]] == [
            trip["origin"],
            trip["destination"],
            trip["status"],
        ]
        excluded = JOURNEY_COLUMNS + OBSERVATION
        assert row["journey"] == {k: v for k, v in trip.items() if k not in excluded}
        observed = {k: trip[k] for k in OBSERVATION if trip.get(k) is not None}
        assert row["observed"] == (observed or None)
        assert row["version_id"] == active["id"]
    stay = next(p for p in migrated["planned_location"] if p["place_id"] == "res_sud")
    assert {(r["destination_id"], r["anchor"]) for r in rows} == {
        ("campus", f"to:{ANALYSE}"),
        ("ile", f"to:{STAGE}"),
        ("res_sud", f"stay-in:{stay['id']}"),
    }
    for before, after in zip(loaded["schedule_version"], migrated["schedule_version"], strict=True):
        assert after == {**before, "summary": summary_at_head(before)}
    rejected = [v for v in migrated["schedule_version"] if v["state"] == "rejected"]
    assert any(v["summary"]["journeys_with_problems"] for v in rejected)

    keyed = {n["id"]: n["dedupe_key"] for n in migrated["notification"]}
    for note in loaded["notification"]:
        identity = OPEN_ISSUES.get(note["message"])
        if note["resolved_at"] is None and identity is not None:
            assert keyed[note["id"]] == f"issue:{identity[0]}:{digest(identity[1])}"
        else:
            assert keyed[note["id"]] == note["dedupe_key"]
    assert sum(1 for n in loaded["notification"] if n["message"] in OPEN_ISSUES) == 4


def is_current(loaded: Snapshot, block: dict[str, Any]) -> bool:
    """In the plan the former code showed: the active version, or locked."""
    return bool(block["locked"]) or block["schedule_version_id"] == active_version_of(loaded)["id"]


def carried_state(block: dict[str, Any], current: bool) -> str:
    """A row of a replaced version still planned began before it was replaced: missed."""
    return "missed" if not current and block["state"] == "planned" else str(block["state"])


def summary_at_head(version: dict[str, Any]) -> dict[str, Any]:
    """A computation's summary from 0014: no journeys nor placements, except the journeys of a
    rejected attempt that are not routed (what ``explain_plan`` read of it)."""
    summary = {k: v for k, v in version["summary"].items() if k not in ("travel", "flexible_slots")}
    if version["state"] == "rejected" and "travel" in version["summary"]:
        summary["journeys_with_problems"] = [
            t for t in version["summary"]["travel"] if t.get("status") != "routed"
        ]
    return summary


def travel_profile_table(engine: Engine, loaded: Snapshot) -> None:
    """0015: a new, empty table; the plan still reads as 0014 migrated it."""
    plan_published(engine, loaded)
    assert snapshot(engine)["travel_profile"] == []


REQUEST_KEYS = ("user_id", "conversation_id", "expires_at")


def proposals_at_0016(loaded: Snapshot) -> dict[uuid.UUID, dict[str, Any]]:
    """The proposals once the owner, thread and expiry left ``details`` for their columns."""
    return {
        p["id"]: {
            **p,
            "details": {k: v for k, v in p["details"].items() if k not in REQUEST_KEYS},
            "user_id": p["details"].get("user_id"),
            "conversation_id": p["details"].get("conversation_id"),
            "expires_at": parsed(p["details"].get("expires_at")),
        }
        for p in loaded["proposal"]
    }


def request_columns(engine: Engine, loaded: Snapshot) -> None:
    """0016: the owner, thread and expiry of a conversational request leave ``details`` for
    their columns (NULL when absent: planner and coach proposals); nothing else changes."""
    travel_profile_table(engine, loaded)
    migrated = {p["id"]: p for p in snapshot(engine)["proposal"]}
    assert migrated == proposals_at_0016(loaded)
    kinds = {p["kind"] for p in migrated.values() if p["expires_at"] is not None}
    assert kinds == {"conversation_draft", "plan_changes"}


CONVERSATIONAL = ("conversation_draft", "plan_changes")


def steps_at_0017(kind: str, details: dict[str, Any]) -> dict[str, Any]:
    """The details of a request of the fixture at 0017 (none holds a re-plan step or a
    reference): the steps under ``plan_changes``, each with ``ids: []``, and a default ``plan``."""
    if kind not in CONVERSATIONAL:
        return details
    steps = details["changes" if kind == "conversation_draft" else "plan_changes"]
    assert not any(step["name"] == "plan_now" for step in steps)
    assert "$ref" not in json.dumps(steps)
    rest = {k: v for k, v in details.items() if k != "changes"}
    return {**rest, "plan_changes": [{**step, "ids": []} for step in steps], "plan": {}}


def travel_at_0029(value: Any) -> Any:
    """``value`` with every ``remote`` as 0029 writes it: neither there nor back, or both."""
    if isinstance(value, list):
        return [travel_at_0029(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: travel_at_0029(v) for k, v in value.items() if k != "remote"}
    if "remote" in value:
        out["travel_to"] = out["travel_back"] = not value["remote"]
    return out


def request_steps(engine: Engine, loaded: Snapshot) -> None:
    """0017: a draft's steps join those of a preview under ``plan_changes``, with the
    identifiers to replay and the re-plan apart; nothing else changes."""
    travel_profile_table(engine, loaded)
    migrated = {p["id"]: p for p in snapshot(engine)["proposal"]}
    assert migrated == {
        identifier: {**p, "details": steps_at_0017(p["kind"], p["details"])}
        for identifier, p in proposals_at_0016(loaded).items()
    }


def without_series_key(loaded: Snapshot, key: str) -> Snapshot:
    """The series tables of the loaded state without ``key`` in the series templates and the
    occurrence overrides."""

    def stripped(table: str, column: str) -> Rows:
        return [
            {**r, column: {k: v for k, v in r[column].items() if k != key}} for r in loaded[table]
        ]

    return {
        "recurrence_series": stripped("recurrence_series", "template"),
        "recurrence_exception": stripped("recurrence_exception", "overrides"),
    }


def without_rest_days(loaded: Snapshot) -> Snapshot:
    """The loaded state without ``activity.rest_days`` and without the ``rest_days`` key of the
    series templates and occurrence overrides."""
    return {
        **loaded,
        "activity": [{k: v for k, v in a.items() if k != "rest_days"} for a in loaded["activity"]],
        **without_series_key(loaded, "rest_days"),
    }


def rest_days_dropped(engine: Engine, loaded: Snapshot) -> None:
    """0018: as 0017 from the loaded state without ``rest_days`` (``without_rest_days``)."""
    expected = without_rest_days(loaded)
    request_steps(engine, expected)
    migrated = snapshot(engine)
    for table in ("recurrence_series", "recurrence_exception"):
        assert migrated[table] == expected[table], table


PLANNER_PROPOSALS = ("move_activity", "move_block", "unlock_block", "unlock_activity")


def without_planner_proposals(loaded: Snapshot) -> Snapshot:
    """The loaded state whose pending moves and unlocks of the planner are obsolete, decided at
    the upgrade (``AnyInstant``)."""
    return {
        **loaded,
        "proposal": [
            {**p, "status": "obsolete", "decided_at": AnyInstant()}
            if p["kind"] in PLANNER_PROPOSALS and p["status"] == "pending"
            else p
            for p in loaded["proposal"]
        ],
    }


def planner_proposals_obsolete(engine: Engine, loaded: Snapshot) -> None:
    """0019: as 0018 from the loaded state whose pending moves and unlocks are obsolete."""
    expected = without_planner_proposals(loaded)
    assert expected["proposal"] != loaded["proposal"]  # the fixture holds pending ones
    rest_days_dropped(engine, expected)


def preferred_length_dropped(engine: Engine, loaded: Snapshot) -> None:
    """0020: as 0019 (the loaded study preferences hold no preferred length)."""
    assert "preferred_block_minutes" not in setting(loaded, "study_preferences")["value"]
    planner_proposals_obsolete(engine, loaded)


def without_priority(loaded: Snapshot) -> Snapshot:
    """The loaded state without ``study_task.target_kind``, the ``priority`` columns and the
    ``priority`` key of the series templates and occurrence overrides."""
    return {
        **loaded,
        "study_task": [
            {k: v for k, v in t.items() if k not in ("target_kind", "priority")}
            for t in loaded["study_task"]
        ],
        "activity": [{k: v for k, v in a.items() if k != "priority"} for a in loaded["activity"]],
        **without_series_key(loaded, "priority"),
    }


def priority_dropped(engine: Engine, loaded: Snapshot) -> None:
    """0021: as 0020 from the loaded state without deadline kind nor priority
    (``without_priority``)."""
    assert {t["target_kind"] for t in loaded["study_task"]} == {"soft", "hard"}
    assert any("priority" in s["template"] for s in loaded["recurrence_series"])
    preferred_length_dropped(engine, without_priority(loaded))


def with_late_allowed(loaded: Snapshot) -> Snapshot:
    """The loaded state where every activity has « retard toléré »: no for the races, yes
    otherwise."""
    activities = [{**a, "late_allowed": a["kind"] != "race"} for a in loaded["activity"]]
    return {**loaded, "activity": activities}


def late_allowed_added(engine: Engine, loaded: Snapshot) -> None:
    """0022: as 0021 from the loaded state with « retard toléré » (``with_late_allowed``)."""
    assert {a["kind"] for a in loaded["activity"]} > {"race"}
    priority_dropped(engine, with_late_allowed(loaded))


OUTAGE_STATUSES = {"stale": "routed", "unconfirmed": "routed", "unknown": "impossible"}
"""The status 0023 gives a published journey of an outage."""


def without_outage_statuses(loaded: Snapshot) -> Snapshot:
    """The loaded state whose published journeys (the active version's) of an outage have the
    status 0023 gives them (``OUTAGE_STATUSES``)."""

    def status(trip: dict[str, Any]) -> dict[str, Any]:
        return {**trip, "status": OUTAGE_STATUSES.get(trip["status"], trip["status"])}

    versions = [
        {**v, "summary": {**v["summary"], "travel": [status(t) for t in v["summary"]["travel"]]}}
        if v["state"] == "active"
        else v
        for v in loaded["schedule_version"]
    ]
    return {**loaded, "schedule_version": versions}


def outage_statuses_replaced(engine: Engine, loaded: Snapshot) -> None:
    """0023: as 0022 from the loaded state whose journey kept 'stale' is 'routed'
    (``without_outage_statuses``)."""
    statuses = [t["status"] for t in active_version_of(loaded)["summary"]["travel"]]
    assert statuses.count("stale") == 1
    late_allowed_added(engine, without_outage_statuses(loaded))


def training_preferences_dropped(engine: Engine, loaded: Snapshot) -> None:
    """0024: as 0023 (the fixture holds no training preference, permanent or temporary)."""
    assert "training_preferences" not in {row["key"] for row in loaded["app_setting"]}
    assert {p["key"] for p in setting(loaded, "temporary_preferences")["value"]} == {
        "activity_hours"
    }
    outage_statuses_replaced(engine, loaded)


WINDOW_TABLES = {"availability_window", "category_window", "availability_exception"}
CONDITION_COLUMNS = ("preferred_start_at", "sequence_group", "sequence_index", "preferred_day")
TODAY = datetime.now(TZ).date()
"""When the migrations run: 0025 ignores the extra time and temporary activity hours of the
days before."""
WEEKLY_NIGHT = [{"end": "06:30"}, {"start": "21:30"}]
"""Outside the fixture's activity hours 07:00-21:30, less its training windows (06:30-21:00
every day)."""


def night_0025() -> list[dict[str, str]]:
    """The night of the fixture migrated today: ``WEEKLY_NIGHT``, and 08:00-20:30 less the
    training windows on the days from today of the temporary activity hours (4/12 to 19/12, the
    noon of 20/12 after their end); its extra study time (31/10, 1/11) is past."""
    first, last = max(date(2026, 12, 4), TODAY), date(2026, 12, 19)
    if first > last:
        return WEEKLY_NIGHT
    run = {"from": first.isoformat(), "to": last.isoformat()}
    return [
        *({**r, "to": (first - timedelta(days=1)).isoformat()} for r in WEEKLY_NIGHT),
        {**run, "end": "06:30"},
        {**run, "start": "21:00"},
        *({**r, "from": "2026-12-20"} for r in WEEKLY_NIGHT),
    ]


def _hm(minutes: int) -> str:
    return "24:00" if minutes == 1440 else f"{minutes // 60:02d}:{minutes % 60:02d}"


def _hours(start: int, end: int) -> dict[str, str]:
    return {**({"start": _hm(start)} if start else {}), **({"end": _hm(end)} if end < 1440 else {})}


def without_conditions(loaded: Snapshot) -> Snapshot:
    """The loaded state without what 0025 turns into conditions: the window and exception
    tables, the activity columns, the activity hours and the temporary activity hours."""
    settings = [
        {
            **row,
            "value": {"value": [i for i in row["value"]["value"] if i["key"] != "activity_hours"]},
        }
        if row["key"] == "temporary_preferences"
        else row
        for row in loaded["app_setting"]
        if row["key"] != "activity_hours"
    ]
    return {
        **{table: rows for table, rows in loaded.items() if table not in WINDOW_TABLES},
        "activity": [
            {k: v for k, v in a.items() if k not in CONDITION_COLUMNS} for a in loaded["activity"]
        ],
        "app_setting": settings,
    }


def window_ranges(loaded: Snapshot, kind: str) -> list[dict[str, Any]]:
    """The ranges 0025 gives the windows of ``kind``, then the extra time that widens them."""
    table = "availability_window" if kind == "study" else "category_window"
    windows = sorted(
        (w["weekday"], w["start_minute"], w["end_minute"])
        for w in loaded[table]
        if kind == "study" or w["kind"] == kind
    )
    extra = sorted(
        (e["day"], e["start_minute"], str(e["id"]), e["end_minute"])
        for e in loaded["availability_exception"]
        if e["available"] and e["kind"] in (None, kind) and e["day"] >= TODAY
    )
    return [{"days": [w], **_hours(s, e)} for w, s, e in windows] + [
        {"from": d.isoformat(), "to": d.isoformat(), **_hours(s, e)} for d, s, _, e in extra
    ]


def conditions_migrated(engine: Engine, loaded: Snapshot) -> None:
    """0025: as 0024 from the loaded state without what becomes conditions
    (``without_conditions``); the windows, exceptions, activity hours, the coach's day, the
    preferred starts and the order are conditions, and every active flexible outdoor training
    has its daylight conditions, one per local day of its window."""
    outage_statuses_replaced(engine, without_conditions(loaded))
    migrated = snapshot(engine)
    assert not WINDOW_TABLES & set(migrated)
    migrated["slot"] = [c for c in migrated["slot"] if not c["trips"]]  # from 0026
    assert all(c["criteria"] is None for c in migrated["slot"])
    general = {(c["category"], c["note"]): c for c in migrated["slot"] if c["activity_id"] is None}
    for kind in ("study", "training"):
        found = general.pop((kind, ""))
        assert (found["wanted"], found["weight"], found["source"]) == (True, 15_000, "user")
        assert found["ranges"] == window_ranges(loaded, kind) and found["ranges"], kind
    night = general.pop((None, "Nuit"))
    assert (night["wanted"], night["weight"], night["ranges"]) == (False, None, night_0025())
    unavailable = [e for e in loaded["availability_exception"] if not e["available"]]
    assert {(c["id"], c["note"]) for c in general.values()} == {
        (e["id"], e["reason"]) for e in unavailable
    }
    for e in unavailable:
        (found,) = [c for c in general.values() if c["id"] == e["id"]]
        day = {"from": e["day"].isoformat(), "to": e["day"].isoformat()}
        assert (found["wanted"], found["weight"], found["category"]) == (False, None, e["kind"])
        assert found["ranges"] == [{**day, **_hours(e["start_minute"], e["end_minute"])}]
    by_activity = [c for c in migrated["slot"] if c["activity_id"] is not None]
    wished = {
        (c["activity_id"], c["source"], json.dumps(c["ranges"], sort_keys=True))
        for c in by_activity
        if c["wanted"] and c["source"] != "daylight"
    }
    expected = set()
    for a in loaded["activity"]:
        ranges: list[dict[str, Any]]
        if a["preferred_day"] is not None:
            ranges = [{"days": [a["preferred_day"].weekday()]}]
            expected.add((a["id"], "coach", json.dumps(ranges, sort_keys=True)))
        if a["preferred_start_at"] is not None:
            local = a["preferred_start_at"].astimezone(TZ)
            begins = local.hour * 60 + local.minute
            ranges = [
                {
                    "days": [local.weekday()],
                    "start": _hm(begins),
                    "end": _hm(begins + a["duration_minutes"]),
                }
            ]
            source = "coach" if a["source"] in ("coach_plan", "email", "email_llm") else "user"
            expected.add((a["id"], source, json.dumps(ranges, sort_keys=True)))
    assert wished == expected and {s for _, s, _ in expected} == {"coach", "user"}
    groups: dict[str, list[dict[str, Any]]] = {}
    for a in sorted(loaded["activity"], key=lambda a: (a["sequence_index"] or 0, a["created_at"])):
        if a["sequence_group"] and not a["sequence_group"].startswith("task:"):
            groups.setdefault(a["sequence_group"], []).append(a)
    order = {
        (c["activity_id"], tuple(r["after"] for r in c["ranges"]))
        for c in by_activity
        if not c["wanted"]
    }
    assert order == {
        (member["id"], tuple(str(m["id"]) for m in members[:k]))
        for members in groups.values()
        for k, member in enumerate(members)
        if k
    }
    assert len(order) == 4  # two weeks of three sessions of the coach
    assert all(
        c["source"] == "coach" and c["weight"] is None for c in by_activity if not c["wanted"]
    )
    daylight: dict[uuid.UUID, set[str]] = {}
    for c in by_activity:
        if c["source"] == "daylight":
            ((item,),) = [c["ranges"]]
            assert c["weight"] == 30_000 and item["from"] == item["to"]
            assert "07:00" < item["start"] < "09:00" and "16:00" < item["end"] < "17:30"
            daylight.setdefault(c["activity_id"], set()).add(item["from"])
    outdoor = [
        a
        for a in loaded["activity"]
        if (a["kind"], a["scheduling"], a["status"], a["indoor"])
        == ("training", "flexible", "active", False)
    ]
    assert daylight.keys() == {a["id"] for a in outdoor} and len(outdoor) > 3
    for a in outdoor:
        first = a["earliest_start_at"].astimezone(TZ).date()
        days = set()
        while datetime.combine(first, datetime.min.time(), tzinfo=TZ) < a["latest_end_at"]:
            days.add(first.isoformat())
            first += timedelta(days=1)
        assert daylight[a["id"]] == days, a["title"]


TRANSPORT_SETTINGS = ("transport_preferences", "temporary_preferences")


def without_transport_settings(loaded: Snapshot) -> Snapshot:
    return {
        **loaded,
        "app_setting": [r for r in loaded["app_setting"] if r["key"] not in TRANSPORT_SETTINGS],
    }


def trip_conditions_migrated(engine: Engine, loaded: Snapshot) -> None:
    """0026: as 0025 without the transport settings; the fixture's permanent preference
    (« ligne_12 », soft, line 12) is a wanted soft condition of every journey, always."""
    conditions_migrated(engine, without_transport_settings(loaded))
    (trip,) = [c for c in snapshot(engine)["slot"] if c["trips"]]
    assert setting(loaded, "transport_preferences") == {
        "value": {"ligne_12": {"line": "12", "strict": False}}
    }
    expected: tuple[Any, ...] = (True, 15_000, None, None, {"line": "12"}, [], "user", "ligne_12")
    assert (
        trip["wanted"],
        trip["weight"],
        trip["category"],
        trip["activity_id"],
        trip["criteria"],
        trip["ranges"],
        trip["source"],
        trip["note"],
    ) == expected


def one_activity_migrated(engine: Engine, loaded: Snapshot) -> None:
    """0027: every task is the activity of its id (study or task, its estimate its duration, the
    end of its deadline day, split in sessions of 30 to 90 minutes when it was splittable, done
    when archived); a recurring goal is a series of its id, its current period the occurrence
    of its id, its work logged by period; the study sessions and the placements are sessions
    of their activity (same ids); the activity of a task's session is gone, its placement a
    session of the task; ``study_preferences`` is ``session_preferences``."""
    migrated = snapshot(engine)
    assert "study_task" not in migrated
    activities = {a["id"]: a for a in migrated["activity"]}
    for task in loaded["study_task"]:
        row = activities[task["id"]]
        assert row["kind"] == ("study" if task["kind"] == "study" else "task")
        assert (row["title"], row["duration_minutes"], row["notes"], row["place_id"]) == (
            task["subject"],
            task["effort_minutes"],
            task["notes"],
            task["place_id"],
        )
        bounds = (30, 90) if task["splittable"] else (None, None)
        assert (row["session_min"], row["session_max"]) == bounds
        status = (
            "done"
            if task["archived"]
            else "to_confirm"
            if task["effort_minutes"] is None
            else "active"
        )
        assert row["status"] == status, task["subject"]
        if task["period"] is None:
            end = None if task["target_date"] is None else end_of_day(task["target_date"], TZ)
            assert (row["latest_end_at"], row["series_id"]) == (end, None)
        else:
            (series,) = [r for r in migrated["recurrence_series"] if r["id"] == task["id"]]
            assert series["template"]["per"] == task["period"] == "week"
            assert row["series_id"] == task["id"]
            assert row["latest_end_at"] == end_of_day(task["target_date"], TZ)
    owners = {t["id"] for t in loaded["study_task"]}
    sessions_of = {a["id"]: a for a in loaded["activity"] if a["task_id"] is not None}
    assert sessions_of and not sessions_of.keys() & activities.keys()
    items = migrated["plan_item"]
    assert {i["kind"] for i in items} == {"session", "travel"}
    for gone in sessions_of.values():
        (session,) = [
            i
            for i in items
            if i["kind"] == "session"
            and i["activity_id"] == gone["task_id"]
            and i["start_at"] == gone["planned_start_at"]
        ]
        assert session["locked"] == gone["locked"]
    for log in loaded["work_log"]:
        (row,) = [w for w in migrated["work_log"] if w["id"] == log["id"]]
        owner = activities[row["activity_id"]]
        assert log["task_id"] in (owner["id"], owner["series_id"]) and owner["id"] in owners | {
            a["id"] for a in migrated["activity"] if a["series_id"] in owners
        }
    goal = next(t for t in loaded["study_task"] if t["period"])
    current = sum(w["minutes"] for w in migrated["work_log"] if w["activity_id"] == goal["id"])
    assert current == goal["completed_minutes"]  # the work of its period, as before
    settings = {r["key"]: r["value"] for r in migrated["app_setting"]}
    assert "study_preferences" not in settings
    assert settings["session_preferences"] == setting(loaded, "study_preferences")


FEED = "université"
"""The name of the fixture's iCal feed."""


def translated(loaded: Snapshot, location: str | None) -> str | None:
    """The place a location text of the loaded state names, as 0028 translates it
    (``PlaceDirectory.resolve``: id, name or alias, rooms of one place)."""
    places = [
        Place(p["id"], p["name"], Coordinates(p["latitude"], p["longitude"]))
        for p in loaded["place"]
    ]
    aliases = {a["alias"]: a["place_id"] for a in loaded["place_alias"]}
    found = PlaceDirectory(places, aliases).resolve(location)
    return None if found is None else found.id


def classes_migrated(engine: Engine, loaded: Snapshot) -> None:
    """0028: every class is the activity of its id (personal, fixed at its times, its summary
    the title, its location translated by the aliases into its place, ``source_ref``
    feed|UID|RECURRENCE-ID, cancelled when it
    disappeared, its lateness tolerated from the user's answer or its title); the attendance,
    the sync runs, the reminder, the anchors, summaries, proposals and notification keys
    follow; the exceptions of a series are their occurrences' state."""
    migrated = snapshot(engine)
    assert not {"fixed_event", "calendar_source", "recurrence_exception"} & migrated.keys()
    activities = {a["id"]: a for a in migrated["activity"]}
    answers = setting(loaded, "exam_answers")["value"]
    words = {"Examen Analyse": False, "Test de laboratoire": None}
    for event in loaded["fixed_event"]:
        row = activities[event["id"]]
        assert (row["kind"], row["scheduling"], row["source"]) == ("class", "fixed", "ical")
        assert row["title"] == event["summary"] and "location" not in row
        assert row["place_id"] == translated(loaded, event["location"])
        assert (row["earliest_start_at"], row["latest_end_at"]) == (
            event["start_at"],
            event["end_at"],
        )
        assert row["source_ref"] == f"{FEED}|{event['uid']}|{event['recurrence_id'] or ''}"
        assert row["status"] == ("active" if event["deleted_at"] is None else "cancelled")
        assert row["created_at"] == event["first_seen_at"]
        answered = event["uid"] in answers
        assert row["user_modified"] == answered
        late = not answers[event["uid"]] if answered else words.get(event["summary"], True)
        assert row["late_allowed"] is late, event["summary"]
    assert "exam_answers" not in {r["key"] for r in migrated["app_setting"]}
    attendance = setting(loaded, "class_attendance")["value"]
    assert {f"event:{r['activity_id']}" for r in migrated["class_attendance"]} == set(attendance)
    assert {r["source"] for r in migrated["sync_run"]} == {FEED}
    assert [{k: v for k, v in r.items() if k != "source"} for r in migrated["sync_run"]] == [
        {k: v for k, v in r.items() if k != "source_id"} for r in loaded["sync_run"]
    ]
    classes = {str(e["id"]) for e in loaded["fixed_event"]}
    reminders = [r for r in migrated["reminder"] if r["target_id"] in classes]
    assert reminders and {r["target_type"] for r in reminders} == {"activity"}
    anchors = {i["anchor"] for i in migrated["plan_item"] if i["kind"] == "travel"}
    assert f"to:{ANALYSE.replace('event:', 'activity:')}" in anchors
    text_of = json.dumps(
        [
            migrated["plan_item"],
            migrated["schedule_version"],
            migrated["proposal"],
            migrated["notification"],
        ],
        default=str,
    )
    assert not re.findall(r"\bevent:([0-9a-f-]{36})", text_of)
    assert ANALYSE.replace("event:", "activity:") in text_of
    exceptions = {(e["series_id"], e["occurrence_key"]): e for e in loaded["recurrence_exception"]}
    for (series, key), exception in exceptions.items():
        (row,) = [
            a
            for a in migrated["activity"]
            if a["series_id"] == series and a["occurrence_key"] == key
        ]
        if exception["cancelled"]:
            assert row["status"] == "cancelled"
        else:
            assert row["user_modified"] and row["status"] == "active"


def travel_fields_migrated(engine: Engine, loaded: Snapshot) -> None:
    """0029: a remote activity goes neither there nor back by a journey, the others both ways,
    none from a departure place; no ``remote`` is left in the templates and proposals."""
    migrated = snapshot(engine)
    rows = migrated["activity"]
    assert all(a["travel_to"] == a["travel_back"] and a["depart_place_id"] is None for a in rows)
    remote = {a["id"] for a in loaded["activity"] if a["remote"]}
    assert remote and remote <= {a["id"] for a in rows if not a["travel_to"]}
    stored = json.dumps([migrated["recurrence_series"], migrated["proposal"]], default=str)
    assert '"remote"' not in stored


def received_added(engine: Engine, loaded: Snapshot) -> None:
    """0030: the version an element received before is not known (compared once with its
    columns, ``domain.ops.upsert_from_source``)."""
    assert all(a["received"] is None for a in snapshot(engine)["activity"])


MAIL_PROPOSALS = ("coach_plan", "training_import")


def without_mail_import(loaded: Snapshot) -> Snapshot:
    """The loaded state without the e-mail import of Tempo: its pending proposals obsolete and
    the questions waiting for one resolved, at the upgrade (``AnyInstant``); its job and the
    messages it had read gone."""
    return {
        **loaded,
        "proposal": [
            {**p, "status": "obsolete", "decided_at": AnyInstant()}
            if p["kind"] in MAIL_PROPOSALS and p["status"] == "pending"
            else p
            for p in loaded["proposal"]
        ],
        "notification": [
            {**n, "resolved_at": AnyInstant()}
            if n["dedupe_key"].startswith("proposal:") and n["resolved_at"] is None
            else n
            for n in loaded["notification"]
        ],
        "job_run": [j for j in loaded["job_run"] if j["name"] != "training_mail"],
        "app_setting": [s for s in loaded["app_setting"] if s["key"] != "training_mail_seen"],
    }


def mail_import_retired(engine: Engine, loaded: Snapshot) -> None:
    """0031: the pending proposals of the e-mail import are obsolete and the questions waiting
    for one resolved; its job and the messages it had read are gone (the fixture holds each)."""
    pending = {
        p["id"]
        for p in loaded["proposal"]
        if p["kind"] in MAIL_PROPOSALS and p["status"] == "pending"
    }
    assert {p["kind"] for p in loaded["proposal"] if p["id"] in pending} == set(MAIL_PROPOSALS)
    migrated = snapshot(engine)
    statuses = {p["id"]: (p["status"], p["decided_at"]) for p in migrated["proposal"]}
    assert all(statuses[i][0] == "obsolete" and statuses[i][1] for i in pending)
    waiting = [n for n in loaded["notification"] if n["dedupe_key"].startswith("proposal:")]
    assert any(n["resolved_at"] is None for n in waiting)
    resolved = {n["id"]: n["resolved_at"] for n in migrated["notification"]}
    assert all(resolved[n["id"]] is not None for n in waiting)
    assert "training_mail" in {j["name"] for j in loaded["job_run"]}
    assert "training_mail" not in {j["name"] for j in migrated["job_run"]}
    assert "training_mail_seen" in {r["key"] for r in loaded["app_setting"]}
    assert "training_mail_seen" not in {r["key"] for r in migrated["app_setting"]}


def access_minutes_unbounded(engine: Engine, loaded: Snapshot) -> None:
    """0032: an access duration has no upper bound any more (accepted above 240 min, in a
    transaction rolled back)."""
    with engine.connect() as conn:
        for table in ("place", "temporary_access"):
            changed = conn.execute(
                text(f"UPDATE {table} SET access_minutes = 300 WHERE access_minutes IS NOT NULL")  # noqa: S608 - constant
            )
            assert changed.rowcount, table
        conn.rollback()


Building = tuple[str, str, float, float, tuple[str, ...]]


def umons_buildings(engine: Engine) -> list[Building]:
    """The buildings migration 0033 loads (identifier, name, latitude, longitude, codes), read
    from the migration itself."""
    url = engine.url.render_as_string(hide_password=False)
    revision = ScriptDirectory.from_config(alembic_config(url)).get_revision("0033")
    assert revision is not None
    return list(revision.module.BUILDINGS)


def as_added(building: Building) -> dict[str, Any]:
    """The row of a building place as 0033 adds it."""
    place_id, name, latitude, longitude, _ = building
    return {
        "id": place_id,
        "name": name,
        "latitude": latitude,
        "longitude": longitude,
        "access_place_id": None,
        "access_minutes": None,
        "motis_stop_id": None,
    }


def umons_buildings_added(engine: Engine, loaded: Snapshot) -> None:
    """0033: no loaded place names a UMONS building, so each is added with its codes as aliases
    (case folded); the loaded places and aliases are untouched (none names a room)."""
    buildings = umons_buildings(engine)
    migrated = snapshot(engine)
    assert {p["id"]: p for p in migrated["place"]} == {
        **{p["id"]: p for p in loaded["place"]},
        **{b[0]: as_added(b) for b in buildings},
    }
    assert {a["alias"]: a["place_id"] for a in migrated["place_alias"]} == {
        **{a["alias"]: a["place_id"] for a in loaded["place_alias"]},
        **{code.casefold(): b[0] for b in buildings for code in b[4]},
    }


def access_points_merged(engine: Engine, loaded: Snapshot) -> None:
    """0034: every access point is a row of ``place_access``, the permanent ones of the loaded
    places without dates, the temporary ones (0013) with theirs; ``place`` has no access column
    left and ``temporary_access`` is gone."""
    migrated = snapshot(engine)
    assert "temporary_access" not in migrated
    assert not {"access_place_id", "access_minutes"} & migrated["place"][0].keys()
    permanent = [
        (p["id"], p["access_place_id"], p["access_minutes"], None, None)
        for p in loaded["place"]
        if p["access_place_id"] is not None
    ]
    dated = [
        (
            a["place_id"],
            a["access_place_id"],
            a["access_minutes"],
            parsed(a["start"]),
            parsed(a["end"]),
        )
        for a in setting(loaded, "access_overrides")["value"]
    ]
    assert permanent and dated
    assert Counter(
        (r["place_id"], r["access_place_id"], r["access_minutes"], r["start_at"], r["end_at"])
        for r in migrated["place_access"]
    ) == Counter(permanent + dated)


def base_locations_migrated(engine: Engine, loaded: Snapshot) -> None:
    """0035: the alternation of the loaded state (two residences, weekly from 23/10, no time of
    every change) becomes one row per residence, a week every two from its turn; the setting
    and the times stated for one date (dropped, answers 4 and 11 of the user) are gone."""
    alternation = setting(loaded, "residence_alternation")["value"]
    assert alternation["switch_at"] is None and setting(loaded, "residence_switches")["value"]
    migrated = snapshot(engine)
    first, period = date.fromisoformat(alternation["first_day"]), alternation["period_days"]
    count = len(alternation["residences"])
    assert [
        (r["place_id"], r["start_day"], r["length_days"], r["every_days"])
        for r in sorted(migrated["base_location"], key=lambda r: r["start_day"])
    ] == [
        (place, first + timedelta(days=i * period), period, count * period)
        for i, place in enumerate(alternation["residences"])
    ]
    keys = {r["key"] for r in migrated["app_setting"]}
    assert not keys & {"residence_alternation", "residence_switches", "residence_switch_at"}


def planned_location_ways_added(engine: Engine, loaded: Snapshot) -> None:
    """0036: every planned location goes there and back (the defaults, the behaviour so far);
    the setting ``home_place_id`` is gone (none in the loaded state)."""
    migrated = snapshot(engine)
    assert migrated["planned_location"]
    assert all(r["travel_to"] and r["travel_back"] for r in migrated["planned_location"])
    assert "home_place_id" not in {r["key"] for r in migrated["app_setting"]}


def study_sessions_widened(engine: Engine, loaded: Snapshot) -> None:
    """0037: no study or task activity nor series template is left at the former default
    sessions, 30 to 90 minutes."""
    migrated = snapshot(engine)
    split = ("study", "task")
    bounds = [
        (r["session_min"], r["session_max"]) for r in migrated["activity"] if r["kind"] in split
    ] + [
        (t.get("session_min"), t.get("session_max"))
        for t in (r["template"] for r in migrated["recurrence_series"])
        if t.get("kind") in split
    ]
    assert bounds and (30, 90) not in bounds


UPGRADE_CHECKS: dict[str, Callable[[Engine, Snapshot], None]] = {
    "0013": dated_data_typed,
    "0014": plan_published,
    "0015": travel_profile_table,
    "0016": request_columns,
    "0017": request_steps,
    "0018": rest_days_dropped,
    "0019": planner_proposals_obsolete,
    "0020": preferred_length_dropped,
    "0021": priority_dropped,
    "0022": late_allowed_added,
    "0023": outage_statuses_replaced,
    "0024": training_preferences_dropped,
    "0025": conditions_migrated,
    "0026": trip_conditions_migrated,
    "0027": one_activity_migrated,
    "0028": classes_migrated,
    "0029": travel_fields_migrated,
    "0030": received_added,
    "0031": mail_import_retired,
    "0032": access_minutes_unbounded,
    "0033": umons_buildings_added,
    "0034": access_points_merged,
    "0035": base_locations_migrated,
    "0036": planned_location_ways_added,
    "0037": study_sessions_widened,
}
"""Revision -> checks of the data once that revision is applied, from the state loaded at 0012."""


# --- how the application reads the migrated state (through the habitual operations) -------------


def read(session: Session, name: str, **arguments: Any) -> dict[str, Any]:
    outcome = run_operation(
        OpContext(session=session, now=NOW, tz=TZ, actor="test", routing=None), name, arguments
    )
    assert outcome["ok"], (name, outcome)
    result: dict[str, Any] = outcome["result"]
    return result


def instant(value: datetime | None) -> datetime:
    assert value is not None
    return value


def expected_schedule_ids(stored: Snapshot, start: datetime, end: datetime) -> set[str]:
    """Items ``get_schedule`` must show in ``[start, end)``, derived from the rows at the head:
    every session but a cancelled one or one of a cancelled activity (past ones included, by
    its row), the fixed activities (classes included) and journeys."""
    items = stored["plan_item"]
    acts = {a["id"]: a for a in stored["activity"]}
    ids = {
        f"block:{i['id']}"
        for i in items
        if i["kind"] == "session"
        and i["state"] != "cancelled"
        and acts[i["activity_id"]]["status"] != "cancelled"
        and i["end_at"] > start
        and i["start_at"] < end
    }
    ids |= {
        f"travel:{i['id']}"
        for i in items
        if i["kind"] == "travel" and i["end_at"] > max(start, i["start_at"]) and i["start_at"] < end
    }
    for a in stored["activity"]:
        if a["scheduling"] != "fixed" or a["status"] not in ("active", "done", "partial"):
            continue
        if a["latest_end_at"] > start and a["earliest_start_at"] < end:
            ids.add(f"activity:{a['id']}")
    return ids


def head_reads(engine: Engine, loaded: Snapshot) -> None:
    """The application reads the state migrated to the head: nothing raises and the loaded
    rows come back through their identifiers."""
    first, last = datetime(2026, 10, 19, tzinfo=TZ), datetime(2026, 12, 20, tzinfo=TZ)
    stored = snapshot(engine)
    with Session(engine) as session:
        for name in (
            "get_context",
            "get_summary",
            "get_rules",
            "list_places",
            "list_reminders",
            "explain_plan",
            "get_sources_status",
            "get_residence_schedule",
        ):
            read(session, name)
        # From 0027 the tasks are activities of their id (a goal's occurrences too); the
        # activity of a task's session is gone.
        history = {"include_inactive": True, "start": "2000-01-01T00:00+00:00"}  # all of it
        activities = read(session, "list_activities", **history)["activities"]
        tasks = {t["id"] for t in loaded["study_task"]}
        occurrences = {a["id"] for a in stored["activity"] if a["series_id"] in tasks}
        assert {a["id"] for a in activities} == {
            str(a)
            for a in {a["id"] for a in loaded["activity"] if a["task_id"] is None}
            | tasks
            | occurrences
        }
        work = {
            a["id"]
            for a in read(session, "list_activities")["activities"]
            if a["kind"] in ("study", "task")
        }
        archived = {str(t["id"]) for t in loaded["study_task"] if t["archived"]}
        assert {str(t) for t in tasks} - archived <= work and not archived & work
        for start, end in (
            (first, datetime(2026, 11, 20, tzinfo=TZ)),
            (datetime(2026, 12, 1, tzinfo=TZ), last),
        ):
            items = read(session, "get_schedule", start=start.isoformat(), end=end.isoformat())[
                "items"
            ]
            assert {i["id"] for i in items} == expected_schedule_ids(stored, start, end)
        listed: dict[str, set[str]] = {}
        for status in ("pending", "approved", "rejected", "obsolete"):
            proposals = read(session, "list_proposals", status=status)["proposals"]
            listed[status] = {p["id"] for p in proposals}
        for status in ("approved", "rejected", "obsolete"):
            assert listed[status] == {
                str(p["id"])
                for p in loaded["proposal"]
                if p["status"] == status and p["kind"] != "conversation_draft"
            }, status
        pending = {
            str(p["id"])
            for p in loaded["proposal"]
            if p["status"] == "pending"
            and p["kind"] != "conversation_draft"
            and (
                p["kind"] != "plan_changes"
                or datetime.fromisoformat(p["details"]["expires_at"]) > NOW
            )
        }
        assert listed["pending"] == pending and pending
        # the conversation's own pending requests (draft and compound change of one thread)
        owner = next(p["details"] for p in loaded["proposal"] if p["kind"] == "conversation_draft")
        context = OpContext(
            session=session,
            now=NOW,
            tz=TZ,
            actor="test",
            routing=None,
            user_id=owner["user_id"],
            conversation_id=owner["conversation_id"],
        )
        thread = {str(row.id) for row in active_requests(context)}
        assert thread == {
            str(p["id"])
            for p in loaded["proposal"]
            if p["kind"] in ("conversation_draft", "plan_changes")
            and p["status"] == "pending"
            and p["details"]["user_id"] == owner["user_id"]
            and p["details"]["conversation_id"] == owner["conversation_id"]
            and datetime.fromisoformat(p["details"]["expires_at"]).astimezone(UTC) > NOW
        }
        assert thread
        notifications = read(session, "list_notifications", unread_only=False, limit=100)
        assert notifications["notifications"]


def dated_data_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0013 the dated data comes from typed rows: the operations return the JSON entries
    as they were and the planner sees the waiting request. From 0019 the refusal of the day is
    history only: the refused activity is placed again."""
    head_reads(engine, loaded)
    with Session(engine) as session:
        for name in ("get_context", "get_rules"):
            found = read(session, name)
            assert found["planned_locations"] == setting(loaded, "stays")["value"], name
            assert found["temporary_access"] == setting(loaded, "access_overrides")["value"], name
        items = read(session, "get_schedule", start="2026-12-08T00:00", end="2026-12-20T00:00")
        shown = {i["id"]: i["attendance"] for i in items["items"] if "attendance" in i}
        stated = setting(loaded, "class_attendance")["value"]
        assert shown.keys() == stated.keys()
        for ref, attendance in stated.items():
            assert {k: parsed(v) if k != "absent" else v for k, v in shown[ref].items()} == {
                k: parsed(v) if k != "absent" else v for k, v in attendance.items()
            }, ref
        request = replan_request(session)
        assert (
            request is not None and request.hex == setting(loaded, "replan_requested")["revision"]
        )
        assert replan_due(session, NOW, TZ) == "requested"
        (refused,) = setting(loaded, "declined_today")["value"]
        activity = refused.removeprefix("activity:")
        window = next(a for a in loaded["activity"] if str(a["id"]) == activity)
        assert window["status"] == "active" and window["latest_end_at"] > NOW  # still placeable
        requested = {a.activity_id for a in build_input(session, NOW, TZ).data.activities}
        assert activity in requested  # a refusal concerns only its proposal


def plan_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0014 the plan is read from ``plan_item``: past sessions of superseded versions are
    shown, journeys by their row, and the planner reads the stored sessions and placements."""
    dated_data_reads(engine, loaded)
    stored = snapshot(engine)
    with Session(engine) as session:
        items = read(session, "get_schedule", start="2026-10-19T00:00", end="2026-12-08T00:00")
        shown = {i["id"] for i in items["items"] if i["type"] == "study"}
        active = active_version_of(loaded)["id"]
        study = {a["id"] for a in stored["activity"] if a["kind"] == "study"}
        history = {
            f"block:{i['id']}"
            for i in stored["plan_item"]
            if i["kind"] == "session"
            and i["activity_id"] in study
            and i["version_id"] not in (active, None)
            and i["state"] != "cancelled"
            and i["end_at"] <= datetime(2026, 12, 8, tzinfo=TZ)
        }
        assert history and history <= shown  # past sessions of replaced versions stay visible
        pending = [p for p in loaded["proposal"] if p["status"] == "pending"]
        assert any(p["input_revision"] for p in pending)
        for proposal in pending:  # their inputs read the same: none becomes obsolete
            details = proposal["details"]
            revision = proposal_revision(session, proposal["kind"], details)
            assert revision == revision_at_0012(loaded, details)
        trips = read(session, "explain_plan")["active_plan"]["journeys_with_problems"]
        published = active_version_of(loaded)["summary"]["travel"]
        assert sorted(t["status"] for t in trips) == sorted(
            t["status"] for t in published if t["status"] != "routed"
        )
        data = build_input(session, NOW, TZ).data
        acts = {a["id"]: a for a in stored["activity"]}
        kept = {
            i["id"]
            for i in stored["plan_item"]
            if i["kind"] == "session"
            and i["state"] == "planned"
            and i["end_at"] > NOW
            and (i["locked"] or i["start_at"] <= NOW)
        }
        assert {k.ref for k in data.kept} == {
            f"block:{i}"
            for i in kept
            if acts[items_by_id(stored)[i]["activity_id"]]["session_min"] is not None
            and acts[items_by_id(stored)[i]["activity_id"]]["place_id"] is None
        }
        requests = {r.activity_id for r in data.activities}
        assert {r.activity_id: set(r.previous) for r in data.activities if r.previous} == {
            a: spans
            for a in requests
            if (
                spans := {
                    Interval(i["start_at"], i["end_at"])
                    for i in stored["plan_item"]
                    if i["kind"] == "session"
                    and str(i["activity_id"]) == a
                    and i["state"] == "planned"
                    and i["id"] not in kept
                }
            )
        }


def items_by_id(stored: Snapshot) -> dict[uuid.UUID, dict[str, Any]]:
    return {i["id"]: i for i in stored["plan_item"]}


def revision_at_0012(loaded: Snapshot, details: dict[str, Any]) -> str | None:
    """``proposal_revision`` as revision 0012 computed it (``study_block``, ``planned_start_at``,
    the re-plan request in its setting)."""
    if "plan_changes" in details:
        request = setting(loaded, "replan_requested")["revision"]
        return digest(f"{active_version_of(loaded)['id']}|{request}")
    parts: list[str] = []
    if "block_id" in details:
        block = next(
            (b for b in loaded["study_block"] if str(b["id"]) == details["block_id"]), None
        )
        parts.append(
            "-"
            if block is None
            else f"{block['start_at']}|{block['end_at']}|{block['locked']}|{block['state']}"
        )
    if "activity_id" in details:
        act = next((a for a in loaded["activity"] if str(a["id"]) == details["activity_id"]), None)
        parts.append(
            "-"
            if act is None
            else f"{act['status']}|{act['locked']}|{act['earliest_start_at']}|"
            f"{act['latest_end_at']}|{act['duration_minutes']}|"
            f"{act['planned_start_at'] if act['locked'] else ''}"
        )
    return digest("#".join(parts)) if parts else None


def profiles_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0015 the worker builds travel profiles from the migrated places, residences, planned
    locations, classes, activities and temporary access points, and the planner reads them."""
    plan_reads(engine, loaded)
    sessions = sessionmaker(engine, expire_on_commit=False)
    served = ServedTimetable("migrated", NOW.date() + timedelta(days=60))
    found = travel_profile_job(sessions, Network(), lambda: served, NOW, TZ, budget=600)
    assert found["built"] and not found["missing"]
    with sessions() as session:
        row = session.scalars(select(TravelProfileRow)).first()
        assert row is not None
        places = place_directory(session)
        origin, destination = places.get(row.origin_place_id), places.get(row.destination_place_id)
        assert origin is not None and destination is not None
        routing = access_routing(session, Network())
        assert (
            reader(session, row.service_date, row.service_date, TZ)(
                routing, origin, destination, row.service_date
            )
            is not None
        )


def listed_at_0015(
    loaded: Snapshot, status: str, user: str, thread: str, now: datetime
) -> dict[str, dict[str, Any]]:
    """``list_proposals`` as revision 0015 answered the assistant of ``user`` in ``thread``:
    details by id (a compound change of its owner, in its thread or without thread, pending
    until its expiry; never a draft; owner and thread not shown)."""
    found = {}
    for p in loaded["proposal"]:
        details = p["details"]
        if p["status"] != status or p["kind"] == "conversation_draft":
            continue
        if p["kind"] == "plan_changes" and (
            details["user_id"] != user
            or details.get("conversation_id") not in (None, thread)
            or (status == "pending" and instant(parsed(details["expires_at"])) <= now)
        ):
            continue
        found[str(p["id"])] = {
            k: v for k, v in details.items() if k not in ("user_id", "conversation_id")
        }
    return found


def request_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0016 the owner, thread and expiry are read from their columns: the assistant of an
    owner, in its thread or another, and of another user lists what revision 0015 listed, with
    the same details (the expiry as stored; ``remote`` as 0029 writes it), before and after the
    expiry of the pending compound change."""
    profiles_reads(engine, loaded)
    owner = next(p["details"] for p in loaded["proposal"] if p["kind"] == "plan_changes")
    user, thread = owner["user_id"], owner["conversation_id"]
    compound = {str(p["id"]) for p in loaded["proposal"] if p["kind"] == "plan_changes"}
    kinds = {str(p["id"]): p["kind"] for p in loaded["proposal"]}
    before_expiry = datetime(2026, 12, 8, 7, 30, tzinfo=TZ)
    assert compound & listed_at_0015(loaded, "pending", user, thread, before_expiry).keys()
    assert not compound & listed_at_0015(loaded, "pending", user, thread, NOW).keys()
    with Session(engine) as session:
        for who, where in ((user, thread), (user, "autre fil"), ("autre", thread)):
            for now in (before_expiry, NOW):
                ctx = OpContext(
                    session=session,
                    now=now,
                    tz=TZ,
                    actor="test",
                    routing=None,
                    user_id=who,
                    conversation_id=where,
                )
                for status in ("pending", "approved", "rejected", "obsolete"):
                    outcome = run_operation(ctx, "list_proposals", {"status": status})
                    assert outcome["ok"], outcome
                    found = {p["id"]: p["details"] for p in outcome["result"]["proposals"]}
                    expected = {
                        identifier: travel_at_0029(steps_at_0017(kinds[identifier], details))
                        for identifier, details in listed_at_0015(
                            loaded, status, who, where, now
                        ).items()
                    }
                    assert found == expected, (who, where, now, status)


def steps_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0017 the conversation reads a migrated draft of its thread with its steps (no
    identifier yet: its first run creates them) and its default re-plan."""
    request_reads(engine, loaded)
    owner = next(p for p in loaded["proposal"] if p["kind"] == "plan_changes")["details"]
    waiting = {
        str(identifier): travel_at_0029(steps_at_0017(p["kind"], p["details"]))
        for identifier, p in proposals_at_0016(loaded).items()
        if p["kind"] == "conversation_draft" and p["status"] == "pending" and p["expires_at"] > NOW
    }
    assert waiting
    with Session(engine) as session:
        ctx = OpContext(
            session=session,
            now=NOW,
            tz=TZ,
            actor="test",
            routing=None,
            user_id=owner["user_id"],
            conversation_id=owner["conversation_id"],
        )
        found = {str(row.id): row.details for row in active_requests(ctx)}
    assert found == waiting


def series_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0018 a series whose template held ``rest_days`` changes time as a whole: its
    template, copied into the new series, holds only fields the application knows."""
    steps_reads(engine, loaded)
    series = next(s for s in loaded["recurrence_series"] if s["template"]["title"] == "Yoga")
    assert "rest_days" in series["template"]
    first = min(
        (a for a in loaded["activity"] if a["series_id"] == series["id"]),
        key=lambda a: a["earliest_start_at"],
    )
    later = first["earliest_start_at"].astimezone(TZ) + timedelta(hours=1)
    with Session(engine) as session:
        moved = read(
            session,
            "update_event",
            activity_id=str(first["id"]),
            scope="series",
            start=later.isoformat(),
        )
        new = session.get(RecurrenceSeriesRow, uuid.UUID(moved["series_id"]))
        assert new is not None
        assert new.template == travel_at_0029(
            {k: v for k, v in series["template"].items() if k != "rest_days"}
        )


def planner_proposals_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0019 the pending moves and unlocks of the planner are listed as obsolete."""
    series_reads(engine, without_planner_proposals(loaded))


def priority_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0021 the series templates hold no ``priority``."""
    planner_proposals_reads(engine, without_priority(loaded))


def late_allowed_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0022 every activity has « retard toléré »."""
    priority_reads(engine, with_late_allowed(loaded))


def outage_statuses_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0023 the journey kept 'stale' is read 'routed'."""
    late_allowed_reads(engine, without_outage_statuses(loaded))


def conditions_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0025 the conditions are read by ``get_rules`` (those in force or to come) and the
    planner: the order of the coach's week as explicit pairs, the night and the study
    preferences."""
    outage_statuses_reads(engine, loaded)
    stored = snapshot(engine)["slot"]
    with Session(engine) as session:
        listed = {c["id"] for c in read(session, "get_rules")["conditions"]}
        general = {str(c["id"]) for c in stored if c["activity_id"] is None}
        past = {str(e["id"]) for e in loaded["availability_exception"] if not e["available"]}
        assert listed & general == general - past and past
        loaded_input = build_input(session, NOW, TZ)
        requests = {a.activity_id: a for a in loaded_input.data.activities}
        last = next(  # the last session of a coach's week, still to place
            a for a in loaded["activity"] if a["sequence_index"] == 2 and str(a["id"]) in requests
        )
        before = sorted(
            str(a["id"])
            for a in loaded["activity"]
            if a["sequence_group"] == last["sequence_group"] and a["sequence_index"] < 2
        )
        assert sorted(requests[str(last["id"])].after) == before
        assert requests[str(last["id"])].conditions  # its day and its daylight
        assert any(r.conditions for r in requests.values() if r.work)  # the study windows


def trip_conditions_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0026 ``get_rules`` lists the trip condition and the planner reads it."""
    conditions_reads(engine, loaded)
    (trip,) = [c for c in snapshot(engine)["slot"] if c["trips"]]
    with Session(engine) as session:
        listed = read(session, "get_rules")["conditions"]
        assert [c["criteria"] for c in listed if c["trips"]] == [{"line": "12"}]
        (read_back,) = build_input(session, NOW, TZ).data.trips.conditions
        assert (read_back.id, read_back.weight, read_back.note) == (
            str(trip["id"]),
            15_000,
            "ligne_12",
        )


def with_class_activities(loaded: Snapshot) -> Snapshot:
    """The loaded state as the head refers to it: from 0028 a class is its activity, every
    ``event:<id>`` of a class reads ``activity:<id>``."""
    classes = {str(e["id"]) for e in loaded["fixed_event"]}
    pattern = re.compile(r"\bevent:([0-9a-f-]{36})")

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return pattern.sub(lambda m: f"activity:{m[1]}" if m[1] in classes else m[0], value)
        if isinstance(value, dict):
            return {walk(k): walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return {table: rows if table == "fixed_event" else walk(rows) for table, rows in loaded.items()}


def classes_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0028 the classes are activities: the references read ``activity:<id>``."""
    trip_conditions_reads(engine, with_class_activities(loaded))


def mail_import_reads(engine: Engine, loaded: Snapshot) -> None:
    """From 0031 the pending proposals of the e-mail import are listed as obsolete."""
    classes_reads(engine, without_mail_import(loaded))


HEAD_READS: Callable[[Engine, Snapshot], None] = mail_import_reads
"""Replace the function (or wrap it) when a step changes what the operations return."""


def without_dead_copies(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0014 gives back, every difference with the loaded state listed:

    - ``study_block``: the copies no reader showed (rows of a version superseded before they
      began, duplicates) are gone; a row of a replaced version that was still ``planned`` comes
      back ``missed``; every other row is identical;
    - ``activity.planned_start_at``: a start left on a fixed activity or on one without
      duration is gone (never read);
    - ``schedule_version.summary``: ``flexible_slots`` is gone (a copy of the placements, which
      the former code recomputes when absent), so are the journeys of the superseded versions
      and the routed journeys of the rejected ones; the journeys of the active version come
      back by start (their calendar UID ``travel:<version>:<rank>`` follows that order; their
      anchor and row identifier do not exist at 0012), their instants written in UTC (the
      same instants);
    - every other table (notification keys included) is identical.

    Read at the head through what 0027 gives back: the sessions of the split work without
    journeys are its study rows, those of the other activities their placements."""
    kinds = {a["id"]: a for a in head["activity"]}

    def study(item: dict[str, Any]) -> bool:
        owner = kinds[item["activity_id"]]
        return (
            owner["kind"] in ("study", "task")
            and owner["session_min"] is not None
            and (owner["place_id"] is None or not (owner["travel_to"] or owner["travel_back"]))
        )

    sessions = [i for i in head["plan_item"] if i["kind"] == "session"]
    kept = {i["id"] for i in sessions if study(i)}
    placed = {
        i["activity_id"]
        for i in sessions
        if kinds[i["activity_id"]]["kind"] not in ("study", "task")
    }
    expected = dict(loaded)
    expected["study_block"] = [
        {**b, "state": carried_state(b, is_current(loaded, b))}
        for b in loaded["study_block"]
        if b["id"] in kept
    ]
    expected["activity"] = [
        a if a["id"] in placed else {**a, "planned_start_at": None} for a in loaded["activity"]
    ]
    versions = []
    for version in loaded["schedule_version"]:
        summary = {
            k: v for k, v in version["summary"].items() if k not in ("travel", "flexible_slots")
        }
        if version["state"] == "active":
            summary["travel"] = sorted(
                (
                    {**t, "start": utc_text(t["start"]), "end": utc_text(t["end"])}
                    for t in version["summary"]["travel"]
                ),
                key=lambda t: (t["start"], t["end"]),
            )
        elif version["state"] == "rejected" and "travel" in version["summary"]:
            summary["travel"] = summary_at_head(version)["journeys_with_problems"]
        versions.append({**version, "summary": summary})
    expected["schedule_version"] = versions
    return expected


def utc_text(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(UTC).isoformat()


class AnyInstant:
    """Equal to any instant: the moment a downgrade decides a request."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, datetime)

    __hash__ = None  # type: ignore[assignment]


def without_pending_requests(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0017 gives back: as from 0014, except that a conversational
    request still pending is obsolete (the former code would not replay its identifiers),
    decided at the downgrade."""
    expected = without_dead_copies(loaded, head)
    expected["proposal"] = [
        {**p, "status": "obsolete", "decided_at": AnyInstant()}
        if p["kind"] in CONVERSATIONAL and p["status"] == "pending"
        else p
        for p in expected["proposal"]
    ]
    return expected


def back_without_rest_days(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0018 gives back: as from 0017, except that every activity has
    ``rest_days`` 0 (the values do not come back) and the series templates and occurrence
    overrides stay without the key (the former code reads them with a default)."""
    expected = without_rest_days(without_pending_requests(loaded, head))
    expected["activity"] = [{**a, "rest_days": 0} for a in expected["activity"]]
    return expected


def back_without_planner_proposals(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0019 gives back: as from 0018, except that the pending moves and
    unlocks of the planner stay obsolete."""
    return back_without_rest_days(without_planner_proposals(loaded), head)


def back_without_priority(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0021 gives back: as from 0019, except that every task has the
    deadline kind ``soft`` and every task and activity the priority 2 (the values do not come
    back), and the series templates and occurrence overrides stay without ``priority`` (the
    former code reads it with a default)."""
    expected = back_without_planner_proposals(without_priority(loaded), head)
    expected["study_task"] = [
        {**t, "target_kind": "soft", "priority": 2} for t in expected["study_task"]
    ]
    expected["activity"] = [{**a, "priority": 2} for a in expected["activity"]]
    return expected


def back_without_outage_statuses(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0023 gives back: as from 0021, except that the journey kept
    'stale' comes back 'routed' (the former statuses do not come back)."""
    return back_without_priority(without_outage_statuses(loaded), head)


def downgraded_id(condition: uuid.UUID, rank: int) -> uuid.UUID:
    """The id 0025's downgrade gives the ``rank``-th row a condition gives back."""
    return uuid.UUID(hashlib.md5(f"{condition}:{rank}".encode()).hexdigest())  # noqa: S324


def back_without_conditions(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0025 gives back: as from 0023, except that
    - the windows come back with ids made from their condition's (``downgraded_id``), and so
      does the extra time to come, without its reason (ranges carry no reason; the past one
      is dropped at the upgrade);
    - the unavailability, the coach's days, the preferred starts and the coach's order come
      back as they were (the order's group named after the coach's week); the sessions of a
      task lose their ``sequence_index`` (their order is not a condition);
    - the activity hours do not come back while temporary hours remain to come (the night
      is cut into periods), else they come back reduced by the training windows; the
      temporary activity hours never do."""
    expected = back_without_outage_statuses(loaded, head)
    conditions = {(c["category"], c["note"]): c for c in head["slot"] if c["activity_id"] is None}
    for kind, table in (("study", "availability_window"), ("training", "category_window")):
        cid = conditions[(kind, "")]["id"]
        rows = [{k: v for k, v in w.items() if k != "id"} for w in loaded[table]]
        ranked = sorted(rows, key=lambda w: (w["weekday"], w["start_minute"], w["end_minute"]))
        expected[table] = sorted(
            (
                {**w, "id": downgraded_id(cid, rank * 7 + w["weekday"])}
                for rank, w in enumerate(ranked)
            ),
            key=lambda w: str(w["id"]),
        )
    study = conditions[("study", "")]
    extra = sorted(
        (e for e in loaded["availability_exception"] if e["available"] and e["day"] >= TODAY),
        key=lambda e: (e["day"], e["start_minute"], str(e["id"])),
    )
    windows = len(loaded["availability_window"])
    assert all(e["kind"] == "study" for e in extra)
    expected["availability_exception"] = sorted(
        [e for e in loaded["availability_exception"] if not e["available"]]
        + [
            {**e, "id": downgraded_id(study["id"], (windows + n) * 1000), "reason": ""}
            for n, e in enumerate(extra)
        ],
        key=lambda e: str(e["id"]),
    )
    expected["activity"] = [
        {**a, "sequence_index": None}
        if a["sequence_group"] is None and a["sequence_index"] is not None
        else a
        for a in expected["activity"]
    ]
    temporary = [
        i for i in setting(loaded, "temporary_preferences")["value"] if i["key"] != "activity_hours"
    ]
    hours = {"start": "06:30", "end": "21:30"} if night_0025() == WEEKLY_NIGHT else None
    expected["app_setting"] = [
        {**row, "value": {"value": temporary}}
        if row["key"] == "temporary_preferences"
        else {**row, "value": {"value": hours}}
        if row["key"] == "activity_hours"
        else row
        for row in expected["app_setting"]
        if row["key"] != "activity_hours" or hours is not None
    ]
    return expected


def back_without_trip_conditions(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0026 gives back: as from 0025, except that the temporary
    preferences, empty since 0025, are not written back (none to give)."""
    expected = back_without_conditions(loaded, head)
    expected["app_setting"] = [
        r for r in expected["app_setting"] if r["key"] != "temporary_preferences"
    ]
    return expected


def back_one_activity(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0027 gives back: as from 0026, except the activity of the session
    of a located or non-splittable task, recreated from the task's session at the head (the
    session's id, its times, its state as status), as 0027's downgrade documents it."""
    expected = back_without_trip_conditions(loaded, head)
    states = {"planned": "active"}
    activities = []
    for a in expected["activity"]:
        if a["task_id"] is None:
            activities.append(a)
            continue
        task = next(t for t in head["activity"] if t["id"] == a["task_id"])
        for item in head["plan_item"]:
            if item["kind"] != "session" or item["activity_id"] != task["id"]:
                continue
            activities.append(
                {
                    **a,
                    "id": item["id"],
                    "status": states.get(item["state"], item["state"]),
                    "earliest_start_at": min(task["earliest_start_at"], item["start_at"]),
                    "latest_end_at": max(task["latest_end_at"] or item["end_at"], item["end_at"]),
                    "created_at": task["created_at"],
                    "planned_start_at": item["start_at"],
                    "locked": item["locked"],
                }
            )
    expected["activity"] = sorted(activities, key=lambda a: a["id"])
    return expected


def exception_id(series: uuid.UUID, key: str) -> uuid.UUID:
    """The id 0028's downgrade gives the exception of an occurrence."""
    return uuid.UUID(hashlib.md5(f"{series}:{key}".encode()).hexdigest())  # noqa: S324


def back_classes(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0028 gives back: as from 0027, except that the feed has a new id
    (made from its name) and a new creation instant, a class the name of its place as location
    (the text translated at the upgrade is lost), its status ``confirmed`` and the
    instant of the downgrade as ``updated_at`` (and ``deleted_at`` when it had disappeared), an
    exception an id made from its occurrence (``exception_id``) and only its changed start as
    ``overrides``; a cancelled or changed occurrence of a series at the head gets one."""
    expected = back_one_activity(loaded, head)
    source = uuid.uuid5(uuid.NAMESPACE_URL, f"tempo:calendar_source:{FEED}")
    expected["calendar_source"] = [
        {**s, "id": source, "created_at": AnyInstant()} for s in loaded["calendar_source"]
    ]
    names = {p["id"]: p["name"] for p in loaded["place"]}
    expected["fixed_event"] = [
        {
            **e,
            "location": names.get(translated(loaded, e["location"]) or ""),  # the text is lost
            "source_id": source,
            "status": "confirmed",
            "updated_at": AnyInstant(),
            "deleted_at": None if e["deleted_at"] is None else AnyInstant(),
        }
        for e in loaded["fixed_event"]
    ]
    expected["sync_run"] = [{**r, "source_id": source} for r in loaded["sync_run"]]
    series = {s["id"]: s for s in head["recurrence_series"]}
    exceptions = []
    for row in head["activity"]:
        if row["series_id"] not in series or not (
            row["user_modified"] or row["status"] == "cancelled"
        ):
            continue
        local = row["earliest_start_at"].astimezone(ZoneInfo(series[row["series_id"]]["timezone"]))
        moved = local.replace(tzinfo=None).isoformat(timespec="minutes") != row["occurrence_key"]
        exceptions.append(
            {
                "id": exception_id(row["series_id"], row["occurrence_key"]),
                "series_id": row["series_id"],
                "occurrence_key": row["occurrence_key"],
                "cancelled": row["status"] == "cancelled",
                "overrides": {"start": local.isoformat()} if moved else {},
            }
        )
    expected["recurrence_exception"] = sorted(exceptions, key=lambda e: str(e["id"]))
    return expected


def back_without_mail_import(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0031 gives back: as from 0028, except that the pending proposals
    of the e-mail import stay obsolete, the questions waiting for one resolved, and its job and
    the messages it had read gone. (The UMONS buildings 0033 added go back: none is used.)"""
    return back_classes(without_mail_import(loaded), head)


def back_without_switch_times(loaded: Snapshot, head: Snapshot) -> Snapshot:
    """What the downgrade from 0035 gives back: as from 0031, but the times stated for one date
    of a residence change (``residence_switches``), dropped by 0035, stay gone; the alternation
    itself comes back as it was."""
    expected = back_without_mail_import(loaded, head)
    expected["app_setting"] = [
        r for r in expected["app_setting"] if r["key"] != "residence_switches"
    ]
    return expected


ROUND_TRIP: Callable[[Snapshot, Snapshot], Snapshot] = back_without_switch_times
"""What the downgrade to 0012 gives back from (loaded state, state at the head)."""


# --- the tests -------------------------------------------------------------------------------


def test_fixture_covers_every_table_and_holds_no_personal_data(scratch_url: str) -> None:
    command.upgrade(alembic_config(scratch_url), BASE_REVISION)
    engine = create_engine(scratch_url)
    try:
        load_fixture(engine)  # also proves every foreign key and check constraint accepts it
        loaded = snapshot(engine)
    finally:
        engine.dispose()
    empty = [table for table, rows in loaded.items() if not rows]
    assert not empty, f"tables without any row in rev0012.sql: {empty}"
    content = FIXTURE.read_text(encoding="utf-8")
    addresses = set(re.findall(r"[\w.+-]+@[A-Za-z][\w-]*(?:\.[\w-]+)+", content))
    assert all(a.endswith(".test") for a in addresses), addresses
    assert "http://" not in content and "https://" not in content
    assert not re.search(r"\+\d{8,}|\b0[1-9]\d{7,}\b", content)  # no phone number


def test_representative_data_goes_up_to_head_is_read_and_comes_back_unchanged(
    scratch_url: str,
) -> None:
    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    try:
        load_fixture(engine)
        loaded = snapshot(engine)
        for revision in revisions_after_base(scratch_url):
            command.upgrade(config, revision)
            check = UPGRADE_CHECKS.get(revision)
            assert check is not None, f"revision {revision} has no entry in UPGRADE_CHECKS"
            check(engine, loaded)
        command.upgrade(config, "head")
        HEAD_READS(engine, loaded)
        head = snapshot(engine)
        command.downgrade(config, BASE_REVISION)
        assert differences(ROUND_TRIP(loaded, head), snapshot(engine)) == []
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("requested", "attempted"),
    [("2026-12-08T11:30:00+00:00", True), ("2026-12-08T11:50:00+00:00", False)],
)
def test_0013_drops_orphan_entries_and_dates_an_older_request(
    scratch_url: str, requested: str, attempted: bool
) -> None:
    """0013 only: entries whose place or class no longer exists are not carried over (the
    readers ignored them) and do not come back; a request written before revisions existed gets
    one, already attempted when the last attempt (at 11:40) came after it. The downgrade writes
    that revision into both settings, which the former code reads the same way."""
    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    try:
        load_fixture(engine)
        loaded = snapshot(engine)
        stays = setting(loaded, "stays")["value"]
        accesses = setting(loaded, "access_overrides")["value"]
        attendance = setting(loaded, "class_attendance")["value"]
        attempt = {"value": "2026-12-08T11:40:00+00:00", "revision": None}
        gone = "lieu_supprime"
        orphans = {
            "stays": {
                "value": [
                    *stays,
                    {
                        "place_id": gone,
                        "start": "2026-12-15T08:00:00+01:00",
                        "end": "2026-12-16T08:00:00+01:00",
                    },
                ]
            },
            "access_overrides": {"value": [*accesses, {**accesses[0], "access_place_id": gone}]},
            "class_attendance": {
                "value": {**attendance, f"event:{uuid.uuid4()}": {"absent": True}}
            },
            "replan_requested": {"value": requested},
            "last_replan_attempt": attempt,
        }
        assert not any(p["id"] == gone for p in loaded["place"])
        with engine.begin() as conn:
            for key, value in orphans.items():
                conn.execute(
                    text("UPDATE app_setting SET value = CAST(:value AS jsonb) WHERE key = :key"),
                    {"key": key, "value": json.dumps(value)},
                )
        command.upgrade(config, "0013")
        migrated = snapshot(engine)
        assert sorted(r["place_id"] for r in migrated["planned_location"]) == sorted(
            s["place_id"] for s in stays
        )
        assert sorted(r["access_place_id"] for r in migrated["temporary_access"]) == sorted(
            a["access_place_id"] for a in accesses
        )
        assert {f"event:{r['event_id']}" for r in migrated["class_attendance"]} == set(attendance)
        (state,) = migrated["replan_state"]
        assert state["revision"] is not None and state["requested_at"] == parsed(requested)
        assert (state["attempt_revision"] == state["revision"]) is attempted
        command.downgrade(config, BASE_REVISION)
        restored = {row["key"]: row["value"] for row in snapshot(engine)["app_setting"]}
        assert restored["stays"] == {"value": stays}
        assert restored["access_overrides"] == {"value": accesses}
        assert restored["class_attendance"] == {"value": attendance}
        revision = state["revision"].hex
        assert restored["replan_requested"] == {"value": requested, "revision": revision}
        assert restored["last_replan_attempt"] == {
            **attempt,
            "revision": revision if attempted else None,
        }
    finally:
        engine.dispose()


def notification_insert(conn: Any, kind: str, key: str, message: str) -> None:
    conn.execute(
        text(
            "INSERT INTO notification (id, kind, title, message, dedupe_key, created_at) "
            "VALUES (:id, :kind, 'Tempo', :message, :key, :at)"
        ),
        {"id": uuid.uuid4(), "kind": kind, "message": message, "key": key, "at": NOW},
    )


def test_0014_keys_open_notifications_by_identity_and_keeps_observations(
    scratch_url: str,
) -> None:
    """0014 only: an open load alert is keyed by its task and day; a text it cannot read, a key
    already taken, or a key that is not a point of the plan (departure, reminder) is left as it
    was. A journey observed by the worker keeps its observation. The downgrade gives every
    former key back, and the observation inside the journey."""
    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    pace = (
        "« Mémoire » : avec les échéances plus proches, 600 min à faire pour 300 min d'étude "
        "disponibles d'ici le 2026-12-27 : la répartition régulière ne suffit plus, à revoir "
        "avec l'utilisateur"
    )
    unplaced = "« Yoga » : aucun créneau libre{} dans sa période sans enfreindre les contraintes"
    homely, anywhere = unplaced.format(" à la résidence"), unplaced.format("")
    observation = {
        "refresh_attempt_at": "2026-12-08T11:45:00+00:00",
        "refresh_status": "checked",
        "observed": {"checked_at": "2026-12-08T11:45:00+00:00", "legs": [], "warnings": []},
    }
    try:
        load_fixture(engine)
        with engine.begin() as conn:
            for kind, key, message in (
                ("plan_issue", f"pace:{digest(pace)}", pace),
                ("departure", "departure:2026-12-09T10:30:00+01:00:leave_now", "Partez"),
                ("departure_reminder", "reminder:2026-12-09T10:30:00+01:00:15", "Départ"),
                ("plan_issue", f"issue:{digest('autre chose')}", "autre chose"),
                ("plan_issue", f"issue:{digest(homely)}", homely),
                ("plan_issue", f"issue:{digest(anywhere)}", anywhere),
            ):
                notification_insert(conn, kind, key, message)
            conn.execute(
                text(
                    "UPDATE schedule_version SET summary = jsonb_set(summary, '{travel}', "
                    "(SELECT jsonb_agg(CASE WHEN t->>'status' = 'routed' THEN t || "
                    "CAST(:observation AS jsonb) ELSE t END) FROM "
                    "jsonb_array_elements(summary->'travel') AS t)) WHERE state = 'active'"
                ),
                {"observation": json.dumps(observation)},
            )
        loaded = snapshot(engine)
        command.upgrade(config, "head")
        keys = {n["message"]: n["dedupe_key"] for n in snapshot(engine)["notification"]}
        assert keys[pace] == f"pace:{digest('Mémoire@2026-12-27')}"
        assert keys["Partez"] == "departure:2026-12-09T10:30:00+01:00:leave_now"
        assert keys["Départ"] == "reminder:2026-12-09T10:30:00+01:00:15"
        assert keys["autre chose"] == f"issue:{digest('autre chose')}"  # unread: kept
        typed = f"issue:unplaced:{digest('Yoga')}"
        assert sorted((keys[homely], keys[anywhere])) == sorted(
            (typed, f"issue:{digest(anywhere)}")
        )
        (observed,) = [
            i["observed"]
            for i in snapshot(engine)["plan_item"]
            if i["kind"] == "travel" and i["observed"] is not None
        ]
        assert observed == observation
        command.downgrade(config, BASE_REVISION)
        restored = snapshot(engine)
        keys = {n["message"]: n["dedupe_key"] for n in restored["notification"]}
        assert keys[pace] == f"pace:{digest(pace)}"
        assert keys[homely] == f"issue:{digest(homely)}"
        assert keys[anywhere] == f"issue:{digest(anywhere)}"
        assert restored["notification"] == without_mail_import(loaded)["notification"]  # 0031
        (trip,) = [
            t
            for v in restored["schedule_version"]
            if v["state"] == "active"
            for t in v["summary"]["travel"]
            if "refresh_status" in t
        ]
        assert {k: trip[k] for k in observation} == observation
    finally:
        engine.dispose()


def test_no_missed_notification_for_a_session_the_former_plan_did_not_show(
    scratch_url: str,
) -> None:
    """After 0014, sessions reported missed are only those the former code showed (active
    version, locked), and from 0027 the session of a task that was its session activity (a past
    session of work never reported is missed, D2). A session of a replaced version that was in
    force when it began and was never reported (out of the former plan) comes ``missed``
    without notification; the downgrade gives it back ``missed`` (listed in
    ``without_dead_copies``)."""
    from tempo.planning.service import mark_missed_blocks

    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    hidden = uuid.uuid4()
    try:
        load_fixture(engine)
        with engine.begin() as conn:  # in force from 23/10 (its version) to 26/10 (the next)
            version, task = conn.execute(
                text(
                    "SELECT v.id, t.id FROM schedule_version v, study_task t "
                    "WHERE v.created_at = '2026-10-23T05:00:01+00:00' AND NOT t.archived "
                    "ORDER BY t.id LIMIT 1"
                )
            ).one()
            conn.execute(
                text(
                    "INSERT INTO study_block (id, task_id, schedule_version_id, start_at, end_at) "
                    "VALUES (:id, :task, :version, '2026-10-24T13:00:00+00:00', "
                    "'2026-10-24T14:00:00+00:00')"
                ),
                {"id": hidden, "task": task, "version": version},
            )
        loaded = snapshot(engine)
        shown = {b["id"] for b in loaded["study_block"] if is_current(loaded, b)}
        command.upgrade(config, "head")
        with Session(engine) as session:
            assert (
                session.execute(
                    text("SELECT state FROM plan_item WHERE id = :id"), {"id": hidden}
                ).scalar()
                == "missed"
            )
            mark_missed_blocks(session, datetime(2027, 1, 15, tzinfo=TZ))
            session.commit()
        head = snapshot(engine)
        kinds = {a["id"]: a["kind"] for a in head["activity"]}
        tasks = {
            i["id"]
            for i in head["plan_item"]
            if i["kind"] == "session" and kinds[i["activity_id"]] == "task"
        }
        notified = {
            uuid.UUID(n["dedupe_key"].removeprefix("missed:"))
            for n in head["notification"]
            if n["dedupe_key"].startswith("missed:")
        }
        before = {
            uuid.UUID(n["dedupe_key"].removeprefix("missed:"))
            for n in loaded["notification"]
            if n["dedupe_key"].startswith("missed:")
        }
        assert notified - before and notified - before <= shown | tasks
        command.downgrade(config, BASE_REVISION)
        (state,) = [b["state"] for b in snapshot(engine)["study_block"] if b["id"] == hidden]
        assert state == "missed"
    finally:
        engine.dispose()


def test_migrated_journeys_keep_their_identifier_at_the_first_recalculation(
    scratch_url: str,
) -> None:
    """The identifier of a journey changes once, at the migration: a journey the first plan
    after it publishes again (same anchor) keeps its row, hence its calendar UID."""
    from tempo.planning.service import replan
    from tests.test_engine import FakeRouting

    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    try:
        load_fixture(engine)
        command.upgrade(config, "head")
        migrated = {
            i["anchor"]: i["id"] for i in snapshot(engine)["plan_item"] if i["kind"] == "travel"
        }
        with Session(engine) as session:
            version = replan(session, FakeRouting(), NOW, TZ, reason="first after 0014")
            assert version.state == "active", version.summary["violations"]
            session.commit()
        published = {
            i["anchor"]: i["id"] for i in snapshot(engine)["plan_item"] if i["kind"] == "travel"
        }
        again = migrated.keys() & published.keys()
        assert again, (migrated, published)
        assert all(published[anchor] == migrated[anchor] for anchor in again)
    finally:
        engine.dispose()


def test_0016_a_request_without_thread_stays_open_to_its_owner_in_any_thread(
    scratch_url: str,
) -> None:
    """0016 with requests the fixture lacks: a compound change written before threads existed
    and a draft, both without thread, their expiry with microseconds. At the head the owner
    lists and decides the change from any thread, nobody else does, and neither is a request
    of a thread. The downgrade gives every key back, the expiry as it was written."""
    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    change, draft = uuid.uuid4(), uuid.uuid4()
    expiry = "2026-12-08T11:10:00.123456+00:00"  # NOW is 11:00 UTC
    requests: dict[uuid.UUID, dict[str, Any]] = {
        change: {
            "plan_changes": [{"name": "create_task", "arguments": {"title": "Lot"}}],
            "keep_activities": [],
            "kept_activities": [],
            "diff": None,
            "user_id": "demo-user",
            "expires_at": expiry,
        },
        draft: {
            "changes": [],
            "keep_activities": [],
            "kept_activities": [],
            "question": "Quelle date ?",
            "reason": "clarification",
            "messages": ["Ajoute un rendez-vous"],
            "user_id": "demo-user",
            "expires_at": "2026-12-09T08:00:00.500000+00:00",
        },
    }
    try:
        load_fixture(engine)
        with engine.begin() as conn:
            for identifier, details in requests.items():
                kind = "plan_changes" if identifier == change else "conversation_draft"
                conn.execute(
                    text(
                        "INSERT INTO proposal (id, kind, title, details, dedupe_key, status, "
                        "created_at) VALUES (:id, :kind, 'Demande', CAST(:details AS jsonb), "
                        ":key, 'pending', :at)"
                    ),
                    {
                        "id": identifier,
                        "kind": kind,
                        "details": json.dumps(details),
                        "key": f"{kind}:{identifier}",
                        "at": NOW,
                    },
                )
        loaded = snapshot(engine)
        command.upgrade(config, "0016")
        rows = {p["id"]: p for p in snapshot(engine)["proposal"]}
        for identifier, details in requests.items():
            assert (rows[identifier]["user_id"], rows[identifier]["conversation_id"]) == (
                "demo-user",
                None,
            )
            assert rows[identifier]["expires_at"] == parsed(details["expires_at"])
        with Session(engine) as session:
            for user, thread in (
                ("demo-user", "demo-conversation"),
                ("demo-user", "autre fil"),
                ("autre", "autre fil"),
            ):
                ctx = OpContext(
                    session=session,
                    now=NOW,
                    tz=TZ,
                    actor="test",
                    routing=None,
                    user_id=user,
                    conversation_id=thread,
                )
                listed = run_operation(ctx, "list_proposals", {})
                assert listed["ok"], listed
                shown = {p["id"]: p["details"] for p in listed["result"]["proposals"]}
                assert shown.get(str(change)) == (
                    {k: v for k, v in requests[change].items() if k != "user_id"}
                    if user == "demo-user"
                    else None
                )
                assert not {change, draft} & {row.id for row in active_requests(ctx)}
            for user, outcome in (("autre", "introuvable"), ("demo-user", "rejected")):
                try:
                    found = decide(
                        session,
                        change,
                        False,
                        actor="test",
                        now=NOW,
                        tz=TZ,
                        user_id=user,
                        conversation_id="autre fil",
                        apply_plan_changes=lambda _: None,
                    )["status"]
                except DomainError as exc:
                    found = str(exc)
                assert outcome in found, user
            session.rollback()
        command.downgrade(config, BASE_REVISION)
        assert snapshot(engine)["proposal"] == loaded["proposal"]
    finally:
        engine.dispose()


def test_0017_moves_the_replan_out_of_the_steps_and_drops_references(scratch_url: str) -> None:
    """0017 with requests the fixture lacks: a pending preview whose step names an earlier one
    (``$ref``) can no longer be replayed and becomes obsolete; a draft's re-plan step becomes its
    ``plan`` (without ``dry_run``). The downgrade puts the re-plan back as the last step, drops
    the identifiers, and makes the pending conversational requests obsolete (the former code
    would not replay their identifiers)."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0016")
    engine = create_engine(scratch_url)
    task = {"title": "Lot", "estimated_minutes": 60, "splittable": True}
    referenced, draft = uuid.uuid4(), uuid.uuid4()
    requests: dict[uuid.UUID, tuple[str, dict[str, Any]]] = {
        referenced: (
            "plan_changes",
            {
                "plan_changes": [
                    {"name": "create_task", "ref": "task", "arguments": task},
                    {
                        "name": "update_task",
                        "arguments": {"task_id": {"$ref": "task.task.id"}, "priority": 1},
                    },
                ],
                "keep_activities": [],
                "kept_activities": [],
                "diff": None,
            },
        ),
        draft: (
            "conversation_draft",
            {
                "changes": [
                    {"name": "create_task", "arguments": task},
                    {"name": "plan_now", "arguments": {"allow_today": True, "dry_run": False}},
                ],
                "keep_activities": [],
                "kept_activities": [],
                "question": "Quelle date ?",
                "reason": "clarification",
                "messages": ["Ajoute le lot"],
            },
        ),
    }
    try:
        with engine.begin() as conn:
            for identifier, (kind, details) in requests.items():
                conn.execute(
                    text(
                        "INSERT INTO proposal (id, kind, title, details, dedupe_key, status, "
                        "created_at, user_id, conversation_id, expires_at) VALUES (:id, :kind, "
                        "'Demande', CAST(:details AS jsonb), :key, 'pending', :at, 'demo-user', "
                        "'fil', :expiry)"
                    ),
                    {
                        "id": identifier,
                        "kind": kind,
                        "details": json.dumps(details),
                        "key": f"{kind}:{identifier}",
                        "at": NOW,
                        "expiry": NOW + timedelta(hours=1),
                    },
                )
        command.upgrade(config, "0017")
        rows = {p["id"]: p for p in snapshot(engine)["proposal"]}
        assert rows[referenced]["status"] == "obsolete" and rows[referenced]["decided_at"]
        assert [s["name"] for s in rows[referenced]["details"]["plan_changes"]] == [
            "create_task",
            "update_task",
        ]
        assert (rows[draft]["status"], rows[draft]["decided_at"]) == ("pending", None)
        assert rows[draft]["details"]["plan_changes"] == [
            {"name": "create_task", "arguments": task, "ids": []}
        ]
        assert rows[draft]["details"]["plan"] == {"allow_today": True}
        assert "changes" not in rows[draft]["details"]
        command.downgrade(config, "0016")
        back = {p["id"]: p for p in snapshot(engine)["proposal"]}
        assert back[draft]["status"] == "obsolete" and back[draft]["decided_at"]
        replan = {"name": "plan_now", "arguments": {"allow_today": True}}  # no simulation
        before = requests[draft][1]
        assert back[draft]["details"] == {**before, "changes": [before["changes"][0], replan]}
        assert back[referenced]["details"]["plan_changes"] == [
            {"name": "create_task", "arguments": task},
            requests[referenced][1]["plan_changes"][1],
        ]
    finally:
        engine.dispose()


def test_0018_drops_rest_days_from_the_training_preferences(scratch_url: str) -> None:
    """0018 only (the fixture holds no training preference): ``rest_days`` leaves the permanent
    training preferences and the temporary ones, every other key and entry kept."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0017")
    engine = create_engine(scratch_url)
    period = {"start": "2026-12-14T00:00:00+01:00", "end": "2026-12-21T00:00:00+01:00"}
    hours = {**period, "key": "activity_hours", "value": {"start": "08:00", "end": "20:30"}}
    training = {**period, "key": "training_preferences", "value": {"free_days": False}}
    stored = {
        "training_preferences": {"daylight": True, "rest_days": 2},
        "temporary_preferences": [
            {**training, "value": {"free_days": False, "rest_days": 1}},
            hours,
        ],
    }
    try:
        with engine.begin() as conn:
            for key, value in stored.items():
                conn.execute(
                    text(
                        "INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"
                    ),
                    {"key": key, "value": json.dumps({"value": value})},
                )
        command.upgrade(config, "0018")
        migrated = {row["key"]: row["value"] for row in snapshot(engine)["app_setting"]}
    finally:
        engine.dispose()
    assert migrated == {
        "training_preferences": {"value": {"daylight": True}},
        "temporary_preferences": {"value": [training, hours]},
    }


def test_0019_drops_allow_today_from_the_pending_requests(scratch_url: str) -> None:
    """0019 with requests the fixture lacks: a pending request keeps its re-plan options
    without ``allow_today``; a decided one keeps its history. The downgrade gives nothing back."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0018")
    engine = create_engine(scratch_url)
    plan = {"allow_today": True, "mode": "global"}
    details = {"plan_changes": [], "keep_activities": [], "kept_activities": [], "plan": plan}
    pending, decided = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as conn:
            for identifier, status in ((pending, "pending"), (decided, "approved")):
                conn.execute(
                    text(
                        "INSERT INTO proposal (id, kind, title, details, dedupe_key, status, "
                        "created_at, user_id, expires_at) VALUES (:id, 'plan_changes', 'Demande', "
                        "CAST(:details AS jsonb), :key, :status, :at, 'demo-user', :expiry)"
                    ),
                    {
                        "id": identifier,
                        "details": json.dumps(details),
                        "key": f"plan_changes:{identifier}",
                        "status": status,
                        "at": NOW,
                        "expiry": NOW + timedelta(hours=1),
                    },
                )
        command.upgrade(config, "0019")
        rows = {p["id"]: p for p in snapshot(engine)["proposal"]}
        assert rows[pending]["details"] == {**details, "plan": {"mode": "global"}}
        assert rows[pending]["status"] == "pending"
        assert rows[decided]["details"] == details
        command.downgrade(config, "0018")
        assert {p["id"]: p for p in snapshot(engine)["proposal"]} == rows
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("stored", "migrated", "restored"),
    [
        (
            {"preferred_block_minutes": 60, "max_block_minutes": 75, "break_minutes": 10},
            {"max_block_minutes": 75, "break_minutes": 10},
            {"preferred_block_minutes": 75, "max_block_minutes": 75, "break_minutes": 10},
        ),
        ({"preferred_block_minutes": 90}, {}, {}),
    ],
)
def test_0020_drops_the_preferred_session_length(
    scratch_url: str, stored: dict[str, int], migrated: dict[str, int], restored: dict[str, int]
) -> None:
    """0020 with study preferences the fixture lacks: the preferred length leaves them, every
    other key kept; the downgrade gives it back equal to a stored maximum (the former code
    reads an absent one as 90, its default maximum)."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0019")
    engine = create_engine(scratch_url)

    def stored_value() -> Any:
        return next(
            row["value"]["value"]
            for row in snapshot(engine)["app_setting"]
            if row["key"] == "study_preferences"
        )

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO app_setting (key, value) "
                    "VALUES ('study_preferences', CAST(:value AS jsonb))"
                ),
                {"value": json.dumps({"value": stored})},
            )
        command.upgrade(config, "0020")
        assert stored_value() == migrated
        command.downgrade(config, "0019")
        assert stored_value() == restored
    finally:
        engine.dispose()


def test_0022_the_downgrade_drops_the_key_from_the_series(scratch_url: str) -> None:
    """0022: « retard toléré » stored in the series templates and the occurrence overrides
    leaves them on the downgrade (the former code refuses an unknown template key); every other
    key stays."""
    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    try:
        load_fixture(engine)
        command.upgrade(config, "0022")
        before = snapshot(engine)
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE recurrence_series SET template = template || CAST(:key AS jsonb)"),
                {"key": json.dumps({"late_allowed": False})},
            )
            conn.execute(
                text(
                    "UPDATE recurrence_exception SET overrides = overrides || CAST(:key AS jsonb)"
                ),
                {"key": json.dumps({"late_allowed": True})},
            )
        command.downgrade(config, "0021")
        after = snapshot(engine)
        for table in ("recurrence_series", "recurrence_exception"):
            assert before[table] and after[table] == before[table], table
    finally:
        engine.dispose()


def test_0023_every_journey_of_an_outage_takes_a_remaining_status(scratch_url: str) -> None:
    """0023: a journey read from the stored timetable (``unconfirmed``) becomes ``routed``, one
    without itinerary (``unknown``) ``impossible``; the downgrade keeps them as they are."""
    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    try:
        load_fixture(engine)
        command.upgrade(config, "0022")
        with engine.begin() as conn:
            for status in ("unconfirmed", "unknown"):
                conn.execute(
                    text(
                        "INSERT INTO plan_item (id, kind, anchor, start_at, end_at, state, "
                        "locked) VALUES (:id, 'travel', :anchor, '2026-12-09T08:00:00+00:00', "
                        "'2026-12-09T09:00:00+00:00', :state, false)"
                    ),
                    {"id": uuid.uuid4(), "anchor": f"home:{status}", "state": status},
                )
        command.upgrade(config, "0023")
        states = {i["anchor"]: i["state"] for i in snapshot(engine)["plan_item"]}
        assert (states["home:unconfirmed"], states["home:unknown"]) == ("routed", "impossible")
        command.downgrade(config, "0022")
        assert {i["anchor"]: i["state"] for i in snapshot(engine)["plan_item"]} == states
    finally:
        engine.dispose()


def test_0024_drops_the_training_preferences(scratch_url: str) -> None:
    """0024 only (the fixture holds no training preference): the permanent training preferences
    and the temporary ones are deleted; the other temporary preferences stay, in their order.
    The downgrade gives nothing back."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0023")
    engine = create_engine(scratch_url)
    period = {"start": "2026-12-14T00:00:00+01:00", "end": "2026-12-21T00:00:00+01:00"}
    hours = {**period, "key": "activity_hours", "value": {"start": "08:00", "end": "20:30"}}
    training = {**period, "key": "training_preferences", "value": {"time_of_day": "evening"}}
    transport = {**period, "key": "transport_preferences", "value": {"bus": {"line": "12"}}}
    stored = {
        "training_preferences": {"daylight": False, "free_days": False},
        "temporary_preferences": [hours, training, transport],
    }
    try:
        with engine.begin() as conn:
            for key, value in stored.items():
                conn.execute(
                    text(
                        "INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"
                    ),
                    {"key": key, "value": json.dumps({"value": value})},
                )
        command.upgrade(config, "0024")
        migrated = {row["key"]: row["value"] for row in snapshot(engine)["app_setting"]}
        assert migrated == {"temporary_preferences": {"value": [hours, transport]}}
        command.downgrade(config, "0023")
        assert {row["key"]: row["value"] for row in snapshot(engine)["app_setting"]} == migrated
    finally:
        engine.dispose()


def test_0025_widens_the_conditions_with_the_extra_time_to_come_and_reduces_the_night(
    scratch_url: str,
) -> None:
    """0025 only, dated from today (the fixture's extra time and temporary hours are past): an
    extra study time to come widens the study condition and reduces the night that day, the
    temporary activity hours give the night of their days; a past extra time is ignored. The
    downgrade gives the window and the extra time to come back; the night cut by dated ranges
    gives no activity hours back (lost, documented)."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0024")
    engine = create_engine(scratch_url)
    day = TODAY + timedelta(days=3)
    past = TODAY - timedelta(days=5)
    temporary = {
        "key": "activity_hours",
        "value": {"start": "08:00", "end": "20:30"},
        "start": midnight(day + timedelta(days=1)).isoformat(),
        "end": midnight(day + timedelta(days=3)).isoformat(),
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO availability_window (id, weekday, start_minute, end_minute) "
                    "VALUES (:id, :weekday, 540, 720)"
                ),
                {"id": uuid.uuid4(), "weekday": day.weekday()},
            )
            for when in (day, past):
                conn.execute(
                    text(
                        "INSERT INTO availability_exception (id, day, start_minute, end_minute, "
                        "available, kind) VALUES (:id, :day, 1260, 1380, true, 'study')"
                    ),
                    {"id": uuid.uuid4(), "day": when},
                )
            for key, value in (
                ("activity_hours", {"start": "07:00", "end": "21:30"}),
                ("temporary_preferences", [temporary]),
            ):
                conn.execute(
                    text(
                        "INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"
                    ),
                    {"key": key, "value": json.dumps({"value": value})},
                )
        command.upgrade(config, "0025")
        migrated = snapshot(engine)
        (study,) = [c for c in migrated["slot"] if c["category"] == "study"]
        dated = {"from": day.isoformat(), "to": day.isoformat()}
        assert (study["wanted"], study["weight"]) == (True, 15_000)
        assert study["ranges"] == [
            {"days": [day.weekday()], "start": "09:00", "end": "12:00"},
            {**dated, "start": "21:00", "end": "23:00"},
        ]
        (night,) = [c for c in migrated["slot"] if c["note"] == "Nuit"]
        before = {"to": (day - timedelta(days=1)).isoformat()}
        hours = {
            "from": (day + timedelta(days=1)).isoformat(),
            "to": (day + timedelta(days=2)).isoformat(),
        }
        after = {"from": (day + timedelta(days=3)).isoformat()}
        assert (night["wanted"], night["weight"]) == (False, None)
        assert night["ranges"] == [
            {"end": "07:00", **before},
            {"start": "21:30", **before},
            {"end": "07:00", **dated},
            {"start": "23:00", **dated},
            {"end": "08:00", **hours},
            {"start": "20:30", **hours},
            {"end": "07:00", **after},
            {"start": "21:30", **after},
        ]
        assert {r["key"]: r["value"] for r in migrated["app_setting"]} == {
            "temporary_preferences": {"value": []}
        }
        command.downgrade(config, "0024")
        back = snapshot(engine)
        assert [
            (w["weekday"], w["start_minute"], w["end_minute"]) for w in back["availability_window"]
        ] == [(day.weekday(), 540, 720)]
        assert [
            (e["day"], e["start_minute"], e["end_minute"], e["available"], e["kind"])
            for e in back["availability_exception"]
        ] == [(day, 1260, 1380, True, "study")]
        assert "activity_hours" not in {r["key"] for r in back["app_setting"]}
    finally:
        engine.dispose()


LEGACY_WEEK = TODAY + timedelta(days=14 - TODAY.weekday())
"""The Monday of the week after next: the period of the temporary preference of the tests of
0026, always to come (0026 ignores a temporary preference entirely past)."""
BEFORE, DURING = LEGACY_WEEK - timedelta(days=6), LEGACY_WEEK + timedelta(days=1)
"""A Tuesday before that period, and the Tuesday of it."""


def midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=TZ)


LEGACY_JOURNEYS = {
    "bus12": _ride(BEFORE, 7, 10, ("BUS", "12", "Kot", "Gare", 30)),
    "edge_in": _ride(BEFORE, 7, 15, ("BUS", "12", "Kot", "Gare", 30)),
    "edge_out": _ride(BEFORE, 7, 16, ("BUS", "12", "Kot", "Gare", 30)),
    "train": _ride(BEFORE, 7, 0, *TRAIN),
    "late12": _ride(BEFORE, 23, 55, ("BUS", "12", "Kot", "Gare", 25)),
    "bus12_later": _ride(DURING, 7, 10, ("BUS", "12", "Kot", "Gare", 30)),
    "train_later": _ride(DURING, 7, 0, *TRAIN),
}
LEGACY_PERMANENT = {
    "bus": {"line": "12", "strict": False},
    "direct": {"max_transfers": 0, "strict": True},
    "matin": {"line": "12", "departure": "07:00:00", "strict": False},
    "minuit": {"departure": "00:05:00", "strict": False},
    "campus": {"origin": "Kot", "stop": "Halte", "strict": False},
}
"""Named permanent transport preferences as ``update_settings`` stored them before 0026."""
LEGACY_TEMPORARY = {
    "key": "transport_preferences",
    "value": {
        "bus": {"line": "71", "strict": False},
        "direct": None,
        "soir": {"mode": "RAIL", "strict": True},
    },
    "start": midnight(LEGACY_WEEK).isoformat(),
    "end": midnight(LEGACY_WEEK + timedelta(days=7)).isoformat(),
}
"""A temporary preference: replaces « bus » by name, disables « direct », adds « soir »."""
LEGACY_PAST = {
    "key": "transport_preferences",
    "value": {"bus": None, "ancien": {"line": "9", "strict": True}},
    "start": midnight(TODAY - timedelta(days=20)).isoformat(),
    "end": midnight(TODAY - timedelta(days=13)).isoformat(),
}
"""A temporary preference entirely past: ignored by 0026, as the former code ignored it."""
LEGACY_SCORES = {
    ("kot", "campus"): {
        "bus12": (0, 2),
        "edge_in": (0, 2),
        "edge_out": (0, 3),
        "train": (1, 3),
        "late12": (0, 2),
        "bus12_later": (1, 3),
        "train_later": (0, 2),
    },
    ("gare", "campus"): {
        "bus12": (0, 1),
        "edge_in": (0, 1),
        "edge_out": (0, 2),
        "train": (1, 3),
        "late12": (0, 1),
        "bus12_later": (1, 2),
        "train_later": (0, 2),
    },
}
"""(strict preferences missed, soft preferences missed) of each journey on each route, measured
on the code before 0026 (its ``TransportPreferences.for_route``): the strict ones filter, the
soft ones rank; a boarding time accepts ±15 min, across midnight too; « campus » only from Kot;
the temporary one replaces « bus » and disables « direct » during its period only."""


def test_0026_turns_the_transport_preferences_into_trip_conditions(
    scratch_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    """0026 only: permanent and temporary preferences become trip conditions that score every
    journey as the former preferences did (``LEGACY_SCORES``, a soft one missed now costs
    15 000); a preference whose place no place has, never applied, is dropped and logged; a
    temporary preference entirely past is ignored (it neither cuts nor adds anything). The
    downgrade gives the former settings back, without the past one; a condition they cannot
    hold is lost, logged."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0025")
    engine = create_engine(scratch_url)
    nowhere = {"origin": "Nulle part", "line": "3", "strict": False}
    try:
        with engine.begin() as conn:
            for place_id, name in (("kot", "Kot"), ("gare", "Gare"), ("campus", "Campus")):
                conn.execute(
                    text(
                        "INSERT INTO place (id, name, latitude, longitude) "
                        "VALUES (:id, :name, 50.8, 4.4)"
                    ),
                    {"id": place_id, "name": name},
                )
            for key, value in (
                ("transport_preferences", {**LEGACY_PERMANENT, "ailleurs": nowhere}),
                ("temporary_preferences", [LEGACY_PAST, LEGACY_TEMPORARY]),
            ):
                conn.execute(
                    text(
                        "INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"
                    ),
                    {"key": key, "value": json.dumps({"value": value})},
                )
        with caplog.at_level(logging.WARNING):
            command.upgrade(config, "0026")
        assert "'ailleurs' dropped: no place named 'Nulle part'" in caplog.text
        migrated = snapshot(engine)
        assert not {r["key"] for r in migrated["app_setting"]} & set(TRANSPORT_SETTINGS)
        found = sorted(
            (c["note"], c["weight"], json.dumps(c["criteria"], sort_keys=True), c["ranges"])
            for c in migrated["slot"]
            if c["trips"]
        )
        first, last = LEGACY_WEEK.isoformat(), (LEGACY_WEEK + timedelta(days=7)).isoformat()
        cut = [{"to": f"{first}T00:00"}, {"from": f"{last}T00:00"}]
        week = [{"from": f"{first}T00:00", "to": f"{last}T00:00"}]
        windows = [{"start": "23:50", "end": "24:00"}, {"start": "00:00", "end": "00:20"}]
        assert found == sorted(
            (note, weight, json.dumps(criteria, sort_keys=True), ranges)
            for note, weight, criteria, ranges in (
                ("bus", 15_000, {"line": "12"}, cut),
                ("bus", 15_000, {"line": "71"}, week),
                ("direct", None, {"max_transfers": 0}, cut),
                (
                    "matin",
                    15_000,
                    {"line": "12", "boarding": [{"start": "06:45", "end": "07:15"}]},
                    [],
                ),
                ("minuit", 15_000, {"boarding": windows}, []),
                ("campus", 15_000, {"stop": "Halte", "from_place": "kot"}, []),
                ("soir", None, {"mode": "RAIL"}, week),
            )
        )
        with Session(engine) as session:
            trips = trip_conditions(session, TZ)
        for (origin, destination), expected in LEGACY_SCORES.items():
            score = trips.scorer(origin, destination)
            assert score is not None
            assert {name: score(j) for name, j in LEGACY_JOURNEYS.items()} == {
                name: (strict, 15_000 * missed) for name, (strict, missed) in expected.items()
            }, origin
        with engine.begin() as conn:  # a condition the former settings cannot hold
            conn.execute(
                text(
                    "INSERT INTO slot (id, wanted, trips, criteria, ranges) VALUES "
                    "(:id, false, true, CAST(:criteria AS jsonb), '[]'::jsonb)"
                ),
                {"id": uuid.uuid4(), "criteria": json.dumps({"line": "12"})},
            )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            command.downgrade(config, "0025")
        assert caplog.text.count("lost (no former preference)") == 1
        back = snapshot(engine)
        assert {r["key"]: r["value"] for r in back["app_setting"]} == {
            "transport_preferences": {"value": LEGACY_PERMANENT},
            "temporary_preferences": {"value": [LEGACY_TEMPORARY]},
        }
        assert [c["note"] for c in back["slot"]] == ["Nuit"]
    finally:
        engine.dispose()


def test_0027_turns_the_tasks_into_activities_and_back(scratch_url: str) -> None:
    """0027 only, dated from today: tasks with and without deadline, splittable or not,
    archived, a recurring goal with work this week and last week, a located task with its
    session activities placed (one locked, a journey anchored to it, a reminder and a
    condition on it), study sessions and the work log. Up: one activity each (same ids), the
    goal a series, the sessions of the located task sessions of the task (ids kept, anchors and
    reminder rewritten, its condition gone). Down: what the former schema holds, the session
    activities back with the id of their session."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0026")
    engine = create_engine(scratch_url)
    tz, day = TZ, TODAY + timedelta(days=5)
    monday = TODAY - timedelta(days=TODAY.weekday())
    created = midnight(TODAY - timedelta(days=10))
    ids = {
        name: uuid.uuid4() for name in ("analyse", "lecture", "rdv", "biblio", "chimie", "hebdo")
    }
    sessions = {name: uuid.uuid4() for name in ("rdv", "biblio1", "biblio2")}
    placements = {name: uuid.uuid4() for name in sessions}
    block, locked_block = uuid.uuid4(), uuid.uuid4()
    tasks = [  # name, subject, effort, target, archived, kind, splittable, place, period
        ("analyse", "Analyse", 300, day, False, "study", True, None, None),
        ("lecture", "Lecture", 120, None, False, "study", True, None, None),
        ("rdv", "Rendez-vous", 45, day, False, "personal", False, "lib", None),
        ("biblio", "Révisions", 180, day, False, "study", True, "lib", None),
        ("chimie", "Chimie", 60, TODAY - timedelta(days=3), True, "study", True, None, None),
        ("hebdo", "Hebdo", 240, monday + timedelta(days=6), False, "study", True, None, "week"),
    ]
    try:
        with engine.begin() as conn:

            def run(sql: str, **values: Any) -> None:
                conn.execute(text(sql), values)

            run(
                "INSERT INTO place (id, name, latitude, longitude) VALUES ('lib', 'Bib', 50.8, 4.4)"
            )
            for name, subject, effort, target, archived, kind, split, place, period in tasks:
                run(
                    "INSERT INTO study_task (id, subject, effort_minutes, target_date, archived, "
                    "created_at, kind, splittable, place_id, period) VALUES (:id, :subject, "
                    ":effort, :target, :archived, :created, :kind, :split, :place, :period)",
                    id=ids[name],
                    subject=subject,
                    effort=effort,
                    target=target,
                    archived=archived,
                    created=created,
                    kind=kind,
                    split=split,
                    place=place,
                    period=period,
                )
            located = [  # session activity, task, length, start, locked
                ("rdv", "rdv", 45, midnight(day) + timedelta(hours=9), True),
                ("biblio1", "biblio", 90, midnight(day) + timedelta(hours=13), False),
                ("biblio2", "biblio", 90, midnight(day) + timedelta(hours=16), False),
            ]
            for name, task, length, start, locked in located:
                run(
                    "INSERT INTO activity (id, kind, title, duration_minutes, earliest_start_at, "
                    "latest_end_at, place_id, locked, source, task_id) VALUES (:id, 'task', "
                    ":title, :length, :early, :late, 'lib', :locked, 'task', :task)",
                    id=sessions[name],
                    title=next(t[1] for t in tasks if t[0] == task),
                    length=length,
                    early=created,
                    late=end_of_day(day, tz),
                    locked=locked,
                    task=ids[task],
                )
                run(
                    "INSERT INTO plan_item (id, kind, activity_id, start_at, end_at) VALUES "
                    "(:id, 'activity', :activity, :start, :end)",
                    id=placements[name],
                    activity=sessions[name],
                    start=start,
                    end=start + timedelta(minutes=length),
                )
                run(
                    "INSERT INTO plan_item (id, kind, anchor, start_at, end_at, state) VALUES "
                    "(:id, 'travel', :anchor, :start, :start, 'routed')",
                    id=uuid.uuid4(),
                    anchor=f"to:activity:{sessions[name]}",
                    start=start - timedelta(minutes=30),
                )
            run(
                "INSERT INTO reminder (id, message, target_type, target_id, offset_minutes) "
                "VALUES (:id, 'Papiers', 'activity', :target, 30)",
                id=uuid.uuid4(),
                target=str(sessions["rdv"]),
            )
            run(
                "INSERT INTO slot (id, wanted, weight, activity_id, ranges) VALUES "
                "(:id, true, 15000, :activity, '[{\"days\": [1]}]'::jsonb)",
                id=uuid.uuid4(),
                activity=sessions["rdv"],
            )
            for row, locked in ((block, False), (locked_block, True)):
                start = midnight(day) + timedelta(hours=8 if locked else 18)
                run(
                    "INSERT INTO plan_item (id, kind, task_id, start_at, end_at, state, locked) "
                    "VALUES (:id, 'study', :task, :start, :end, 'planned', :locked)",
                    id=row,
                    task=ids["analyse"],
                    start=start,
                    end=start + timedelta(minutes=90),
                    locked=locked,
                )
            logs = [  # task, minutes, recorded, block
                ("analyse", 30, midnight(TODAY - timedelta(days=1)), None),
                ("hebdo", 60, midnight(monday) + timedelta(hours=1), None),
                ("hebdo", 30, midnight(monday - timedelta(days=3)), None),
            ]
            for task, minutes, recorded, used in logs:
                run(
                    "INSERT INTO work_log (id, task_id, block_id, minutes, recorded_at) VALUES "
                    "(:id, :task, :block, :minutes, :at)",
                    id=uuid.uuid4(),
                    task=ids[task],
                    block=used,
                    minutes=minutes,
                    at=recorded,
                )
            run("UPDATE study_task SET completed_minutes = 60 WHERE id = :id", id=ids["hebdo"])
            run("UPDATE study_task SET completed_minutes = 30 WHERE id = :id", id=ids["analyse"])
        loaded = snapshot(engine)
        command.upgrade(config, "0027")
        up = snapshot(engine)
        acts = {a["id"]: a for a in up["activity"]}
        assert not set(sessions.values()) & acts.keys()
        analyse, lecture, rdv = acts[ids["analyse"]], acts[ids["lecture"]], acts[ids["rdv"]]
        assert (analyse["kind"], analyse["duration_minutes"], analyse["session_min"]) == (
            "study",
            300,
            30,
        )
        assert analyse["latest_end_at"] == end_of_day(day, tz) and lecture["latest_end_at"] is None
        assert (rdv["kind"], rdv["session_min"], rdv["place_id"]) == ("task", None, "lib")
        assert acts[ids["biblio"]]["session_max"] == 90
        assert acts[ids["chimie"]]["status"] == "done"
        hebdo = acts[ids["hebdo"]]
        assert hebdo["series_id"] == ids["hebdo"] and hebdo["status"] == "active"
        assert (hebdo["earliest_start_at"], hebdo["latest_end_at"]) == (
            midnight(monday),
            midnight(monday + timedelta(days=7)),
        )
        (last_week,) = [
            a for a in up["activity"] if a["series_id"] == ids["hebdo"] and a["id"] != ids["hebdo"]
        ]
        assert last_week["status"] == "partial"  # 30 of 240 min that week
        items = {i["id"]: i for i in up["plan_item"]}
        assert items[placements["rdv"]]["activity_id"] == ids["rdv"]
        assert items[placements["rdv"]]["locked"] and items[placements["rdv"]]["state"] == "planned"
        assert {items[placements[n]]["activity_id"] for n in ("biblio1", "biblio2")} == {
            ids["biblio"]
        }
        assert (items[block]["kind"], items[block]["activity_id"]) == ("session", ids["analyse"])
        assert items[locked_block]["locked"]
        anchors = {i["anchor"] for i in up["plan_item"] if i["kind"] == "travel"}
        assert anchors == {
            f"to:activity:{ids['rdv']}",
            f"to:activity:{ids['biblio']}",
            f"to:activity:{ids['biblio']}/1",
        }
        (reminder,) = up["reminder"]
        assert reminder["target_id"] == str(ids["rdv"])
        assert not [c for c in up["slot"] if c["activity_id"] in sessions.values()]
        owners = Counter((w["activity_id"], w["minutes"]) for w in up["work_log"])
        assert owners == Counter(
            {(ids["analyse"], 30): 1, (ids["hebdo"], 60): 1, (last_week["id"], 30): 1}
        )
        command.downgrade(config, "0026")
        back = snapshot(engine)
        study = {t["id"]: t for t in back["study_task"]}
        assert study.keys() == {t["id"] for t in loaded["study_task"]}
        for former in loaded["study_task"]:
            assert study[former["id"]] == former, former["subject"]
        recreated = {a["id"]: a for a in back["activity"]}
        assert recreated.keys() == set(placements.values())  # the id of their session
        for name, task, length, _, locked in located:
            back_row = recreated[placements[name]]
            assert (back_row["task_id"], back_row["duration_minutes"], back_row["locked"]) == (
                ids[task],
                length,
                locked,
            )
        assert {i["anchor"] for i in back["plan_item"] if i["kind"] == "travel"} == {
            f"to:activity:{p}" for p in placements.values()
        }
        assert back["reminder"][0]["target_id"] == str(placements["rdv"])
        assert Counter((w["task_id"], w["minutes"]) for w in back["work_log"]) == Counter(
            (w["task_id"], w["minutes"]) for w in loaded["work_log"]
        )
        studied = {i["id"]: i for i in back["plan_item"] if i["kind"] == "study"}
        assert studied.keys() == {block, locked_block} and studied[locked_block]["locked"]
        assert back["recurrence_series"] == []
    finally:
        engine.dispose()


def test_0028_turns_the_classes_into_activities_and_back(scratch_url: str) -> None:
    """0028 only: classes (one with a 500-character UID and a RECURRENCE-ID, one gone from the
    feed, one with its attendance stated, one answered an exam, one whose title may be an
    exam), a reminder, a journey, a notification and a pending request on a class; a series
    with an occurrence cancelled, one moved and one moved but never materialised. Up: one
    activity per class (same ids) and the references rewritten, the exceptions are rows. Down:
    the former tables come back (the differences of ``back_classes``)."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0027")
    engine = create_engine(scratch_url)
    day = midnight(TODAY + timedelta(days=3))
    long_uid = "x" * 488 + "@exemple.test"
    names = ("long", "gone", "stated", "exam", "doubt")
    ids = {name: uuid.uuid4() for name in names}
    source, series = uuid.uuid4(), uuid.uuid4()
    journey, notice, request = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    classes = [  # name, uid, recurrence id, hour, title, deleted
        ("long", long_uid, "2026-12-01T09:00:00+00:00", 8, "Analyse", False),
        ("gone", "gone@exemple.test", None, 10, "Chimie", True),
        ("stated", "stated@exemple.test", None, 12, "Physique", False),
        ("exam", "exam@exemple.test", None, 14, "Test de labo", False),
        ("doubt", "doubt@exemple.test", None, 16, "Contrôle", False),
    ]
    week = [day + timedelta(days=7 * n, hours=18) for n in range(3)]
    keys = [w.astimezone(TZ).replace(tzinfo=None).isoformat(timespec="minutes") for w in week]
    try:
        with engine.begin() as conn:

            def run(sql: str, **values: Any) -> None:
                conn.execute(text(sql), values)

            run(
                "INSERT INTO calendar_source (id, name, created_at) VALUES (:id, 'université', "
                ":at)",
                id=source,
                at=day - timedelta(days=30),
            )
            run(
                "INSERT INTO place (id, name, latitude, longitude) VALUES "
                "('campus', 'Campus', 50.85, 4.35)"
            )
            run("INSERT INTO place_alias (alias, place_id) VALUES ('auditoire a.1', 'campus')")
            for name, uid, recurrence, hour, title, deleted in classes:
                start = day + timedelta(hours=hour)
                run(
                    "INSERT INTO fixed_event (id, source_id, uid, recurrence_id, start_at, end_at, "
                    "summary, location, status, first_seen_at, updated_at, deleted_at) VALUES "
                    "(:id, :source, :uid, :rid, :start, :end, :title, 'Auditoire A.1', "
                    "'confirmed', :seen, :seen, :deleted)",
                    id=ids[name],
                    source=source,
                    uid=uid,
                    rid=recurrence,
                    start=start,
                    end=start + timedelta(minutes=110, seconds=30),
                    title=title,
                    seen=day - timedelta(days=30),
                    deleted=day - timedelta(days=1) if deleted else None,
                )
            run(
                "INSERT INTO class_attendance (event_id, absent, arrive_at, leave_at) VALUES "
                "(:id, false, :arrive, :leave)",
                id=ids["stated"],
                arrive=day + timedelta(hours=12, minutes=30),
                leave=day + timedelta(hours=13),
            )
            run(
                "INSERT INTO app_setting (key, value) VALUES ('exam_answers', "
                "CAST(:value AS jsonb))",
                value=json.dumps({"value": {"exam@exemple.test": True}}),
            )
            run(
                "INSERT INTO sync_run (id, source_id, started_at, window_start, window_end, "
                "status, added, removed, changed, restored, skipped) VALUES (:id, :source, "
                ":at, :at, :at, 'success', 5, 0, 0, 0, '{}'::jsonb)",
                id=uuid.uuid4(),
                source=source,
                at=day - timedelta(days=30),
            )
            run(
                "INSERT INTO reminder (id, message, target_type, target_id, offset_minutes) "
                "VALUES (:id, 'Calculatrice', 'event', :target, 30)",
                id=uuid.uuid4(),
                target=str(ids["long"]),
            )
            run(
                "INSERT INTO plan_item (id, kind, anchor, start_at, end_at, state, journey) "
                "VALUES (:id, 'travel', :anchor, :start, :start, 'routed', CAST(:journey AS "
                "jsonb))",
                id=journey,
                anchor=f"to:event:{ids['long']}",
                start=day + timedelta(hours=7),
                journey=json.dumps({"serves": [f"event:{ids['long']}"], "legs": []}),
            )
            run(
                "INSERT INTO notification (id, kind, title, message, dedupe_key, created_at) "
                "VALUES (:id, 'plan_issue', 'Tempo', 'lieu inconnu', :key, :at)",
                id=notice,
                key=f"issue:unknown_location:{digest(f'event:{ids["doubt"]}')}",
                at=day - timedelta(days=1),
            )
            details = {
                "user_id": "u",
                "conversation_id": "c",
                "steps": [
                    {
                        "name": "set_exam",
                        "arguments": {"event_id": f"event:{ids['doubt']}", "exam": True},
                        "ids": [],
                    }
                ],
            }
            run(
                "INSERT INTO proposal (id, kind, title, details, dedupe_key, status, created_at, "
                "user_id, conversation_id, expires_at) VALUES (:id, 'plan_changes', 'Examen', "
                "CAST(:details AS jsonb), 'request', 'pending', :at, 'u', 'c', :expires)",
                id=request,
                details=json.dumps(details),
                at=day - timedelta(days=1),
                expires=day + timedelta(days=1),
            )
            template = {
                "title": "Chorale",
                "kind": "personal",
                "scheduling": "fixed",
                "duration_minutes": 60,
                "remote": True,
            }
            run(
                "INSERT INTO recurrence_series (id, rrule, dtstart, timezone, template) VALUES "
                "(:id, 'FREQ=WEEKLY', :start, 'Europe/Brussels', CAST(:template AS jsonb))",
                id=series,
                start=week[0],
                template=json.dumps(template),
            )
            for n, (start, status) in enumerate(((week[0], "cancelled"), (week[1], "active"))):
                moved = start + timedelta(hours=n)  # the second one moved an hour later
                run(
                    "INSERT INTO activity (id, kind, title, duration_minutes, earliest_start_at, "
                    "latest_end_at, status, source, scheduling, remote, series_id, "
                    "occurrence_key, user_modified) VALUES (:id, 'personal', 'Chorale', 60, "
                    ":start, :end, :status, 'series', 'fixed', true, :series, :key, :changed)",
                    id=uuid.uuid4(),
                    start=moved,
                    end=moved + timedelta(hours=1),
                    status=status,
                    series=series,
                    key=keys[n],
                    changed=n == 1,
                )
            exceptions = [  # key, cancelled, overrides
                (keys[0], True, {}),
                (keys[1], False, {"start": (week[1] + timedelta(hours=1)).isoformat()}),
                (keys[2], False, {"start": (week[2] + timedelta(hours=2)).isoformat()}),
            ]
            for key, cancelled, overrides in exceptions:
                run(
                    "INSERT INTO recurrence_exception (id, series_id, occurrence_key, cancelled, "
                    "overrides) VALUES (:id, :series, :key, :cancelled, CAST(:overrides AS "
                    "jsonb))",
                    id=uuid.uuid4(),
                    series=series,
                    key=key,
                    cancelled=cancelled,
                    overrides=json.dumps(overrides),
                )
        loaded = snapshot(engine)
        command.upgrade(config, "0028")
        up = snapshot(engine)
        acts = {a["id"]: a for a in up["activity"]}
        long = acts[ids["long"]]
        assert long["source_ref"] == f"université|{long_uid}|2026-12-01T09:00:00+00:00"
        assert (long["kind"], long["scheduling"], long["duration_minutes"]) == (
            "class",
            "fixed",
            111,
        )
        assert long["place_id"] == "campus" and long["late_allowed"] is True
        assert "location" not in long  # translated before it is written
        assert acts[ids["gone"]]["status"] == "cancelled"
        assert (acts[ids["exam"]]["late_allowed"], acts[ids["exam"]]["user_modified"]) == (
            False,
            True,
        )
        assert acts[ids["doubt"]]["late_allowed"] is None
        assert [r["activity_id"] for r in up["class_attendance"]] == [ids["stated"]]
        assert "exam_answers" not in {r["key"] for r in up["app_setting"]}
        assert [r["source"] for r in up["sync_run"]] == ["université"]
        (reminder,) = up["reminder"]
        assert (reminder["target_type"], reminder["target_id"]) == ("activity", str(ids["long"]))
        (item,) = up["plan_item"]
        assert item["anchor"] == f"to:activity:{ids['long']}"
        assert item["journey"]["serves"] == [f"activity:{ids['long']}"]
        (note,) = up["notification"]
        assert note["dedupe_key"] == f"issue:unknown_location:{digest(f'activity:{ids["doubt"]}')}"
        (step,) = up["proposal"][0]["details"]["steps"]
        assert step["arguments"] == {"activity_id": f"activity:{ids['doubt']}", "exam": True}
        occurrences = sorted(
            (a for a in up["activity"] if a["series_id"] == series),
            key=lambda a: a["occurrence_key"],
        )
        assert [(a["status"], a["user_modified"]) for a in occurrences] == [
            ("cancelled", False),
            ("active", True),
            ("active", True),
        ]
        assert occurrences[2]["earliest_start_at"] == week[2] + timedelta(hours=2)
        assert occurrences[2]["latest_end_at"] == week[2] + timedelta(hours=3)
        command.downgrade(config, "0027")
        back = snapshot(engine)
        expected = {
            "calendar_source": [
                {
                    "id": uuid.uuid5(uuid.NAMESPACE_URL, "tempo:calendar_source:université"),
                    "name": "université",
                    "created_at": AnyInstant(),
                }
            ],
            "fixed_event": [
                {
                    **e,
                    "location": "Campus",  # the name of its place: the text is lost
                    "source_id": uuid.uuid5(uuid.NAMESPACE_URL, "tempo:calendar_source:université"),
                    "updated_at": AnyInstant(),
                    "deleted_at": None if e["deleted_at"] is None else AnyInstant(),
                }
                for e in loaded["fixed_event"]
            ],
        }
        for table, rows in expected.items():
            assert back[table] == rows, table
        for table in ("class_attendance", "reminder", "plan_item", "notification", "proposal"):
            assert back[table] == loaded[table], table
        assert {r["key"]: r["value"] for r in back["app_setting"]} == {
            r["key"]: r["value"] for r in loaded["app_setting"]
        }
        assert [r["source_id"] for r in back["sync_run"]] == [
            uuid.uuid5(uuid.NAMESPACE_URL, "tempo:calendar_source:université")
        ]
        assert sorted(
            (e["occurrence_key"], e["cancelled"], e["overrides"])
            for e in back["recurrence_exception"]
        ) == sorted(exceptions)
        assert {a["id"] for a in back["activity"]} == {
            a["id"] for a in up["activity"] if a["source"] != "ical"
        }
    finally:
        engine.dispose()


def test_0027_a_goal_keeps_its_period_under_way_both_ways(scratch_url: str) -> None:
    """0027: a goal whose target date was left behind (the worker had not renewed it) gets an
    occurrence for the period under way; down, a goal (created after the upgrade too) gives back
    the task of the period under way, never the farthest one materialised."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0026")
    engine = create_engine(scratch_url)
    monday = TODAY - timedelta(days=TODAY.weekday())
    stale, later = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO study_task (id, subject, effort_minutes, target_date, created_at, "
                    "kind, splittable, period) VALUES (:id, 'Lecture', 240, :target, :created, "
                    "'study', true, 'week')"
                ),
                {
                    "id": stale,
                    "target": monday - timedelta(days=8),
                    "created": midnight(monday - timedelta(days=21)),
                },
            )
        command.upgrade(config, "0027")
        up = snapshot(engine)
        now = datetime.now(TZ)
        (current,) = [
            a
            for a in up["activity"]
            if a["series_id"] == stale and a["earliest_start_at"] <= now < a["latest_end_at"]
        ]
        assert (current["id"], current["status"]) == (stale, "active")
        template = {
            "title": "Hebdo",
            "kind": "study",
            "scheduling": "flexible",
            "duration_minutes": 120,
            "session_min": 30,
            "session_max": 90,
            "per": "week",
            "remote": False,
        }
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO recurrence_series (id, rrule, dtstart, timezone, template) VALUES "
                    "(:id, 'FREQ=WEEKLY', :start, 'Europe/Brussels', CAST(:template AS jsonb))"
                ),
                {"id": later, "start": midnight(monday), "template": json.dumps(template)},
            )
            for week in range(3):
                start = midnight(monday + timedelta(weeks=week))
                conn.execute(
                    text(
                        "INSERT INTO activity (id, kind, title, duration_minutes, session_min, "
                        "session_max, earliest_start_at, latest_end_at, source, series_id, "
                        "occurrence_key) VALUES (:id, 'study', 'Hebdo', 120, 30, 90, :start, "
                        ":end, 'series', :series, :key)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "start": start,
                        "end": midnight(monday + timedelta(weeks=week + 1)),
                        "series": later,
                        "key": start.replace(tzinfo=None).isoformat(timespec="minutes"),
                    },
                )
        command.downgrade(config, "0026")
        targets = {t["id"]: t["target_date"] for t in snapshot(engine)["study_task"]}
        sunday = monday + timedelta(days=6)
        assert targets == {stale: sunday, later: sunday}
    finally:
        engine.dispose()


def test_0029_a_remote_activity_goes_there_and_back_by_own_means_and_back(
    scratch_url: str,
) -> None:
    """0029: a remote activity goes there and back by the user's own means (an inexact
    equivalence, decided), on its row, in the series templates and in the proposals (the
    arguments and results of their steps); down, ``remote`` = neither there nor back, the
    departure place lost."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0028")
    engine = create_engine(scratch_url)
    remote, near, series, draft = (uuid.uuid4() for _ in range(4))
    start = datetime(2026, 12, 8, 14, tzinfo=ZoneInfo("Europe/Brussels"))
    template = {"title": "Chorale", "kind": "personal", "duration_minutes": 60, "remote": True}
    step = {
        "name": "create_event",
        "arguments": {"title": "Visio", "remote": True},
        "ids": [],
        "result": {"activity": {"title": "Visio", "remote": False}},
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO place (id, name, latitude, longitude) VALUES "
                    "('pool', 'Piscine', 50.67, 4.62), ('friend', 'Chez Léa', 50.5, 4.5)"
                )
            )
            for row, flag in ((remote, True), (near, False)):
                conn.execute(
                    text(
                        "INSERT INTO activity (id, kind, title, duration_minutes, "
                        "earliest_start_at, latest_end_at, place_id, scheduling, remote) VALUES "
                        "(:id, 'personal', 'Kiné', 60, :start, :end, 'pool', 'fixed', :remote)"
                    ),
                    {"id": row, "start": start, "end": start + timedelta(hours=1), "remote": flag},
                )
            conn.execute(
                text(
                    "INSERT INTO recurrence_series (id, rrule, dtstart, timezone, template) VALUES "
                    "(:id, 'FREQ=WEEKLY', :start, 'Europe/Brussels', CAST(:template AS jsonb))"
                ),
                {"id": series, "start": start, "template": json.dumps(template)},
            )
            conn.execute(
                text(
                    "INSERT INTO proposal (id, kind, title, details, dedupe_key, status, "
                    "created_at) VALUES (:id, 'plan_changes', 'Visio', CAST(:details AS jsonb), "
                    "'visio', 'pending', :start)"
                ),
                {"id": draft, "start": start, "details": json.dumps({"plan_changes": [step]})},
            )
        command.upgrade(config, "0029")
        up = snapshot(engine)
        rows = {a["id"]: a for a in up["activity"]}
        assert {k: rows[remote][k] for k in ("travel_to", "travel_back", "depart_place_id")} == {
            "travel_to": False,
            "travel_back": False,
            "depart_place_id": None,
        }
        assert (rows[near]["travel_to"], rows[near]["travel_back"]) == (True, True)
        assert "remote" not in rows[remote]
        (stored,) = up["recurrence_series"]
        assert stored["template"] == {
            "title": "Chorale",
            "kind": "personal",
            "duration_minutes": 60,
            "travel_to": False,
            "travel_back": False,
        }
        (changes,) = (p["details"]["plan_changes"] for p in up["proposal"])
        assert changes[0]["arguments"] == {
            "title": "Visio",
            "travel_to": False,
            "travel_back": False,
        }
        assert changes[0]["result"]["activity"] == {
            "title": "Visio",
            "travel_to": True,
            "travel_back": True,
        }
        with engine.begin() as conn:  # what only the new schema says
            conn.execute(
                text("UPDATE activity SET depart_place_id = 'friend' WHERE id = :id"),
                {"id": remote},
            )
            conn.execute(
                text("UPDATE activity SET travel_back = false WHERE id = :id"), {"id": near}
            )
        command.downgrade(config, "0028")
        down = snapshot(engine)
        rows = {a["id"]: a for a in down["activity"]}
        assert (rows[remote]["remote"], rows[near]["remote"]) == (True, False)
        assert not {"travel_to", "travel_back", "depart_place_id"} & rows[remote].keys()
        assert down["recurrence_series"][0]["template"] == template
        assert down["proposal"][0]["details"] == {"plan_changes": [step]}
    finally:
        engine.dispose()


def test_0032_the_downgrade_brings_a_longer_access_back_to_240_min(scratch_url: str) -> None:
    config = alembic_config(scratch_url)
    command.upgrade(config, BASE_REVISION)
    engine = create_engine(scratch_url)
    try:
        load_fixture(engine)
        command.upgrade(config, "0032")
        with engine.begin() as conn:
            conn.execute(text("UPDATE place SET access_minutes = 300 WHERE id = 'res_sud'"))
            conn.execute(text("UPDATE temporary_access SET access_minutes = 241"))
        command.downgrade(config, "0031")
        with engine.connect() as conn:
            place = conn.scalar(text("SELECT access_minutes FROM place WHERE id = 'res_sud'"))
            temporary = set(conn.scalars(text("SELECT access_minutes FROM temporary_access")))
        assert (place, temporary) == (240, {240})
    finally:
        engine.dispose()


def places_and_aliases(
    engine: Engine,
) -> tuple[dict[str, tuple[str, float, float]], dict[str, str]]:
    """The places (name, coordinates) and the aliases stored."""
    with engine.connect() as conn:
        places = {
            row.id: (row.name, row.latitude, row.longitude)
            for row in conn.execute(text("SELECT id, name, latitude, longitude FROM place"))
        }
        aliases = {
            row.alias: row.place_id for row in conn.execute(text("SELECT * FROM place_alias"))
        }
    return places, aliases


def class_places(engine: Engine, *locations: str) -> dict[str, str | None]:
    """Where the iCal sync of the application at the head puts a class held at each location
    (its title)."""
    start = NOW + timedelta(days=1)
    events = [
        FixedEvent(f"{rank}@umons", start, start + timedelta(hours=2), location, location)
        for rank, location in enumerate(locations)
    ]
    with Session(engine) as session:
        window = (NOW, NOW + timedelta(days=30))
        apply_ics_sync(session, "umons", IcsImport(events), window, now=NOW)
        session.commit()
        rows = session.execute(select(ActivityRow.title, ActivityRow.place_id))
        return {row.title: row.place_id for row in rows}


def test_0033_an_empty_database_gets_every_umons_building_and_back(scratch_url: str) -> None:
    """0033 on a new database: a place per building, its codes as aliases; a room of iCal finds
    its building by the code (« Cha.BioPark » is « Cha »: Biopark has no code of its own, its
    classes go to the Charleroi campus). Down: every building goes, as none is used."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0032")
    engine = create_engine(scratch_url)
    try:
        buildings = umons_buildings(engine)
        assert len(buildings) == 26 and len({b[0] for b in buildings}) == 26
        command.upgrade(config, "0033")
        assert places_and_aliases(engine) == (
            {b[0]: (b[1], b[2], b[3]) for b in buildings},
            {code.casefold(): b[0] for b in buildings for code in b[4]},
        )
        command.downgrade(config, "0032")
        assert places_and_aliases(engine) == ({}, {})
        command.upgrade(config, "0033")
        assert class_places(
            engine, "NiDeVinci.Vaughan", "NiVésale.LaFontaine", "Cha.BioPark.GrandTP"
        ) == {
            "NiDeVinci.Vaughan": "umons_nimy_de_vinci",
            "NiVésale.LaFontaine": "umons_nimy_vesale",
            "Cha.BioPark.GrandTP": "umons_charleroi",
        }
    finally:
        engine.dispose()


def test_0033_a_known_place_takes_its_building_code_and_keeps_it_down(scratch_url: str) -> None:
    """0033 overwrites nothing: a code goes to the place that already names it (an alias, the
    building of a room alias, its name; the first by identifier), the other codes of a building
    to its known place (its identifier taken, else one naming one of its codes, else one at its
    coordinates); only the buildings without a known place are added. Every alias of a room
    (with a dot) goes: the place of « nidevinci.vaughan » now carries « nidevinci », which the
    iCal sync finds; « auditoire a.1 » names no building, its link is lost. Down: a building
    added goes unless used (a class, a series) or changed by the user; the codes given to known
    places stay, the aliases of rooms do not come back."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0032")
    engine = create_engine(scratch_url)
    try:
        buildings = {b[0]: b for b in umons_buildings(engine)}
        parc_22 = buildings["umons_parc_22"]
        known = {
            "nimy": ("Campus de Nimy (exemple)", 50.47, 3.96),
            "vinci": ("Labo De Vinci (exemple)", 50.48, 3.97),
            "umons_warocque": ("Chez Léa (exemple)", 50.4, 3.9),  # an identifier taken
            "parc": ("Parc (exemple)", parc_22[2], parc_22[3]),  # at a building's coordinates
            "cerf": ("Cerf Blanc (exemple)", 50.459, 3.951),
            "bsm": ("NiBSM", 50.6, 4.1),  # named by a code
            "pentagone": ("Pentagone (exemple)", 50.61, 4.11),
            "labo": ("Labo (exemple)", 50.5, 4.0),
        }
        rooms = {
            "nidevinci.vaughan": "nimy",
            "niga.curie": "nimy",
            "campus nimy": "nimy",
            "nidevinci.russel": "vinci",
            "pa.cerfblanc.3-4": "cerf",
            "nip": "pentagone",  # the code itself
            "auditoire a.1": "labo",
        }
        with engine.begin() as conn:
            for place_id, (name, latitude, longitude) in known.items():
                conn.execute(
                    text(
                        "INSERT INTO place (id, name, latitude, longitude) "
                        "VALUES (:id, :name, :latitude, :longitude)"
                    ),
                    {"id": place_id, "name": name, "latitude": latitude, "longitude": longitude},
                )
            for alias, place_id in rooms.items():
                conn.execute(
                    text("INSERT INTO place_alias (alias, place_id) VALUES (:alias, :place_id)"),
                    {"alias": alias, "place_id": place_id},
                )
        command.upgrade(config, "0033")
        reused = {
            "umons_nimy_de_vinci",
            "umons_nimy_grands_amphis",
            "umons_warocque",
            "umons_parc_22",
            "umons_parc_autres",
            "umons_nimy_bsm",
            "umons_nimy_pentagone",
        }
        added = {i: (b[1], b[2], b[3]) for i, b in buildings.items() if i not in reused}
        given = {
            "campus nimy": "nimy",
            "nidevinci": "nimy",
            "niga": "nimy",
            "wa": "umons_warocque",
            "pa22": "parc",
            "pa": "cerf",
            "pa19": "cerf",
            "pa26": "cerf",
            "nibsm": "bsm",
            "nip": "pentagone",
        }
        codes = {code.casefold(): i for i in added for code in buildings[i][4]}
        assert places_and_aliases(engine) == (known | added, given | codes)
        assert class_places(
            engine, "NiDeVinci.Vaughan", "NiDeVinci.Russel", "NiB4.R1", "Wa.211W", "Auditoire A.1"
        ) == {
            "NiDeVinci.Vaughan": "nimy",
            "NiDeVinci.Russel": "nimy",
            "NiB4.R1": "umons_nimy_b4",
            "Wa.211W": "umons_warocque",
            "Auditoire A.1": None,
        }
        weekly = {"title": "Sport", "kind": "training", "place_id": "umons_joncquois"}
        with engine.begin() as conn:  # a use known by JSON only, a building changed
            conn.execute(
                text(
                    "INSERT INTO recurrence_series (id, rrule, dtstart, timezone, template) VALUES "
                    "(:id, 'FREQ=WEEKLY', :start, 'Europe/Brussels', CAST(:template AS jsonb))"
                ),
                {"id": uuid.uuid4(), "start": NOW, "template": json.dumps(weekly)},
            )
            conn.execute(text("UPDATE place SET name = 'Congrès' WHERE id = 'umons_pcm'"))
        command.downgrade(config, "0032")
        kept = {
            "umons_nimy_b4": added["umons_nimy_b4"],  # a class's place
            "umons_joncquois": added["umons_joncquois"],
            "umons_pcm": ("Congrès", *added["umons_pcm"][1:]),
        }
        assert places_and_aliases(engine) == (
            known | kept,
            given | {"nib4": "umons_nimy_b4", "jo": "umons_joncquois", "pcm": "umons_pcm"},
        )
    finally:
        engine.dispose()


def test_0035_moves_the_alternation_and_refuses_a_lossy_downgrade(scratch_url: str) -> None:
    """0035 with a stated Friday still ahead and a time of every change: the rotation is read
    the same before that Friday (the rhythm already runs), the time becomes the setting of every
    change, the times of one date go; the downgrade gives the alternation back, and refuses
    unequal rhythms rather than lose them."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0034")
    engine = create_engine(scratch_url)
    alternation = {
        "residences": ["mum", "dad"],
        "first_day": "2026-12-18",
        "switch_at": "18:00",
        "period_days": 7,
    }
    stored = {"residence_alternation": alternation, "residence_switches": {"2026-12-18": "09:00"}}
    try:
        with engine.begin() as conn:
            for place_id, latitude in (("mum", 50.1), ("dad", 50.2)):
                conn.execute(
                    text(
                        "INSERT INTO place (id, name, latitude, longitude) "
                        "VALUES (:id, :id, :latitude, 4)"
                    ),
                    {"id": place_id, "latitude": latitude},
                )
            for key, value in stored.items():
                conn.execute(
                    text(
                        "INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"
                    ),
                    {"key": key, "value": json.dumps({"value": value})},
                )
        command.upgrade(config, "0035")
        migrated = snapshot(engine)
        assert sorted(
            (r["place_id"], r["start_day"], r["length_days"], r["every_days"])
            for r in migrated["base_location"]
        ) == [("dad", date(2026, 12, 25), 7, 14), ("mum", date(2026, 12, 18), 7, 14)]
        assert {r["key"]: r["value"] for r in migrated["app_setting"]} == {
            "residence_switch_at": {"value": "18:00"}
        }
        command.upgrade(config, "head")  # read by the application as it is now
        with Session(engine) as session:
            where = read(session, "get_location", at="2026-12-11T19:00")
            assert (where["place_id"], where["position"]) == ("dad", "residence")
            assert read(session, "get_location", at="2026-12-18T17:00")["place_id"] == "dad"
            assert read(session, "get_location", at="2026-12-18T18:00")["place_id"] == "mum"
        command.downgrade(config, "0034")
        back = {r["key"]: r["value"] for r in snapshot(engine)["app_setting"]}
        assert back == {"residence_alternation": {"value": alternation}}
        command.upgrade(config, "0035")
        with engine.begin() as conn:  # the father's one weekend in two
            conn.execute(text("DELETE FROM base_location"))
            conn.execute(
                text(
                    "INSERT INTO base_location (id, place_id, start_day, length_days, every_days) "
                    "VALUES (gen_random_uuid(), 'dad', '2026-12-18', 2, 14), "
                    "(gen_random_uuid(), 'mum', '2026-12-20', 12, 14)"
                )
            )
        with pytest.raises(RuntimeError, match="downgrade refused"):
            command.downgrade(config, "0034")
        assert len(snapshot(engine)["base_location"]) == 2
    finally:
        engine.dispose()


def test_0035_an_alternation_naming_a_residence_twice_gives_no_row(scratch_url: str) -> None:
    """An inherited alternation citing the same residence twice writes no base location, like
    one naming a deleted place; the time of every change is kept."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0034")
    engine = create_engine(scratch_url)
    alternation = {
        "residences": ["mum", "mum"],
        "first_day": "2026-12-18",
        "switch_at": "18:00",
        "period_days": 7,
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO place (id, name, latitude, longitude) "
                    "VALUES ('mum', 'mum', 50.1, 4)"
                )
            )
            conn.execute(
                text("INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"),
                {"key": "residence_alternation", "value": json.dumps({"value": alternation})},
            )
        command.upgrade(config, "0035")
        migrated = snapshot(engine)
        assert migrated["base_location"] == []
        assert {r["key"]: r["value"] for r in migrated["app_setting"]} == {
            "residence_switch_at": {"value": "18:00"}
        }
    finally:
        engine.dispose()


def test_0036_a_planned_location_goes_there_and_back_by_default(scratch_url: str) -> None:
    """0036: a planned location stated before has its journeys there and back (the defaults);
    the unread setting ``home_place_id`` goes. The downgrade drops the two columns, the
    planned location stays; the setting does not come back."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0035")
    engine = create_engine(scratch_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO place (id, name, latitude, longitude) "
                    "VALUES ('mum', 'mum', 50.1, 4)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO planned_location (id, place_id, start_at, end_at) VALUES "
                    "(gen_random_uuid(), 'mum', '2026-12-18T09:15Z', '2026-12-18T15:00Z')"
                )
            )
            conn.execute(
                text("INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"),
                {"key": "home_place_id", "value": json.dumps({"value": "mum"})},
            )
        command.upgrade(config, "0036")
        migrated = snapshot(engine)
        assert [
            (r["place_id"], r["travel_to"], r["travel_back"]) for r in migrated["planned_location"]
        ] == [("mum", True, True)]
        assert migrated["app_setting"] == []
        with engine.begin() as conn:
            conn.execute(text("UPDATE planned_location SET travel_back = false"))
        command.downgrade(config, "0035")
        back = snapshot(engine)
        assert [r["place_id"] for r in back["planned_location"]] == ["mum"]
        assert not {"travel_to", "travel_back"} & back["planned_location"][0].keys()
        assert back["app_setting"] == []
    finally:
        engine.dispose()


def test_0037_study_sessions_at_the_former_defaults_take_the_new_ones_and_back(
    scratch_url: str,
) -> None:
    """0037: a split study or task activity, or such a series template, still at the former
    default sessions (30 to 90 minutes) takes the new ones (60 to 120); stated bounds and one
    block keep theirs. The downgrade gives the former defaults back, under the same
    conditions."""
    config = alembic_config(scratch_url)
    command.upgrade(config, "0036")
    engine = create_engine(scratch_url)
    activities = [
        ("study", "Former", 30, 90),
        ("study", "Stated", 45, 90),
        ("task", "Task", 30, 90),
        ("study", "Block", None, None),
    ]
    templates = [
        {"kind": "study", "title": "Weekly", "per": "week", "session_min": 30, "session_max": 90},
        {"kind": "task", "title": "Chores", "per": "week", "session_min": 30, "session_max": 90},
    ]
    try:
        with engine.begin() as conn:
            for kind, title, low, high in activities:
                conn.execute(
                    text(
                        "INSERT INTO activity (id, kind, title, duration_minutes, session_min, "
                        "session_max, earliest_start_at, latest_end_at) VALUES "
                        "(gen_random_uuid(), :kind, :title, 180, :low, :high, "
                        "'2026-12-08T08:00Z', '2026-12-20T00:00Z')"
                    ),
                    {"kind": kind, "title": title, "low": low, "high": high},
                )
            for template in templates:
                conn.execute(
                    text(
                        "INSERT INTO recurrence_series (id, rrule, dtstart, timezone, template) "
                        "VALUES (gen_random_uuid(), 'FREQ=WEEKLY', '2026-12-07T00:00Z', "
                        "'Europe/Brussels', CAST(:template AS jsonb))"
                    ),
                    {"template": json.dumps(template)},
                )
        before = snapshot(engine)

        def bounds(state: Snapshot) -> dict[str, tuple[int | None, int | None]]:
            found = {r["title"]: (r["session_min"], r["session_max"]) for r in state["activity"]}
            for row in state["recurrence_series"]:
                template = row["template"]
                found[template["title"]] = (template["session_min"], template["session_max"])
            return found

        command.upgrade(config, "0037")
        assert bounds(snapshot(engine)) == {
            "Former": (60, 120),
            "Stated": (45, 90),
            "Task": (60, 120),
            "Block": (None, None),
            "Weekly": (60, 120),
            "Chores": (60, 120),
        }
        command.downgrade(config, "0036")
        assert differences(before, snapshot(engine)) == []
    finally:
        engine.dispose()
