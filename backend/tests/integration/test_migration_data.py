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
  (identifiers of the loaded rows must come back through them).

The round trip is always the same: after downgrading to 0012, every table equals what was
loaded, row by row (JSON compared as objects).
"""

import json
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from tempo.assistant.catalog import OpContext, run_operation
from tempo.assistant.pending import active_requests
from tempo.db.migrations import alembic_config
from tempo.db.store import replan_request
from tempo.planning.service import build_input
from tempo.worker.jobs import replan_due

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


UPGRADE_CHECKS: dict[str, Callable[[Engine, Snapshot], None]] = {"0013": dated_data_typed}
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


def expected_schedule_ids(loaded: Snapshot, start: datetime, end: datetime) -> set[str]:
    """Items ``get_schedule`` must show in ``[start, end)``, derived from the loaded rows."""
    active = {v["id"] for v in loaded["schedule_version"] if v["state"] == "active"}
    ids = {
        f"block:{b['id']}"
        for b in loaded["study_block"]
        if (b["locked"] or b["schedule_version_id"] in active)
        and b["state"] in ("planned", "missed", "partial")
        and b["end_at"] > start
        and b["start_at"] < end
    }
    ids |= {
        f"event:{e['id']}"
        for e in loaded["fixed_event"]
        if e["deleted_at"] is None
        and e["status"] != "cancelled"
        and e["end_at"] > start
        and e["start_at"] < end
    }
    for a in loaded["activity"]:
        begins = a["earliest_start_at"] if a["scheduling"] == "fixed" else a["planned_start_at"]
        if a["status"] != "active" or begins is None or a["duration_minutes"] is None:
            continue
        if begins + timedelta(minutes=a["duration_minutes"]) > start and begins < end:
            ids.add(f"activity:{a['id']}")
    return ids


def head_reads(engine: Engine, loaded: Snapshot) -> None:
    """The application reads the state migrated to the head: nothing raises and the loaded
    rows come back through their identifiers."""
    first, last = datetime(2026, 10, 19, tzinfo=TZ), datetime(2026, 12, 20, tzinfo=TZ)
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
        tasks = read(session, "list_tasks", include_archived=True)["tasks"]
        assert {t["id"] for t in tasks} == {str(t["id"]) for t in loaded["study_task"]}
        open_tasks = read(session, "list_tasks")["tasks"]
        assert {t["id"] for t in open_tasks} == {
            str(t["id"]) for t in loaded["study_task"] if not t["archived"]
        }
        assert len(loaded["activity"]) < 100  # list_activities returns at most 100 rows
        activities = read(session, "list_activities", include_inactive=True)["activities"]
        assert {a["id"] for a in activities} == {str(a["id"]) for a in loaded["activity"]}
        for start, end in (
            (first, datetime(2026, 11, 20, tzinfo=TZ)),
            (datetime(2026, 12, 1, tzinfo=TZ), last),
        ):
            items = read(session, "get_schedule", start=start.isoformat(), end=end.isoformat())[
                "items"
            ]
            shown = {i["id"] for i in items if i["type"] != "travel"}
            assert shown == expected_schedule_ids(loaded, start, end), (start, end)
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
    as they were, the planner applies the refusal of the day and sees the waiting request."""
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
        assert activity not in requested  # refused today: not placed again before tomorrow


HEAD_READS: Callable[[Engine, Snapshot], None] = dated_data_reads
"""Replace the function (or wrap it) when a step changes what the operations return."""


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
        command.downgrade(config, BASE_REVISION)
        assert differences(loaded, snapshot(engine)) == []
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
