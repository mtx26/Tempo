"""Activities a request keeps (``keep_activities`` of ``clarify_request`` and
``resume_request``), through Lia's turn protocol: checked when the request is resumed, previewed
and agreed (ARCHITECTURE.md §2)."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.application.requests import DecideIn, Reply, confirm, start_turn, turn_call
from tempo.assistant.catalog import OpContext
from tempo.db.models import ActivityRow, ProposalRow
from tempo.planning.service import replan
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
        session=session,
        now=NOW,
        tz=TZ,
        actor="assistant",
        routing=FakeRouting(),
        user_id="student",
        conversation_id="lia-kept",
    )


def call(session: Session, message: str, name: str, arguments: dict[str, Any]) -> Reply:
    """A turn of Lia's whose only call ends it (``clarify_request`` or ``resume_request``)."""
    ctx = context(session)
    _, state = start_turn(ctx, message)
    reply, _ = turn_call(ctx, state, name, arguments, 1)
    assert isinstance(reply, Reply), reply
    return reply


def training(session: Session) -> ActivityRow:
    return session.scalars(select(ActivityRow).where(ActivityRow.title == "Fractionné")).one()


def kept_request(session: Session, keep: list[str]) -> str:
    """A study session added while keeping ``keep``: asked, then previewed. Its id."""
    draft = call(
        session,
        "ajoute deux heures de physique, sans toucher au fractionné",
        "clarify_request",
        {"question": "Avant jeudi ?", "keep_activities": keep, "changes": [_create()]},
    )
    assert draft.status == "clarification" and draft.draft_id, draft.text
    preview = call(session, "oui", "resume_request", {"draft_id": draft.draft_id})
    assert preview.status == "pending_confirmation", preview.text
    return draft.draft_id


def _create() -> dict[str, Any]:
    return {"name": "create_event", "arguments": STUDY}


def agree(session: Session, proposal: str) -> tuple[str, str]:
    return confirm(context(session), DecideIn(proposal_id=uuid.UUID(proposal), approve=True))


def test_a_kept_activity_moved_by_a_real_time_plan_is_put_back_by_the_agreement(
    session: Session,
) -> None:
    """A real-time plan of the worker moves the kept training between the preview and the
    agreement: as for any real-time change, the preview is published as it is, the training
    where it showed it (§2, user's decision of 21/12; before, the agreement was interrupted:
    « une activité à conserver a changé depuis l'aperçu »)."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="test")
    kept = training(session)
    shown = kept.start_at
    assert shown is not None
    proposal = kept_request(session, [str(kept.id)])
    words = session.get_one(ProposalRow, uuid.UUID(proposal)).details["kept_activities"]
    assert [a["id"] for a in words] == [str(kept.id)]
    # What a real-time plan of the worker publishes: the training elsewhere, nothing the
    # revision of the preview reads (``store.proposal_revision``).
    kept.place(shown + timedelta(hours=1))
    session.flush()
    status, told = agree(session, proposal)
    assert status == "completed", told
    session.refresh(kept)
    assert kept.start_at == shown


def test_a_class_kept_by_a_request_asks_nothing(session: Session) -> None:
    """A class never moves for a request (iCal is its authority): keeping it is accepted and
    left out of what the request keeps (user's decision of 21/12; before, refused: « cours
    universitaire : l'iCal fait autorité … »)."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="test")
    lesson = session.scalars(select(ActivityRow).where(ActivityRow.kind == "class")).first()
    assert lesson is not None
    kept = training(session)
    proposal = kept_request(session, [str(lesson.id), str(kept.id)])
    details = session.get_one(ProposalRow, uuid.UUID(proposal)).details
    assert details["keep_activities"] == [str(lesson.id), str(kept.id)]
    assert [a["id"] for a in details["kept_activities"]] == [str(kept.id)]
    status, told = agree(session, proposal)
    assert status == "completed", told


@pytest.mark.parametrize("prefix", ["", "activity:"])
def test_a_request_resumed_compares_each_kept_activity_by_its_id(
    session: Session, prefix: str
) -> None:
    """Resumed with another activity to keep, behind a kept class (left out of what is kept):
    the activities it kept are compared by their id, bare or as the plan lists it
    (``activity:<id>``), the request is previewed. Once the training moved, resuming it is
    refused, which the model reads; the request keeps waiting as it was. Released (bare or
    prefixed too), it is previewed without it."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="test")
    lesson = session.scalars(select(ActivityRow).where(ActivityRow.kind == "class")).first()
    race = session.scalars(select(ActivityRow).where(ActivityRow.kind == "race")).one()
    assert lesson is not None
    kept = training(session)
    draft = call(
        session,
        "ajoute deux heures de physique, sans toucher au fractionné",
        "clarify_request",
        {
            "question": "Avant jeudi ?",
            "keep_activities": [f"{prefix}{lesson.id}", f"{prefix}{kept.id}"],
            "changes": [_create()],
        },
    )
    assert draft.draft_id
    more = {"draft_id": draft.draft_id, "keep_activities": [f"{prefix}{race.id}"]}
    preview = call(session, "oui, et garde le 10 km", "resume_request", more)
    assert preview.status == "pending_confirmation", preview.text
    details = session.get_one(ProposalRow, uuid.UUID(draft.draft_id)).details
    assert [a["id"] for a in details["kept_activities"]] == [str(kept.id), str(race.id)]
    assert kept.start_at is not None
    kept.place(kept.start_at + timedelta(hours=1))
    session.flush()
    ctx = context(session)
    _, state = start_turn(ctx, "finalement avant mercredi")
    outcome, _ = turn_call(ctx, state, "resume_request", {"draft_id": draft.draft_id}, 1)
    assert isinstance(outcome, dict) and not outcome["ok"], outcome
    assert "une activité à conserver a changé depuis la clarification" in str(outcome)
    assert session.get_one(ProposalRow, uuid.UUID(draft.draft_id)).status == "pending"
    released = {"draft_id": draft.draft_id, "release_activities": [f"{prefix}{kept.id}"]}
    preview = call(session, "tant pis pour le fractionné", "resume_request", released)
    assert preview.status == "pending_confirmation" and preview.proposal_id, preview.text
    details = session.get_one(ProposalRow, uuid.UUID(preview.proposal_id)).details
    assert [a["id"] for a in details["kept_activities"]] == [str(race.id)]


def test_what_is_complete_is_previewed_at_once_with_the_question(session: Session) -> None:
    """User's decision of 24/12 (#71): a question about one part of a request no longer holds
    the rest. The changes the model says complete are previewed at once, the question is asked
    beside the preview, and the agreement applies them; without that word, the request waits
    whole for its answer, as before."""
    seed(session)
    asked = "C'est quand ton examen de chimie ?"
    reply = call(
        session,
        "ajoute deux heures de physique, et de la chimie pour l'examen",
        "clarify_request",
        {"question": asked, "changes": [_create()], "preview_now": True},
    )
    assert reply.status == "pending_confirmation" and reply.proposal_id, reply.text
    assert reply.text.startswith("Aperçu à confirmer. Ajout de l'activité « Physique »")
    assert reply.text.endswith(f"Autre point, à préciser : {asked}")
    status, told = agree(session, reply.proposal_id)
    assert status == "completed", told
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Physique")).one()
    waiting = call(
        session,
        "et de l'anglais",
        "clarify_request",
        {"question": "Combien d'heures ?", "changes": [_create()]},
    )
    assert waiting.status == "clarification" and waiting.draft_id, waiting.text
