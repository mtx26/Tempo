"""Thin asynchronous client for the private Tempo backend HTTP API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast
from urllib.parse import quote

import aiohttp
from yarl import URL

from .const import CHANGE_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS, WORK_KINDS


class TempoError(Exception):
    """Base error raised by the Tempo API client."""


class TempoConnectionError(TempoError):
    """The backend could not be reached or answered with a server error."""


class TempoTimeoutError(TempoConnectionError):
    """No answer in time: whether the backend applied the request is unknown."""


class TempoAuthError(TempoError):
    """The token was rejected (HTTP 401/403)."""


class TempoNotFoundError(TempoError):
    """The resource or route does not exist (HTTP 404)."""


class TempoConflictError(TempoError):
    """The request conflicts with the current state (HTTP 409)."""


class TempoApiError(TempoError):
    """Any other unexpected client-side error answered by the backend."""

    def __init__(self, status: int, message: str) -> None:
        """Store the HTTP status alongside the message."""
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.detail = message


def normalize_url(url: str) -> str:
    """Return a canonical base URL (lower-case scheme/host, no trailing slash)."""
    parsed = URL(url.strip())
    if not parsed.scheme or not parsed.host or parsed.scheme not in ("http", "https"):
        raise ValueError("invalid url")
    path = parsed.path.rstrip("/")
    port = f":{parsed.explicit_port}" if parsed.explicit_port is not None else ""
    return f"{parsed.scheme.lower()}://{parsed.host.lower()}{port}{path}"


def _seg(value: str) -> str:
    """Quote a single path segment."""
    return quote(value, safe="")


class TempoApiClient:
    """Client for the Tempo backend. All /v1 routes use a bearer token."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str, token: str) -> None:
        """Initialize the client with an existing aiohttp session."""
        self._session = session
        self._base_url = normalize_url(base_url)
        self._token = token

    @property
    def base_url(self) -> str:
        """Return the normalized base URL."""
        return self._base_url

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: Any = None,
        auth: bool = True,
        seconds: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> Any:
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            async with self._session.request(
                method,
                f"{self._base_url}{path}",
                params=params,
                json=json,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=seconds),
            ) as resp:
                if resp.status in (401, 403):
                    raise TempoAuthError("authentication rejected")
                if resp.status == 404:
                    raise TempoNotFoundError(f"{method} {path} not found")
                if resp.status == 409:
                    raise TempoConflictError(await _detail(resp))
                if resp.status >= 500:
                    raise TempoConnectionError(f"server error {resp.status}")
                if resp.status >= 400:
                    raise TempoApiError(resp.status, await _detail(resp))
                if resp.status == 204:
                    return None
                body = await resp.text()
                if not body:
                    return None
                return await resp.json(content_type=None)
        except TimeoutError as err:
            raise TempoTimeoutError("timeout") from err
        except aiohttp.ClientError as err:
            raise TempoConnectionError(str(err) or type(err).__name__) from err
        except ValueError as err:
            raise TempoConnectionError(f"invalid JSON from backend: {err}") from err

    # --- status -----------------------------------------------------------------------------

    async def health(self) -> dict[str, Any]:
        """GET /health (no authentication)."""
        return cast(dict[str, Any], await self._request("GET", "/health", auth=False))

    async def status(self) -> dict[str, Any]:
        """GET /v1/status: validates the token."""
        return cast(dict[str, Any], await self._get("/v1/status"))

    async def diagnostics(self) -> dict[str, Any]:
        """GET /v1/diagnostics: service health, with its ``problems`` in plain words."""
        return cast(dict[str, Any], await self._get("/v1/diagnostics"))

    async def post_location(self, payload: dict[str, Any]) -> None:
        """POST /v1/location: the phone's real GPS position (telemetry, not an operation)."""
        await self._send("POST", "/v1/location", payload)

    async def put_zones(self, zones: list[dict[str, Any]]) -> None:
        """PUT /v1/zones: the zones chosen in the options, Tempo's known places (issue #34)."""
        await self._send("PUT", "/v1/zones", {"zones": zones})

    async def put_calendars(
        self, read_from: datetime, read_to: datetime, calendars: list[dict[str, Any]]
    ) -> None:
        """PUT /v1/calendars: the events of the calendars ticked in the options, read over
        [read_from, read_to] (issue #25)."""
        await self._send(
            "PUT",
            "/v1/calendars",
            {
                "read_from": read_from.isoformat(),
                "read_to": read_to.isoformat(),
                "calendars": calendars,
            },
        )

    # --- reads and technical settings: the same operation catalogue as the conversation --

    async def summary(self) -> dict[str, Any]:
        """Operation get_summary."""
        return await self.result("get_summary")

    async def schedule(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Operation get_schedule for [start, end)."""
        found = await self.result(
            "get_schedule", {"start": start.isoformat(), "end": end.isoformat()}
        )
        return list(found["items"])

    async def tasks(self) -> list[dict[str, Any]]:
        """Operation list_activities: the open work (study and tasks, whatever its deadline)."""
        found = (await self.result("list_activities"))["activities"]
        return [a for a in found if a.get("kind") in WORK_KINDS]

    async def places(self) -> list[dict[str, Any]]:
        """Operation list_places."""
        return list((await self.result("list_places"))["places"])

    async def context(self) -> dict[str, Any]:
        """Operation get_context: home place, tracker, horizon, margins, planned locations."""
        return await self.result("get_context")

    async def proposals(self) -> list[dict[str, Any]]:
        """Operation list_proposals (pending)."""
        return list((await self.result("list_proposals"))["proposals"])

    async def notifications(self) -> list[dict[str, Any]]:
        """Operation list_notifications (unread)."""
        found = await self.result("list_notifications", {"unread_only": True, "limit": 50})
        return list(found["notifications"])

    async def ack_notification(self, notification_id: str) -> None:
        """Operation acknowledge_notification."""
        await self.result("acknowledge_notification", {"id": notification_id})

    async def update_settings(self, values: dict[str, Any]) -> None:
        """Operation update_settings (technical setup: tracker, home place)."""
        await self.result("update_settings", values)

    async def operation(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/operations/{name}: ``{"ok": true, "result": ...}`` (422 when refused)."""
        return cast(
            dict[str, Any], await self._send("POST", f"/v1/operations/{_seg(name)}", arguments)
        )

    async def result(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run an operation and return its result."""
        outcome = await self.operation(name, arguments or {})
        return cast(dict[str, Any], outcome["result"])

    async def submit(
        self, changes: list[dict[str, Any]], *, at_once: bool = False
    ) -> dict[str, Any]:
        """POST /v1/changes: the changes of one gesture (``name``, ``arguments``), applied at once
        (``completed``) or previewed when something else moves (``pending_confirmation``);
        ``at_once``: never previewed."""
        return await self._change("/v1/changes", {"changes": changes, "at_once": at_once})

    async def decide(self, proposal_id: str, approve: bool) -> dict[str, Any]:
        """POST /v1/changes/{proposal_id}: the preview applied, or given up."""
        return await self._change(f"/v1/changes/{_seg(proposal_id)}", {"approve": approve})

    # --- helpers ----------------------------------------------------------------------------

    async def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def _change(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            await self._request("POST", path, json=payload, seconds=CHANGE_TIMEOUT_SECONDS),
        )

    async def _send(self, method: str, path: str, payload: Any = None) -> Any:
        return await self._request(method, path, json=payload)


async def _detail(resp: aiohttp.ClientResponse) -> str:
    """Extract a short error detail from a FastAPI-style error body."""
    try:
        data = await resp.json(content_type=None)
    except (aiohttp.ClientError, ValueError):
        return getattr(resp, "reason", None) or "error"
    if isinstance(data, dict) and "detail" in data:
        return str(data["detail"])[:300]
    return getattr(resp, "reason", None) or "error"
