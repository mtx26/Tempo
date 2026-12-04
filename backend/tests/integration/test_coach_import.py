"""M5b on a REAL PostgreSQL: coach .docx plans imported, updated without duplicates, confirmed
and planned with the coach's order (synthetic fixtures)."""

import itertools
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.assistant.catalog import OpContext, pending_question, run_operation
from tempo.config import Settings
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    NotificationRow,
    PlaceRow,
    ProposalRow,
)
from tempo.db.store import set_setting
from tempo.planning.service import replan
from tempo.sync.coach_import import PlanImport, apply_weekly_plan
from tempo.sync.coach_plan import parse_plan_docx
from tempo.sync.training_mail import MailMessage
from tempo.worker.jobs import training_mail_job
from tests.docx_fixtures import EXAMPLE_WEEK, THEME, plan_docx
from tests.integration.conftest import reset, study_hours
from tests.integration.test_assistant import (
    ScriptedModels,
    assistant,
    response,
    say,
    tool_use,
)
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TODAY = date(2026, 11, 20)  # Friday before the plan's week (23..29/11/2026)


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def import_plan(
    sessions: sessionmaker[Session], data: bytes, origin: str, today: date = TODAY
) -> PlanImport:
    with sessions() as s:
        report = apply_weekly_plan(
            s, parse_plan_docx(data, today), tz=TZ, today=today, origin=origin
        )
        s.commit()
        return report


def rows(sessions: sessionmaker[Session]) -> list[ActivityRow]:
    """The sessions of the coach, by their day (``source_ref`` = ``<monday>:<weekday>``)."""
    with sessions() as s:
        return list(s.scalars(select(ActivityRow).order_by(ActivityRow.source_ref)))


def day_of(row: ActivityRow) -> date:
    monday, weekday = str(row.source_ref).split(":")
    return date.fromisoformat(monday) + timedelta(days=int(weekday))


def coach(sessions: sessionmaker[Session], row: ActivityRow) -> list[tuple[bool, Any]]:
    """The coach's conditions of a session: (wanted, ranges)."""
    with sessions() as s:
        found = s.scalars(
            select(ConditionRow).where(
                ConditionRow.activity_id == row.id, ConditionRow.source == "coach"
            )
        )
        return sorted(((c.wanted, c.ranges) for c in found), key=lambda c: c[0])


def test_import_then_resend_unchanged_modified_and_shortened(
    sessions: sessionmaker[Session],
) -> None:
    import_plan(sessions, plan_docx(), "m1")
    first = rows(sessions)
    assert [(r.title, r.status, r.duration_minutes) for r in first] == [
        ("Test VMA", "to_confirm", None),
        ("Endurance Fondamentale", "active", 75),
        ("Sortie Longue", "active", 85),
    ]
    # The suggested day (wanted soft) and the order (never before the end of the earlier
    # sessions of the week) are the coach's conditions.
    vma, ef, long = first
    assert coach(sessions, vma) == [(True, [{"days": [2]}])]
    assert coach(sessions, ef) == [(False, [{"after": str(vma.id)}]), (True, [{"days": [4]}])]
    assert coach(sessions, long) == [
        (False, [{"after": str(vma.id)}, {"after": str(ef.id)}]),
        (True, [{"days": [6]}]),
    ]

    # Identical re-send, later in the week: nothing duplicated, nothing changed (its week).
    resent = import_plan(sessions, plan_docx(), "m2", today=date(2026, 11, 24))
    assert [r.id for r in rows(sessions)] == [r.id for r in first]
    assert (resent.created, resent.updated) == ([], [])

    week = {k: list(v) for k, v in EXAMPLE_WEEK.items()}
    week[THEME][4] = "Endurance fondamentale 1h05'"
    week[THEME][6] = ""
    week["Objectif"][6] = ""
    week["Contenu"][6] = ""
    import_plan(sessions, plan_docx(week=week), "m3")
    after = rows(sessions)
    assert len(after) == 2
    assert after[1].id == first[1].id and after[1].duration_minutes == 65  # updated in place
    with sessions() as s:
        kinds = [n.kind for n in s.scalars(select(NotificationRow))]
    assert kinds.count("coach_plan") == 2 and "coach_plan_confirm" in kinds


def test_user_edits_are_never_overwritten(sessions: sessionmaker[Session]) -> None:
    import_plan(sessions, plan_docx(), "m1")
    with sessions() as s:
        row = s.scalars(select(ActivityRow).where(ActivityRow.duration_minutes == 75)).one()
        row.notes, row.user_modified = "ma version", True
        s.commit()
    week = {k: list(v) for k, v in EXAMPLE_WEEK.items()}
    week[THEME][4] = "Endurance fondamentale 1h05'"
    import_plan(sessions, plan_docx(week=week), "m2")
    edited = next(r for r in rows(sessions) if day_of(r) == date(2026, 11, 27))
    assert edited.notes == "ma version" and edited.duration_minutes == 75
    with sessions() as s:
        assert any(n.kind == "coach_plan_conflict" for n in s.scalars(select(NotificationRow)))


