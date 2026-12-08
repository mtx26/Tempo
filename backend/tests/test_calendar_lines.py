"""Journey titles and descriptions of the phone calendar feed: short and readable."""

from zoneinfo import ZoneInfo

from tempo.api.calendar_feed import _description, _title

TZ = ZoneInfo("Europe/Brussels")


def leg(mode: str, start: str, end: str, frm: str, to: str, line: str | None = None) -> dict:  # type: ignore[type-arg]
    return {
        "mode": mode,
        "line": line,
        "agency": "LETEC",
        "from": frm,
        "to": to,
        "start": f"2026-11-27T{start}:00+00:00",
        "end": f"2026-11-27T{end}:00+00:00",
    }


TRIP = {
    "type": "travel",
    "status": "routed",
    "title": "Trajet Maison → UMONS",
    "legs": [
        leg("ACCESS", "05:46", "05:56", "Maison", "Arrêt BEAUMONT Athénée"),
        leg("WALK", "05:56", "05:58", "START", "BEAUMONT Athénée"),
        leg("BUS", "05:58", "06:51", "BEAUMONT Athénée", "MONS Lycée", "E110"),
        leg("BUS", "06:55", "07:05", "MONS Lycée", "MONS Grand-Place", "18"),
        leg("WALK", "07:05", "07:15", "MONS Grand-Place", "END"),
    ],
}


def test_title_lists_only_the_lines() -> None:
    assert _title(TRIP) == "E110 → 18"
    assert _title({**TRIP, "legs": [leg("WALK", "05:00", "05:20", "a", "END")]}) == "À pied"
    assert _title({**TRIP, "status": "impossible"}) == "Trajet Maison → UMONS"
    assert _title({"type": "training", "title": "Footing"}) == "Footing"


def test_description_is_a_readable_line_per_step() -> None:
    """Demande du 08/12 : départ et arrivée d'abord, une ligne par étape (les trajets à pied et
    l'accès aux transports regroupés, sans « START »/« END »), le texte de HA
    (``travel_details``)."""
    assert _description(TRIP, TZ).splitlines() == [
        "Départ 06:46, arrivée 08:15.",
        "",
        "06:46 → 06:58  Rejoindre BEAUMONT Athénée, 12 min",
        "06:58 → 07:51  Bus E110",
        "   de BEAUMONT Athénée à MONS Lycée",
        "07:55 → 08:05  Bus 18",
        "   de MONS Lycée à MONS Grand-Place",
        "08:05 → 08:15  Rejoindre la destination, 10 min",
    ]


def test_description_says_where_and_how_long_before() -> None:
    trip = {
        **TRIP,
        "destination_name": "UMONS",
        "event_title": "Analyse",
        "arrival_margin_seconds": 900,
    }
    lines = _description(trip, TZ).splitlines()
    assert lines[0] == "Départ 06:46, arrivée 08:15 à UMONS, 15 min avant « Analyse »."
    assert lines[-1] == "08:05 → 08:15  Rejoindre UMONS, 10 min"


def test_description_uses_reported_tracks() -> None:
    rail = leg("RAIL", "06:00", "06:45", "Mons", "Bruxelles", "IC")
    rail.update(
        departure_track="4",
        scheduled_departure_track="2",
        scheduled_arrival_track="8",
        headsign="Liège",
        cancelled=True,
    )
    assert _description({**TRIP, "legs": [rail]}, TZ).splitlines()[2:] == [
        "07:00 → 07:45  Train IC direction Liège (supprimé)",
        "   de Mons (quai 4, prévu 2) à Bruxelles (quai prévu 8)",
    ]


def test_an_expired_snapshot_keeps_its_steps_and_marks_estimates() -> None:
    rail = leg("RAIL", "06:00", "06:45", "Mons", "Bruxelles", "IC")
    rail.update(departure_track="4", skipped_stops=["Jurbise"])
    trip = {
        **TRIP,
        "status": "routed",
        "stale_snapshot": True,
        "legs": [rail],
        "connections": [
            {"arrival_stop": "Bruxelles", "departure_stop": "Gare Centrale", "margin_seconds": 240}
        ],
        "alternatives": [
            {"departure": "2026-11-27T05:30:00+00:00", "arrival": "2026-11-27T06:20:00+00:00"}
        ],
        "warnings": ["Alerte au moment du calcul"],
    }
    text = _description(trip, TZ)
    assert "prévisions du planning périmées" in text
    assert "de Mons (quai 4) à Bruxelles" in text
    assert "arrêts supprimés : Jurbise" in text
    assert text.endswith(
        "À savoir :\n"
        "- Correspondance à Gare Centrale : 4 min pour changer, non garantie.\n"
        "- Autre possibilité : départ 06:30, arrivée 07:20.\n"
        "- Alerte au moment du calcul"
    )
