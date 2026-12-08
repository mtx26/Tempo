"""A turn driven call by call (``requests.turn_call``), the way Lia drives Tempo: what only this
way shows. The rest of its behaviour is the conversation corpus, run with both ways
(``conftest.pilot``)."""

import json
from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tempo.application.conversation import LiveTurn, ProtocolTurn, TurnPort
from tempo.application.requests import TurnState, end_turn, model_tools, start_turn, turn_call
from tempo.assistant.catalog import OpContext, run_operation
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    PlanItemRow,
    ProposalRow,
    RecurrenceSeriesRow,
    ScheduleVersion,
)
from tempo.planning.service import replan
from tests.integration.test_assistant import (
    ScriptedModels,
    assistant,
    decision_turn,
    response,
    say,
    tool_use,
)
from tests.integration.test_planning_service import NOW, TZ, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration

STUDY = {
    "kind": "study",
    "title": "Physique",
    "duration_minutes": 120,
    "splittable": True,
    "deadline": "2026-12-11",
}


def context(session: Session) -> OpContext:
    return OpContext(
        session=session, now=NOW, tz=TZ, actor="assistant", routing=FakeRouting(), user_id="student"
    )


@pytest.fixture
def replans(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """How many re-plans ran (each one is a full computation of the solver)."""
    count: Counter[str] = Counter()

    def counted(*args: Any, **kwargs: Any) -> Any:
        count["replan"] += 1
        return replan(*args, **kwargs)

    monkeypatch.setattr("tempo.assistant.catalog.replan", counted)
    return count


def test_a_simulated_call_leaves_no_trace(session: Session) -> None:
    """A call that does not end the turn is undone: no activity, request, audit or version;
    the state, through JSON, keeps the identifiers its change created."""
    seed(session)
    session.flush()
    before = {
        table: session.scalar(select(func.count()).select_from(table))
        for table in (ActivityRow, ProposalRow, AuditEntry, ScheduleVersion)
    }
    ctx = context(session)
    _, state = start_turn(ctx, "ajoute 2 h de physique")
    outcome, state = turn_call(ctx, state, "create_event", STUDY, 1)
    assert isinstance(outcome, dict) and outcome["ok"], outcome
    state = TurnState.model_validate(json.loads(state.model_dump_json()))
    assert state.calls[0].ids == [outcome["result"]["activity"]["id"]]
    assert {
        table: session.scalar(select(func.count()).select_from(table)) for table in before
    } == before
    assert ctx.changed == []
    # the identifiers stay those the model read: the preview names the same activity
    reply = end_turn(ctx, state, "C'est prêt.")
    assert reply.status == "pending_confirmation"
    row = session.get(ProposalRow, reply.proposal_id)
    assert row is not None
    assert row.details["plan_changes"][0]["ids"] == state.calls[0].ids


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        # « recalcule » alone: published once, at the end of the turn
        ([response(tool_use("plan_now", {})), response(say("Voilà."))], 1),
        # a change then a re-plan: one preview computation, as in the process
        (
            [
                response(tool_use("create_event", STUDY)),
                response(tool_use("plan_now", {})),
                response(say("Prêt.")),
            ],
            1,
        ),
        # « et si » after a change: the simulation, then the preview
        (
            [
                response(tool_use("create_event", STUDY)),
                response(tool_use("plan_now", {"dry_run": True})),
                response(say("Voici.")),
            ],
            2,
        ),
        # a global re-plan, then a local one: both published at the end, as in the process
        (
            [
                response(tool_use("plan_now", {"mode": "global"})),
                response(tool_use("plan_now", {})),
                response(say("Voilà.")),
            ],
            3,
        ),
    ],
)
@pytest.mark.parametrize("turns", [LiveTurn, ProtocolTurn])
def test_the_re_plans_of_a_turn_are_those_of_the_process(
    session: Session,
    replans: Counter[str],
    script: list[Any],
    expected: int,
    turns: Callable[[OpContext, str], TurnPort],
) -> None:
    """Driven call by call, a turn computes as many re-plans as in the process (user's decision
    of 08/12: a re-plan to publish runs once, at the end of the turn)."""
    seed(session)
    assistant(ScriptedModels(*script), turns=turns).reply(context(session), "message", [])
    assert replans["replan"] == expected


