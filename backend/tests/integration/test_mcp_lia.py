"""Tempo's MCP server for Lia (``/mcp`` with Lia's token, step E3): the tools and instructions
Lia's model receives, and the turn kept by Lia between calls (``requests.turn_call``) through
``_meta``, with the official ``mcp`` client over real HTTP (uvicorn + PostgreSQL)."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import RequestParamsMeta
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tempo.api.app import create_app
from tempo.application.conversation import SERVICE
from tempo.application.requests import CONTROL_TOOLS
from tempo.assistant.catalog import tool_definitions
from tempo.config import Settings
from tempo.db.models import PlaceRow, ProposalRow
from tests.integration.conftest import reset, residences
from tests.integration.test_mcp import CLAUDE, HA, TOKEN, serve
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
LIA = "L" + TOKEN[1:]
PLACE = {"place_id": "campus", "name": "Campus", "latitude": 50.85, "longitude": 4.35}
GARE = {"place_id": "gare", "name": "Gare", "latitude": 50.45, "longitude": 3.94}
PROTOCOL = ["start_turn", "end_turn", "interrupt_turn", "inbox", "start_review"]


@pytest.fixture
def server(database_url: str, engine: Engine) -> Iterator[str]:
    with Session(engine) as session:  # a residence, for a plan to preview
        session.add(PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612))
        session.flush()
        residences(session, "home")
        session.commit()
    settings = Settings(
        api_token=TOKEN,
        ha_token=HA,
        claude_token=CLAUDE,
        lia_token=LIA,
        database_url=database_url,
    )
    app = create_app(settings)
    app.state.routing = FakeRouting()
    with serve(app) as base:
        yield base
    reset(engine)


def connect(base: str, token: str = LIA) -> Client:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60)
    return Client(streamable_http_client(f"{base}/mcp", http_client=http))


class Lia:
    """What Lia's loop does with the turn: it keeps ``lia/turn`` and gives it back."""

    def __init__(self, client: Client) -> None:
        self.client = client
        self.turn: Any = None

    async def start(self, text: str, **more: Any) -> tuple[str, dict[str, Any] | None]:
        """The prompt of the turn, or the reply already given (same idempotency key)."""
        result = await self.client.call_tool("start_turn", {"text": text, **more})
        assert not result.is_error, result.content
        meta = result.meta or {}
        self.turn = meta.get("lia/turn")
        return (result.structured_content or {}).get("prompt", ""), meta.get("lia/reply")

    async def call(
        self, name: str, arguments: dict[str, Any], calls: int = 1, answer: int | None = 1
    ) -> Any:
        """The outcome the model reads, or the reply that ends the turn (``lia/reply``);
        ``answer`` None: a Lia that does not say which answer of the model it is."""
        meta = {"lia/turn": self.turn, "lia/calls": calls}
        if answer is not None:
            meta["lia/answer"] = answer
        result = await self.client.call_tool(name, arguments, meta=cast(RequestParamsMeta, meta))
        assert not result.is_error, result.content
        meta = result.meta or {}
        if "lia/reply" in meta:
            self.turn = None
            return meta["lia/reply"]
        self.turn = meta["lia/turn"]
        return result.structured_content

    async def end(self, text: str, said: list[str] | None = None) -> dict[str, Any]:
        reply = await self.call("end_turn", {"text": text, "said": said or []})
        assert "reply" in reply, reply
        return dict(reply)


def places(engine: Engine) -> list[str]:
    with Session(engine) as session:
        return sorted(session.scalars(select(PlaceRow.id)))


def waiting(engine: Engine) -> int:
    with Session(engine) as session:
        return len(list(session.scalars(select(ProposalRow))))


