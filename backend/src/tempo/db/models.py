"""PostgreSQL schema (SQLAlchemy 2 ORM). All instants are ``timestamptz``.

Migrations live in ``tempo/db/alembic``; ``tests/integration`` asserts they match this metadata.
"""

import uuid
from datetime import date, datetime, timedelta
from typing import Any, ClassVar

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, QueryableAttribute, mapped_column, relationship

from tempo.domain.models import EventStatus, TargetKind
from tempo.transport.places import Coordinates

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

Timestamp = DateTime(timezone=True)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)
    type_annotation_map: ClassVar[dict[Any, Any]] = {datetime: Timestamp, dict[str, Any]: JSONB}


def _enum(enum_cls: type[EventStatus] | type[TargetKind], name: str) -> Enum:
    return Enum(enum_cls, name=name, values_callable=lambda e: [m.value for m in e])


def column_length(attribute: QueryableAttribute[Any]) -> int:
    """Length of a ``String(n)`` column: the bound of every text written to it."""
    column_type = attribute.type
    if not isinstance(column_type, String) or column_type.length is None:
        raise TypeError(f"{attribute} has no length")
    return column_type.length


class CalendarSource(Base):
    """A configured iCal feed. The feed URL is configuration/secret, never stored here."""

    __tablename__ = "calendar_source"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class FixedEventRow(Base):
    __tablename__ = "fixed_event"
    __table_args__ = (
        UniqueConstraint(
            "source_id",
            "uid",
            "recurrence_id",
            name="occurrence",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("end_at > start_at", name="positive_duration"),
        Index("ix_fixed_event_active_start", "start_at", postgresql_where="deleted_at IS NULL"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("calendar_source.id"))
    uid: Mapped[str] = mapped_column(String(512))
    recurrence_id: Mapped[str | None] = mapped_column(String(64))
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
    summary: Mapped[str] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(Text)
    status: Mapped[EventStatus] = mapped_column(_enum(EventStatus, "event_status"))
    first_seen_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    deleted_at: Mapped[datetime | None]
    """Set when the occurrence disappears from the source; rows are kept for history."""

    source: Mapped[CalendarSource] = relationship()


class ClassAttendanceRow(Base):
    """Attendance stated for one class occurrence (``set_class_attendance``): absent, or the
    stated arrival and departure inside the class. No row: the whole class is attended. A row
    stays while its class is soft-deleted (it may come back) and goes with the class row."""

    __tablename__ = "class_attendance"
    __table_args__ = (
        CheckConstraint("absent = (arrive_at IS NULL AND leave_at IS NULL)", name="shape"),
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("fixed_event.id", ondelete="CASCADE"), primary_key=True
    )
    absent: Mapped[bool]
    arrive_at: Mapped[datetime | None]
    leave_at: Mapped[datetime | None]


class SyncRun(Base):
    __tablename__ = "sync_run"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("calendar_source.id"))
    started_at: Mapped[datetime]
    window_start: Mapped[datetime]
    window_end: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(20))
    added: Mapped[int] = mapped_column(Integer, default=0)
    removed: Mapped[int] = mapped_column(Integer, default=0)
    changed: Mapped[int] = mapped_column(Integer, default=0)
    restored: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[dict[str, Any]] = mapped_column(default=dict)


