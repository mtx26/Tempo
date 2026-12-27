"""PostgreSQL schema (SQLAlchemy 2 ORM). All instants are ``timestamptz``.

Migrations live in ``tempo/db/alembic``; ``tests/integration`` asserts they match this metadata.
"""

import uuid
from datetime import date, datetime, timedelta
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ColumnElement,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    and_,
    func,
    or_,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, QueryableAttribute, mapped_column, relationship

from tempo.const import WORK_CATEGORIES
from tempo.domain.models import class_late_allowed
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


def column_length(attribute: QueryableAttribute[Any]) -> int:
    """Length of a ``String(n)`` column: the bound of every text written to it."""
    column_type = attribute.type
    if not isinstance(column_type, String) or column_type.length is None:
        raise TypeError(f"{attribute} has no length")
    return column_type.length


class SyncRun(Base):
    """One synchronisation of an imported calendar (``sync.ics_repository``) and its counts."""

    __tablename__ = "sync_run"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(100))
    """The name of the feed: the entity of the calendar in Home Assistant."""
    started_at: Mapped[datetime]
    window_start: Mapped[datetime]
    window_end: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(20))
    added: Mapped[int] = mapped_column(Integer, default=0)
    removed: Mapped[int] = mapped_column(Integer, default=0)
    changed: Mapped[int] = mapped_column(Integer, default=0)
    restored: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[dict[str, Any]] = mapped_column(default=dict)


class WorkLogRow(Base):
    """Work actually done on an activity of a work category (``const.WORK_CATEGORIES``; a
    correction is a negative entry). Idempotent by key."""

    __tablename__ = "work_log"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    activity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("activity.id", ondelete="CASCADE"))
    block_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plan_item.id", ondelete="SET NULL")
    )
    """The session reported (``log_work``, ``report_activity``)."""
    minutes: Mapped[int]
    recorded_at: Mapped[datetime]
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(200), unique=True)


