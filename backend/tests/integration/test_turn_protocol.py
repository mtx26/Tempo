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
from tempo.application.requests import TurnState, end_turn, start_turn, turn_call
from tempo.assistant.catalog import OpContext
from tempo.db.models import ActivityRow, AuditEntry, ProposalRow, ScheduleVersion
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
