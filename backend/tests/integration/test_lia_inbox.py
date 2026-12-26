"""Tempo's questions and problems handed to Lia (#36): the inbox, a review without the user
(``start_review``, read tools, ``answer_question`` with proofs), the notification Tempo
writes for Lia, and a button pressed in the item's thread, through Tempo's MCP server for Lia
over real HTTP (uvicorn + PostgreSQL)."""

import asyncio
import pathlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from lia.app import create_app as create_lia
from lia.config import Settings as LiaSettings
from mcp import Client
from mcp.types import RequestParamsMeta
from sqlalchemy import delete, select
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
from tempo.db.store import TripNotice, notify, notify_trip, propose
from tempo.planning.history import lines
from tests.integration.conftest import add_class
from tests.integration.test_assistant import ScriptedModels, response, say, tool_use
from tests.integration.test_mcp_lia import LIA, connect, server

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
    old = question(engine, "attendance", "Tu vas au cours ?", None)  # asked before its subject
    with Session(engine) as session, session.begin():
        session.get_one(NotificationRow, uuid.UUID(handed)).acknowledged_at = SOON
        coach = propose(session, "coach_plan_change", "Le coach a modifié « Fractionné »", {}, "c")
        propose(session, "plan_changes", "Aperçu", {}, "p", user_id="u", conversation_id="lia-1")
        ctx = OpContext(session=session, now=SOON, tz=ZoneInfo("Europe/Brussels"), actor="ha")
        assert run_operation(ctx, "get_summary", {})["result"]["inbox"] == 4
        listed = run_operation(ctx, "list_notifications", {})["result"]["notifications"]
        assert {n["kind"]: n["lia"] for n in listed} == {
            "question": True,
            "plan_issue": True,
            "attendance": True,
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
        {"id": old, "type": "attendance", "text": "Tu vas au cours ?", "choices": []},
        {
            "id": str(coach),
            "type": "proposal",
            "text": "Le coach a modifié « Fractionné »",
            "choices": ["Accepter", "Refuser"],
        },
    ]


def test_lia_s_answer_with_proof_is_applied_and_told(server: str, engine: Engine) -> None:
    lesson(engine)
    lesson(engine, "u2")
    with Session(engine) as session:
        class_id, other = session.scalars(select(ActivityRow.id).where(ActivityRow.kind == "class"))
    subject = {"type": "exam", "activities": [str(class_id), str(other)]}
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
            select(AuditEntry).where(AuditEntry.action == "question_reviewed")
        ).one()
        assert (audit.actor, audit.entity_id, audit.details) == (
            "lia",
            exam,
            {"choice": "Examen", "proofs": ["Analyse"], "applied": True},
        )
        ([line], _) = lines(session, 5)  # one answer, one line, in words
        assert len(line.entries) == 2 and line.undoable
        assert all("Analyse" in (entry.words or "") for entry in line.entries)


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
    lesson(engine)
    with Session(engine) as session:
        (class_id,) = session.scalars(select(ActivityRow.id))
    subject = {"type": "exam", "activities": [str(class_id)]}
    exam = question(engine, "question", "« Analyse » est-il un examen ?", subject)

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
    assert row(engine, ActivityRow, str(class_id)).late_allowed is True  # nothing applied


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
            with Session(engine) as session:
                assert session.scalars(select(ClassAttendanceRow.activity_id)).all() == [class_id]
            corrected = await client.call_tool("start_turn", {"text": "J'y vais", **thread})
            typed = await client.call_tool("start_turn", {"text": "J'arrive à 10 h", **thread})
            refused = await client.call_tool(
                "start_turn",
                {"text": "Refuser", "conversation_id": f"lia-tempo-{coach}", "user_id": "u"},
            )
            assert (corrected.meta or {})["lia/reply"]["reply"] == "Réponse « J'y vais » appliquée."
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
    with Session(engine) as session:  # « J'y vais » took the absence back
        assert session.scalars(select(ClassAttendanceRow.activity_id)).all() == []
    # Any other text is a turn of the model, which reads the thread's question as data.
    assert (
        "Question de Tempo de ce fil (données)" in typed["prompt"]
        and "Tu vas au cours ?" in typed["prompt"]
    )
    assert (refused["reply"], refused["changed"]) == (
        "Refusé : « Le coach a modifié « Fractionné » ».",
        True,
    )
    # A source's proposal is decided once: no button left to correct it.
    assert refused["notify"][0]["data"]["actions"] == [
        {"title": "Répondre", "behavior": "textInput"}
    ]
    assert row(engine, ProposalRow, str(coach)).status == "rejected"