def test_lia_receives_the_model_s_tools_and_instructions(server: str) -> None:
    lia_tools = [
        *tool_definitions(),
        *(
            {"name": name, "description": text, "input_schema": model.model_json_schema()}
            for name, (model, text) in CONTROL_TOOLS.items()
        ),
    ]

    async def scenario() -> None:
        async with connect(server) as client:
            assert client.instructions == SERVICE and "Tu es Tempo" not in SERVICE
            assert "HOME_STAY" not in SERVICE and "au moins 1 h 30 avant" in SERVICE
            # A planned location the user did not go to is removed, not only its journey; one
            # they are already at begins now (user's request of 08/12).
            assert "(clear_planned_location sur sa période), pas seulement son trajet" in SERVICE
            assert "« J'y suis déjà » : son début devient maintenant" in SERVICE
            assert "un entraînement sans lieu se fait à la base en vigueur" in SERVICE
            assert "si l'alternance le dit déjà, rien ne change" in SERVICE
            # A departure under way is a planned location from now (prod, 11/12).
            assert (
                "« je suis sur le trajet » : lieu prévu qui commence maintenant, avec son"
                in SERVICE
            )
            assert "un accord, un refus ou un abandon passe par decide_proposal" in SERVICE
            # « J'y vais » answered to « tu vas au cours ? » changes nothing; Home Assistant
            # alone acknowledges a notification (user's decisions of 19/12, #7).
            assert (
                "« J'y vais » seul, en réponse à la question de Tempo « Tu vas (encore) au "
                "cours ? », est une simple réponse : rien ne change" in SERVICE
            )
            tools = (await client.list_tools()).tools
            assert "acknowledge_notification" not in {t.name for t in tools}
            assert [(t.name, t.description, t.input_schema) for t in tools[: len(lia_tools)]] == [
                (t["name"], t["description"], t["input_schema"]) for t in lia_tools
            ]
            assert [t.name for t in tools[len(lia_tools) :]] == ["answer_question", *PROTOCOL]
            marked = {t.name: t.meta or {} for t in tools}
            assert all(marked[name].get("lia/protocol") for name in PROTOCOL)
            assert not any(marked[t["name"]].get("lia/protocol") for t in lia_tools)
            first = [n for n, meta in marked.items() if meta.get("lia/first")]
            assert first == ["decide_proposal", "answer_question"]
            # A review reads these and answers with the one tool marked lia/proofs (#36).
            assert [n for n, meta in marked.items() if meta.get("lia/proofs")] == [
                "answer_question"
            ]
            assert {n for n, meta in marked.items() if meta.get("lia/review")} == {
                "get_schedule",
                "list_places",
                "get_context",
                "get_residence_schedule",
            }
        async with connect(server, CLAUDE) as client:  # Claude's surface is another server
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "confirm_changes" in names
            assert not names & {*PROTOCOL, "decide_proposal", "answer_question"}

    asyncio.run(scenario())


def test_lia_s_token_opens_only_mcp(server: str) -> None:
    with httpx2.Client(base_url=server, headers={"Authorization": f"Bearer {LIA}"}) as rest:
        assert rest.get("/v1/operations").status_code == 403
        assert rest.post("/v1/operations/get_summary", json={}).status_code == 403


