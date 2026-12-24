"""Real time for the field bench: a proxy in front of MOTIS that delays or cancels the rides of a
line in the answers Tempo reads (``/api/v6/plan`` and ``/api/v6/refresh-itinerary``).

MOTIS serves the timetable alone on the bench. The rules are read from ``RULES`` at each request
(``bench delay``, ``bench cancel``, ``bench ontime`` write them): a list of
``{"line": "71", "delay": 12}`` or ``{"line": "71", "cancelled": true}``; ``"trip"`` (a MOTIS
trip id) may replace ``"line"``. A delayed ride keeps its scheduled times and is marked real
time, as MOTIS marks one; the walk after it starts when it arrives. A journey whose change no
longer holds is left out of a search and kept, broken, in a refresh: MOTIS does the same.

Standard library only: it runs in any Python image.
"""

import itertools
import json
import os
import sys
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

UPSTREAM = os.environ.get("UPSTREAM", "http://routing:8080")
RULES = Path(os.environ.get("RULES", "/realtime/rules.json"))
STREET = {"WALK", "BIKE", "CAR", "RENTAL", "CAR_PARKING", "ODM", "FLEX"}
TIMES = ("startTime", "endTime")
STOP_TIMES = ("departure", "arrival")


def rules() -> list[dict[str, Any]]:
    try:
        found = json.loads(RULES.read_text())
    except (OSError, ValueError):
        return []
    return found if isinstance(found, list) else []


def when(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def shifted(value: str, by: timedelta) -> str:
    return (when(value) + by).isoformat().replace("+00:00", "Z")


def rule_of(leg: dict[str, Any], known: list[dict[str, Any]]) -> dict[str, Any] | None:
    names = {leg.get("displayName"), leg.get("routeShortName"), leg.get("tripShortName")}
    for rule in known:
        trip, line = rule.get("trip"), rule.get("line")
        if (trip and trip == leg.get("tripId")) or (line and line in names):
            return rule
    return None


def move(leg: dict[str, Any], by: timedelta) -> None:
    """The leg ``by`` later: its times and those of its stops (scheduled ones unchanged)."""
    for key in TIMES:
        leg[key] = shifted(leg[key], by)
    for stop in (leg["from"], leg["to"], *leg.get("intermediateStops", ())):
        for key in STOP_TIMES:
            if stop.get(key):
                stop[key] = shifted(stop[key], by)


def apply(itinerary: dict[str, Any], known: list[dict[str, Any]]) -> bool:
    """The rules on one itinerary. False when a change no longer holds (a leg starts before the
    one before it ends) or a ride is cancelled: such a journey is not proposed."""
    if not itinerary.get("legs"):
        return True
    cancelled, late = False, timedelta()
    for leg in itinerary["legs"]:
        if leg["mode"] in STREET:  # walked once the ride before it has arrived
            move(leg, late)
            continue
        rule = rule_of(leg, known)
        late = timedelta(minutes=float((rule or {}).get("delay", 0)))
        if rule is None:
            continue
        if rule.get("cancelled"):
            leg["cancelled"] = cancelled = True
        move(leg, late)
        leg["realTime"] = True
    legs = itinerary["legs"]
    running = len(legs) > 1 and legs[1].get("realTime") and not legs[1].get("cancelled")
    if running and legs[0]["mode"] in STREET:
        # The walk to a ride running late leaves later too: the user is told when to leave.
        move(legs[0], when(legs[1]["startTime"]) - when(legs[0]["endTime"]))
    itinerary["startTime"], itinerary["endTime"] = legs[0]["startTime"], legs[-1]["endTime"]
    moments = [(when(a["endTime"]), when(b["startTime"])) for a, b in itertools.pairwise(legs)]
    return not cancelled and all(end <= start for end, start in moments)


def rewrite(path: str, body: bytes) -> bytes:
    known = rules()
    if not known or not path.startswith(("/api/v6/plan", "/api/v6/refresh-itinerary")):
        return body
    try:
        answer = json.loads(body)
    except ValueError:
        return body
    if "itineraries" in answer:  # a search: what still holds
        answer["itineraries"] = [i for i in answer["itineraries"] if apply(i, known)]
    elif "legs" in answer:  # a refresh: as it is now, broken or not
        apply(answer, known)
    return json.dumps(answer).encode()


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _forward(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else None
        headers = {
            k: v for k, v in self.headers.items() if k.lower() not in ("host", "accept-encoding")
        }
        request = Request(UPSTREAM + self.path, data=data, headers=headers, method=self.command)  # noqa: S310
        try:
            with urlopen(request, timeout=120) as response:  # noqa: S310
                status, kind, body = (
                    response.status,
                    response.headers.get("Content-Type"),
                    response.read(),
                )
        except HTTPError as error:
            status, kind, body = error.code, error.headers.get("Content-Type"), error.read()
        except OSError as error:  # MOTIS not reachable: said so, as a gateway does
            status, kind, body = 502, "text/plain", str(error).encode()
        if status == 200:
            body = rewrite(self.path, body)
        self.send_response(status)
        self.send_header("Content-Type", kind or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _forward  # noqa: N815

    def log_message(self, *_: Any) -> None:
        return


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    ThreadingHTTPServer(("0.0.0.0", port), Proxy).serve_forever()  # noqa: S104
