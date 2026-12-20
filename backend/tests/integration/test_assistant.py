"""The conversation corpus on a REAL PostgreSQL with a scripted Claude API, through Lia's own
loop (``lia_pilot``: Lia holds the conversation, issue #32).

The scripted API stands in for Claude (no network, no key, no cost), built as in Lia's own tests
(``tests/test_claude.py``): it proves the turn runs the operations the model asks for, returns
their real results and keeps going until the model answers; a model that cannot answer leaves
nothing of the turn."""

import itertools
import json
import logging
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from fastapi.testclient import TestClient
from lia.claude import ClaudeChat
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.application.conversation import SERVICE
from tempo.application.requests import Change, ProposeIn, model_tools, prepare
from tempo.assistant.catalog import CATALOG, OpContext, OpError, run_operation
from tempo.config import Settings
from tempo.db.models import (
    ActivityRow,
    NotificationRow,
    ProposalRow,
    ReminderRow,
    ScheduleVersion,
)
from tempo.db.store import active_version, notify, replan_request
from tests.integration.conftest import reset
from tests.integration.lia_pilot import MODEL, LiaAssistant, LLMUnavailableError, converse
from tests.integration.test_planning_service import NOW, TZ, published_trips, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def tool_use(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "tool_use",
        "id": f"toolu_{uuid.uuid4().hex[:8]}",
        "name": name,
        "input": arguments,
    }


def say(words: str) -> dict[str, Any]:
    return {"type": "text", "text": words}


def response(*content: dict[str, Any], stop: str | None = None) -> httpx2.Response:
    """A message of the Claude API; it stops for its tool calls, if any."""
    calls = any(block["type"] == "tool_use" for block in content)
    body = {
        "id": f"msg_{uuid.uuid4().hex[:8]}",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": list(content),
        "stop_reason": stop or ("tool_use" if calls else "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 7},
    }
    return httpx2.Response(200, json=body)


def blocked() -> httpx2.Response:
    return response(stop="refusal")


def error(status: int, kind: str) -> httpx2.Response:
    return httpx2.Response(
        status, json={"type": "error", "error": {"type": kind, "message": "non"}}
    )


class ScriptedModels:
    """The Claude API: returns scripted responses in order and records every request."""

    def __init__(self, *script: httpx2.Response | Exception) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []
        self.client = AsyncAnthropic(
            api_key="k",
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self._answer)),
        )

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def assistant(models: ScriptedModels, **options: Any) -> LiaAssistant:
    """Lia's loop over Tempo's turn, with the scripted Claude API."""
    return LiaAssistant(models.client, **options)


def tool_results(request: dict[str, Any]) -> list[dict[str, Any]]:
    """Tool results sent back in the last user turn, as plain dicts."""
    last = request["messages"][-1]
    assert last["role"] == "user"
    return [json.loads(b["content"]) for b in last["content"] if b["type"] == "tool_result"]


def outage() -> httpx2.ConnectError:
    return httpx2.ConnectError("Claude API unreachable")


def decision(proposal_id: str, approve: bool = True) -> httpx2.Response:
    """The model records the user's own answer on a request presented before their message."""
    return response(tool_use("decide_proposal", {"proposal_id": proposal_id, "approve": approve}))


def decision_turn(proposal_id: str, approve: bool = True) -> list[httpx2.Response]:
    """The decision, then the model's answer once it has read the outcome."""
    return [decision(proposal_id, approve), response(say("C'est noté."))]