ASKED = "Tu n'es pas parti. Tu vas au cours ?"


def carried(engine: Engine) -> tuple[uuid.UUID, str]:
    """« Tu vas au cours ? » asked by the notification of a late trip, both delivered: the
    question's id and the trip."""
    lesson(engine)
    trip = SOON.isoformat()
    with Session(engine) as session, session.begin():
        (class_id,) = session.scalars(select(ActivityRow.id))
        subject = {"type": "attendance", "activity": str(class_id), "trip": trip}
        notify(session, "attendance", "Analyse", ASKED, f"attendance:{class_id}", subject=subject)
        going = session.scalars(
            select(NotificationRow).where(NotificationRow.kind == "attendance")
        ).one()
        going.acknowledged_at = datetime.now(UTC)
        both = ["J'y vais", "Je n'y vais pas"]
        asked = {"thread": f"lia-tempo-{going.id}", "text": ASKED, "choices": both}
        late = TripNotice("departure", "Analyse", f"Retard\n{ASKED}", "late", 2, question=asked)
        notify_trip(session, trip, late, datetime.now(UTC), SOON)
        session.flush()
        live = session.scalars(select(NotificationRow).where(NotificationRow.kind == "departure"))
        live.one().acknowledged_at = datetime.now(UTC)
        return going.id, trip


def press_in(server: str, question_id: uuid.UUID, *texts: str) -> list[dict[str, Any]]:
    """Buttons pressed in the question's thread: Tempo's answers to Lia."""
    thread = {"conversation_id": f"lia-tempo-{question_id}", "user_id": "u"}

    async def scenario() -> list[dict[str, Any]]:
        async with connect(server) as client:
            return [
                ((await client.call_tool("start_turn", {"text": t, **thread})).meta or {})[
                    "lia/reply"
                ]
                for t in texts
            ]

    return asyncio.run(scenario())


def live_trip(engine: Engine) -> NotificationRow:
    with Session(engine, expire_on_commit=False) as session:
        return session.scalars(
            select(NotificationRow).where(NotificationRow.dedupe_key.startswith("departure:"))
        ).one()


def test_a_press_on_the_question_a_trip_asks_is_told_by_that_trip(
    server: str, engine: Engine
) -> None:
    """User's decision of 22/12 (issue #6): « Tu vas au cours ? », asked by the trip's
    notification (``subject.trip``, handed over at once), never waits in Lia's inbox. A press
    of its buttons, in the question's thread, is applied without the model and closes the
    question; the trip's notification says the answer, without a sound, with the other choice
    to correct it, and Tempo gives Lia no notification of its own (it would be a second one)."""
    going_id, _ = carried(engine)

    async def inbox() -> list[dict[str, Any]]:
        async with connect(server) as client:
            return await Review(client).items()

    assert str(going_id) not in [i["id"] for i in asyncio.run(inbox())]
    absent, back = press_in(server, going_id, "Je n'y vais pas", "J'y vais")
    assert (absent["reply"], absent["used_llm"], absent["notify"]) == (
        "Réponse « Je n'y vais pas » appliquée.",
        False,
        [],
    )
    with Session(engine) as session:
        question_row = session.get(NotificationRow, going_id)
        assert question_row is not None and question_row.resolved_at is not None
    # The correction, by the button left on the trip's notification.
    assert (back["reply"], back["notify"]) == ("Réponse « J'y vais » appliquée.", [])
    live = live_trip(engine)
    assert live.message == "Réponse « J'y vais » appliquée." and live.acknowledged_at is None
    assert live.subject is not None and live.subject["silent"]
    assert live.subject["question"]["choices"] == ["Je n'y vais pas"]
    with Session(engine) as session:
        assert session.scalars(select(ClassAttendanceRow.activity_id)).all() == []


def test_a_press_the_trip_cannot_apply_is_told_by_that_trip(server: str, engine: Engine) -> None:
    """Not applied (the class is gone): the trip's notification says why, the question stays
    open with all its buttons, and still no second notification."""
    going_id, _ = carried(engine)
    with Session(engine) as session, session.begin():
        session.execute(delete(ActivityRow))
    (failed,) = press_in(server, going_id, "Je n'y vais pas")
    assert (failed["status"], failed["notify"]) == ("interrupted", [])
    live = live_trip(engine)
    assert live.message == failed["reply"] and live.subject is not None
    assert live.subject["question"]["choices"] == ["J'y vais", "Je n'y vais pas"]
    question_row = row(engine, NotificationRow, str(going_id))
    assert question_row.resolved_at is None