class ScheduleVersion(Base):
    """One planning computation (the journal of the calculations): its outcome and diagnostics
    in ``summary``. What it published is in ``plan_item``."""

    __tablename__ = "schedule_version"
    __table_args__ = (
        # One plan in force: the one published (``planning.service``), the others superseded.
        Index(
            "ix_schedule_version_active", "state", unique=True, postgresql_where="state = 'active'"
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    state: Mapped[str] = mapped_column(String(20))
    """active (the plan in force), superseded or rejected."""
    solver_status: Mapped[str] = mapped_column(String(20))
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)


class PlanItemRow(Base):
    """The published plan, one row per item, each with a stable identifier (§8):

    - ``session``: a session of the activity ``activity_id`` (several for a split activity);
      ``state`` planned, done, partial, missed or cancelled (its activity was closed: never
      notified). A session keeps its row from one publication to the next (matched at
      publication); a past session stays, whatever its state, until the retention purges it
      (``VERSION_RETENTION`` after its end).
    - ``travel``: a journey, identified by its ``anchor`` (what it serves: ``to:<event>``,
      ``stay-in:<planned location>``, ``stay-out:<planned location>``, ``switch:<day>``,
      ``home:<event>`` within a day, ``home:<day>`` for the evening); ``state`` is its routing
      status, ``journey`` the itinerary published and ``observed`` what the worker last
      observed of it (the only part the worker writes).

    ``version_id``: the computation that last published the row. A session: what the next
    computation compares with (its diff). A journey: the worker records an observation only if
    the row was not published again meanwhile."""

    __tablename__ = "plan_item"
    __table_args__ = (
        CheckConstraint("kind IN ('session', 'travel')", name="kind"),
        CheckConstraint("(kind = 'session') = (activity_id IS NOT NULL)", name="activity_ref"),
        CheckConstraint("kind = 'travel' OR end_at > start_at", name="positive_duration"),
        CheckConstraint(
            "kind = 'travel' OR state IN ('planned', 'done', 'partial', 'missed', 'cancelled')",
            name="session_state",
        ),
        Index("ix_plan_item_anchor", "anchor", unique=True, postgresql_where="anchor IS NOT NULL"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(10))
    activity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("activity.id", ondelete="CASCADE"), index=True
    )
    anchor: Mapped[str | None] = mapped_column(String(200))
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
    state: Mapped[str | None] = mapped_column(String(20))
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
    change_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    """The change it belongs to: one decision of the user, whatever its operations (#80)."""
    words: Mapped[str | None] = mapped_column(Text)
    """What it did, as its preview says it."""
    undone_at: Mapped[datetime | None]
    undone_by: Mapped[str | None] = mapped_column(String(50))


class ChangeRow(Base):
    """A row a change wrote, before and after it (``planning.history``), so that the change can
    be undone. Written by the trigger ``record_change`` (revision 0049), which sees SQL
    statements and cascades as well."""

    __tablename__ = "change_row"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    """The order of the writes."""
    change_id: Mapped[uuid.UUID] = mapped_column(index=True)
    table_name: Mapped[str] = mapped_column(String(63))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    """None: the change created the row."""
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    """None: the change deleted it."""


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
    in_zones: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    """The chosen zones of Home Assistant the phone is in, as it decides (issue #34); None:
    not said by the integration."""


class PlaceRow(Base):
    """Named place with coordinates (home, campus, club...), managed in conversation; its
    transport access points are rows of ``place_access``. A place linked to a zone of Home
    Assistant (``zone``, issue #34) takes its name, coordinates and radius from it (``PUT
    /v1/zones``); Tempo keeps its MOTIS stop, aliases and accesses."""

    __tablename__ = "place"
    __table_args__ = (
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_range"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_range"),
        CheckConstraint("radius_m > 0", name="radius_positive"),
    )
    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    latitude: Mapped[float]
    longitude: Mapped[float]
    motis_stop_id: Mapped[str | None] = mapped_column(String(300))
    zone: Mapped[str | None] = mapped_column(String(255), unique=True)
    """The zone of Home Assistant it is (``zone.home``): its only source of name and place."""
    radius_m: Mapped[float | None]
    """The zone's radius: the phone is there within it (``transport.location.place_at``)."""

    @property
    def coordinates(self) -> Coordinates:
        return Coordinates(self.latitude, self.longitude, self.motis_stop_id)


class PlaceAliasRow(Base):
    """Another name of a place, normalised (spaces collapsed, casefold): for an iCal LOCATION,
    the code of a building (``sync.ics_repository.buildings``); in the conversation, the text
    as the user says it."""

    __tablename__ = "place_alias"
    alias: Mapped[str] = mapped_column(String(500), primary_key=True)
    place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="CASCADE"))