def test_solre_workday_survives_clarification(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    from tempo.db.models import PlaceRow

    now = datetime(2026, 11, 27, 21, 23, tzinfo=TZ)
    work = {
        "title": "Travail avec mon père à Solre-sur-Sambre",
        "scheduling": "fixed",
        "start": "2026-11-28T00:00",
        "all_day": True,
        "place_id": "florne",
        "travel_to": False,
        "travel_back": False,
    }
    with sessions.begin() as session:
        seed(session)
        session.add(PlaceRow(id="florne", name="Maison de Florne", latitude=50.3, longitude=4.2))
        ctx = OpContext(session, now, TZ, "assistant", FakeRouting())
        dinner = run_operation(
            ctx,
            "create_event",
            {
                "title": "Souper chez ma copine",
                "scheduling": "fixed",
                "travel_to": False,
                "travel_back": False,
                "start": "2026-11-28T18:00",
                "duration_minutes": 360,
            },
        )["result"]["activity"]["id"]
        training = run_operation(
            ctx,
            "create_event",
            {
                "title": "Endurance Fondamentale",
                "kind": "training",
                "scheduling": "flexible",
                "window_start": "2026-11-28T11:15",
                "window_end": "2026-11-28T12:15",
                "duration_minutes": 60,
            },
        )["result"]["activity"]["id"]
        run_operation(ctx, "plan_now", {})
        training_row = session.get(ActivityRow, uuid.UUID(training))
        assert training_row is not None
        assert training_row.start_at == datetime(2026, 11, 28, 11, 15, tzinfo=TZ)
    llm = ScriptedModels(
        response(tool_use("create_event", work)),
        response(tool_use("plan_now", {})),
        response(
            say("J'ai ajouté le travail."),
            tool_use(
                "clarify_request",
                {
                    "question": "Voulez-vous garder Endurance Fondamentale à 11 h 15 ?",
                    "keep_activities": [dinner],
                },
            ),
        ),
    )
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.assistant = assistant(llm)
    app.state.routing = FakeRouting()
    app.state.clock = lambda: now
    with TestClient(app) as api:
        initial = converse(
            api,
            {
                "text": (
                    "Demain, je travaille toute la journée avec mon père dans la maison de "
                    "Florne à Solre-sur-Sambre. Je viens en voiture, donc pas besoin de noter "
                    "le transport."
                )
            },
        )
        assert initial["status"] == "clarification" and not initial["changed"]
        assert "J'ai ajouté" not in initial["reply"]
        draft_id = initial["draft_id"]
        with sessions() as session:
            draft = session.get(ProposalRow, uuid.UUID(draft_id))
            assert draft is not None and draft.details["plan_changes"][0]["arguments"] == work
            assert (
                session.scalar(select(ActivityRow).where(ActivityRow.title == work["title"]))
                is None
            )
        cancellation = {
            "name": "cancel_event",
            "arguments": {"activity_id": training, "scope": "occurrence"},
        }
        # The next turn uses a fresh assistant and reads the prepared steps from PostgreSQL.
        llm.script.append(
            response(
                tool_use(
                    "resume_request",
                    {
                        "draft_id": draft_id,
                        "changes": [cancellation],
                    },
                )
            )
        )
        app.state.assistant = assistant(llm)
        preview = converse(
            api, {"text": "L'entraînement annule-le et oui je vais toujours chez ma copine."}
        )
        assert preview["proposal_id"] == draft_id and not preview["changed"], preview
        for label in (
            "Solre-sur-Sambre",
            "Annulation de « Endurance Fondamentale »",
            "Souper",
            "18:00",
            "Aucun trajet ajouté",
            "chevauche",
        ):
            assert label in preview["reply"]
        with sessions() as session:
            assert (
                session.scalar(select(ActivityRow).where(ActivityRow.title == work["title"]))
                is None
            )
            row = session.get(ProposalRow, uuid.UUID(draft_id))
            assert row is not None
            work_step, cancel_step = row.details["plan_changes"]
            assert work_step["arguments"] == work and cancel_step == {**cancellation, "ids": []}
        assert preview["reply"].endswith("Êtes-vous d'accord ?")
        llm.script += decision_turn(draft_id)
        approval = converse(api, {"text": "Oui, vas-y."})
        assert approval["changed"], approval
        llm.script += [decision(draft_id), response(say("C'est déjà fait."))]
        duplicate = converse(api, {"text": "Oui !"})
        assert not duplicate["changed"]
    with sessions() as session:
        added = session.scalars(select(ActivityRow).where(ActivityRow.title == work["title"])).one()
        assert not added.travel_to and not added.travel_back
        assert added.all_day and added.place_id == "florne"
        cancelled = session.get(ActivityRow, uuid.UUID(training))
        saved = session.get(ActivityRow, uuid.UUID(dinner))
        assert cancelled is not None and cancelled.status == "cancelled"
        assert saved is not None and saved.status == "active"
        assert saved.earliest_start_at == datetime(2026, 11, 28, 18, tzinfo=TZ)
        plan = active_version(session)
        assert plan is not None
        trips = published_trips(session)
        assert all(journey["event_title"] != work["title"] for journey in trips)


@pytest.mark.parametrize("with_saved_place", [False, True])
def test_revise_workday_preview_after_question_about_hours(
    session: Session, with_saved_place: bool
) -> None:
    from tempo.db.models import PlaceRow

    seed(session)
    now = datetime(2026, 11, 27, 21, 23, tzinfo=TZ)
    ctx = OpContext(session, now, TZ, "assistant", FakeRouting(), user_id="student")
    title = "Travail à Solre-sur-Sambre"
    work = {
        "title": title,
        "scheduling": "fixed",
        "all_day": True,
        "start": "2026-11-28T00:00",
        "travel_to": False,
        "travel_back": False,
    }
    changes: list[dict[str, Any]] = []
    if with_saved_place:
        changes.append(
            {
                "name": "upsert_place",
                "arguments": {
                    "place_id": "solre_sur_sambre",
                    "name": "Solre-sur-Sambre",
                    "latitude": 50.3,
                    "longitude": 4.2,
                },
            }
        )
        work["place_id"] = "solre_sur_sambre"
    changes.append({"name": "create_event", "arguments": work})
    script = ScriptedModels(
        response(*(tool_use(change["name"], change["arguments"]) for change in changes)),
        response(say("Voici le résultat.")),
        response(say("Pour le 28 novembre, de minuit au minuit suivant.")),
    )
    agent = assistant(script)
    original = agent.reply(ctx, "Demain je travaille toute la journée à Solre, sans trajet.", [])
    original_id = original.proposal_id
    assert original_id is not None
    assert "00:00 à 00:00 le 29/11" in original.text
    question = agent.reply(
        ctx, "Attends, journée entière c'est de quelle heure à quelle heure ?", []
    )
    assert question.status == "informative" and question.draft_id is None
    original_row = session.get(ProposalRow, uuid.UUID(original_id))
    assert original_row is not None and original_row.status == "pending"

    edit: dict[str, Any] = {
        "all_day": False,
        "start": "2026-11-28T08:00",
        "end": "2026-11-28T17:00",
    }
    if with_saved_place:
        edit["place_id"] = "solre_sur_sambre"
        script.script.append(
            response(
                tool_use(
                    "resume_request",
                    {
                        "draft_id": original_id,
                        "edits": [
                            {
                                "step": len(changes),
                                "arguments": {
                                    **edit,
                                    "place_id": {"is_ref": True, "ref": "missing"},
                                },
                            }
                        ],
                    },
                )
            )
        )
        script.script.append(response(say("Quel lieu ?")))
        invalid = agent.reply(ctx, "De 8 à 17 h.", [])
        assert invalid.proposal_id is None and invalid.draft_id is None
        (told,) = tool_results(script.requests[-1])  # the model reads the error (B2, 06/12)
        assert told["ok"] is False
        assert "validation error" not in told["error"] and "pydantic.dev" not in told["error"]
        assert original_row.status == "pending"
    script.script.append(
        response(
            tool_use(
                "resume_request",
                {
                    "draft_id": original_id,
                    "edits": [{"step": len(changes), "arguments": edit}],
                },
            )
        )
    )
    revised = agent.reply(ctx, "Oui, genre 8 à 17 h.", [])
    assert original_id in script.requests[-1]["messages"][-1]["content"]
    new_id = revised.proposal_id
    assert new_id is not None and new_id != original_id, revised.text
    assert "08:00 à 17:00" in revised.text and "Aucun trajet ajouté" in revised.text
    assert original_row.status == "obsolete"
    assert (
        ctx.changed == []
        and session.scalar(select(ActivityRow).where(ActivityRow.title == title)) is None
    )
    assert session.get(PlaceRow, "solre_sur_sambre") is None
    former = assistant(
        ScriptedModels(decision(original_id), response(say("Cet aperçu a été remplacé.")))
    ).reply(ctx, "oui", [])
    assert not former.operations[0]["ok"] and ctx.changed == []
    approval = assistant(ScriptedModels(*decision_turn(new_id))).reply(ctx, "oui", [])
    assert approval.status == "completed", approval
    activity = session.scalars(select(ActivityRow).where(ActivityRow.title == title)).one()
    assert not (activity.travel_to or activity.travel_back or activity.all_day)
    assert activity.earliest_start_at == datetime(2026, 11, 28, 8, tzinfo=TZ)
    assert activity.latest_end_at == datetime(2026, 11, 28, 17, tzinfo=TZ)
    assert activity.place_id == ("solre_sur_sambre" if with_saved_place else None)
    assert (session.get(PlaceRow, "solre_sur_sambre") is not None) == with_saved_place


def test_compound_request_previews_real_results_before_applying(session: Session) -> None:
    seed(session)
    llm = ScriptedModels(
        response(say("Je regarde."), tool_use("get_context", {})),
        response(
            tool_use(
                "create_event",
                {
                    "kind": "study",
                    "title": "Physique",
                    "duration_minutes": 900,
                    "splittable": True,
                    "deadline": "2026-12-11",
                },
            ),
            tool_use(
                "create_event",
                {
                    "title": "Dentiste",
                    "scheduling": "fixed",
                    "start": "2026-12-10T21:00",
                    "duration_minutes": 30,
                    "travel_to": False,
                    "travel_back": False,
                },
            ),
        ),
        response(tool_use("plan_now", {})),
        response(say("C'est noté : 15 h de physique et le dentiste jeudi.")),
    )
    ctx = OpContext(
        session=session, now=NOW, tz=TZ, actor="assistant", routing=FakeRouting(), user_id="student"
    )
    reply = assistant(llm).reply(ctx, "15 h de physique avant vendredi et dentiste jeudi 21h", [])
    assert reply.text.startswith("Aperçu à confirmer")
    assert [o["name"] for o in reply.operations] == [
        "get_context",
        "create_event",
        "create_event",
        "plan_now",
    ]
    assert all(o["ok"] for o in reply.operations)
    # the two parallel calls were answered in ONE user message, with real results
    results = tool_results(llm.requests[2])
    assert len(results) == 2 and all(r["ok"] for r in results)
    plan = tool_results(llm.requests[3])[0]
    # computed once, at the end of the turn (user's decision of 08/12)
    assert plan["result"]["status"] == "deferred"
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Physique")) is None
    assert replan_request(session) is None
    assert reply.proposal_id is not None
    assert ctx.changed == []
    decided = assistant(ScriptedModels(*decision_turn(reply.proposal_id))).reply(
        ctx, "d'accord", []
    )
    assert decided.status == "completed" and decided.text.startswith("Confirmé"), decided.text
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Physique")).one()
    # the request carries the stable cached system prompt, tools and today's date
    first = llm.requests[0]
    assert first["system"] == [
        {"type": "text", "text": SERVICE, "cache_control": {"type": "ephemeral"}}
    ]
    assert any(tool["name"] == "create_event" for tool in first["tools"])
    # identical prefix on every call (tools, then instructions): Claude's prompt cache hits
    for later in llm.requests[1:]:
        assert later["system"] == first["system"]
        assert later["tools"] == first["tools"]
    assert "2026" in first["messages"][-1]["content"]
    assert ctx.changed == ["create_event", "create_event", "decide_proposal"]


def test_failed_operation_is_reported_to_the_model_and_rolled_back(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    seed(session)
    llm = ScriptedModels(
        response(
            tool_use(
                "create_event",
                {
                    "title": "Sortie",
                    "scheduling": "flexible",
                    "window_start": "2026-12-11T18:00",
                    "window_end": "2026-12-11T23:00",
                },
            ),
        ),
        response(say("Combien de temps dure la sortie ?")),
    )
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant")
    with caplog.at_level(logging.INFO):  # Lia's logger
        reply = assistant(llm).reply(ctx, "ajoute une sortie vendredi soir", [])
    usage = [r.getMessage() for r in caplog.records if "llm usage" in r.getMessage()]
    assert len(usage) == 2 and all("purpose=conversation" in line for line in usage)
    assert not any("sortie" in line.lower() for line in usage)  # no content in the log
    assert reply.text.endswith("?")
    result = tool_results(llm.requests[1])[0]
    assert not result["ok"] and "durée non précisée" in result["error"]
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Sortie")).first() is None
    assert ctx.changed == []


def test_unavailable_llm_raises_to_be_reported(session: Session) -> None:
    llm = ScriptedModels(outage())
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant")
    with pytest.raises(LLMUnavailableError):
        assistant(llm).reply(ctx, "bonjour", [])
    refused = ScriptedModels(blocked())
    with pytest.raises(LLMUnavailableError):
        assistant(refused).reply(ctx, "bonjour", [])


def test_runaway_loop_is_bounded_by_the_time_budget(session: Session) -> None:
    """No cap on the number of steps: a model that never answers is stopped by the 60 s
    budget (each step here takes 10 s), nothing changed."""
    seed(session)
    llm = ScriptedModels(*[response(tool_use("get_summary", {})) for _ in range(20)])
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant")
    clock = itertools.count(0, 10).__next__
    reply = assistant(llm, budget_seconds=60, clock=clock).reply(ctx, "boucle", [])
    assert "manque de temps" in reply.text and len(llm.requests) == 5


def test_a_request_holds_every_change_the_user_asks_for(session: Session) -> None:
    """No artificial cap on the steps of a request (formerly five): six changes, one preview."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    tasks = [
        {"kind": "study", "title": f"Tâche {n}", "duration_minutes": 30, "splittable": True}
        for n in range(6)
    ]
    llm = ScriptedModels(
        response(*(tool_use("create_event", task) for task in tasks)), response(say("Prêt."))
    )
    reply = assistant(llm).reply(ctx, "ajoute ces six tâches", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id is not None, reply.text
    row = session.get(ProposalRow, uuid.UUID(reply.proposal_id))
    assert row is not None
    assert [step["arguments"] for step in row.details["plan_changes"]] == tasks


def test_a_later_replan_without_options_keeps_the_one_asked(session: Session) -> None:
    """A global re-plan asked in the turn stays the request's re-plan: a later plan_now without
    options does not make the turn direct."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    llm = ScriptedModels(
        response(tool_use("plan_now", {"mode": "global"})),
        response(tool_use("plan_now", {})),
        response(say("Tout est réorganisé.")),
    )
    reply = assistant(llm).reply(ctx, "réorganise tout", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id is not None, reply.text
    row = session.get(ProposalRow, uuid.UUID(reply.proposal_id))
    assert row is not None and row.details["plan"] == {"mode": "global"}
    assert ctx.changed == [] and replan_request(session) is None


def test_a_failed_change_not_corrected_stops_the_batch(session: Session) -> None:
    """The model may correct a failed change in the turn; when it does not, the failure is told
    and nothing of the batch is applied (nor announced as done)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    event = {
        "title": "Dentiste",
        "scheduling": "fixed",
        "start": "2026-12-10T21:00",
        "duration_minutes": 30,
        "travel_to": False,
        "travel_back": False,
    }
    llm = ScriptedModels(
        response(tool_use("create_event", event)),
        response(tool_use("update_event", {"activity_id": "faux", "duration_minutes": 60})),
        response(say("C'est fait.")),
    )
    reply = assistant(llm).reply(ctx, "ajoute le dentiste et passe la tâche à une heure", [])
    assert reply.status == "interrupted" and reply.text.startswith("Lot interrompu : ")
    assert "update_event" not in reply.text, reply.text  # never a tool name (review of 04/12)
    assert "introuvable" in reply.text and "Aucune modification appliquée" in reply.text
    assert "Fait :" not in reply.text and "C'est fait" not in reply.text
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Dentiste")) is None
    assert ctx.changed == [] and replan_request(session) is None


def test_a_simulated_simple_addition_is_previewed_then_applied_on_yes(session: Session) -> None:
    """« Et si j'ajoutais… » in one turn: the model adds then simulates (plan_now dry_run); the
    addition is previewed with the plan's diff, not applied; « oui » applies it."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    task = {"kind": "study", "title": "Chimie", "duration_minutes": 120, "splittable": True}
    llm = ScriptedModels(
        response(tool_use("create_event", task)),
        response(tool_use("plan_now", {"dry_run": True})),
        response(say("Voici la simulation.")),
    )
    reply = assistant(llm).reply(ctx, "et si j'ajoutais 2 h de chimie ?", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id is not None, reply.text
    assert reply.text.startswith("Aperçu à confirmer. Ajout de l'activité « Chimie » (120 min).")
    assert "Aucun autre changement du planning" not in reply.text  # the plan's diff is told
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Chimie")) is None
    applied = assistant(ScriptedModels(*decision_turn(reply.proposal_id))).reply(ctx, "oui", [])
    assert applied.status == "completed", applied.text
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Chimie")).one()


def test_a_preview_shows_the_plan_before_and_after_for_lia_s_card(session: Session) -> None:
    """A preview carries a display block for Lia's card (decision of 08/12: Lia knows nothing of
    Tempo; Tempo's preview of the plan joins it): the days that change, before and after, the
    request to decide, and the answers that decide it (said in the conversation)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    task = {"kind": "study", "title": "Chimie", "duration_minutes": 120, "splittable": True}
    llm = ScriptedModels(
        response(tool_use("create_event", task)),
        response(say("J'ajoute la chimie.")),
    )
    reply = assistant(llm).reply(ctx, "ajoute 2 h de chimie", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id is not None, reply.text
    [block] = reply.display
    assert block["element"] == "tempo-plan-preview"
    assert block["text"] == reply.text  # what a card without Tempo's element shows
    assert block["actions"] == [
        {"label": "Accepter", "say": "oui"},
        {"label": "Refuser", "say": "non"},
    ]
    data = block["data"]
    assert data["proposal_id"] == reply.proposal_id
    assert data["days"], data
    for day in data["days"]:
        assert day["before"] != day["after"]
    after = [item["title"] for day in data["days"] for item in day["after"]]
    before = [item["title"] for day in data["days"] for item in day["before"]]
    assert "Étude : Chimie" in after and "Étude : Chimie" not in before
    item = next(i for d in data["days"] for i in d["after"] if i["title"] == "Étude : Chimie")
    assert set(item) == {"type", "title", "start", "end", "location", "fixed"}
    plain = assistant(ScriptedModels(response(say("Rien.")))).reply(ctx, "bonjour", [])
    assert plain.display == []  # only a preview of the plan shows one


def test_a_preview_of_absences_names_each_class_and_its_attendance(session: Session) -> None:
    """06/12, C: absences previewed by class, day and attendance, then everything the re-plan
    changes (the user's correction of 07/12: « montre tout ce qui change »)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    classes = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    ).all()
    calls = [
        tool_use(
            "set_class_attendance", {"activity_id": f"activity:{row.id}", "attendance": "absent"}
        )
        for row in classes[:2]
    ]
    partial = {
        "activity_id": f"activity:{classes[2].id}",
        "attendance": "partial",
        "arrive_at": "2026-12-09T11:00",
    }
    llm = ScriptedModels(
        response(*calls, tool_use("set_class_attendance", partial)), response(say("Prêt."))
    )
    reply = assistant(llm).reply(ctx, "je ne vais pas en cours lundi ni mardi", [])
    assert reply.status == "pending_confirmation", reply.text
    assert reply.text.startswith(
        "Aperçu à confirmer. "
        "Présence au cours « Analyse » le 07/12 de 10:00 à 12:00 : absent. "
        "Présence au cours « Analyse » le 08/12 de 10:00 à 12:00 : absent. "
        "Présence au cours « Analyse » le 09/12 de 10:00 à 12:00 : arrivée 11:00, départ 12:00."
    ), reply.text
    assert reply.text.endswith("Êtes-vous d'accord ?")


def test_a_preview_of_a_planned_location_names_the_place_and_its_period(
    session: Session,
) -> None:
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    stay = {"place_id": "club", "start": "2026-12-08T19:00", "end": "2026-12-09T08:00"}
    llm = ScriptedModels(response(tool_use("set_planned_location", stay)), response(say("Prêt.")))
    reply = assistant(llm).reply(ctx, "je dors au club mardi", [])
    assert reply.text.startswith(
        "Aperçu à confirmer. Lieu prévu « Club » le 08/12 de 19:00 à 08:00 le 09/12. "
    ), reply.text


def test_a_preview_never_tells_the_start_of_a_window_as_a_time(session: Session) -> None:
    """A flexible activity not placed yet has no time: never « le 08/12 à 00:00 » from its
    window."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    training = {
        "kind": "training",
        "title": "Gainage",
        "scheduling": "flexible",
        "duration_minutes": 30,
        "window_start": "2026-12-08T00:00",
        "window_end": "2026-12-09T00:00",
        "travel_to": False,
        "travel_back": False,
    }
    llm = ScriptedModels(
        response(tool_use("create_event", training)),
        response(tool_use("plan_now", {"dry_run": True})),
        response(say("Prêt.")),
    )
    reply = assistant(llm).reply(ctx, "et si j'ajoutais du gainage mardi ?", [])
    assert reply.text.startswith("Aperçu à confirmer. Ajout de l'activité « Gainage » (30 min)")
    assert "00:00" not in reply.text, reply.text


def test_a_preview_keeps_the_new_problems_of_its_replan(session: Session) -> None:
    """What the user must know before agreeing: a new problem of the re-plan is told."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    blocked = {
        "title": "Bloquée",
        "scheduling": "flexible",
        "duration_minutes": 120,
        "window_start": "2026-12-09T10:00",
        "window_end": "2026-12-09T12:00",
        "travel_to": False,
        "travel_back": False,
    }
    llm = ScriptedModels(
        response(tool_use("create_event", blocked)),
        response(tool_use("plan_now", {"dry_run": True})),
        response(say("Prêt.")),
    )
    reply = assistant(llm).reply(ctx, "et si j'ajoutais ça mercredi ?", [])
    assert "Attention : « Bloquée » sans créneau possible." in reply.text, reply.text


def _absence_preview(session: Session, ctx: OpContext, day: int = 0) -> str:
    """A preview of the absence from the seed's class of ``day`` (0: Monday 07/12)."""
    lessons = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    ).all()
    absent = {"activity_id": f"activity:{lessons[day].id}", "attendance": "absent"}
    llm = ScriptedModels(response(tool_use("set_class_attendance", absent)), response(say("Prêt.")))
    preview = assistant(llm).reply(ctx, "je ne vais pas au cours", [])
    assert preview.proposal_id is not None, preview.text
    return preview.proposal_id


def _versions(session: Session) -> int:
    return len(session.scalars(select(ScheduleVersion.id)).all())


def test_a_confirmation_tells_what_it_did_with_one_replan(session: Session) -> None:
    """06/12 (A6, §8): the confirmation tells the changes made and the new problems of its
    re-plan (the model has no reason to re-plan again): one version, never « Planning
    inchangé »."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    proposal = _absence_preview(session, ctx)
    before = _versions(session)
    llm = ScriptedModels(*decision_turn(proposal))
    reply = assistant(llm).reply(ctx, "oui", [])
    assert reply.status == "completed", reply.text
    assert reply.text.startswith(
        "Confirmé : Présence au cours « Analyse » le 07/12 de 10:00 à 12:00 : absent."
    ), reply.text
    assert "Planning inchangé" not in reply.text
    (told,) = tool_results(llm.requests[1])
    assert told["result"] == reply.text.split("\n")[0]
    assert _versions(session) == before + 1


QUESTION = "Tempo me demande : « Analyse à 10:00 : Tu n'es pas parti. Tu vas au cours ? » "
"""What Home Assistant says to Lia when « tu vas au cours ? » is answered on the phone, before
the answer (``notify_bridge``)."""


def _asked_to_class(session: Session) -> tuple[ActivityRow, NotificationRow, OpContext]:
    """« Tu vas au cours ? » about the seed's first class, delivered (Home Assistant acknowledged
    it), and the conversation where the phone's answer is said."""
    seed(session)
    lesson = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    ).first()
    assert lesson is not None
    message = "Tu n'es pas parti. Tu vas au cours ?"
    notify(session, "attendance", "Analyse à 10:00", message, f"attendance:{lesson.id}")
    question = session.scalars(select(NotificationRow)).one()
    question.acknowledged_at = NOW
    session.flush()
    thread = f"lia-tempo-{question.id}"
    ctx = OpContext(
        session, NOW, TZ, "assistant", FakeRouting(), user_id="student", conversation_id=thread
    )
    return lesson, question, ctx