def test_a_press_once_the_trip_s_notification_closed_is_told_by_lia(
    server: str, engine: Engine
) -> None:
    """The trip's notification closed meanwhile (on board, a commitment started): the answer
    is Lia's notification, in the question's thread, as for any question."""
    going_id, trip = carried(engine)
    with Session(engine) as session, session.begin():
        notify_trip(session, trip, None, datetime.now(UTC), SOON)
    (absent,) = press_in(server, going_id, "Je n'y vais pas")
    (note,) = absent["notify"]
    assert note["data"]["tag"] == f"lia-tempo-{going_id}"
    assert note["message"] == f"{ASKED}\nRéponse « Je n'y vais pas » appliquée."


def test_lia_s_answer_on_a_source_s_proposal_is_final(server: str, engine: Engine) -> None:
    """A source's proposal is decided by Lia's proven answer too, once: no button left to
    correct it (decision of the user, 21/12)."""
    with Session(engine) as session, session.begin():
        coach = str(
            propose(session, "coach_plan_change", "Le coach a modifié « Fractionné »", {}, "c")
        )
    departure = question(engine, "departure", "Pars à 8h10", None)

    async def scenario() -> list[Any]:
        async with connect(server) as client:
            lia = Review(client)
            await lia.start(coach)
            await lia.call("answer_question", {"choice": "Refuser", "proofs": ["Fractionné"]})
            decided = await lia.call("end_turn", {"text": "fini", "said": []})
            return [decided, await lia.start(departure)]

    decided, information = asyncio.run(scenario())
    (note,) = decided["notify"]
    assert note["message"].endswith("Lia a répondu « Refuser », d'après « Fractionné ».")
    assert note["data"]["actions"] == [{"title": "Répondre", "behavior": "textInput"}]
    assert row(engine, ProposalRow, coach).status == "rejected"
    # Information is Home Assistant's: never an item, never handed over by a review.
    assert information == {"reply": "", "notify": []}
    assert row(engine, NotificationRow, departure).acknowledged_at is None


def test_lia_s_own_review_through_her_app(
    server: str, engine: Engine, tmp_path: pathlib.Path
) -> None:
    """End to end with Lia's app (her pinned release) and a scripted Claude: ``POST /v1/inbox``
    reads Tempo's inbox; a problem goes as it is, without the model; an exam question is
    reviewed, Lia's proof is checked by Lia, the choice applied by Tempo."""
    lesson(engine)
    with Session(engine) as session:
        (class_id,) = session.scalars(select(ActivityRow.id))
    exam = question(
        engine,
        "question",
        "« Analyse » est-il un examen ?",
        {"type": "exam", "activities": [str(class_id)]},
    )
    issue = question(engine, "plan_issue", "Aucun trajet de retour", None)
    span = {"start": SOON.isoformat(), "end": (SOON + timedelta(days=1)).isoformat()}
    models = ScriptedModels(
        response(tool_use("get_schedule", span)),
        response(tool_use("answer_question", {"choice": "Examen", "proofs": ["Analyse"]})),
        response(say("Répondu.")),
    )
    settings = LiaSettings(
        ha_token="H" * 32,
        servers={"tempo": f"{server}/mcp"},
        server_tokens={"tempo": LIA},
        data_dir=tmp_path,
    )
    lia = TestClient(
        create_lia(settings, claude=models.client),
        headers={"Authorization": f"Bearer {'H' * 32}"},
    )
    answer = lia.post("/v1/inbox")
    assert answer.status_code == 200, answer.text
    notes = {note["data"]["tag"]: note for note in answer.json()["notify"]}
    assert set(notes) == {f"lia-tempo-{exam}", f"lia-tempo-{issue}"}
    assert notes[f"lia-tempo-{issue}"]["message"] == "Aucun trajet de retour"
    assert "Lia a répondu « Examen », d'après « Analyse »." in notes[f"lia-tempo-{exam}"]["message"]
    assert models.script == []  # one review only: the problem needed no model
    assert row(engine, ActivityRow, str(class_id)).late_allowed is False
    assert lia.post("/v1/inbox").json() == {"notify": []}  # handed over once
