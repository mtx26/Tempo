"""Weekly training plan from the coach's ``.docx`` attachment (ARCHITECTURE.md §6).

Format of the coach's real documents (observed 2026-11): a small table ``S3 | 23 au 29/11/2026``
(week number, Monday..Sunday range), then a table whose rows are a label (``Objectif``,
``Thème de la séance``, ``Contenu``) followed by seven cells, Monday..Sunday, without weekday
names; a merged row (e.g. ``VMA 17,4``) is not a day row. Empty cells mean no training.

Rules implemented here (deterministic, nothing invented):
- the full text of every row is kept verbatim in the session notes;
- the total duration is the single explicit duration of the theme row; otherwise the first line
  of the content row when that line is ONLY a duration (``1h15'``, any apostrophe). Durations
  inside the instructions belong to parts of the session (``RAC : 10'``, ``r 30''``,
  repetitions) and are never summed or promoted to a total. Otherwise the duration is None:
  "to confirm" by the user;
- a session whose theme says rest (``Repos``) is not a training;
- a competition keyword (course, compétition, cross, semi, marathon, trail) marks a race; it is
  never scheduled without the user's approval (fixed commitment).
"""

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from docx import Document
from docx.table import Table

from tempo.ai.text_parser import resolve_day
from tempo.const import MAX_NOTES_CHARS
from tempo.db.models import ActivityRow, column_length
from tempo.text import plain as _plain

MAX_DOCX_BYTES = 2_000_000
MAX_TABLES = 10
MAX_ROWS = 60
MAX_COLUMNS = 20
MAX_PARAGRAPHS = 500
MAX_UNCOMPRESSED = 20_000_000
DAY_COLUMNS = 7
"""Columns after the row label: Monday..Sunday, in this order."""
REST_WORDS = ("repos", "off", "rien")
RACE_WORDS = (
    "competition",
    "compet ",
    "cross",
    "semi-marathon",
    "marathon",
    "dossard",
    "championnat",
)
"""Unambiguous race markers only ("course", "trail" or "10 km" often describe ordinary training)."""
PART_PREFIX = re.compile(
    r"(?:^|[\s(,;+])(rac|retour au calme|echauffement|echauf|ech\.?|r|recup|recuperation|x)"
    r"\s*[:=]?\s*$"
)
_DURATION = re.compile(r"(?<![\d.])(\d{1,2})\s*h\s*(\d{2})?\s*'?|(?<![\dx.])(\d{1,3})\s*'(?!')")
_QUOTES = str.maketrans(
    {"\u2019": "'", "\u2018": "'", "\u2032": "'", "\u201d": '"', "\u201c": '"', "\u2033": '"'}
)
_WEEK = re.compile(
    r"(?<!\d)(?P<d1>\d{1,2})(?:[/.](?P<m1>\d{1,2}))?(?:[/.](?P<y1>\d{4}))?"
    r"\s+au\s+(?P<d2>\d{1,2})[/.](?P<m2>\d{1,2})(?:[/.](?P<y2>\d{4}))?"
)


class PlanFormatError(ValueError):
    """The attachment is not a readable weekly plan (reported to the user, nothing imported)."""


@dataclass(frozen=True, slots=True)
class PlanSession:
    weekday: int
    """0 = Monday: the coach's suggestion, not a commitment."""
    title: str
    notes: str
    duration_minutes: int | None
    """None = no single explicit total duration: to be confirmed by the user."""
    is_race: bool
    order: int
    """Position of the session in the week (recovery/sequence constraints)."""


@dataclass(slots=True)
class WeeklyPlan:
    monday: date | None
    """None: the document does not state its Monday..Sunday week clearly (the user is asked)."""
    sessions: list[PlanSession] = field(default_factory=list)

    @property
    def sunday(self) -> date:
        return self.day(6)

    def day(self, weekday: int) -> date:
        if self.monday is None:
            raise ValueError("week of the plan unknown")
        return self.monday + timedelta(days=weekday)


def total_duration(text: str) -> int | None:
    """The single explicit total duration in ``text`` (minutes), else None."""
    totals: set[int] = set()
    plain = _plain(text).translate(_QUOTES)
    for match in _DURATION.finditer(plain):
        prefix = plain[max(0, match.start() - 25) : match.start()]
        if PART_PREFIX.search(prefix) or re.search(r"\d\s*x\s*$", prefix):
            continue  # part of the session (warm-up, recovery, repetitions)
        hours_form = match[3] is None
        minutes = int(match[1]) * 60 + int(match[2] or 0) if hours_form else int(match[3])
        if 0 < minutes <= 6 * 60:
            totals.add(minutes)
    return totals.pop() if len(totals) == 1 else None