def test_protected_sessions_are_never_overwritten_nor_removed(
    sessions: sessionmaker[Session],
) -> None:
    """A session the user edited or completed keeps its version: a change of the coach becomes
    a proposal (the coach's version and day), a removal is only told."""
    import_plan(sessions, plan_docx(), "m1")
    vma, ef, long = rows(sessions)
    with sessions() as s:
        s.get_one(ActivityRow, ef.id).user_modified = True
        s.get_one(ActivityRow, long.id).status = "done"
        s.commit()
    week = {k: list(v) for k, v in EXAMPLE_WEEK.items()}
    week[THEME][4] = "Endurance fondamentale 1h05'"
    for cells in week.values():
        cells[6] = ""  # Sunday dropped
    import_plan(sessions, plan_docx(week=week), "m2")
    after = {r.id: r for r in rows(sessions)}
    assert set(after) == {vma.id, ef.id, long.id}
    assert after[ef.id].duration_minutes == 75
    with sessions() as s:
        proposal = s.scalars(select(ProposalRow)).one()
        told = {n.kind: n.message for n in s.scalars(select(NotificationRow))}
    assert proposal.kind == "coach_plan_change"
    assert proposal.title == "Le coach a modifié « Endurance fondamentale 1h05' » (27/11)"
    assert proposal.details["activity_id"] == str(ef.id)
    assert proposal.details["values"]["duration_minutes"] == 65
    assert proposal.details["values"]["preferred_day"] == "2026-11-27"
    assert proposal.details["previous"] == {"title": ef.title, "notes": ef.notes}
    assert "Sortie Longue (retirée du plan)" in told["coach_plan_conflict"]


@pytest.mark.parametrize("content", ["1h00\u2019\nCross régional", "Cross régional"])
def test_a_confirmed_race_resent_unchanged_gives_no_proposal(
    sessions: sessionmaker[Session], content: str
) -> None:
    """The user's own changes (here the confirmation of a race) are never the coach's: only a
    change of the coach becomes a proposal, once per version."""
    week = {k: list(v) for k, v in EXAMPLE_WEEK.items()}
    week[THEME][5] = "Cross"
    week["Contenu"][5] = content
    import_plan(sessions, plan_docx(week=week), "m1")
    with sessions() as s:
        race = s.scalars(select(ActivityRow).where(ActivityRow.kind == "race")).one()
        context = OpContext(
            session=s, now=datetime(2026, 11, 20, 9, tzinfo=TZ), tz=TZ, actor="test"
        )
        confirmed = run_operation(
            context,
            "confirm_activity",
            {"activity_id": str(race.id), "duration_minutes": 60, "start": "2026-11-28T10:00"},
        )
        assert confirmed["ok"], confirmed
        s.commit()
    import_plan(sessions, plan_docx(week=week), "m2")
    with sessions() as s:
        assert s.scalars(select(ProposalRow)).all() == []
        assert s.get_one(ActivityRow, race.id).status == "active"
    week["Objectif"][5] = "Championnat"
    import_plan(sessions, plan_docx(week=week), "m3")
    import_plan(sessions, plan_docx(week=week), "m4")
    with sessions() as s:
        assert len(s.scalars(select(ProposalRow)).all()) == 1


def test_an_element_received_before_0030_is_compared_with_its_columns_once(
    sessions: sessionmaker[Session],
) -> None:
    """The version received before migration 0030 is not known: a protected session is then
    compared with its columns (a proposal when they differ), then with the version kept."""
    import_plan(sessions, plan_docx(), "m1")
    with sessions() as s:
        ef = s.scalars(select(ActivityRow).where(ActivityRow.duration_minutes == 75)).one()
        ef.received, ef.user_modified, ef.notes = None, True, "ma version"
        long = s.scalars(select(ActivityRow).where(ActivityRow.duration_minutes == 85)).one()
        long.received, long.user_modified = None, True
        s.commit()
    import_plan(sessions, plan_docx(), "m2")
    import_plan(sessions, plan_docx(), "m3")
    with sessions() as s:
        proposals = s.scalars(select(ProposalRow)).all()
        assert [p.details["activity_id"] for p in proposals] == [str(ef.id)]
        assert s.get_one(ActivityRow, ef.id).received is not None


def test_past_days_are_skipped(sessions: sessionmaker[Session]) -> None:
    import_plan(sessions, plan_docx(), "m1", today=date(2026, 11, 28))
    assert [day_of(r) for r in rows(sessions)] == [date(2026, 11, 29)]


