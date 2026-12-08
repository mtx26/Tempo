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
from tempo.assistant.catalog import OpContext
from tempo.db.models import ActivityRow, AuditEntry, PlanItemRow, ProposalRow, ScheduleVersion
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


def test_a_failed_batch_waits_under_a_question_that_says_what_happens(session: Session) -> None:
    """08/12: « Que faut-il compléter ? » left the user without knowing that every new request
    of the thread joins the failed batch."""
    seed(session)
    script = [
        response(tool_use("create_event", STUDY)),
        response(tool_use("delete_place", {"place_id": "campus"})),
        response(say("Prêt.")),
    ]
    reply = assistant(ScriptedModels(*script), turns=LiveTurn).reply(context(session), "lot", [])
    assert reply.draft_id is not None, reply.text
    assert "Que faut-il corriger ? Une nouvelle demande s'ajoute à celle-ci." in reply.text
    assert "lieu encore utilisé" in reply.text