def test_going_to_class_is_a_simple_answer(session: Session, replans: Counter[str]) -> None:
    """Issue #7: « J'y vais » took a minute and asked to confirm « Notification lue.
    Trajets recalculés ». User's decisions of 19/12: a simple answer; the model is not given the
    acknowledgement of a notification (Home Assistant's alone), nothing is previewed or
    re-planned."""
    _, question, ctx = _asked_to_class(session)
    assert "acknowledge_notification" not in {tool["name"] for tool in model_tools()}
    models = ScriptedModels(
        response(tool_use("acknowledge_notification", {"id": str(question.id)})),  # as observed
        response(say("Très bien, bon cours !")),
    )
    reply = assistant(models).reply(ctx, QUESTION + "Ma réponse : J'y vais", [])
    assert (reply.status, reply.proposal_id) == ("informative", None), reply.text
    assert reply.text == "Très bien, bon cours !"
    (told,) = tool_results(models.requests[1])
    assert told == {"ok": False, "error": "opération inconnue : acknowledge_notification"}
    assert replans["replan"] == 0 and session.scalars(select(ProposalRow)).all() == []
    assert ctx.changed == [] and replan_request(session) is None


def test_not_going_to_class_is_previewed_with_its_re_plan(
    session: Session, replans: Counter[str]
) -> None:
    """« Je n'y vais pas » changes the plan (the class without its journeys): previewed with its
    re-plan, to confirm (19/12)."""
    lesson, _, ctx = _asked_to_class(session)
    absent = {"activity_id": f"activity:{lesson.id}", "attendance": "absent"}
    models = ScriptedModels(
        response(tool_use("set_class_attendance", absent)), response(say("Prêt."))
    )
    reply = assistant(models).reply(ctx, QUESTION + "Ma réponse : Je n'y vais pas", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id is not None, reply.text
    assert reply.text.startswith(
        "Aperçu à confirmer. Présence au cours « Analyse » le 07/12 de 10:00 à 12:00 : absent."
    ), reply.text
    assert replans["replan"] == 1


def test_no_request_acknowledges_a_notification(session: Session) -> None:
    """Home Assistant alone acknowledges a notification it delivered (user's decision of 19/12):
    never a step of a request, Claude's included."""
    _, question, ctx = _asked_to_class(session)
    read = Change(name="acknowledge_notification", arguments={"id": str(question.id)})
    with pytest.raises(OpError):
        prepare(ctx, ProposeIn(changes=[read]))


REMINDER = {"message": "Appeler le coach", "at": "2026-12-09T09:00"}


def test_a_change_that_leaves_the_plan_as_it_is_is_never_re_planned(
    session: Session, replans: Counter[str]
) -> None:
    """User's decision of 19/12 (#7): a batch without a change of the plan (a reminder) is
    previewed and confirmed without a re-plan; its confirmation publishes nothing it did not
    show."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    versions = _versions(session)
    models = ScriptedModels(response(tool_use("create_reminder", REMINDER)), response(say("Prêt.")))
    reply = assistant(models).reply(ctx, "rappelle-moi d'appeler le coach mercredi", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id is not None, reply.text
    assert reply.text.startswith("Aperçu à confirmer. Ajout du rappel"), reply.text
    applied = assistant(ScriptedModels(*decision_turn(reply.proposal_id))).reply(ctx, "oui", [])
    assert applied.status == "completed", applied.text
    assert session.scalars(
        select(ReminderRow).where(ReminderRow.message == REMINDER["message"])
    ).one()
    assert replans["replan"] == 0 and _versions(session) == versions


def test_a_re_plan_asked_with_a_reminder_is_previewed_and_confirmed(
    session: Session, replans: Counter[str]
) -> None:
    """The re-plan the user asks for changes the plan: with a reminder, it is previewed and
    confirmed with it (19/12), its plan published as previewed, without another calculation
    (issue #2)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    models = ScriptedModels(
        response(tool_use("plan_now", {})),
        response(tool_use("create_reminder", REMINDER)),
        response(say("Prêt.")),
    )
    reply = assistant(models).reply(ctx, "recalcule et rappelle-moi d'appeler le coach", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id is not None, reply.text
    assert replans["replan"] == 2  # the re-plan asked, then the preview's (a step followed)
    applied = assistant(ScriptedModels(*decision_turn(reply.proposal_id))).reply(ctx, "oui", [])
    assert applied.status == "completed", applied.text
    assert replans["replan"] == 2


@pytest.mark.parametrize("first", ["reminder", "change"])
def test_a_reminder_joined_with_a_change_of_the_plan_is_re_planned(
    session: Session, replans: Counter[str], first: str
) -> None:
    """19/12 (#7): a reminder and a change of the plan in the same request waiting in the
    thread, in either order, are re-planned together at the preview, whose plan the
    confirmation publishes (issue #2)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    turns = {
        "reminder": ("rappelle-moi d'appeler le coach", tool_use("create_reminder", REMINDER)),
        "change": ("ajoute le dentiste jeudi à 21 h", tool_use("create_event", DENTIST)),
    }
    second = "change" if first == "reminder" else "reminder"
    for name, before in ((first, 0), (second, 1)):
        message, call = turns[name]
        models = ScriptedModels(response(call), response(say("Prêt.")))
        reply = assistant(models).reply(ctx, message, [])
        assert reply.status == "pending_confirmation" and reply.proposal_id, reply.text
        assert replans["replan"] == before + (first == "change")
    assert reply.proposal_id is not None
    applied = assistant(ScriptedModels(*decision_turn(reply.proposal_id))).reply(ctx, "oui", [])
    assert applied.status == "completed", applied.text
    assert replans["replan"] == 1 + (first == "change")


def test_a_request_of_claude_with_a_reminder_only_is_not_re_planned(
    session: Session, replans: Counter[str]
) -> None:
    """19/12 (#7): Claude's request (``prepare``) holding only a reminder, without a re-plan
    asked, is previewed without one."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    reply = prepare(ctx, ProposeIn(changes=[Change(name="create_reminder", arguments=REMINDER)]))
    assert reply.status == "pending_confirmation", reply.text
    assert replans["replan"] == 0


def test_a_request_saved_before_the_19_12_is_obsolete(
    session: Session, replans: Counter[str]
) -> None:
    """A request saved before 19/12 held ``plan: {}`` for « re-plan by default », without the
    plan of its preview: it can no longer be published as previewed, its agreement is refused
    as obsolete (user's decision of 19/12, issue #2)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    models = ScriptedModels(response(tool_use("create_reminder", REMINDER)), response(say("Prêt.")))
    reply = assistant(models).reply(ctx, "rappelle-moi d'appeler le coach mercredi", [])
    assert reply.status == "pending_confirmation" and reply.proposal_id, reply.text
    row = session.get_one(ProposalRow, uuid.UUID(reply.proposal_id))
    assert row.details["plan"] is None
    row.details = {**row.details, "plan": {}}
    session.flush()
    applied = assistant(ScriptedModels(*decision_turn(reply.proposal_id))).reply(ctx, "oui", [])
    assert row.status == "obsolete", applied.text
    assert not session.scalars(
        select(ReminderRow).where(ReminderRow.message == REMINDER["message"])
    ).all()
    assert replans["replan"] == 0


AFTER_REFUSAL = "Rien d'autre n'est préparé après un refus : redites votre autre demande."


def test_a_refusal_ends_the_turn_without_replan(session: Session) -> None:
    """06/12 (A6, C): « un refus abandonne tout » : after a refusal, nothing else is prepared
    or computed in the message; the model reads why, the user reads the refusal and that
    nothing else was prepared (07/12, M3)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    proposal = _absence_preview(session, ctx)
    before = _versions(session)
    llm = ScriptedModels(
        decision(proposal, approve=False),
        response(tool_use("plan_now", {})),
        response(say("J'ai recalculé les trajets.")),
    )
    reply = assistant(llm).reply(ctx, "non", [])
    (told,) = tool_results(llm.requests[2])
    assert told["ok"] is False and "refus" in told["error"], told
    assert reply.status == "rejected"
    assert reply.text == f"Refusé : les changements de l'aperçu.\n{AFTER_REFUSAL}", reply.text
    assert _versions(session) == before and replan_request(session) is None


def test_a_refusal_never_prepares_a_new_preview(session: Session) -> None:
    """06/12 (C): a refusal read as a new request made a new preview; the refusal ends the
    turn (decision D3: a new request waits for the next message)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    proposal = _absence_preview(session, ctx)
    lesson = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    ).all()[1]
    again = {"activity_id": f"activity:{lesson.id}", "attendance": "absent"}
    llm = ScriptedModels(
        decision(proposal, approve=False),
        response(tool_use("set_class_attendance", again)),
        response(tool_use("clarify_request", {"question": "Et mardi ?"})),
        response(say("Voici un nouvel aperçu.")),
    )
    reply = assistant(llm).reply(ctx, "non, corrige l'interprétation des absences", [])
    assert [r["ok"] for r in tool_results(llm.requests[2])] == [False]
    assert [r["ok"] for r in tool_results(llm.requests[3])] == [False]
    assert reply.status == "rejected" and reply.proposal_id is None and reply.draft_id is None
    assert reply.text == f"Refusé : les changements de l'aperçu.\n{AFTER_REFUSAL}", reply.text
    statuses = session.scalars(select(ProposalRow.status)).all()
    assert statuses == ["rejected"]
    assert lesson.attendance is None


DENTIST = {
    "title": "Dentiste",
    "scheduling": "fixed",
    "start": "2026-12-10T21:00",
    "duration_minutes": 30,
    "travel_to": False,
    "travel_back": False,
}


@pytest.mark.parametrize("waiting", ["preview", "draft", "coach"])
def test_a_refusal_says_once_that_the_other_request_was_not_prepared(
    session: Session, waiting: str
) -> None:
    """07/12 (M3 of the review, R4): a refusal ends the message, whatever is refused (the
    thread's preview or draft, a proposal of the coach); another request of the same message
    is not prepared and the reply says so, once, even when facts replace the model's text."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    if waiting == "preview":
        refused, told = _absence_preview(session, ctx), "Refusé : les changements de l'aperçu."
    elif waiting == "draft":
        asked = assistant(
            ScriptedModels(response(tool_use("clarify_request", {"question": "Quand ?"})))
        ).reply(ctx, "ajoute un rendez-vous", [])
        refused, told = str(asked.draft_id), "Demande abandonnée."
    else:
        coach = ProposalRow(
            kind="coach_plan_change", title="Séance du coach", dedupe_key="c", created_at=NOW
        )
        session.add(coach)
        session.flush()
        refused, told = str(coach.id), "Refusé : « Séance du coach »."
    llm = ScriptedModels(
        response(
            tool_use("decide_proposal", {"proposal_id": refused, "approve": False}),
            tool_use("create_event", DENTIST),
        ),
        response(tool_use("plan_now", {})),
        response(say("C'est noté, le dentiste est ajouté.")),
    )
    reply = assistant(llm).reply(ctx, "non, et ajoute le dentiste jeudi à 21 h", [])
    assert reply.status == "rejected", reply.text
    assert reply.text == f"{told}\n{AFTER_REFUSAL}", reply.text
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Dentiste")) is None
    assert session.scalars(select(ProposalRow).where(ProposalRow.status == "pending")).all() == []


def test_a_refusal_alone_and_a_refusal_cut_short_are_told_as_they_are(session: Session) -> None:
    """The announcement follows an attempt only: a refusal alone is told alone; a turn that
    runs out of time after an attempt tells it before the interruption."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    alone = assistant(ScriptedModels(*decision_turn(_absence_preview(session, ctx), False)))
    assert alone.reply(ctx, "non", []).text == "Refusé : les changements de l'aperçu."
    proposal = _absence_preview(session, ctx, day=1)
    ticks = iter([0.0, 0.0, 58.0])
    llm = ScriptedModels(
        response(
            tool_use("decide_proposal", {"proposal_id": proposal, "approve": False}),
            tool_use("create_event", DENTIST),
        )
    )
    cut = assistant(llm, budget_seconds=60, clock=lambda: next(ticks)).reply(
        ctx, "non, et le dentiste", []
    )
    assert cut.text == (
        f"Refusé : les changements de l'aperçu.\n{AFTER_REFUSAL}\n"
        "Je manque de temps pour finir. Aucune modification appliquée."
    ), cut.text


def test_the_instructions_leave_the_replan_to_tempo() -> None:
    """The code re-plans after a change, for a preview and at confirmation: the model is not
    told to call plan_now after changes (06/12, A6)."""
    assert "Après des changements qui touchent le planning, appelle plan_now" not in SERVICE
    assert "Un refus clôt la demande" in SERVICE


def test_a_replan_is_not_a_step_of_a_request(session: Session) -> None:
    """The re-plan of a request is its options, never a declared step: the model reads why
    (like the error of any other tool) and answers in the same turn."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    declared = {"changes": [{"name": "plan_now", "arguments": {}}], "question": "Quand ?"}
    llm = ScriptedModels(
        response(tool_use("clarify_request", declared)), response(say("Quand veux-tu ?"))
    )
    reply = assistant(llm).reply(ctx, "réorganise plus tard", [])
    (told,) = tool_results(llm.requests[1])
    assert told == {
        "ok": False,
        "error": "étape impossible dans une demande : une consultation ou un recalcul n'en est "
        "pas une",
    }
    assert reply.text == "Quand veux-tu ?" and not reply.draft_id
    assert list(session.scalars(select(ProposalRow))) == []


def test_a_clarification_with_an_invalid_step_is_corrected_in_the_turn(session: Session) -> None:
    """B2 (06/12): a step with invalid arguments in ``clarify_request`` is an error the model
    reads; corrected in the same turn, the draft is made (one turn, no interruption)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")

    def asked(at: str) -> dict[str, Any]:
        change = {"name": "set_residence_switch", "arguments": {"day": "2026-12-11", "at": at}}
        return {"changes": [change], "question": "À partir de quel vendredi ?"}

    llm = ScriptedModels(
        response(tool_use("clarify_request", asked("midi"))),
        response(tool_use("clarify_request", asked("12:00"))),
    )
    reply = assistant(llm).reply(ctx, "je change de résidence à midi", [])
    (told,) = tool_results(llm.requests[1])
    assert told["ok"] is False and "at" in told["error"], told
    assert reply.status == "clarification" and reply.draft_id is not None, reply.text
    draft = session.get(ProposalRow, uuid.UUID(reply.draft_id))
    assert draft is not None
    assert [step["arguments"] for step in draft.details["plan_changes"]] == [
        {"day": "2026-12-11", "at": "12:00"}
    ]


def test_a_resumed_request_whose_step_fails_is_told_to_the_model_and_kept(
    session: Session,
) -> None:
    """B2 (06/12): a step of a resumed draft that fails when it runs again is an error the
    model reads; the draft keeps its steps and waits, nothing is written."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    rename = {"name": "update_event", "arguments": {"activity_id": str(training.id), "title": "X"}}
    kept = assistant(
        ScriptedModels(
            response(tool_use("clarify_request", {"changes": [rename], "question": "Quand ?"}))
        )
    ).reply(ctx, "renomme le fractionné", [])
    assert kept.draft_id is not None
    assert run_operation(ctx, "cancel_event", {"activity_id": str(training.id)})["ok"]
    llm = ScriptedModels(
        response(tool_use("resume_request", {"draft_id": kept.draft_id})),
        response(say("Le fractionné est annulé : que veux-tu faire ?")),
    )
    reply = assistant(llm).reply(ctx, "mardi", [])
    (told,) = tool_results(llm.requests[1])
    assert told["ok"] is False and told["error"].startswith("lot interrompu à l'étape 1 : ")
    assert reply.text == "Le fractionné est annulé : que veux-tu faire ?", reply.text
    draft = session.get(ProposalRow, uuid.UUID(kept.draft_id))
    assert draft is not None and draft.status == "pending"
    assert draft.details["plan_changes"][0]["arguments"] == rename["arguments"]
    assert session.get(ActivityRow, training.id).title != "X"  # type: ignore[union-attr]
    assert list(session.scalars(select(ProposalRow))) == [draft]


def test_a_control_tool_called_with_others_is_an_error_the_model_reads(session: Session) -> None:
    """``clarify_request`` is called alone: with another call, the model reads why, the other
    call runs, and a second ``clarify_request`` keeps it in the draft."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    task = {"kind": "study", "title": "Chimie", "duration_minutes": 60, "splittable": True}
    question = {"question": "Pour quand ?"}
    llm = ScriptedModels(
        response(tool_use("create_event", task), tool_use("clarify_request", question)),
        response(tool_use("clarify_request", question)),
    )
    reply = assistant(llm).reply(ctx, "ajoute de la chimie", [])
    results = tool_results(llm.requests[1])
    assert [r["ok"] for r in results] == [True, False], results
    assert reply.status == "clarification" and reply.draft_id is not None, reply.text
    draft = session.get(ProposalRow, uuid.UUID(reply.draft_id))
    assert draft is not None
    assert [step["name"] for step in draft.details["plan_changes"]] == ["create_event"]
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Chimie")) is None


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def test_operations_api_catalogue_and_idempotency(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    with sessions() as s:
        seed(s)
        s.commit()
    with TestClient(create_app(Settings(api_token=TOKEN, database_url=database_url))) as api:
        catalogue = api.get("/v1/operations", headers=AUTH).json()
        names = {op["name"] for op in catalogue}
        assert {"create_event", "log_work", "search_journey"} <= names
        assert "decide_proposal" not in names  # the user decides, in conversation only
        body = {"title": "Rapport", "kind": "task", "duration_minutes": 60, "splittable": True}
        headers = {**AUTH, "Idempotency-Key": "abc-1"}
        one = api.post("/v1/operations/create_event", headers=headers, json=body)
        two = api.post("/v1/operations/create_event", headers=headers, json=body)
        assert one.status_code == 200 and one.json() == two.json()
        conflict = api.post(
            "/v1/operations/create_event", headers=headers, json={**body, "title": "Autre"}
        )
        assert conflict.status_code == 409
        bad = api.post("/v1/operations/create_event", headers=AUTH, json={"title": ""})
        assert bad.status_code == 422
        unknown = api.post("/v1/operations/nope", headers=AUTH, json={})
        assert unknown.status_code == 404
        decision = {"proposal_id": "0" * 8, "approve": True}
        refused = api.post("/v1/operations/decide_proposal", headers=AUTH, json=decision)
        assert (refused.status_code, refused.json()) == (404, unknown.json())
    with sessions() as s:
        assert len(list(s.scalars(select(ActivityRow).where(ActivityRow.title == "Rapport")))) == 1
    _ = datetime.now(UTC)


def test_concurrent_replans_never_overwrite_each_other(sessions: sessionmaker[Session]) -> None:
    """B13: API and worker re-planning at the same time are serialised (advisory lock):
    exactly one active version remains and the second plans on top of the first."""
    import threading

    from tempo.db.models import ScheduleVersion
    from tempo.planning.service import replan

    with sessions() as s:
        seed(s)
        s.commit()
    errors: list[BaseException] = []

    def run(reason: str) -> None:
        try:
            with sessions() as s:
                replan(s, FakeRouting(), NOW, TZ, reason=reason)
                s.commit()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(f"r{i}",)) for i in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not errors, errors
    with sessions() as s:
        states = [v.state for v in s.scalars(select(ScheduleVersion))]
    assert states.count("active") == 1 and states.count("superseded") == 2


def test_llm_outage_after_a_change_rolls_back_the_turn(session: Session) -> None:
    """An interrupted Claude turn leaves no business change or replan request."""
    seed(session)
    llm = ScriptedModels(
        response(
            tool_use("create_event", {"kind": "study", "title": "Économie", "duration_minutes": 60})
        ),
        outage(),
    )
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant")
    with pytest.raises(LLMUnavailableError):
        assistant(llm).reply(ctx, "ajoute 1 h d'économie", [])
    assert ctx.changed == []
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Économie")) is None


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (outage(), "LLM injoignable"),
        (error(401, "authentication_error"), "accès à l'API Claude refusé (clé)"),
    ],
    ids=["unreachable", "denied"],
)
def test_claude_api_failure_is_reported_without_writes(
    sessions: sessionmaker[Session],
    database_url: str,
    failure: httpx2.Response | Exception,
    reason: str,
) -> None:
    """The Claude API out of reach or refusing the key is an announced outage, even after a
    change in the turn."""
    with sessions() as s:
        seed(s)
        s.commit()
    llm = ScriptedModels(
        response(
            tool_use("create_event", {"kind": "study", "title": "Économie", "duration_minutes": 60})
        ),
        failure,
    )
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    with TestClient(app) as api:
        app.state.assistant = assistant(llm)
        body = converse(api, {"text": "ajoute 1 h d'économie"})
    assert body["error"] == "llm_unavailable" and body["changed"] is False
    assert reason in body["reply"] and "Rien n'a été modifié" in body["reply"]
    with sessions() as s:
        assert s.scalar(select(ActivityRow).where(ActivityRow.title == "Économie")) is None
        assert replan_request(s) is None


def test_time_budget_rolls_back_the_whole_turn(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(session)
    ticks = iter([0.0, 1.0, 58.0, 58.0])
    bounds: list[float] = []
    step = ClaudeChat.step

    async def bounded(chat: ClaudeChat, conversation: Any, seconds: float) -> Any:
        bounds.append(seconds)  # what Lia's Claude adapter gives the API call (asyncio.timeout)
        return await step(chat, conversation, seconds)

    monkeypatch.setattr(ClaudeChat, "step", bounded)
    llm = ScriptedModels(
        response(
            tool_use(
                "create_event",
                {"kind": "study", "title": "Bio", "duration_minutes": 30, "splittable": True},
            )
        ),
        response(say("jamais atteint")),
    )
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant")
    agent = assistant(llm, budget_seconds=60, clock=lambda: next(ticks))
    reply = agent.reply(ctx, "ajoute bio", [])
    assert "manque de temps" in reply.text and "Aucune modification" in reply.text
    assert ctx.changed == [] and replan_request(session) is None
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Bio")) is None
    assert len(llm.requests) == 1
    assert bounds == [59.0]  # the call is bounded by what remains of the budget, not all of it


@pytest.mark.parametrize("failure", ["repeated", "truncated"])
def test_interrupted_compound_turn_never_commits_a_prefix(session: Session, failure: str) -> None:
    seed(session)
    first = response(
        tool_use(
            "create_event",
            {"kind": "study", "title": "Lot A", "duration_minutes": 45, "splittable": True},
        )
    )
    following = {
        "repeated": [first],
        "truncated": [
            response(
                tool_use("create_event", {"kind": "study", "title": "Lot B"}), stop="max_tokens"
            )
        ],
    }
    ctx = OpContext(
        session=session, now=NOW, tz=TZ, actor="assistant", routing=FakeRouting(), user_id="a"
    )
    result = assistant(ScriptedModels(first, *following[failure])).reply(ctx, "modifie le lot", [])
    assert "Aucune modification" in result.text
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Lot A")) is None
    assert ctx.changed == [] and replan_request(session) is None
    # user's decision of 08/12: nothing is kept for a later turn either
    assert result.status == "interrupted" and result.draft_id is None
    assert session.scalar(select(func.count()).select_from(ProposalRow)) == 0


@pytest.mark.parametrize("decision", ["approved", "rejected", "expired", "stale"])
def test_proposal_api_binds_user_revision_arguments_and_expiry(
    sessions: sessionmaker[Session], database_url: str, decision: str
) -> None:
    with sessions.begin() as session:
        seed(session)
    changes: list[dict[str, Any]] = [
        {
            "name": "create_event",
            "arguments": {
                "kind": "study",
                "title": "Lot approuvé",
                "duration_minutes": 60,
                "splittable": True,
            },
        },
        {
            "name": "create_event",
            "arguments": {
                "kind": "study",
                "title": "Lot complément",
                "duration_minutes": 30,
                "splittable": True,
            },
        },
    ]
    script = ScriptedModels(
        response(*(tool_use(change["name"], change["arguments"]) for change in changes)),
        response(say("Prêt.")),
    )
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.assistant = assistant(script)
    app.state.routing = FakeRouting()
    app.state.clock = lambda: NOW
    with TestClient(app) as api:
        preview = converse(api, {"text": "simule", "user_id": "a"})
        assert not preview["changed"]
        proposal_id = preview["proposal_id"]
        assert preview["reply"].endswith("Êtes-vous d'accord ?")
        with sessions() as session:
            row = session.get(ProposalRow, uuid.UUID(proposal_id))
            assert row is not None
            steps = row.details["plan_changes"]
            assert [{"name": s["name"], "arguments": s["arguments"]} for s in steps] == changes
            assert (
                session.scalar(select(ActivityRow).where(ActivityRow.title == "Lot approuvé"))
                is None
            )
            assert replan_request(session) is None
        answer = {"proposal_id": proposal_id, "approve": decision != "rejected"}
        # Another user's « oui »: the request is not theirs, the model cannot decide it.
        script.script += [
            response(tool_use("decide_proposal", answer)),
            response(say("Aucune demande à confirmer.")),
        ]
        response_other = converse(api, {"text": "oui", "user_id": "b"})
        assert not response_other["changed"]
        assert not response_other["operations"][0]["ok"]
        if decision == "expired":
            app.state.clock = lambda: NOW + timedelta(minutes=16)
        if decision == "stale":
            assert (
                api.post(
                    "/v1/operations/create_event",
                    headers=AUTH,
                    json={
                        "kind": "study",
                        "title": "Autre tâche",
                        "duration_minutes": 60,
                        "splittable": True,
                    },
                ).status_code
                == 200
            )
        script.script += [
            response(tool_use("decide_proposal", answer)),
            response(say("C'est noté.")),  # the model reads the outcome and answers
        ]
        said = "non merci" if decision == "rejected" else "ouais vas-y"
        first = converse(api, {"text": said, "user_id": "a"})
        assert first["operations"][0]["name"] == "decide_proposal"
        assert first["changed"] == (decision in {"approved", "rejected"})
    with sessions() as session:
        tasks = list(
            session.scalars(select(ActivityRow).where(ActivityRow.title == "Lot approuvé"))
        )
        assert len(tasks) == int(decision == "approved")
        row = session.get(ProposalRow, uuid.UUID(proposal_id))
        assert row is not None
        expected = {"expired": "pending", "stale": "obsolete"}.get(decision, decision)
        assert row.status == expected
    assert len(script.requests) == 6  # preview, the other user, the decision (2 each)


TRANSACTIONAL = {
    "create_event",
    "update_event",
    "cancel_event",
    "delete_event",
    "set_lock",
    "report_activity",
    "confirm_activity",
    "log_work",
    "upsert_place",
    "delete_place",
    "update_settings",
    "set_class_attendance",
    "set_condition",
    "delete_condition",
    "set_planned_location",
    "clear_planned_location",
    "set_place_access",
    "clear_place_access",
    "set_residence_alternation",
    "set_base_locations",
    "set_residence_switch",
    "clear_residence_alternation",
    "create_reminder",
    "cancel_reminder",
    "set_exam",
    "acknowledge_notification",
    "plan_now",
}
"""Changes audited as transactional: they only write PostgreSQL and read routing."""


def test_a_turn_runs_only_changes_audited_as_transactional() -> None:
    """A turn runs the model's changes for real and rolls them back for a preview: a new
    mutation of the catalogue fails here until it is audited (nothing outside PostgreSQL)."""
    assert {name for name, op in CATALOG.items() if op.mutates} == TRANSACTIONAL


def test_approval_rolls_back_the_prefix_on_a_business_failure(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(session)
    changes = [
        {
            "name": "create_reminder",
            "arguments": {"message": "Préfixe", "at": "2026-12-10T08:00"},
        },
        {
            "name": "create_event",
            "arguments": {
                "title": "Dernière étape",
                "scheduling": "fixed",
                "start": "2026-12-11T21:00",
                "duration_minutes": 30,
                "travel_to": False,
                "travel_back": False,
            },
        },
    ]
    ctx = OpContext(
        session=session, now=NOW, tz=TZ, actor="assistant", routing=FakeRouting(), user_id="a"
    )
    first = assistant(
        ScriptedModels(
            response(
                tool_use(
                    "clarify_request",
                    {
                        "changes": changes,
                        "question": "Gardez-vous deux étapes ?",
                    },
                )
            )
        )
    ).reply(ctx, "Prépare le lot", [])
    assert first.draft_id is not None
    proposal = (
        assistant(
            ScriptedModels(
                response(
                    tool_use(
                        "resume_request",
                        {
                            "draft_id": first.draft_id,
                        },
                    )
                )
            )
        )
        .reply(ctx, "Oui, les deux.", [])
        .proposal_id
    )
    assert proposal is not None

    def invalid(ctx: OpContext, body: Any) -> dict[str, Any]:
        raise OpError("La deuxième étape n'est plus faisable")

    monkeypatch.setitem(CATALOG, "create_event", replace(CATALOG["create_event"], handler=invalid))
    outcome = assistant(ScriptedModels(*decision_turn(proposal))).reply(ctx, "oui", [])
    assert outcome.status == "interrupted" and "étape 2" in outcome.text
    assert outcome.text.count("Lot interrompu") == 1, outcome.text  # told once, as a sentence
    assert session.scalar(select(ReminderRow).where(ReminderRow.message == "Préfixe")) is None
    row = session.get(ProposalRow, uuid.UUID(proposal))
    assert row is not None and row.status == "pending"
    assert ctx.changed == [] and replan_request(session) is None


def test_open_questions_are_asked_one_at_a_time_by_urgency(session: Session) -> None:
    """Questions persist in the database (not per conversation), the most urgent is given to
    the model with the message, one at a time; reading one in Home Assistant does not answer
    it; once resolved, the next one is given. Tempo never adds it to the answer: the model
    judges whether to ask it (user's decision of 19/12, #8)."""
    from datetime import timedelta

    from tempo.db.store import notify

    seed(session)
    for text_, key, days in (
        ("Où a lieu le TP ?", "question:tp", 1),
        ("Est-ce un examen ?", "question:exam", 3),
    ):
        notify(session, "question", "Q", text_, key, due_at=NOW + timedelta(days=days))
    for row in session.scalars(select(NotificationRow)):
        row.acknowledged_at = NOW  # Home Assistant delivered them
    session.flush()
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=FakeRouting())
    fresh = ScriptedModels(response(say("Bonjour !")))
    first = assistant(fresh).reply(ctx, "bonjour", [])  # a NEW conversation, no history
    sent = fresh.requests[0]["messages"][-1]["content"]
    assert "Où a lieu le TP ?" in sent and "1 autre(s)" in sent and "examen" not in sent
    assert first.text == "Bonjour !"
    tp = next(n for n in session.scalars(select(NotificationRow)) if "TP" in n.message)
    tp.resolved_at = NOW  # answered: the planner no longer raises it
    session.flush()
    then = ScriptedModels(response(say("C'est noté.")))
    following = assistant(then).reply(ctx, "salle B", [])
    assert following.text == "C'est noté."
    assert "Est-ce un examen ?" in then.requests[0]["messages"][-1]["content"]


@pytest.mark.parametrize("approve", [True, False])
def test_a_new_request_joins_the_one_waiting_in_its_thread(session: Session, approve: bool) -> None:
    """One request waits in a thread (the user's decision of 07/12, D4: « l'aperçu, c'est tous
    les changements en attente de validation »): a new request adds its steps to the waiting
    preview, which gets a new id; the preview tells the effects of both, then everything the
    re-plan changes; an agreement applies both, a refusal nothing."""
    seed(session)
    ctx = OpContext(
        session=session,
        now=NOW,
        tz=TZ,
        actor="assistant",
        routing=FakeRouting(),
        user_id="u",
        conversation_id="c",
    )
    lesson = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    ).first()
    assert lesson is not None
    absent = {"activity_id": f"activity:{lesson.id}", "attendance": "absent"}
    weekly = {
        "title": "Projet B",
        "scheduling": "fixed",
        "start": "2026-12-10T21:00",
        "duration_minutes": 30,
        "travel_to": False,
        "travel_back": False,
        "rrule": "FREQ=WEEKLY;COUNT=3",
    }
    models = ScriptedModels(
        response(tool_use("set_class_attendance", absent)),
        response(say("Prêt.")),
        response(say("Il fera beau.")),
        response(tool_use("create_event", weekly)),
        response(say("Prêt.")),
    )
    bot = assistant(models)
    pending = select(ProposalRow.id).where(ProposalRow.status == "pending")
    first = bot.reply(ctx, "Je ne vais pas au cours lundi", [])
    assert first.proposal_id is not None, first.text
    bot.reply(ctx, "Quel temps fera-t-il demain ?", [])
    both = bot.reply(ctx, "Ajoute aussi le projet B chaque jeudi", [])
    assert first.proposal_id in models.requests[-2]["messages"][-1]["content"]
    assert both.status == "pending_confirmation", both.text
    assert both.proposal_id not in (None, first.proposal_id)
    assert both.text.startswith(
        "Aperçu à confirmer. Présence au cours « Analyse » le 07/12 de 10:00 à 12:00 : absent. "
        "Ajout de l'activité « Projet B »"
    ), both.text
    assert [str(row) for row in session.scalars(pending)] == [both.proposal_id]
    former = session.get(ProposalRow, uuid.UUID(first.proposal_id))
    row = session.get(ProposalRow, uuid.UUID(both.proposal_id))
    assert former is not None and former.status == "obsolete"
    assert row is not None
    assert [step["arguments"] for step in row.details["plan_changes"]] == [absent, weekly]
    models.script += decision_turn(both.proposal_id, approve)
    decided = bot.reply(ctx, "oui" if approve else "non", [])
    assert decided.status == ("completed" if approve else "rejected"), decided.text
    assert (lesson.attendance is not None) == approve
    titles = session.scalars(select(ActivityRow.title).where(ActivityRow.status == "active"))
    assert ("Projet B" in set(titles)) == approve
    assert list(session.scalars(pending)) == []


def test_a_clarification_joins_the_preview_waiting_in_its_thread(session: Session) -> None:
    """A new request paused for a question joins the waiting preview: one draft holds the steps
    of both, once each (the preview it replaces becomes obsolete); once answered, one preview of
    everything."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    proposal = _absence_preview(session, ctx)
    former = session.get(ProposalRow, uuid.UUID(proposal))
    assert former is not None
    (absence,) = [
        {"name": step["name"], "arguments": step["arguments"]}
        for step in former.details["plan_changes"]
    ]
    task = {"kind": "study", "title": "Projet A", "duration_minutes": 60, "splittable": True}
    paused = {  # the model declares the waiting step again: it is not added twice
        "changes": [absence, {"name": "create_event", "arguments": task}],
        "question": "Quelle échéance ?",
    }
    asked = assistant(ScriptedModels(response(tool_use("clarify_request", paused)))).reply(
        ctx, "ajoute le projet A", []
    )
    assert asked.status == "clarification" and asked.draft_id not in (None, proposal)
    draft = session.get(ProposalRow, uuid.UUID(str(asked.draft_id)))
    assert draft is not None and former.status == "obsolete"
    names = [step["name"] for step in draft.details["plan_changes"]]
    assert names == ["set_class_attendance", "create_event"]
    resumed = assistant(
        ScriptedModels(response(tool_use("resume_request", {"draft_id": asked.draft_id})))
    ).reply(ctx, "vendredi", [])
    assert resumed.proposal_id == asked.draft_id, resumed.text
    assert ": absent. Ajout de l'activité « Projet A »" in resumed.text, resumed.text


def _pending(session: Session) -> list[str]:
    rows = session.scalars(select(ProposalRow.id).where(ProposalRow.status == "pending"))
    return [str(row) for row in rows]


def test_a_simple_creation_is_previewed_and_joins_the_waiting_preview(session: Session) -> None:
    """The user's decision of 07/12: nothing is applied directly in the conversation, a simple
    isolated creation included; while a preview waits, the creation joins it (R5 of the review:
    applied directly, it made the waiting preview obsolete at the agreement)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    proposal = _absence_preview(session, ctx)
    models = ScriptedModels(response(tool_use("create_event", DENTIST)), response(say("Noté.")))
    both = assistant(models).reply(ctx, "ajoute le dentiste jeudi à 21 h", [])
    assert both.status == "pending_confirmation", both.text
    assert both.proposal_id not in (None, proposal) and _pending(session) == [both.proposal_id]
    assert ": absent. Ajout de l'activité « Dentiste »" in both.text, both.text
    assert ctx.changed == []
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Dentiste")) is None
    done = assistant(ScriptedModels(*decision_turn(both.proposal_id))).reply(ctx, "oui", [])
    assert done.status == "completed", done.text
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Dentiste")).one()
    lesson = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    ).first()
    assert lesson is not None and lesson.attendance is not None


NOT_ADDED = "Votre nouvelle demande n'a pas pu être ajoutée à l'aperçu en attente : "
UNCHANGED = ". L'aperçu en attente reste inchangé."


def test_a_request_that_cannot_join_the_waiting_preview_leaves_it_as_it_was(
    session: Session,
) -> None:
    """07/12 (M2 of the review, R1): a new request whose steps fail once added to the waiting
    preview is not kept, the reply says why (no step number of the merged batch) and the
    preview waits as it was, confirmable by « oui »."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    setup = OpContext(session, NOW, TZ, "assistant", FakeRouting())
    activity = run_operation(setup, "create_event", DENTIST)["result"]["activity"]["id"]
    cancel = ScriptedModels(
        response(tool_use("cancel_event", {"activity_id": activity})), response(say("Prêt."))
    )
    preview = assistant(cancel).reply(ctx, "annule le dentiste", []).proposal_id
    assert preview is not None
    rename = {"activity_id": activity, "title": "Contrôle"}
    later = assistant(
        ScriptedModels(response(tool_use("update_event", rename)), response(say("Prêt.")))
    ).reply(ctx, "renomme le dentiste en contrôle", [])
    assert later.status == "interrupted" and later.proposal_id is later.draft_id is None
    assert later.text == (
        f"{NOT_ADDED}activité annulée : non modifiable (seule une activité annulée se "
        f"restaure){UNCHANGED}"
    ), later.text
    assert _pending(session) == [preview] and ctx.changed == []
    row = session.get(ProposalRow, uuid.UUID(preview))
    assert row is not None and [step["name"] for step in row.details["plan_changes"]] == [
        "cancel_event"
    ]
    done = assistant(ScriptedModels(*decision_turn(preview))).reply(ctx, "oui", [])
    assert done.status == "completed", done.text
    dentist = session.get(ActivityRow, uuid.UUID(activity))
    assert dentist is not None and (dentist.status, dentist.title) == ("cancelled", "Dentiste")


def test_an_interruption_leaves_the_waiting_preview_as_it_was(session: Session) -> None:
    """07/12 (m1 of the review, R3): a turn interrupted while a preview waits keeps none of its
    changes and says so; the preview waits as it was (no draft takes its place)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    proposal = _absence_preview(session, ctx)
    lesson = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    ).all()[1]
    second = {"activity_id": f"activity:{lesson.id}", "attendance": "absent"}
    lost = {"activity_id": str(uuid.uuid4()), "title": "x"}
    llm = ScriptedModels(
        response(tool_use("set_class_attendance", second), tool_use("update_event", lost)),
        response(say("Prêt.")),
    )
    reply = assistant(llm).reply(ctx, "ni mardi, et renomme l'autre", [])
    assert reply.status == "interrupted" and reply.proposal_id is reply.draft_id is None
    assert reply.text.startswith(f"{NOT_ADDED}lot interrompu : activité introuvable"), reply.text
    assert reply.text.endswith(UNCHANGED), reply.text
    assert _pending(session) == [proposal] and lesson.attendance is None
    row = session.get(ProposalRow, uuid.UUID(proposal))
    assert row is not None and len(row.details["plan_changes"]) == 1
    assert assistant(ScriptedModels(*decision_turn(proposal))).reply(ctx, "oui", []).status == (
        "completed"
    )


def _draft(ctx: OpContext) -> str:
    """A draft of work, waiting for the answer to « Quelle échéance ? »."""
    work = {"kind": "study", "title": "Projet en attente", "duration_minutes": 60}
    paused = {
        "changes": [{"name": "create_event", "arguments": {**work, "splittable": True}}],
        "question": "Quelle échéance ?",
    }
    asked = assistant(ScriptedModels(response(tool_use("clarify_request", paused)))).reply(
        ctx, "ajoute le projet", []
    )
    assert asked.draft_id is not None, asked.text
    return asked.draft_id


def test_an_interruption_leaves_the_waiting_draft_as_it_was(session: Session) -> None:
    """User's decision of 08/12 (a failed batch leaves no draft waiting): a turn interrupted
    while a draft waits adds nothing to it; the draft keeps its steps and question."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    draft = _draft(ctx)
    lost = {"activity_id": str(uuid.uuid4()), "title": "x"}
    llm = ScriptedModels(
        response(tool_use("create_event", DENTIST), tool_use("update_event", lost)),
        response(say("Prêt.")),
    )
    reply = assistant(llm).reply(ctx, "et le dentiste jeudi, et renomme l'autre", [])
    assert reply.status == "interrupted" and reply.draft_id is None, reply.text
    assert reply.text == (
        "Votre nouvelle demande n'a pas pu être ajoutée à la demande en attente : lot "
        "interrompu : activité introuvable. La demande en attente reste inchangée."
    ), reply.text
    row = session.get(ProposalRow, uuid.UUID(draft))
    assert row is not None and row.details["question"] == "Quelle échéance ?"
    titles = [step["arguments"]["title"] for step in row.details["plan_changes"]]
    assert titles == ["Projet en attente"] and _pending(session) == [draft]


def test_a_new_request_while_a_draft_waits_stays_in_it_under_its_question(
    session: Session,
) -> None:
    """07/12 (M1 of the review, R2): a new request while a draft waits for its answer joins the
    draft, which keeps its question: nothing incomplete becomes confirmable; the preview of
    everything follows the answer. A new request that needs its own answer adds its question
    to the draft's."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    draft = _draft(ctx)
    models = ScriptedModels(response(tool_use("create_event", DENTIST)), response(say("Prêt.")))
    joined = assistant(models).reply(ctx, "ajoute aussi le dentiste jeudi à 21 h", [])
    assert (joined.status, joined.draft_id, joined.proposal_id) == ("clarification", draft, None)
    assert joined.text == (
        "Demande en attente. Aucune modification appliquée. Quelle échéance ? Pour abandonner "
        "la demande, dites-le simplement."
    ), joined.text
    early = assistant(ScriptedModels(*decision_turn(draft))).reply(ctx, "oui", [])
    assert early.status == "interrupted" and _pending(session) == [draft], early.text
    outing = {"name": "create_event", "arguments": {"title": "Sortie", "scheduling": "fixed"}}
    paused = {"changes": [outing], "question": "À quelle heure, la sortie ?"}
    asked = assistant(ScriptedModels(response(tool_use("clarify_request", paused)))).reply(
        ctx, "et une sortie samedi", []
    )
    assert asked.draft_id == draft, asked.text
    row = session.get(ProposalRow, uuid.UUID(draft))
    assert row is not None
    assert row.details["question"] == "Quelle échéance ? À quelle heure, la sortie ?"
    titles = [step["arguments"]["title"] for step in row.details["plan_changes"]]
    assert titles == ["Projet en attente", "Dentiste", "Sortie"]
    deadline = {"step": 1, "arguments": {"deadline": "2026-12-11"}}
    answer = {"draft_id": draft, "edits": [deadline, {"step": 3, "remove": True}]}
    resumed = assistant(ScriptedModels(response(tool_use("resume_request", answer)))).reply(
        ctx, "vendredi, et oublie la sortie", []
    )
    assert resumed.proposal_id == draft, resumed.text
    assert "« Projet en attente »" in resumed.text and "« Dentiste »" in resumed.text


@pytest.mark.parametrize(("user", "thread"), [("a", "other"), ("b", "first")])
def test_only_owner_and_thread_can_resume_or_cancel(
    sessions: sessionmaker[Session], database_url: str, user: str, thread: str
) -> None:
    with sessions.begin() as session:
        seed(session)
    llm = ScriptedModels(
        response(
            tool_use(
                "clarify_request",
                {
                    "question": "Fractionnable en plusieurs séances ?",
                    "reason": "missing_information",
                },
            )
        )
    )
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.assistant = assistant(llm)
    with TestClient(app) as api:
        owner = {"user_id": "a", "conversation_id": "first"}
        other = {"user_id": user, "conversation_id": thread}
        first = converse(api, {**owner, "text": "rapport 3 h"})
        assert first["status"] == "missing_information"
        draft_id = first["draft_id"]
        public = api.post("/v1/operations/list_proposals", headers=AUTH, json={}).json()
        assert draft_id not in str(public)
        llm.script += [
            response(tool_use("resume_request", {"draft_id": draft_id})),
            response(say("Je ne trouve pas cette demande.")),
        ]
        wrong = converse(api, {**other, "text": "oui"})
        assert not wrong["changed"] and "introuvable" in tool_results(llm.requests[-1])[0]["error"]
        sent = llm.requests[-2]["messages"]
        assert len(sent) == 1 and "rapport 3 h" not in sent[0]["content"]
        # Another user or thread cannot decide it; its owner cannot confirm a draft (it waits
        # for its answer), only abandon it.
        for said, scope, approve, status in (
            ("laisse tomber", other, False, "informative"),
            ("oui", owner, True, "interrupted"),
            ("non, laisse tomber", owner, False, "rejected"),
        ):
            llm.script += decision_turn(draft_id, approve)
            outcome = converse(api, {**scope, "text": said})
            assert not outcome["changed"]
            assert outcome["status"] == status, outcome
    with sessions() as session:
        draft = session.get(ProposalRow, uuid.UUID(draft_id))
        assert draft is not None and draft.status == "rejected"


def test_three_clarifications_preserve_and_edit_multiple_steps(session: Session) -> None:
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    work = {"kind": "study", "title": "Projet", "duration_minutes": 60, "splittable": False}
    event = {
        "title": "Rendez-vous",
        "scheduling": "fixed",
        "travel_to": False,
        "travel_back": False,
        "start": "2026-12-10T21:00",
        "duration_minutes": 30,
    }
    script = ScriptedModels(
        response(tool_use("create_event", work), tool_use("create_event", event)),
        response(
            tool_use("clarify_request", {"question": "Le titre du projet est-il définitif ?"})
        ),
    )
    first = assistant(script).reply(ctx, "Ajoute le projet et le rendez-vous.", [])
    draft_id = first.draft_id
    assert draft_id is not None
    row = session.get(ProposalRow, uuid.UUID(draft_id))
    assert row is not None
    responses = [
        {
            "edits": [{"step": 1, "arguments": {"title": "Projet physique"}}],
            "question": "Combien de temps pour le projet ?",
        },
        {
            "edits": [{"step": 1, "arguments": {"duration_minutes": 120}}],
            "question": "Gardez-vous le rendez-vous à 21 h ?",
        },
        {},
    ]
    for extra, words in zip(responses, ("Projet physique", "2 heures", "oui"), strict=True):
        script = ScriptedModels(
            response(tool_use("resume_request", {"draft_id": draft_id, **extra}))
        )
        answer = assistant(script).reply(ctx, words, [])
        sent = script.requests[0]["messages"][-1]["content"]
        assert "Rendez-vous" in sent and draft_id in sent
        if "question" in extra:
            assert answer.draft_id == draft_id and answer.status == "clarification"
        else:
            assert answer.proposal_id == draft_id and answer.status == "pending_confirmation"
        assert ctx.changed == [] and replan_request(session) is None
    assert [step["arguments"] for step in row.details["plan_changes"]] == [
        {**work, "title": "Projet physique", "duration_minutes": 120},
        event,
    ]


def test_a_new_request_joins_the_draft_of_its_thread(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    """A clarification retried with the same key is made once. Another request while the draft
    waits joins it and waits with it for the answer to its question (07/12, M1 of the review);
    once answered, the draft's row becomes the preview of both."""
    with sessions.begin() as session:
        seed(session)
    work = {
        "kind": "study",
        "title": "Projet en attente",
        "duration_minutes": 60,
        "splittable": True,
    }
    other = {
        "title": "Projet indépendant",
        "scheduling": "fixed",
        "start": "2026-12-10T21:00",
        "duration_minutes": 45,
        "travel_to": False,
        "travel_back": False,
        "rrule": "FREQ=WEEKLY;COUNT=2",
    }
    llm = ScriptedModels(
        response(
            tool_use(
                "clarify_request",
                {
                    "changes": [{"name": "create_event", "arguments": work}],
                    "question": "Quelle échéance ?",
                },
            )
        ),
        response(tool_use("create_event", other)),
        response(say("Prêt.")),
    )
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.assistant = assistant(llm)
    app.state.routing = FakeRouting()
    app.state.clock = lambda: NOW
    with TestClient(app) as api:
        first = converse(api, {"text": "Ajoute le projet"})
        second = converse(api, {"text": "Prépare un autre projet indépendant"})
        assert len(llm.requests) == 3
        assert second["status"] == "clarification", second
        assert second["draft_id"] == first["draft_id"] and "proposal_id" not in second
        assert "Quelle échéance ?" in second["reply"]
        with sessions() as session:
            row = session.get(ProposalRow, uuid.UUID(second["draft_id"]))
            assert row is not None and row.kind == "conversation_draft"
            steps = [(step["name"], step["arguments"]) for step in row.details["plan_changes"]]
            assert steps == [("create_event", work), ("create_event", other)]
        deadline = {"step": 1, "arguments": {"deadline": "2026-12-11"}}
        answer = {"draft_id": first["draft_id"], "edits": [deadline]}
        llm.script.append(response(tool_use("resume_request", answer)))
        third = converse(api, {"text": "Vendredi"})
    assert third["status"] == "pending_confirmation", third
    assert third["proposal_id"] == first["draft_id"]
    assert all(f"« {title} »" in third["reply"] for title in (work["title"], other["title"]))
    with sessions() as session:
        row = session.get(ProposalRow, uuid.UUID(third["proposal_id"]))
        assert row is not None and row.kind == "plan_changes" and row.status == "pending"


def test_expired_draft_cannot_be_resumed(session: Session) -> None:
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", user_id="student")
    first = assistant(
        ScriptedModels(response(tool_use("clarify_request", {"question": "Quelle date ?"})))
    ).reply(ctx, "Ajoute un rendez-vous", [])
    assert first.draft_id is not None
    later = ScriptedModels(
        response(tool_use("resume_request", {"draft_id": first.draft_id})),
        response(say("Cette demande a expiré.")),
    )
    assistant(later).reply(replace(ctx, now=NOW + timedelta(hours=24)), "demain", [])
    assert "expirée" in tool_results(later.requests[1])[0]["error"]
    assert "Quelle date" not in later.requests[0]["messages"][-1]["content"]


def test_text_question_does_not_suspend_prepared_operation(session: Session) -> None:
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", routing=FakeRouting(), user_id="student")
    script = ScriptedModels(
        response(
            tool_use(
                "create_event",
                {
                    "kind": "study",
                    "title": "Projet",
                    "duration_minutes": 60,
                    "splittable": True,
                },
            )
        ),
        response(say("Projet ajouté. Autre chose ?")),
    )
    answer = assistant(script).reply(ctx, "Ajoute le projet", [])
    assert answer.status == "pending_confirmation" and answer.draft_id is None, answer.text
    assert answer.proposal_id is not None and ctx.changed == []


def test_draft_replays_dependent_changes_with_actual_ids(session: Session) -> None:
    """A step names what an earlier step of the turn created: the draft keeps the identifier,
    the preview and the approval recreate the entity under it."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting(), user_id="student")
    project = {"kind": "study", "title": "Projet", "duration_minutes": 60, "splittable": True}
    script = ScriptedModels(
        response(tool_use("create_event", project)),
        response(tool_use("clarify_request", {"question": "Quelle durée finale ?"})),
    )
    first = assistant(script).reply(ctx, "Prépare le projet", [])
    assert first.draft_id is not None
    (created,) = tool_results(script.requests[1])
    task_id = created["result"]["activity"]["id"]
    resumed = assistant(
        ScriptedModels(
            response(
                tool_use(
                    "resume_request",
                    {
                        "draft_id": first.draft_id,
                        "changes": [
                            {
                                "name": "update_event",
                                "arguments": {"activity_id": task_id, "duration_minutes": 120},
                            }
                        ],
                    },
                )
            )
        )
    ).reply(ctx, "2 heures", [])
    assert resumed.proposal_id == first.draft_id, resumed.text
    approval = assistant(ScriptedModels(*decision_turn(first.draft_id))).reply(ctx, "parfait", [])
    assert approval.status == "completed", approval
    task = session.scalars(select(ActivityRow).where(ActivityRow.title == "Projet")).one()
    assert task.duration_minutes == 120 and str(task.id) == task_id