def _check_archive(data: bytes) -> None:
    if len(data) > MAX_DOCX_BYTES:
        raise PlanFormatError("attachment larger than 2 MB")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(info.file_size for info in archive.infolist()) > MAX_UNCOMPRESSED:
                raise PlanFormatError("attachment expands too much (zip bomb guard)")
    except zipfile.BadZipFile as exc:
        raise PlanFormatError("attachment is not a .docx file") from exc


def _week(texts: list[str], today: date) -> date | None:
    """Monday of the "<d>[/<m>[/<yyyy>]] au <d>/<m>[/<yyyy>]" range: six days before its end
    date, whatever month or year the week starts in; without a year, the next such date (as
    for e-mails). None when no range is found or it is not Monday..Sunday: the week is then
    asked to the user."""
    for text in texts:
        if (match := _WEEK.search(_plain(text))) is None:
            continue
        day, month = int(match["d2"]), int(match["m2"])
        end = (
            date(int(match["y2"]), month, day)
            if match["y2"]
            else resolve_day(f"{day}/{month}", today)
        )
        if end is None:
            return None
        monday = end - timedelta(days=6)
        start = (
            int(match["d1"]),
            int(match["m1"] or monday.month),
            int(match["y1"] or monday.year),
        )
        clear = monday.weekday() == 0 and start == (monday.day, monday.month, monday.year)
        return monday if clear else None
    return None


def _day_rows(grid: list[list[str]]) -> list[tuple[str, list[str]]]:
    """Rows made of a label and exactly seven day cells (merged banner rows are skipped)."""
    return [
        (row[0].strip(), row[1:])
        for row in grid
        if len(row) == 1 + DAY_COLUMNS and row[0].strip() and len(set(row)) > 1
    ]


def _duration(entries: list[tuple[str, str]], theme: str) -> int | None:
    """Theme-row duration, else a content first line that is only a duration (``1h15'``)."""
    minutes = total_duration(theme)
    if minutes is not None:
        return minutes
    for label, value in entries:
        if _plain(label).startswith("contenu"):
            first = _plain(value.splitlines()[0]).translate(_QUOTES).strip()
            if _DURATION.fullmatch(first):
                return total_duration(first)
    return None


def parse_plan_docx(data: bytes, today: date) -> WeeklyPlan:
    """Parse a coach plan; ANY malformed content raises ``PlanFormatError`` (reported to the
    user as unreadable, never a crash that would silently drop the e-mail)."""
    _check_archive(data)
    try:
        document = Document(io.BytesIO(data))
    except Exception as exc:  # python-docx raises several types for corrupt files
        raise PlanFormatError("unreadable .docx") from exc
    try:
        return _parse_document(document, today)
    except PlanFormatError:
        raise
    except (ValueError, IndexError, KeyError, AttributeError, TypeError) as exc:
        raise PlanFormatError(f"unexpected plan layout ({type(exc).__name__})") from exc


def _rows(table: Table) -> list[list[str]]:
    """Cell texts per row, computed once per row (``row.cells`` is costly), size-capped."""
    rows = table.rows
    if len(rows) > MAX_ROWS:
        raise PlanFormatError(f"table has more than {MAX_ROWS} rows")
    return [[cell.text for cell in row.cells][:MAX_COLUMNS] for row in rows]


def _parse_document(document: Any, today: date) -> WeeklyPlan:
    tables = list(document.tables)[:MAX_TABLES]
    grids = [_rows(table) for table in tables]
    texts = [p.text for p in document.paragraphs[:MAX_PARAGRAPHS]]
    for grid in grids:
        texts += [cell for row in grid for cell in row]
    monday = _week(texts, today)
    for grid in grids:
        rows = _day_rows(grid)
        if not rows:
            continue
        cells: dict[int, list[tuple[str, str]]] = {d: [] for d in range(DAY_COLUMNS)}
        for label, days in rows:
            for weekday, raw in enumerate(days):
                if value := raw.strip():
                    cells[weekday].append((label, value))
        plan = WeeklyPlan(monday)
        order = 0
        for weekday in range(DAY_COLUMNS):
            entries = cells[weekday]
            if not entries:
                continue
            body = "\n".join(f"{label} : {value}" if label else value for label, value in entries)
            plain = _plain(body)
            values = [value for _, value in entries]
            theme = next(
                (v for label, v in entries if _plain(label).startswith(("seance", "theme"))),
                values[0],
            )
            title = " ".join(theme.split())
            if any(re.fullmatch(rf"\s*{w}\s*", _plain(title)) for w in REST_WORDS):
                continue
            plan.sessions.append(
                PlanSession(
                    weekday=weekday,
                    title=title[: column_length(ActivityRow.title)],
                    notes=body[:MAX_NOTES_CHARS],
                    duration_minutes=_duration(entries, theme),
                    is_race=any(word in plain for word in RACE_WORDS),
                    order=order,
                )
            )
            order += 1
        return plan
    raise PlanFormatError("no table with a label and seven Monday..Sunday columns found")