@pytest.mark.parametrize("turns", [LiveTurn, ProtocolTurn])
def test_an_agreement_costs_one_re_plan(
    session: Session, replans: Counter[str], turns: Callable[[OpContext, str], TurnPort]
) -> None:
    """« oui » applies the preview with one re-plan, as in the process: the simulated decision
    does not re-plan (M1)."""
    seed(session)
    ctx = context(session)
    script = [response(tool_use("create_event", STUDY)), response(say("Prêt."))]
    preview = assistant(ScriptedModels(*script), turns=LiveTurn).reply(ctx, "physique", [])
    assert preview.proposal_id is not None
    replans.clear()
    ctx = context(session)
    done = assistant(ScriptedModels(*decision_turn(preview.proposal_id)), turns=turns).reply(
        ctx, "oui", []
    )
    assert done.status == "completed", done.text
    assert replans["replan"] == 1


@pytest.mark.parametrize(("turns", "expected"), [(LiveTurn, 1), (ProtocolTurn, 2)])
def test_a_failed_control_costs_the_re_plans_of_the_turn_again(
    session: Session,
    replans: Counter[str],
    turns: Callable[[OpContext, str], TurnPort],
    expected: int,
) -> None:
    """A control runs for real with the turn's re-plans (not simulated first: one computation
    when it succeeds); when it fails, they are computed again at the end (review of b28b14d)."""
    seed(session)
    script = [
        response(tool_use("plan_now", {})),
        response(tool_use("clarify_request", {})),
        response(say("Voilà.")),
    ]
    reply = assistant(ScriptedModels(*script), turns=turns).reply(context(session), "message", [])
    assert reply.status != "interrupted", reply.text
    assert replans["replan"] == expected


def test_the_model_is_told_how_a_waiting_request_is_decided(session: Session) -> None:
    """« oui » to a preview: the prompt names the request and says it is decided by
    decide_proposal, never by a re-plan (08/12: a « oui » became a plan_now)."""
    seed(session)
    ctx = context(session)
    script = [response(tool_use("create_event", STUDY)), response(say("Prêt."))]
    preview = assistant(ScriptedModels(*script), turns=LiveTurn).reply(ctx, "physique", [])
    assert preview.proposal_id is not None
    text, _ = start_turn(context(session), "oui")
    assert str(preview.proposal_id) in text
    assert "decide_proposal avec l'id, jamais par un recalcul" in text


def test_update_event_says_how_a_place_is_removed() -> None:
    """08/12: without it, the model sent null (unchanged) then the residence's id."""
    tool = next(tool for tool in model_tools() if tool["name"] == "update_event")
    assert "'' = no place any more" in tool["input_schema"]["properties"]["place_id"]["description"]


def anchors(session: Session) -> set[str | None]:
    """What the journeys of the active plan belong to."""
    query = (
        select(PlanItemRow.anchor)
        .join(ScheduleVersion, PlanItemRow.version_id == ScheduleVersion.id)
        .where(PlanItemRow.kind == "travel", ScheduleVersion.state == "active")
    )
    return set(session.scalars(query))