def test_a_turn_kept_by_lia_previews_then_applies(server: str, engine: Engine) -> None:
    async def scenario() -> None:
        async with connect(server) as client:
            lia = Lia(client)
            prompt, replayed = await lia.start("Ajoute le lieu Campus")
            assert replayed is None and prompt.endswith(" Ajoute le lieu Campus")
            assert isinstance(lia.turn, dict)
            outcome = await lia.call("upsert_place", PLACE)
            assert outcome["ok"], outcome
            assert places(engine) == ["home"] and waiting(engine) == 0  # simulated, undone
            listed = await lia.call("list_places", {})
            assert listed["ok"]
            reply = await lia.end("J'ajoute Campus.")
            assert reply["status"] == "pending_confirmation", reply
            assert reply["used_llm"] and not reply["changed"]
            assert [op["name"] for op in reply["operations"]] == ["upsert_place", "list_places"]
            assert places(engine) == ["home"] and waiting(engine) == 1

            prompt, _ = await lia.start("oui")
            assert reply["proposal_id"] in prompt  # waiting for the user's decision (data)
            decided = await lia.call(
                "decide_proposal", {"proposal_id": reply["proposal_id"], "approve": True}
            )
            assert decided["ok"], decided
            assert places(engine) == ["home"]  # not before the end of the turn
            done = await lia.end("C'est fait.")
            assert done["status"] == "completed" and done["changed"], done
            assert places(engine) == ["campus", "home"]

            await lia.start("Ajoute la gare")
            await lia.call("upsert_place", GARE)
            other = await lia.end("J'ajoute la gare.")
            assert "proposal_id" in other, other
            await lia.start("non")
            refused = await lia.call(
                "decide_proposal", {"proposal_id": other["proposal_id"], "approve": False}
            )
            assert refused["ok"], refused
            closed = await lia.end("C'est abandonné.")
            assert closed["status"] == "rejected", closed
            assert places(engine) == ["campus", "home"]

    asyncio.run(scenario())


def test_a_decision_comes_before_anything_the_model_reads(server: str, engine: Engine) -> None:
    """Lia#1, user's decision of 21/12 (#44): a text read in the turn (an agenda title, a coach's
    e-mail, a Moodle page) never decides for the person. A decision after a read of Tempo, or
    after the model's first answer (it may have read another server: ``lia/answer``), or
    without knowing which answer it is, is refused and the request keeps waiting; taken first,
    then a read, it is applied."""

    async def scenario() -> None:
        async with connect(server) as client:
            lia = Lia(client)
            await lia.start("Ajoute le lieu Campus")
            await lia.call("upsert_place", PLACE)
            preview = await lia.end("J'ajoute Campus, d'accord ?")
            decide = {"proposal_id": preview["proposal_id"], "approve": True}
            for read, answer in ((True, 1), (False, 2), (False, None)):
                await lia.start("Qu'est-ce que j'ai demain ?")
                if read:
                    assert (await lia.call("list_places", {}))["ok"]
                trapped = await lia.call("decide_proposal", decide, answer=answer)
                assert not trapped["ok"] and "avant toute lecture" in trapped["error"], trapped
                kept = await lia.end("Rien demain.")
                assert not kept["changed"] and places(engine) == ["home"], kept
            await lia.start("oui")
            assert (await lia.call("decide_proposal", decide))["ok"]
            assert (await lia.call("list_places", {}, answer=2))["ok"]  # read once decided
            done = await lia.end("C'est fait.")
            assert done["status"] == "completed" and places(engine) == ["campus", "home"], done

    asyncio.run(scenario())


def test_a_confirmed_reminder_is_notified_once_through_lia(server: str, engine: Engine) -> None:
    """Lia#1: the reply of the turn that confirms a reminder carries one notification for
    Lia's gateway (``notify``); the preview carries none, the reminder is still sent later."""
    at = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0).isoformat()

    async def scenario() -> None:
        async with connect(server) as client:
            lia = Lia(client)
            await lia.start("Rappelle-moi d'appeler le garage")
            outcome = await lia.call("create_reminder", {"message": "Appeler le garage", "at": at})
            assert outcome["ok"], outcome
            preview = await lia.end("Je prépare le rappel.")
            assert preview["status"] == "pending_confirmation" and "notify" not in preview
            await lia.start("oui")
            await lia.call(
                "decide_proposal", {"proposal_id": preview["proposal_id"], "approve": True}
            )
            done = await lia.end("C'est noté.")
            assert done["status"] == "completed", done
            [note] = done["notify"]
            assert note["title"] == "Rappel programmé" and note["sujet"] == "rappel"
            assert note["urgence"] == "info" and note["message"].startswith(
                "Appeler le garage : le "
            )
            await lia.start("merci")
            assert "notify" not in await lia.end("Avec plaisir.")

    asyncio.run(scenario())