class StudyTaskRow(Base):
    """A task: study work for a subject (``kind = 'study'``) or a personal task.

    ``effort_minutes`` NULL = duration unknown: the task is kept but never planned with a
    guessed length. ``target_date`` NULL = no deadline. ``completed_minutes`` is a cache of the
    sum of ``work_log`` rows, recomputed only by ``tempo.domain.ops.record_work``."""

    __tablename__ = "study_task"
    __table_args__ = (
        CheckConstraint("effort_minutes IS NULL OR effort_minutes > 0", name="positive_effort"),
        CheckConstraint("completed_minutes >= 0", name="non_negative_completed"),
        CheckConstraint("kind IN ('study', 'personal')", name="kind"),
        CheckConstraint("priority BETWEEN 1 AND 3", name="priority_range"),
        CheckConstraint("period IN ('day', 'week', 'month')", name="period"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    subject: Mapped[str] = mapped_column(String(200))
    """Study subject, or the title of a personal task."""
    effort_minutes: Mapped[int | None]
    completed_minutes: Mapped[int] = mapped_column(default=0, server_default="0")
    target_date: Mapped[date | None] = mapped_column(Date)
    target_kind: Mapped[TargetKind] = mapped_column(
        _enum(TargetKind, "target_kind"), default=TargetKind.SOFT, server_default="soft"
    )
    archived: Mapped[bool] = mapped_column(default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    kind: Mapped[str] = mapped_column(String(10), default="study", server_default="study")
    priority: Mapped[int] = mapped_column(default=2, server_default="2")
    """1 = low, 2 = normal, 3 = high."""
    splittable: Mapped[bool] = mapped_column(default=True, server_default="true")
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    place_id: Mapped[str | None] = mapped_column(ForeignKey("place.id", ondelete="SET NULL"))
    """A located task is planned as one flexible session (an ``activity`` of kind 'task')."""
    period: Mapped[str | None] = mapped_column(String(5))
    """Recurring goal: ``effort_minutes`` per day, week or month. Before each re-plan the
    current period becomes its target and ``completed_minutes`` counts that period's work
    only; reaching it never completes the task."""


class WorkLogRow(Base):
    """Work actually done on a task (a correction is a negative entry). Idempotent by key."""

    __tablename__ = "work_log"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("study_task.id", ondelete="CASCADE"))
    block_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plan_item.id", ondelete="SET NULL")
    )
    """The study session reported (``log_work``)."""
    minutes: Mapped[int]
    recorded_at: Mapped[datetime]
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(200), unique=True)


class ScheduleVersion(Base):
    """One planning computation (the journal of the calculations): its outcome and diagnostics
    in ``summary``. What it published is in ``plan_item``."""

    __tablename__ = "schedule_version"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    state: Mapped[str] = mapped_column(String(20), default="proposed")
    solver_status: Mapped[str] = mapped_column(String(20))
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)


class PlanItemRow(Base):
    """The published plan, one row per item, each with a stable identifier (§8):

    - ``study``: a study session of ``task_id``; ``state`` planned, done, partial, missed or
      cancelled (its task was completed: never notified); ``locked`` on the user's request. A
      session keeps its row from one publication to the next (matched at publication); a past
      session stays, whatever its state, until the retention purges it (``VERSION_RETENTION``
      after its end, the former lifetime of its plan version).
    - ``activity``: the start the plan chose for the flexible activity ``activity_id`` (one row
      per activity); its status stays in ``activity``.
    - ``travel``: a journey, identified by its ``anchor`` (what it serves: ``to:<event>``,
      ``stay-in:<planned location>``, ``stay-out:<planned location>``, ``switch:<day>``,
      ``home:<day>``); ``state`` is its routing status, ``journey`` the itinerary published and
      ``observed`` what the worker last observed of it (the only part the worker writes).

    ``version_id``: the computation that last published the row. A placement: what the next
    computation compares with (its diff). A journey: the worker records an observation only if
    the row was not published again meanwhile. A study session: read only by the downgrade of
    revision 0014 (``study_block.schedule_version_id``); it can go once that downgrade is no
    longer required."""

    __tablename__ = "plan_item"
    __table_args__ = (
        CheckConstraint("kind IN ('study', 'activity', 'travel')", name="kind"),
        CheckConstraint("(kind = 'study') = (task_id IS NOT NULL)", name="study_task"),
        CheckConstraint("(kind = 'activity') = (activity_id IS NOT NULL)", name="activity_ref"),
        CheckConstraint("kind = 'study' OR NOT locked", name="lock_only_study"),
        CheckConstraint("(kind = 'activity') = (state IS NULL)", name="state"),
        CheckConstraint("kind = 'travel' OR end_at > start_at", name="positive_duration"),
        Index(
            "ix_plan_item_activity",
            "activity_id",
            unique=True,
            postgresql_where="kind = 'activity'",
        ),
        Index("ix_plan_item_anchor", "anchor", unique=True, postgresql_where="anchor IS NOT NULL"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(10))
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("study_task.id", ondelete="CASCADE")
    )
    activity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("activity.id", ondelete="CASCADE")
    )
    anchor: Mapped[str | None] = mapped_column(String(200))
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
    state: Mapped[str | None] = mapped_column(String(20))
    locked: Mapped[bool] = mapped_column(default=False, server_default="false")
    origin_id: Mapped[str | None] = mapped_column(String(50))
    destination_id: Mapped[str | None] = mapped_column(String(50))
    journey: Mapped[dict[str, Any] | None]
    observed: Mapped[dict[str, Any] | None]
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schedule_version.id", ondelete="SET NULL")
    )

    @property
    def trip(self) -> dict[str, Any]:
        """A journey as published, with the worker's latest observation (``observed``,
        ``refresh_status``, ``refresh_attempt_at``)."""
        return {
            **(self.journey or {}),
            **(self.observed or {}),
            "start": self.start_at.isoformat(),
            "end": self.end_at.isoformat(),
            "origin": self.origin_id,
            "destination": self.destination_id,
            "status": self.state,
        }