@pytest.mark.parametrize("turns", [LiveTurn, ProtocolTurn])
def test_a_training_without_a_place_any_more_has_no_journey_to_it(
    session: Session, turns: Callable[[OpContext, str], TurnPort]
) -> None:
    """« la séance n'a pas de lieu » (08/12): place_id "" removes it; once agreed, the training
    takes place at the base: no journey goes to it any more."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="requested")
    training = session.scalars(select(ActivityRow).where(ActivityRow.title == "Fractionné")).one()
    assert f"to:activity:{training.id}" in anchors(session)
    change = {"activity_id": str(training.id), "place_id": ""}
    script = [response(tool_use("update_event", change)), response(say("Prêt."))]
    preview = assistant(ScriptedModels(*script), turns=turns).reply(
        context(session), "la séance n'a pas de lieu", []
    )
    assert preview.proposal_id is not None, preview.text
    done = assistant(ScriptedModels(*decision_turn(preview.proposal_id)), turns=turns).reply(
        context(session), "oui", []
    )
    assert done.status == "completed", done.text
    session.refresh(training)
    assert training.place_id is None
    assert f"to:activity:{training.id}" not in anchors(session)
    planned = select(PlanItemRow.id).where(PlanItemRow.activity_id == training.id)
    assert session.scalars(
        planned.join(ScheduleVersion).where(ScheduleVersion.state == "active")
    ).first()


@pytest.mark.parametrize("turns", [LiveTurn, ProtocolTurn])
def test_a_failed_batch_leaves_nothing_waiting(
    session: Session, turns: Callable[[OpContext, str], TurnPort]
) -> None:
    """User's decision of 08/12: a batch with a failed step leaves no draft that the next
    requests of the thread would join; the reply gives the error."""
    seed(session)
    script = [
        response(tool_use("create_event", STUDY)),
        response(tool_use("delete_place", {"place_id": "campus"})),
        response(say("Prêt.")),
    ]
    reply = assistant(ScriptedModels(*script), turns=turns).reply(context(session), "lot", [])
    assert (reply.status, reply.draft_id, reply.proposal_id) == ("interrupted", None, None)
    assert "lieu encore utilisé" in reply.text and "Aucune modification appliquée." in reply.text
    assert session.scalar(select(func.count()).select_from(ProposalRow)) == 0


@pytest.mark.parametrize("scope", ["occurrence", "following", "series"])
def test_a_recurring_training_loses_its_place_with_any_scope(session: Session, scope: str) -> None:
    """place_id "" on a series (review of 08/12): the template stored "" and the write failed
    on the place's foreign key."""
    seed(session)
    weekly = {
        "kind": "training",
        "title": "Piste",
        "duration_minutes": 60,
        "start": "2026-12-09T18:00:00+01:00",
        "rrule": "FREQ=WEEKLY;COUNT=4",
        "place_id": "club",
        "scheduling": "fixed",
    }
    assert run_operation(context(session), "create_event", weekly)["ok"]
    first = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.title == "Piste")
        .order_by(ActivityRow.earliest_start_at)
    ).first()
    assert first is not None
    change = {"activity_id": str(first.id), "scope": scope, "place_id": ""}
    outcome = run_operation(context(session), "update_event", change)
    assert outcome["ok"], outcome
    session.flush()
    places = session.scalars(
        select(ActivityRow.place_id).where(
            ActivityRow.title == "Piste", ActivityRow.status == "active"
        )
    ).all()
    expected = ["club"] * 3 + [None] if scope == "occurrence" else [None] * 4
    assert sorted(places, key=str) == sorted(expected, key=str)
    if scope != "occurrence":
        templates = session.scalars(select(RecurrenceSeriesRow.template)).all()
        piste = [t for t in templates if t.get("title") == "Piste"]
        # following: the series ends before it, a new one carries the change
        assert any(t.get("place_id") is None for t in piste)


@pytest.mark.parametrize("rrule", [None, "FREQ=WEEKLY;COUNT=2"])
def test_an_event_created_without_a_place(session: Session, rrule: str | None) -> None:
    """place_id "" at creation means no place, as for update_event (review of 08/12)."""
    seed(session)
    event: dict[str, Any] = {
        "kind": "training",
        "title": "Gainage",
        "duration_minutes": 30,
        "place_id": "",
        "scheduling": "fixed",
        "start": "2026-12-09T18:00:00+01:00",
    }
    if rrule:
        event["rrule"] = rrule
    outcome = run_operation(context(session), "create_event", event)
    assert outcome["ok"], outcome
    places = session.scalars(select(ActivityRow.place_id).where(ActivityRow.title == "Gainage"))
    assert set(places) == {None}