def test_a_turn_without_end_leaves_nothing(server: str, engine: Engine) -> None:
    """Lia stops between two calls (its model down, Lia restarted): nothing was applied."""

    async def scenario() -> None:
        async with connect(server) as client:
            lia = Lia(client)
            await lia.start("Ajoute le lieu Campus")
            await lia.call("upsert_place", PLACE)
            await lia.call("plan_now", {})
        assert places(engine) == ["home"] and waiting(engine) == 0

    asyncio.run(scenario())


def test_a_paused_or_interrupted_turn_ends_with_tempo_s_reply(server: str, engine: Engine) -> None:
    async def scenario() -> None:
        async with connect(server) as client:
            lia = Lia(client)
            await lia.start("Ajoute un lieu")
            paused = await lia.call("clarify_request", {"question": "Quel lieu ?"})
            assert paused["status"] == "clarification" and paused["draft_id"], paused
            assert waiting(engine) == 1

            await lia.start("Campus")
            resumed = await lia.call(
                "resume_request",
                {
                    "draft_id": paused["draft_id"],
                    "changes": [{"name": "upsert_place", "arguments": PLACE}],
                },
            )
            assert "status" in resumed, resumed
            assert resumed["status"] == "pending_confirmation", resumed

            await lia.start("Ajoute aussi la gare")
            await lia.call("upsert_place", GARE)
            stopped = await lia.call("interrupt_turn", {"reason": "je manque de temps pour finir"})
            assert stopped["status"] == "interrupted", stopped
            assert "je manque de temps pour finir" in stopped["reply"]
        assert places(engine) == ["home"]

    asyncio.run(scenario())


def test_the_same_key_gives_the_same_reply(server: str, engine: Engine) -> None:
    """Home Assistant retries with the same key once: Tempo kept the reply with its effects."""

    async def scenario() -> None:
        async with connect(server) as client:
            lia = Lia(client)
            _, replayed = await lia.start("Ajoute le lieu Campus", idempotency_key="k1")
            assert replayed is None
            await lia.call("upsert_place", PLACE)
            first = await lia.end("J'ajoute Campus.")
            _, again = await lia.start("Ajoute le lieu Campus", idempotency_key="k1")
            assert again == first and lia.turn is None
            assert waiting(engine) == 1
            other = await client.call_tool(
                "start_turn", {"text": "Autre chose", "idempotency_key": "k1"}
            )
            assert other.is_error
            assert "idempotency key already used" in other.content[0].text  # type: ignore[union-attr]

    asyncio.run(scenario())


def test_a_call_without_its_turn_is_refused(server: str) -> None:
    async def scenario() -> None:
        async with connect(server) as client:
            for meta in (None, cast(RequestParamsMeta, {"lia/turn": {"state": "forged"}})):
                refused = await client.call_tool("list_places", {}, meta=meta)
                assert refused.is_error, meta

    asyncio.run(scenario())


def test_a_read_after_the_decision_shows_the_plan_of_the_preview(server: str) -> None:
    """Issue #70: in the turn that agrees to a preview, a read made after the decision shows
    the sessions of that preview, as the reads of the following turns do."""
    deadline = (datetime.now(UTC) + timedelta(days=5)).date().isoformat()
    study = {"kind": "study", "title": "Maths", "duration_minutes": 180, "deadline": deadline}

    async def scenario() -> None:
        async with connect(server) as client:
            lia = Lia(client)
            await lia.start("Ajoute 3 h de maths")
            assert (await lia.call("create_event", study))["ok"]
            preview = await lia.end("Je prépare ça.")
            await lia.start("oui")
            decide = {"proposal_id": preview["proposal_id"], "approve": True}
            assert (await lia.call("decide_proposal", decide))["ok"]
            days = {"start": datetime.now(UTC).isoformat(), "end": f"{deadline}T23:00:00Z"}
            read = await lia.call("get_schedule", days, answer=2)
            assert read["ok"] and "Maths" in str(read), read
            await lia.end("C'est fait.")

    asyncio.run(scenario())