class AuditEntry(Base):
    __tablename__ = "audit_entry"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    at: Mapped[datetime]
    actor: Mapped[str] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(50))
    entity: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)


class PhonePositionRow(Base):
    """Latest position of a configured HA phone tracker; only the latest fix is kept."""

    __tablename__ = "phone_position"
    __table_args__ = (
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_range"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_range"),
        CheckConstraint("accuracy_m >= 0", name="accuracy_non_negative"),
    )
    entity_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    latitude: Mapped[float]
    longitude: Mapped[float]
    accuracy_m: Mapped[float]
    observed_at: Mapped[datetime]
    received_at: Mapped[datetime]


class PlaceRow(Base):
    """Named place with coordinates (home, campus, club...), managed in conversation.

    ``access_place_id`` +
    ``access_minutes``: public transport is reached at another place after a fixed, user-given
    duration (e.g. driven to a bus stop); both or neither, never guessed."""

    __tablename__ = "place"
    __table_args__ = (
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_range"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_range"),
        CheckConstraint(
            "(access_place_id IS NULL) = (access_minutes IS NULL)", name="access_complete"
        ),
        CheckConstraint(
            "access_minutes IS NULL OR access_minutes BETWEEN 1 AND 240",
            name="access_minutes_range",
        ),
        CheckConstraint("access_place_id IS NULL OR access_place_id <> id", name="access_other"),
    )
    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    latitude: Mapped[float]
    longitude: Mapped[float]
    motis_stop_id: Mapped[str | None] = mapped_column(String(300))
    access_place_id: Mapped[str | None] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    access_minutes: Mapped[int | None]

    @property
    def coordinates(self) -> Coordinates:
        return Coordinates(self.latitude, self.longitude, self.motis_stop_id)


class PlaceAliasRow(Base):
    """Exact location text (e.g. iCal LOCATION) mapped to a place; normalised (casefold)."""

    __tablename__ = "place_alias"
    alias: Mapped[str] = mapped_column(String(500), primary_key=True)
    place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="CASCADE"))