class BaseLocationRow(Base):
    """A base location (residence): ``place_id`` for ``length_days`` days every
    ``every_days`` days, one of those periods starting on ``start_day``, the rhythm running
    before it too (``transport.location.BaseLocation``). Several rows may name one place. The
    rows give exactly one place to every day, checked when they are written
    (``db.store.set_base_locations``). A place with a row cannot be deleted."""

    __tablename__ = "base_location"
    __table_args__ = (
        CheckConstraint("length_days >= 1", name="length_positive"),
        CheckConstraint("every_days >= length_days", name="within_cycle"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    start_day: Mapped[date] = mapped_column(Date)
    length_days: Mapped[int]
    every_days: Mapped[int]


class PlannedLocationRow(Base):
    """Where the user will be for a period (``set_planned_location``): a temporary exception to
    the base locations, never the real GPS position. A new period is cut out of the
    existing ones. A place still planned cannot be deleted."""

    __tablename__ = "planned_location"
    __table_args__ = (CheckConstraint("end_at > start_at", name="positive_duration"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
    travel_to: Mapped[bool] = mapped_column(default=True, server_default="true")
    """« Aller »: a journey takes the user there; False: taken there, with no journey
    (``transport.location.DeclaredStay``)."""
    travel_back: Mapped[bool] = mapped_column(default=True, server_default="true")
    """« Retour »: a journey takes the user back at its end; False: they leave by other means
    and are at their base from its end."""


class PlaceAccessRow(Base):
    """Transport access point of a place: public transport is reached at another known place
    after a fixed duration the user gave (e.g. driven to a bus stop), never guessed. Without
    dates it is the place's permanent access point (at most one); with dates it is used instead
    during that period, the permanent one staying unchanged, and a new period of a place is cut
    out of its existing ones (both stated by ``set_place_access``). Neither place can
    be deleted while the row exists."""

    __tablename__ = "place_access"
    __table_args__ = (
        CheckConstraint("access_minutes > 0", name="access_minutes_positive"),
        CheckConstraint("access_place_id <> place_id", name="access_other"),
        CheckConstraint("(start_at IS NULL) = (end_at IS NULL)", name="period_complete"),
        CheckConstraint("end_at > start_at", name="positive_duration"),
        Index(
            "ix_place_access_permanent",
            "place_id",
            unique=True,
            postgresql_where="start_at IS NULL",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    access_place_id: Mapped[str] = mapped_column(ForeignKey("place.id", ondelete="RESTRICT"))
    access_minutes: Mapped[int]
    start_at: Mapped[datetime | None]
    end_at: Mapped[datetime | None]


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


class ClassAttendanceRow(Base):
    """Attendance stated for one class occurrence (``set_class_attendance``): absent, or the
    stated arrival and departure inside the class. No row: the whole class is attended. A row
    stays while its class is cancelled (it may come back) and goes with the class."""

    __tablename__ = "class_attendance"
    __table_args__ = (
        CheckConstraint("absent = (arrive_at IS NULL AND leave_at IS NULL)", name="shape"),
    )
    activity_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("activity.id", ondelete="CASCADE"), primary_key=True
    )
    absent: Mapped[bool]
    arrive_at: Mapped[datetime | None]
    leave_at: Mapped[datetime | None]


def _default_scheduling(context: Any) -> str:
    return "fixed" if context.get_current_parameters().get("kind") == "race" else "flexible"


def _default_late_allowed(context: Any) -> bool | None:
    """Yes, never for a race; a class: from its title (None when it may be an exam: an
    explicit None is the default too, so this is how a class gets it)."""
    values = context.get_current_parameters()
    if values.get("kind") == "class":
        return class_late_allowed(values.get("title") or "")
    return bool(values.get("kind") != "race")


ICAL = "ical"
"""The source of the university classes (``activity.source``): only the synchronisation reads
it (``source_ref``); a class is known by its category ``class``."""


def occurrence_ref(feed: str, uid: str, recurrence_id: str | None) -> str:
    """The identity of a class (``activity.source_ref``): the feed's name, the UID and the
    RECURRENCE-ID (empty for a single event)."""
    return f"{feed}|{uid}|{recurrence_id or ''}"


def feed_of(ref: str | None) -> str:
    """The feed of a class's identity (``occurrence_ref``)."""
    return (ref or "").split("|", 1)[0]


def series_ref(ref: str) -> str:
    """The beginning of the identity of every occurrence of the same series (feed, UID)."""
    return ref.rsplit("|", 1)[0] + "|"


SHOWN = ("planned", "done", "partial", "missed")
"""States of a session that is part of the plan (a cancelled one is not)."""


class ActivityRow(Base):
    """An activity, the one kind of data the planner places (ARCHITECTURE.md §5): study work,
    a task, a training, a race, a personal event or a university class, by category
    (``kind``); a class is fixed, written by the synchronisation of its calendar only (source
    ``ical``).

    Category and scheduling mode are independent. Fixed activities occupy
    ``earliest_start_at`` .. ``latest_end_at``; flexible ones are placed in that window, in
    sessions (``plan_item``): one block of ``duration_minutes``, or split into sessions of
    ``session_min`` to ``session_max`` minutes for a total of ``duration_minutes``. Their
    ``latest_end_at`` is their deadline (NULL: none). The rest of an activity of a work
    category is its duration less its logged work (``domain.ops.remaining``)."""

    __tablename__ = "activity"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('study', 'task', 'training', 'race', 'personal', 'class')", name="kind"
        ),
        CheckConstraint("scheduling IN ('fixed', 'flexible')", name="scheduling"),
        CheckConstraint(
            "status IN ('active', 'to_confirm', 'done', 'partial', 'missed', 'cancelled')",
            name="status",
        ),
        CheckConstraint("kind <> 'race' OR scheduling = 'fixed'", name="race_fixed"),
        UniqueConstraint("series_id", "occurrence_key", name="series_occurrence"),
        CheckConstraint(
            "duration_minutes IS NULL OR duration_minutes > 0", name="positive_duration"
        ),
        CheckConstraint(
            # Without its duration: waiting for it, or closed as it is (0041, 0044).
            "duration_minutes IS NOT NULL "
            "OR status IN ('to_confirm', 'done', 'partial', 'missed', 'cancelled')",
            name="duration_known",
        ),
        CheckConstraint(
            "latest_end_at IS NULL OR latest_end_at > earliest_start_at", name="window"
        ),
        CheckConstraint("latest_end_at IS NOT NULL OR scheduling = 'flexible'", name="fixed_end"),
        CheckConstraint(
            "(session_min IS NULL) = (session_max IS NULL) AND "
            "(session_min IS NULL OR 0 < session_min AND session_min <= session_max)",
            name="session_bounds",
        ),
        UniqueConstraint("source", "source_ref", name="source_ref"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(String(300))
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    """Prescribed content, preserved verbatim (e.g. from the coach's e-mail)."""
    duration_minutes: Mapped[int | None]
    """The whole duration (the work to do, split or not); None only while ``status =
    'to_confirm'`` (coach plan without explicit duration, task without estimate)."""
    session_min: Mapped[int | None]
    session_max: Mapped[int | None]
    """A split activity: the bounds of its sessions; None: one block."""
    earliest_start_at: Mapped[datetime]
    latest_end_at: Mapped[datetime | None]
    """Races: exactly start + duration. Flexible: the end of the window they may be placed in,
    their deadline (None: no deadline)."""
    place_id: Mapped[str | None] = mapped_column(ForeignKey("place.id", ondelete="SET NULL"))
    """Where it takes place; a class: its iCal LOCATION translated by the aliases at the
    synchronisation (``sync.ics_repository``), NULL when none translates it (asked)."""
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    source: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual")
    source_ref: Mapped[str | None] = mapped_column(String(700))
    """Its identity in its source: a class, ``<feed>|<UID>|<RECURRENCE-ID>``
    (``occurrence_ref``)."""
    received: Mapped[dict[str, Any] | None]
    """The last version its source sent (``domain.ops.upsert_from_source``): once the user
    protected it, only a different version is proposed. An occurrence of a calendar: its
    ``room`` only, the rest is its columns. NULL: not from a source, or received before
    migration 0030 (a calendar's occurrence: before its room was kept, issue #38)."""
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    user_modified: Mapped[bool] = mapped_column(default=False, server_default="false")
    """Edited by the user: a re-sent coach plan never overwrites it silently, a change of its
    whole series leaves it as it is (an occurrence changed alone), a class keeps the user's
    answer about an exam (``late_allowed``)."""
    scheduling: Mapped[str] = mapped_column(
        String(10), default=_default_scheduling, server_default="flexible"
    )
    """Races are always fixed (database check); other kinds default to flexible."""
    all_day: Mapped[bool] = mapped_column(default=False, server_default="false")
    busy: Mapped[bool] = mapped_column(default=True, server_default="true")
    """All-day events: busy ones block their days, informative ones block nothing."""
    travel_to: Mapped[bool] = mapped_column(default=True, server_default="true")
    """« Aller »: a journey takes the user there; False: they go by their own means
    (``transport.location.LocatedEvent``)."""
    travel_back: Mapped[bool] = mapped_column(default=True, server_default="true")
    """« Retour »: the chain of journeys goes on from there; False: the user goes back by their
    own means and is at their base after it."""
    depart_place_id: Mapped[str | None] = mapped_column(ForeignKey("place.id", ondelete="SET NULL"))
    """« Départ depuis »: the place the journey there leaves from, after the previous event;
    NULL: from where the chain is."""
    series_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("recurrence_series.id", ondelete="SET NULL")
    )
    occurrence_key: Mapped[str | None] = mapped_column(String(40))
    """Original start (UTC ISO) of a series occurrence: stable identity across edits."""
    part_of: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("activity.id", ondelete="CASCADE"), index=True
    )
    """A session the user sets at a day and time (issue #90): the study or task it is a part of,
    whose work it counts in (``domain.ops.set_minutes``)."""
    indoor: Mapped[bool] = mapped_column(default=False, server_default="false")
    """Trainings: the daylight is only for outdoor ones (default,
    ``planning.service._daylight``)."""
    late_allowed: Mapped[bool | None] = mapped_column(
        default=_default_late_allowed, server_default="true"
    )
    """Lateness tolerated (« retard toléré »): fixed or under way, its journeys may
    arrive up to ``class_tolerance_minutes`` late or leave that early when that gives a better
    journey. Yes by default, never by default for a race; a class: not for an exam, None while
    its title leaves a doubt (the user is asked; none tolerated meanwhile)."""
    sessions: Mapped[list[PlanItemRow]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by=PlanItemRow.start_at
    )
    """Where the plan placed it (``plan_item``), written by the publication, ``place`` and
    the reports."""
    attendance: Mapped[ClassAttendanceRow | None] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )
    """The attendance stated for a class (``set_class_attendance``); None: attended as it is."""

    @classmethod
    def current(cls, now: datetime) -> ColumnElement[bool]:
        """Not another period of a recurring goal than the one under way: only that one counts
        (its rest, its listing)."""
        return or_(
            cls.series_id.is_(None),
            cls.kind.not_in(WORK_CATEGORIES),
            and_(cls.earliest_start_at <= now, cls.ends_after(now)),
        )

    @classmethod
    def in_series(cls, ref: str | None) -> ColumnElement[bool]:
        """The occurrences of the class series of ``ref`` (same feed and UID)."""
        prefix = series_ref(ref or "")
        return and_(cls.kind == "class", cls.source_ref.startswith(prefix, autoescape=True))

    @classmethod
    def ends_after(cls, instant: datetime) -> ColumnElement[bool]:
        """Its window ends after ``instant`` (or never: no deadline)."""
        return or_(cls.latest_end_at.is_(None), cls.latest_end_at > instant)

    @property
    def split(self) -> bool:
        return self.session_min is not None

    @property
    def room(self) -> str | None:
        """The LOCATION of a calendar's occurrence as written (a class's rooms, another
        commitment's address): told and published, never planned with (``place_id``, the
        place it is translated to)."""
        return (self.received or {}).get("room")

    @property
    def shown(self) -> list[PlanItemRow]:
        """Its sessions in the plan (not cancelled), by start."""
        return sorted((s for s in self.sessions if s.state in SHOWN), key=lambda s: s.start_at)

    @property
    def start_at(self) -> datetime | None:
        """Imposed start (fixed) or that of its first planned session (flexible, None when
        none is planned)."""
        if self.scheduling == "fixed":
            return self.earliest_start_at
        planned = [s.start_at for s in self.sessions if s.state == "planned"]
        return min(planned) if planned else None

    def blocks_time(self) -> bool:
        """It takes time: not an informative all-day event."""
        return not (self.all_day and not self.busy)

    def attended(self) -> tuple[datetime, datetime] | None:
        """The time of a fixed activity as the user attends it: None when absent, else the
        stated arrival and departure, or its own times."""
        stated = self.attendance
        if stated is not None and stated.absent:
            return None
        assert self.latest_end_at is not None  # noqa: S101 - a fixed activity has its end
        return (
            (stated.arrive_at if stated else None) or self.earliest_start_at,
            (stated.leave_at if stated else None) or self.latest_end_at,
        )

    def place(self, start: datetime | None, *, minutes: int | None = None) -> None:
        """Place this one-block activity at ``start`` (None: out of the plan): its planned
        session is moved, created or removed (``minutes``: its length, by default its
        duration)."""
        planned = [s for s in self.sessions if s.state == "planned"]
        for extra in planned[1:] if start is not None else planned:
            self.sessions.remove(extra)
        length = self.duration_minutes if minutes is None else minutes
        if start is None or length is None:
            return
        end = start + timedelta(minutes=length)
        if planned:
            planned[0].start_at, planned[0].end_at = start, end
        else:
            self.sessions.append(
                PlanItemRow(kind="session", start_at=start, end_at=end, state="planned")
            )


class RecurrenceSeriesRow(Base):
    """RRULE series of personal activities; occurrences are materialised on a bounded horizon,
    each once (``activity.series_id`` and ``occurrence_key``): an occurrence cancelled or
    changed alone is its own row (``status``, its fields, ``user_modified``)."""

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


class ConditionRow(Base):
    """A condition of the schedule (ARCHITECTURE.md §5, table ``slot``): wanted or avoided,
    strict (``weight`` NULL) or soft with a weight, on everything flexible (``category`` and
    ``activity_id`` NULL), one category or one activity, over ``ranges`` (one of them suffices):
    ``{days?, from?, to?, start?, end?}`` in local wall-clock time, or ``{after: activity id}``
    (avoided strict: never before the end of that activity, the order). Its source says who
    writes it (``user``, ``coach``, ``time``: the time the user gave to the
    activity, ``domain.ops.given_time``): a writer replaces only its own conditions.
    ``trips``: a condition of the journeys (every one, or those to and from ``activity_id``),
    what a journey is in ``criteria`` (``transport.itinerary.Criteria``), when it applies in
    ``ranges`` (weekdays, dated period; none: always)."""

    __tablename__ = "slot"
    __table_args__ = (
        CheckConstraint("category IS NULL OR activity_id IS NULL", name="one_scope"),
        CheckConstraint(
            "category IS NULL OR category IN ('study', 'training', 'personal', 'task')",
            name="category",
        ),
        CheckConstraint("NOT trips OR category IS NULL", name="trips_scope"),
        CheckConstraint("(criteria IS NULL) = (NOT trips)", name="criteria"),
        CheckConstraint("trips OR jsonb_array_length(ranges) > 0", name="ranges"),
        CheckConstraint("weight IS NULL OR weight >= 0", name="weight"),
        CheckConstraint("source IN ('user', 'coach', 'time')", name="source"),
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    wanted: Mapped[bool]
    """Wanted (in one of its ranges) or avoided (out of them)."""
    weight: Mapped[int | None]
    """Soft: what a session pays when the condition is not met (plus a cost per minute);
    NULL: strict."""
    category: Mapped[str | None] = mapped_column(String(10))
    activity_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("activity.id", ondelete="CASCADE"), index=True
    )
    trips: Mapped[bool] = mapped_column(default=False, server_default="false")
    criteria: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    ranges: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(String(10), default="user", server_default="user")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ReminderRow(Base):
    """User reminder: at a fixed time, or ``offset_minutes`` before an activity's start (a
    class too).

    Relative reminders follow their target: the due time is recomputed from the target's
    current start at each check, so a moved activity never leaves a stale reminder."""

    __tablename__ = "reminder"
    __table_args__ = (
        CheckConstraint("target_type IN ('time', 'activity')", name="target_type"),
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
    handed_at: Mapped[datetime | None]
    """A source's proposal (``coach_plan_change``): when it was handed over to Lia (#36);
    NULL: not yet."""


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
    subject: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    """Questions: what the question is about (its type and the element it concerns, #36); a
    trip's notification: what it says and whether it sounds (``store.notify_trip``); NULL:
    another notification, or a question asked without it."""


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
    reasons: Mapped[list[str] | None] = mapped_column(JSONB)
    """What asked for the request still waiting (``request_replan``), for the plan's audit."""


class JobRunRow(Base):
    __tablename__ = "job_run"
    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    last_started_at: Mapped[datetime | None]
    last_finished_at: Mapped[datetime | None]
    last_success_at: Mapped[datetime | None]
    last_status: Mapped[str] = mapped_column(String(20), default="never", server_default="never")
    last_error: Mapped[str | None] = mapped_column(Text)
