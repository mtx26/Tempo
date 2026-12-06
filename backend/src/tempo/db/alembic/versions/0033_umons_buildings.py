"""the UMONS buildings are places with their codes as aliases; the aliases of a room go

Decisions of the user (04/12, lot du 04/12 point 3; ARCHITECTURE.md §6): an iCal room counts by
its building, the text before its first dot (« NiDeVinci.Vaughan » is « NiDeVinci »), an alias
holds only a building code, and this migration loads the buildings of the UMONS, as data
(``BUILDINGS``: the codes from the room list of its Hyperplanning and the legend of its plans;
the entrance of the building in OpenStreetMap, else its centroid; surveyed on 04/12/2026).

Upgrade, overwriting nothing:
- a code (case folded, like every alias) goes to the place that already names it: by its name,
  an alias, or the building of a room alias (« nidevinci.vaughan » names « nidevinci »), the
  first by identifier; an alias already stored stays where it is;
- the other codes of a building go to its known place: the place of its identifier, else one
  naming one of its codes, else one at its coordinates (``upsert_place`` refuses a second place
  at the same spot); a building without a known place is added (identifier, name,
  coordinates; no MOTIS stop, no access point);
- every alias of a room (with a dot) is deleted: its place carries the code of its building
  when that building is a UMONS one; any other loses its link (the iCal sync, which cuts a
  room at its first dot, no longer found it).
Biopark (Gosselies) has no code of its own: « Cha.BioPark.* » is « Cha », the Charleroi
campus, so no class would find it; it is not added.

Downgrade: a building added and still as added (name, coordinates, no stop, no access point,
no alias but its codes) is deleted with its aliases, unless its identifier appears in another
row (a class, a condition, a setting, the plan, the history...): it then stays. The codes given
to known places stay (valid before, and indistinguishable from codes the user gave); the
aliases of rooms are lost.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-04 22:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033"
down_revision: str | Sequence[str] | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BUILDINGS: tuple[tuple[str, str, float, float, tuple[str, ...]], ...] = (
    (
        "umons_nimy_pentagone",
        "UMONS Plaine de Nimy - Pentagone (bât. 1)",
        50.463314,
        3.955341,
        ("NiP",),
    ),
    (
        "umons_nimy_fti_eii",
        "UMONS Plaine de Nimy - FTI-EII (bât. 2)",
        50.463102,
        3.955841,
        ("NiEII",),
    ),
    (
        "umons_nimy_mendeleiev",
        "UMONS Plaine de Nimy - Mendeleïev (bât. 3)",
        50.464801,
        3.957308,
        ("NiMen",),
    ),
    ("umons_nimy_b4", "UMONS Plaine de Nimy - Bâtiment 4", 50.464867, 3.956113, ("NiB4",)),
    ("umons_nimy_b5", "UMONS Plaine de Nimy - Bâtiment 5", 50.465186, 3.95675, ("NiB5",)),
    ("umons_nimy_b6", "UMONS Plaine de Nimy - Bâtiment 6", 50.464372, 3.955346, ("NiB6",)),
    (
        "umons_nimy_grands_amphis",
        "UMONS Plaine de Nimy - Grands Amphithéâtres (bât. 7)",
        50.463768,
        3.954596,
        ("NiGA",),
    ),
    (
        "umons_nimy_vesale",
        "UMONS Plaine de Nimy - Centre Vésale (bât. 8)",
        50.46298,
        3.954508,
        ("NiVésale",),
    ),
    (
        "umons_nimy_restaurant",
        "UMONS Plaine de Nimy - Restaurant de la Plaine (bât. 9)",
        50.463589,
        3.954232,
        ("Ni",),
    ),
    (
        "umons_nimy_de_vinci",
        "UMONS Plaine de Nimy - De Vinci (bât. 10)",
        50.465082,
        3.957178,
        ("NiDeVinci",),
    ),
    ("umons_nimy_bsm", "UMONS Plaine de Nimy - BSM (bât. 11)", 50.464662, 3.955689, ("NiBSM",)),
    ("umons_warocque", "UMONS - Bâtiment Warocqué", 50.459165, 3.950305, ("Wa",)),
    ("umons_parc_18", "UMONS - Place du Parc 18", 50.458661, 3.951614, ("Pa18",)),
    ("umons_parc_20", "UMONS - Place du Parc 20 (siège social)", 50.458712, 3.952145, ("Pa20",)),
    ("umons_parc_22", "UMONS - Place du Parc 22", 50.458821, 3.952665, ("Pa22",)),
    (
        "umons_parc_23_rectorat",
        "UMONS - Place du Parc 23 (Rectorat)",
        50.458379,
        3.95313,
        ("Pa23",),
    ),
    (
        "umons_parc_autres",
        "UMONS - Site Place du Parc (autres locaux)",
        50.458845,
        3.952158,
        ("Pa", "Pa19", "Pa26"),
    ),
    (
        "umons_rossignol",
        "UMONS - Rue du Rossignol (Bibliothèque du Parc, Verlaine)",
        50.458718,
        3.953641,
        ("Ro",),
    ),
    ("umons_houdain", "UMONS - Site Houdain (Polytech)", 50.452149, 3.953137, ("Ho",)),
    ("umons_havre_archi", "UMONS - Site Archi (rue d'Havré)", 50.453803, 3.956478, ("Ha",)),
    ("umons_rosa_parks", "UMONS - Bâtiment Rosa Parks", 50.450756, 3.956478, ("RosaParks",)),
    ("umons_joncquois", "UMONS - Site Joncquois (Polytech)", 50.446128, 3.956748, ("Jo",)),
    (
        "umons_epargne",
        "UMONS - Site Épargne (Polytech)",
        50.447508,
        3.95648,
        ("EpB01", "EpB02", "EpB03", "EpB04", "EpB05", "EpB06", "EpB07", "EpB10", "EpB12"),
    ),
    ("umons_dolez", "UMONS - Site Dolez (Polytech)", 50.451664, 3.958946, ("Do",)),
    ("umons_pcm", "Palais des Congrès de Mons (WCCM)", 50.456986, 3.941451, ("PCM",)),
    (
        "umons_charleroi",
        "CampusUCharleroi - Zénobe Gramme, Solvay, Maçonnerie",
        50.416283,
        4.447166,
        ("Cha",),
    ),
)
"""Identifier, name, latitude, longitude and codes of each UMONS building (supposed: ``Pa``,
``Pa19`` and ``Pa26``, absent from the legend, at the other premises of the Place du Parc)."""


def _normalise(text: str) -> str:
    """A text as an alias is stored (spaces collapsed, case folded)."""
    return " ".join(text.split()).casefold()


def upgrade() -> None:
    conn = op.get_bind()
    spots: dict[str, tuple[float, float]] = {}
    namers: dict[str, set[str]] = {}  # a text -> the known places that name it
    for row in conn.execute(sa.text("SELECT id, name, latitude, longitude FROM place")):
        spots[row.id] = (round(row.latitude, 6), round(row.longitude, 6))
        namers.setdefault(_normalise(row.name), set()).add(row.id)
    stored: set[str] = set()
    for row in conn.execute(sa.text("SELECT alias, place_id FROM place_alias")):
        stored.add(row.alias)
        namers.setdefault(_normalise(row.alias.split(".", 1)[0]), set()).add(row.place_id)
    for place_id, name, latitude, longitude, written in BUILDINGS:
        codes = [_normalise(code) for code in written]
        spot = (round(latitude, 6), round(longitude, 6))
        known = (
            ([place_id] if place_id in spots else [])
            + sorted(set().union(*(namers.get(code, set()) for code in codes)))
            + sorted(other for other, at in spots.items() if at == spot)
        )
        if not known:
            conn.execute(
                sa.text(
                    "INSERT INTO place (id, name, latitude, longitude) "
                    "VALUES (:id, :name, :latitude, :longitude)"
                ),
                {"id": place_id, "name": name, "latitude": latitude, "longitude": longitude},
            )
            known = [place_id]
        for code in codes:
            if code not in stored:
                owner = min(namers[code]) if code in namers else known[0]
                conn.execute(
                    sa.text("INSERT INTO place_alias (alias, place_id) VALUES (:alias, :owner)"),
                    {"alias": code, "owner": owner},
                )
                stored.add(code)
    conn.execute(sa.text("DELETE FROM place_alias WHERE strpos(alias, '.') > 0"))


def downgrade() -> None:
    conn = op.get_bind()
    added = {building[0]: building for building in BUILDINGS}
    unchanged = {
        row.id
        for row in conn.execute(
            sa.text(
                "SELECT id, name, latitude, longitude FROM place WHERE id = ANY(:ids) "
                "AND motis_stop_id IS NULL AND access_place_id IS NULL"
            ),
            {"ids": list(added)},
        )
        if (row.name, row.latitude, row.longitude) == added[row.id][1:4]
    }
    for row in conn.execute(
        sa.text("SELECT alias, place_id FROM place_alias WHERE place_id = ANY(:ids)"),
        {"ids": list(unchanged)},
    ):
        if row.alias not in {_normalise(code) for code in added[row.place_id][4]}:
            unchanged.discard(row.place_id)
    tables = conn.scalars(
        sa.text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = "
            "current_schema() AND table_type = 'BASE TABLE' AND table_name NOT IN "
            "('alembic_version', 'place_alias', 'travel_profile')"
        )
    ).all()
    for table in tables:  # its aliases and travel profiles go with a place
        own = " AND t.id <> ALL(:ids)" if table == "place" else ""  # its own row
        mentioned = conn.scalars(
            sa.text(
                "SELECT c.id FROM unnest(CAST(:ids AS text[])) AS c(id) WHERE EXISTS "  # noqa: S608 - a table of the catalog
                f'(SELECT 1 FROM "{table}" AS t WHERE strpos(CAST(t AS text), c.id) > 0{own})'
            ),
            {"ids": list(unchanged)},
        )
        unchanged -= set(mentioned)
    conn.execute(sa.text("DELETE FROM place WHERE id = ANY(:ids)"), {"ids": list(unchanged)})