class PlannedLocationRow(Base):
    """Where the user will be for a period (``set_planned_location``): a temporary exception to
    the residence alternation, never the real GPS position. A new period is cut out of the
    existing ones. A place still planned cannot be deleted."""

    __tablename__ = "planned_location"
    __table_args__ = (CheckConstraint("end_at > start_at", name="positive_duration"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]


class TemporaryAccessRow(Base):
    """Transport access point of a place for a period (``set_temporary_access``), used instead
    of the place's default access, which stays unchanged. A new period of a place is cut out of
    its existing ones. Neither place can be deleted while the row exists."""

    __tablename__ = "temporary_access"
    __table_args__ = (
        CheckConstraint("end_at > start_at", name="positive_duration"),
        CheckConstraint("access_minutes BETWEEN 1 AND 240", name="access_minutes_range"),
        CheckConstraint("access_place_id <> place_id", name="access_other"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    access_place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    access_minutes: Mapped[int]
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]


class TravelProfileRow(Base):
    """Every journey of one day between two places: the answers of one whole-day MOTIS search
    on the static timetable of ``feed_version`` (``itinerary.answer_payload``), never real time
    nor a GPS position. ``context_hash`` digests the rest of what they depend on: routing
    identity of both places, access regimes of that day, door-to-door limit
    (``planning.profiles``). Goes with either place."""

    __tablename__ = "travel_profile"
    feed_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    """Timetable MOTIS served (``motis.ServedTimetable.version``)."""
    origin_place_id: Mapped[str] = mapped_column(
        ForeignKey("place.id", ondelete="CASCADE"), primary_key=True
    )
    destination_place_id: Mapped[str] = mapped_column(
        ForeignKey("place.id", ondelete="CASCADE"), primary_key=True
    )
    service_date: Mapped[date] = mapped_column(Date, primary_key=True)
    """Local day of the departures."""
    context_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    journeys: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    """One search answer per access regime of the day."""
    computed_at: Mapped[datetime]


class AvailabilityRow(Base):
    """Weekly window in which study is allowed (local wall-clock time). Time only: the user
    studies wherever they are (residence, university, a stay elsewhere)."""

    __tablename__ = "availability_window"
    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday_range"),
        CheckConstraint("end_minute > start_minute", name="positive_duration"),
        CheckConstraint("start_minute >= 0 AND end_minute <= 1440", name="minute_range"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    weekday: Mapped[int]
    """0 = Monday."""
    start_minute: Mapped[int]
    end_minute: Mapped[int]


class CategoryWindowRow(Base):
    """Weekly window in which flexible activities of one category may be placed (B07).

    A category with at least one window is restricted to its windows (hard rule); a category
    without windows is only bounded by the daily activity hours."""

    __tablename__ = "category_window"
    __table_args__ = (
        CheckConstraint("kind IN ('training', 'personal', 'task')", name="kind"),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday_range"),
        CheckConstraint("end_minute > start_minute", name="positive_duration"),
        CheckConstraint("start_minute >= 0 AND end_minute <= 1440", name="minute_range"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(10))
    weekday: Mapped[int]
    """0 = Monday."""
    start_minute: Mapped[int]
    end_minute: Mapped[int]


def _default_scheduling(context: Any) -> str:
    return "fixed" if context.get_current_parameters().get("kind") == "race" else "flexible"


class ActivityRow(Base):
    """A planned activity: training (flexible, prescribed content kept), race (fixed), personal
    event (fixed appointment or flexible outing) or a located task session.

    Category (``kind``), scheduling mode and lock are independent. Fixed activities occupy
    ``earliest_start_at`` .. ``latest_end_at``; flexible ones move inside that window and their
    chosen start belongs to the plan (``placement``)."""

    __tablename__ = "activity"
    __table_args__ = (
        CheckConstraint("kind IN ('training', 'race', 'personal', 'task')", name="kind"),
        CheckConstraint("scheduling IN ('fixed', 'flexible')", name="scheduling"),
        CheckConstraint("kind <> 'race' OR scheduling = 'fixed'", name="race_fixed"),
        CheckConstraint("priority BETWEEN 1 AND 3", name="priority_range"),
        UniqueConstraint("series_id", "occurrence_key", name="series_occurrence"),
        CheckConstraint(
            "duration_minutes IS NULL OR duration_minutes > 0", name="positive_duration"
        ),
        CheckConstraint(
            "duration_minutes IS NOT NULL OR status = 'to_confirm'", name="duration_known"
        ),
        CheckConstraint("latest_end_at > earliest_start_at", name="window"),
        UniqueConstraint("source", "source_ref", name="source_ref"),
        CheckConstraint("rest_days BETWEEN 0 AND 7", name="rest_days_range"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(300))
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    """Prescribed content, preserved verbatim (e.g. from the coach's e-mail)."""
    duration_minutes: Mapped[int | None]
    """None only while ``status = 'to_confirm'`` (coach plan without explicit total duration)."""
    earliest_start_at: Mapped[datetime]
    latest_end_at: Mapped[datetime]
    """Races: exactly start + duration. Trainings: the window they may move in."""
    preferred_start_at: Mapped[datetime | None]
    place_id: Mapped[str | None] = mapped_column(ForeignKey("place.id", ondelete="SET NULL"))
    locked: Mapped[bool] = mapped_column(default=False, server_default="false")
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    source: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual")
    source_ref: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    user_modified: Mapped[bool] = mapped_column(default=False, server_default="false")
    """Edited by the user: a re-sent coach plan never overwrites it silently."""
    sequence_group: Mapped[str | None] = mapped_column(String(100))
    """Sessions of one coach plan week keep their order and recovery days (same group)."""
    sequence_index: Mapped[int | None]
    preferred_day: Mapped[date | None] = mapped_column(Date)
    """The coach's suggested day (a soft preference, not a commitment)."""
    scheduling: Mapped[str] = mapped_column(
        String(10), default=_default_scheduling, server_default="flexible"
    )
    """Races are always fixed (database check); other kinds default to flexible."""
    all_day: Mapped[bool] = mapped_column(default=False, server_default="false")
    busy: Mapped[bool] = mapped_column(default=True, server_default="true")
    """All-day events: busy ones block their days, informative ones block nothing."""
    remote: Mapped[bool] = mapped_column(default=False, server_default="false")
    """Remote / no-travel activity: never gets a journey."""
    priority: Mapped[int] = mapped_column(default=2, server_default="2")
    series_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("recurrence_series.id", ondelete="SET NULL")
    )
    occurrence_key: Mapped[str | None] = mapped_column(String(40))
    """Original start (UTC ISO) of a series occurrence: stable identity across edits."""
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("study_task.id", ondelete="CASCADE")
    )
    indoor: Mapped[bool] = mapped_column(default=False, server_default="false")
    """Trainings: darkness only matters outdoors (default)."""
    rest_days: Mapped[int] = mapped_column(default=0, server_default="0")
    """Explicit recovery (coach or user): calendar days after the previous training."""
    placement: Mapped[PlanItemRow | None] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )
    """Where the plan placed a flexible activity (``plan_item``), written by ``place``."""

    @property
    def start_at(self) -> datetime | None:
        """Imposed start (fixed) or the one chosen by the plan (flexible, None until placed)."""
        if self.scheduling == "fixed":
            return self.earliest_start_at
        return None if self.placement is None else self.placement.start_at

    def place(self, start: datetime | None) -> None:
        """The plan places this flexible activity at ``start`` (None: it leaves the plan): its
        single placement row is moved, created or removed."""
        if start is None or self.duration_minutes is None:
            self.placement = None
            return
        end = start + timedelta(minutes=self.duration_minutes)
        if self.placement is None:
            self.placement = PlanItemRow(kind="activity", start_at=start, end_at=end)
        else:
            self.placement.start_at, self.placement.end_at = start, end


class RecurrenceSeriesRow(Base):
    """RRULE series of personal activities; occurrences are materialised on a bounded horizon."""

    __tablename__ = "recurrence_series"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    rrule: Mapped[str] = mapped_column(String(500))
    dtstart: Mapped[datetime]
    """First occurrence start; expanded in ``timezone`` wall-clock time (DST-safe)."""
    timezone: Mapped[str] = mapped_column(String(64))
    template: Mapped[dict[str, Any]] = mapped_column(default=dict)
    """Fields copied to each occurrence (title, kind, scheduling, duration, place...)."""
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    ended_at: Mapped[datetime | None]
    """Set when the whole series is cancelled (rows kept for history)."""


class RecurrenceExceptionRow(Base):
    __tablename__ = "recurrence_exception"
    __table_args__ = (UniqueConstraint("series_id", "occurrence_key", name="exception_occurrence"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    series_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("recurrence_series.id", ondelete="CASCADE")
    )
    occurrence_key: Mapped[str] = mapped_column(String(40))
    cancelled: Mapped[bool] = mapped_column(default=False, server_default="false")
    overrides: Mapped[dict[str, Any]] = mapped_column(default=dict)


class AvailabilityExceptionRow(Base):
    """Dated availability exception: blocked time (``available`` false) or extra time.

    ``kind`` NULL applies to every flexible activity (general unavailability); otherwise only
    to one category (``study``, ``training``, ``personal``, ``task``). Extra time opens study
    time, or widens the windows of a category that has some."""

    __tablename__ = "availability_exception"
    __table_args__ = (
        CheckConstraint("end_minute > start_minute", name="positive_duration"),
        CheckConstraint("start_minute >= 0 AND end_minute <= 1440", name="minute_range"),
        CheckConstraint(
            "kind IS NULL OR kind IN ('study', 'training', 'personal', 'task')", name="kind"
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    day: Mapped[date] = mapped_column(Date)
    start_minute: Mapped[int]
    end_minute: Mapped[int]
    available: Mapped[bool]
    kind: Mapped[str | None] = mapped_column(String(10))
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")


class ReminderRow(Base):
    """User reminder: at a fixed time, or ``offset_minutes`` before an activity/event start.

    Relative reminders follow their target: the due time is recomputed from the target's
    current start at each check, so a moved activity never leaves a stale reminder."""

    __tablename__ = "reminder"
    __table_args__ = (
        CheckConstraint("target_type IN ('time', 'activity', 'event')", name="target_type"),
        CheckConstraint("status IN ('active', 'cancelled', 'done')", name="status"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    message: Mapped[str] = mapped_column(String(300))
    target_type: Mapped[str] = mapped_column(String(10))
    target_id: Mapped[str | None] = mapped_column(String(64))
    offset_minutes: Mapped[int] = mapped_column(default=0, server_default="0")
    remind_at: Mapped[datetime | None]
    """Absolute time for ``target_type = 'time'`` (first occurrence when recurring)."""
    rrule: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(10), default="active", server_default="active")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ConversationTurnRow(Base):
    """Recent conversation history (context for references such as "déplace-le")."""

    __tablename__ = "conversation_turn"
    __table_args__ = (Index("ix_conversation_turn_conv", "conversation_id", "created_at"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(10))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime]


class ProposalRow(Base):
    """Change to a protected commitment awaiting the user's approval in Home Assistant."""

    __tablename__ = "proposal"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'rejected', 'obsolete')", name="status"),
        Index("ix_proposal_pending", "created_at", postgresql_where="status = 'pending'"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)
    dedupe_key: Mapped[str] = mapped_column(String(300), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    created_at: Mapped[datetime]
    decided_at: Mapped[datetime | None]
    input_revision: Mapped[str | None] = mapped_column(String(64))
    """Digest of the inputs the proposal was computed on; approval re-checks it (obsolete)."""
    user_id: Mapped[str | None] = mapped_column(String(100))
    conversation_id: Mapped[str | None] = mapped_column(String(100))
    """Owner and thread of a conversational request (NULL otherwise; NULL thread: a request
    written before threads existed, open to its owner in any thread)."""
    expires_at: Mapped[datetime | None]
    """End of validity of a conversational request; NULL: no expiry."""


class NotificationRow(Base):
    __tablename__ = "notification"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    message: Mapped[str] = mapped_column(Text)
    dedupe_key: Mapped[str] = mapped_column(String(300), unique=True)
    created_at: Mapped[datetime]
    acknowledged_at: Mapped[datetime | None]
    """Delivered to / read by the user (Home Assistant acknowledges on delivery)."""
    due_at: Mapped[datetime | None]
    """Questions: when the answer is needed (urgency order)."""
    resolved_at: Mapped[datetime | None]
    """Questions: answered, or no longer raised by the latest plan."""


class SettingRow(Base):
    """Small key/value configuration set from Home Assistant (home place, tracker, prefs)."""

    __tablename__ = "app_setting"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(default=dict)


class ReplanStateRow(Base):
    """The re-plan request and the worker's last attempt (a single row).

    ``revision`` identifies the request waiting for a plan: a new one per request, cleared by
    the publication that read it (a newer request is kept). ``attempt_revision`` is the request
    the last attempt was made for: the retry delay applies to that request only."""

    __tablename__ = "replan_state"
    __table_args__ = (
        CheckConstraint("singleton", name="one_row"),
        CheckConstraint("(revision IS NULL) = (requested_at IS NULL)", name="request_complete"),
    )
    singleton: Mapped[bool] = mapped_column(primary_key=True, default=True, server_default="true")
    revision: Mapped[uuid.UUID | None]
    requested_at: Mapped[datetime | None]
    attempt_at: Mapped[datetime | None]
    attempt_revision: Mapped[uuid.UUID | None]


class JobRunRow(Base):
    __tablename__ = "job_run"
    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    last_started_at: Mapped[datetime | None]
    last_finished_at: Mapped[datetime | None]
    last_success_at: Mapped[datetime | None]
    last_status: Mapped[str] = mapped_column(String(20), default="never", server_default="never")
    last_error: Mapped[str | None] = mapped_column(Text)
