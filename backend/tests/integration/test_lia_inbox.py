"""Tempo's questions and problems handed to Lia (#36): the inbox, a review without the user
(``start_review``, read tools, ``answer_question`` with proofs), the notification Tempo
writes for Lia, and a button pressed in the item's thread, through Tempo's MCP server for Lia
over real HTTP (uvicorn + PostgreSQL)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from mcp import Client
from mcp.types import RequestParamsMeta
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tempo.assistant.catalog import OpContext, run_operation
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    ClassAttendanceRow,
    NotificationRow,
    ProposalRow,
)
from tempo.db.store import notify, propose
from tests.integration.conftest import add_class
from tests.integration.test_mcp_lia import connect, server

pytestmark = pytest.mark.integration
__all__ = ["server"]  # the fixture, shared with test_mcp_lia
SOON = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)


def question(engine: Engine, kind: str, message: str, subject: dict[str, Any] | None) -> str:
    """A notification, as Tempo raises it: its id."""
    key = f"{kind}:{uuid.uuid4()}"
    with Session(engine) as session, session.begin():
        notify(session, kind, f"Titre {kind}", message, key, subject=subject)
    with Session(engine) as session:
        query = select(NotificationRow.id).where(NotificationRow.dedupe_key == key)
        return str(session.scalars(query).one())


def lesson(engine: Engine, uid: str = "u1", title: str = "Analyse") -> ActivityRow:
    with Session(engine, expire_on_commit=False) as session, session.begin():
        return add_class(session, uid, SOON, SOON + timedelta(hours=2), title)


def row(engine: Engine, model: type[Any], key: str) -> Any:
    with Session(engine, expire_on_commit=False) as session:
        return session.get(model, uuid.UUID(key))


class Review:
    """What Lia does with a review: it keeps ``lia/turn`` and gives it back."""

    def __init__(self, client: Client) -> None:
        self.client: Client = client
        self.turn: Any = None

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        meta = None if self.turn is None else cast(RequestParamsMeta, {"lia/turn": self.turn})
        result = await self.client.call_tool(name, arguments, meta=meta)
        assert not result.is_error, result.content
        more = result.meta or {}
        if "lia/reply" in more:
            self.turn = None
            return more["lia/reply"]
        self.turn = more.get("lia/turn", self.turn)
        return result.structured_content

    async def items(self) -> list[dict[str, Any]]:
        return list((await self.call("inbox", {}))["items"])

    async def start(self, item_id: str) -> Any:
        return await self.call("start_review", {"item": {"id": item_id}})


def test_the_questions_and_problems_wait_in_lia_s_inbox(server: str, engine: Engine) -> None:
    exam = question(engine, "question", "« Analyse » est-il un examen ?", {"type": "exam"})
    issue = question(engine, "plan_issue", "Aucun trajet de retour", None)
    question(engine, "departure", "Pars à 8h10", None)  # information: Home Assistant's
    handed = question(engine, "question", "Déjà confiée", None)
    with Session(engine) as session, session.begin():
        session.get_one(NotificationRow, uuid.UUID(handed)).acknowledged_at = SOON
        coach = propose(session, "coach_plan_change", "Le coach a modifié « Fractionné »", {}, "c")
        propose(session, "plan_changes", "Aperçu", {}, "p", user_id="u", conversation_id="lia-1")
        ctx = OpContext(session=session, now=SOON, tz=ZoneInfo("Europe/Brussels"), actor="ha")
        assert run_operation(ctx, "get_summary", {})["result"]["inbox"] == 3
        listed = run_operation(ctx, "list_notifications", {})["result"]["notifications"]
        assert {n["kind"]: n["lia"] for n in listed} == {
            "question": True,
            "plan_issue": True,
            "departure": False,
        }

    async def scenario() -> list[dict[str, Any]]:
        async with connect(server) as client:
            return await Review(client).items()

    assert asyncio.run(scenario()) == [
        {
            "id": exam,
            "type": "exam",
            "text": "« Analyse » est-il un examen ?",
            "choices": ["Examen", "Cours normal"],
        },
        {"id": issue, "type": "plan_issue", "text": "Aucun trajet de retour", "choices": []},
        {
            "id": str(coach),
            "type": "proposal",
            "text": "Le coach a modifié « Fractionné »",
            "choices": ["Accepter", "Refuser"],
        },
    ]


def test_lia_s_answer_with_proof_is_applied_and_told(server: str, engine: Engine) -> None:
    lesson(engine)
    with Session(engine) as session:
        (class_id,) = session.scalars(select(ActivityRow.id).where(ActivityRow.kind == "class"))
    subject = {"type": "exam", "activities": [str(class_id)]}
    exam = question(engine, "question", "« Analyse » est-il un examen ?", subject)

    async def scenario() -> dict[str, Any]:
        async with connect(server) as client:
            lia = Review(client)
            started = await lia.start(exam)
            assert "Revue, sans l'utilisateur" in started["prompt"] and lia.turn["review"] == exam
            span = {"start": SOON.isoformat(), "end": (SOON + timedelta(days=1)).isoformat()}
            read = await lia.call("get_schedule", span)
            assert read["ok"] is True, read
            # A review only reads, and answers once with a choice of the question and proofs.
            assert (await lia.call("set_exam", {"activity_id": str(class_id), "exam": False}))[
                "ok"
            ] is False
            assert (await lia.call("answer_question", {"choice": "Peut-être", "proofs": ["x"]}))[
                "ok"
            ] is False
            assert (await lia.call("answer_question", {"choice": "Examen", "proofs": []}))[
                "ok"
            ] is False
            answer = {"choice": "Examen", "proofs": ["Analyse"]}
            assert (await lia.call("answer_question", answer))["ok"] is True
            assert (await lia.call("answer_question", answer))["ok"] is False
            reply = await lia.call("end_turn", {"text": "fini", "said": []})
            assert (await lia.items()) == []
            assert await lia.start(exam) == {"reply": "", "notify": []}  # handed over once
            return dict(reply)

    reply = asyncio.run(scenario())
    (note,) = reply["notify"]
    assert note["sujet"] == "questions" and note["urgence"] == "info"
    assert note["message"].endswith("Lia a répondu « Examen », d'après « Analyse ».")
    # The other choice corrects it with one press.
    assert note["data"] == {
        "tag": f"lia-tempo-{exam}",
        "actions": [{"title": "Cours normal"}, {"title": "Répondre", "behavior": "textInput"}],
    }
    assert row(engine, ActivityRow, str(class_id)).late_allowed is False  # an exam
    assert row(engine, NotificationRow, exam).acknowledged_at is not None
    with Session(engine) as session:
        audit = session.scalars(
            select(AuditEntry).where(AuditEntry.action == "question_answered")
        ).one()
        assert (audit.actor, audit.entity_id, audit.details) == (
            "lia",
            exam,
            {"choice": "Examen", "proofs": ["Analyse"]},
        )


def test_without_an_answer_the_user_gets_the_question(server: str, engine: Engine) -> None:
    lesson(engine)
    with Session(engine) as session:
        (class_id,) = session.scalars(select(ActivityRow.id))
    going = question(
        engine, "attendance", "Tu vas au cours ?", {"type": "attendance", "activity": str(class_id)}
    )
    exam = question(
        engine,
        "question",
        "« Analyse » est-il un examen ?",
        {"type": "exam", "activities": [str(class_id)]},
    )

    async def scenario() -> list[Any]:
        async with connect(server) as client:
            lia = Review(client)
            await lia.start(going)
            interrupted = await lia.call("interrupt_turn", {"reason": "hors délai"})
            await lia.start(exam)
            ended = await lia.call("end_turn", {"text": "je ne sais pas", "said": []})
            return [interrupted, ended, await lia.items()]

    interrupted, ended, left = asyncio.run(scenario())
    (note,) = interrupted["notify"]
    assert (note["message"], note["urgence"]) == ("Tu vas au cours ?", "important")
    assert [a["title"] for a in note["data"]["actions"]] == [
        "J'y vais",
        "Je n'y vais pas",
        "Répondre",
    ]
    (note,) = ended["notify"]
    assert [a["title"] for a in note["data"]["actions"]] == ["Examen", "Cours normal", "Répondre"]
    assert left == [] and row(engine, ActivityRow, str(class_id)).late_allowed is True


def test_an_item_without_choices_is_relayed_at_once(server: str, engine: Engine) -> None:
    issue = question(engine, "plan_issue", "Aucun trajet de retour", None)

    async def scenario() -> Any:
        async with connect(server) as client:
            return await Review(client).start(issue)

    reply = asyncio.run(scenario())
    (note,) = reply["notify"]
    assert note["message"] == "Aucun trajet de retour"
    assert note["data"]["actions"] == [{"title": "Répondre", "behavior": "textInput"}]
    assert row(engine, NotificationRow, issue).acknowledged_at is not None


def test_a_question_changed_during_its_review_waits_for_the_next(
    server: str, engine: Engine
) -> None:
    exam = question(
        engine, "question", "« Analyse » est-il un examen ?", {"type": "exam", "activities": []}
    )

    async def scenario() -> list[Any]:
        async with connect(server) as client:
            lia = Review(client)
            await lia.start(exam)
            with Session(engine) as session, session.begin():
                session.get_one(
                    NotificationRow, uuid.UUID(exam)
                ).message = "« Algèbre » est-il un examen ?"
            await lia.call("answer_question", {"choice": "Examen", "proofs": ["Analyse"]})
            ended = await lia.call("end_turn", {"text": "fini", "said": []})
            return [ended, [i["id"] for i in await lia.items()]]

    assert asyncio.run(scenario()) == [{"reply": "", "notify": []}, [exam]]


def test_a_press_is_applied_without_the_model(server: str, engine: Engine) -> None:
    lesson(engine)
    with Session(engine) as session:
        (class_id,) = session.scalars(select(ActivityRow.id))
    going = question(
        engine, "attendance", "Tu vas au cours ?", {"type": "attendance", "activity": str(class_id)}
    )
    with Session(engine) as session, session.begin():
        coach = propose(session, "coach_plan_change", "Le coach a modifié « Fractionné »", {}, "c")
    thread = {"conversation_id": f"lia-tempo-{going}", "user_id": "u"}

    async def scenario() -> list[Any]:
        async with connect(server) as client:
            pressed = await client.call_tool("start_turn", {"text": "Je n'y vais pas", **thread})
            typed = await client.call_tool("start_turn", {"text": "J'arrive à 10 h", **thread})
            refused = await client.call_tool(
                "start_turn",
                {"text": "Refuser", "conversation_id": f"lia-tempo-{coach}", "user_id": "u"},
            )
            return [
                (pressed.meta or {})["lia/reply"],
                typed.structured_content,
                (refused.meta or {})["lia/reply"],
            ]

    pressed, typed, refused = asyncio.run(scenario())
    assert (pressed["reply"], pressed["used_llm"]) == (
        "Réponse « Je n'y vais pas » appliquée.",
        False,
    )
    (note,) = pressed["notify"]
    assert note["data"]["tag"] == f"lia-tempo-{going}"
    assert [a["title"] for a in note["data"]["actions"]] == ["J'y vais", "Répondre"]
    with Session(engine) as session:
        assert session.scalars(select(ClassAttendanceRow.activity_id)).all() == [class_id]
    # Any other text is a turn of the model, which reads the thread's question as data.
    assert (
        "Question de Tempo de ce fil (données)" in typed["prompt"]
        and "Tu vas au cours ?" in typed["prompt"]
    )
    assert refused["reply"] == "Refusé : « Le coach a modifié « Fractionné » »."
    assert row(engine, ProposalRow, str(coach)).status == "rejected"