def test_confirm_api_and_planning_respects_order(
    database_url: str, sessions: sessionmaker[Session]
) -> None:
    import_plan(sessions, plan_docx(), "m1")
    with sessions() as s:
        s.add(PlaceRow(id="home", name="Kot", latitude=50.67, longitude=4.61))
        s.flush()
        study_hours(s)
        set_setting(
            s,
            "residence_alternation",
            {
                "residences": ["home"],
                "first_day": "2026-01-02",
                "switch_at": "12:00",
                "period_days": 7,
            },
        )
        set_setting(s, "horizon_days", 10)
        s.commit()
    now = datetime(2026, 11, 22, 18, tzinfo=TZ).astimezone(UTC)
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.clock = lambda: now
    with TestClient(app) as api:
        summary = api.post("/v1/operations/get_summary", json={}, headers=AUTH).json()
        assert [a["kind"] for a in summary["result"]["to_confirm"]] == ["training"]
        vma = next(
            a
            for a in api.post("/v1/operations/list_activities", json={}, headers=AUTH).json()[
                "result"
            ]["activities"]
            if a["status"] == "to_confirm"
        )
        rules = api.post("/v1/operations/get_rules", json={}, headers=AUTH).json()["result"]
        suggested = [c for c in rules["conditions"] if c["activity_id"] == vma["id"]]
        assert [(c["source"], c["ranges"]) for c in suggested] == [("coach", [{"days": [2]}])]

        def confirm(minutes: int) -> Any:
            return api.post(
                "/v1/operations/confirm_activity",
                json={"activity_id": vma["id"], "duration_minutes": minutes},
                headers=AUTH,
            )

        assert confirm(0).status_code == 422  # never a guessed or empty duration
        ok = confirm(50)
        assert ok.status_code == 200 and ok.json()["result"]["activity"]["status"] == "active"
        again = confirm(50)
        assert again.status_code == 422 and "déjà" in again.json()["detail"]
    with sessions() as s:
        version = replan(s, FakeRouting(), now, TZ, reason="coach plan")
        s.commit()
        assert version.state == "active", version.summary["issues"]
    placed = sorted((r.start_at, day_of(r)) for r in rows(sessions) if r.start_at)
    assert [day for _, day in placed] == sorted(day for _, day in placed)  # the coach's order
    days = [start.astimezone(TZ).date() for start, _ in placed]
    assert days == [date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 29)]
    assert all((b - a) >= timedelta(days=2) for a, b in itertools.pairwise(days))


def test_coach_email_with_docx_attachment(sessions: sessionmaker[Session]) -> None:
    message = MailMessage(
        "<plan@coach>",
        "coach@club.be",
        "plan",
        "Confirme la réception",
        (("Plan Matis (1).docx", plan_docx()),),
    )
    now = datetime(2026, 11, 20, 8, tzinfo=UTC)
    stats = training_mail_job(sessions, _Mail([message]), now, TZ, None)
    assert stats["trainings"] == 3 and stats["failed"] == 0
    assert len(rows(sessions)) == 3
    broken = MailMessage("<bad@coach>", "coach@club.be", "plan", "x", (("p.docx", b"junk"),))
    training_mail_job(sessions, _Mail([broken]), now, TZ, None)
    with sessions() as s:
        assert any(n.kind == "coach_plan_unreadable" for n in s.scalars(select(NotificationRow)))


def test_plan_with_an_unclear_week_waits_for_the_users_answer(
    sessions: sessionmaker[Session],
) -> None:
    """No import is lost on an unclear week: the plan waits as a proposal, its question is
    asked at the next exchange, and the answer (a day of the week, its Monday used) imports
    it: the model records the user's answer with ``decide_proposal``."""
    message = MailMessage(
        "<unclear@coach>",
        "coach@club.be",
        "plan",
        "",
        (("Plan.docx", plan_docx(week_range="Programme de la semaine")),),
    )
    now = datetime(2026, 11, 20, 8, tzinfo=UTC)
    stats = training_mail_job(sessions, _Mail([message]), now, TZ, None)
    assert stats["proposals"] == 1 and stats["trainings"] == 0 and not rows(sessions)
    with sessions() as s:
        context = OpContext(
            session=s, now=now, tz=TZ, actor="assistant", routing=FakeRouting(), user_id="u"
        )
        waiting = pending_question(s)
        assert waiting is not None and "Plan.docx" in waiting["question"]
        assert waiting["question"].endswith("quel est le lundi de cette semaine ?")
        plan = s.scalars(select(ProposalRow).where(ProposalRow.kind == "coach_plan")).one()
        answer = {"proposal_id": str(plan.id), "approve": True, "week_start": "2026-11-25"}
        model = ScriptedModels(
            response(tool_use("decide_proposal", answer)), response(say("Importé."))
        )
        answered = assistant(model).reply(context, "c'est la semaine du 25 novembre", [])
        assert answered.status == "completed", answered
        s.commit()
        assert pending_question(s) is None
    days = [day_of(r) for r in rows(sessions)]
    assert days == [date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 29)]


class _Mail:
    def __init__(self, messages: list[MailMessage]) -> None:
        self.messages = messages

    def fetch(self, since: date) -> list[MailMessage]:
        return self.messages
