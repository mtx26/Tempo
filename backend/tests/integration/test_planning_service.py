"""Planning service on a REAL PostgreSQL: inputs, versions, proposals, notifications."""

import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import OpContext, run_operation
from tempo.const import PREFERRED_WEIGHT, WORK_CATEGORIES
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    NotificationRow,
    PlaceAliasRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    ScheduleVersion,
)
from tempo.db.store import set_setting
from tempo.domain.ops import daylight, logged
from tempo.planning.engine import OutcomeStatus, PlanningOutcome
from tempo.planning.service import (
    PlanningNotConfiguredError,
    _notices,
    _publish_notices,
    replan,
)
from tests.integration.conftest import add_class, class_rows, residences, study_hours, study_task
from tests.test_engine import FakeRouting

TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 7, 6, tzinfo=TZ)  # Monday


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def study_rows(session: Session, version: ScheduleVersion | None = None) -> list[PlanItemRow]:
    """Study sessions of the published plan; ``version``: those it published (still to come)."""
    query = (
        select(PlanItemRow)
        .join(ActivityRow, PlanItemRow.activity_id == ActivityRow.id)
        .where(PlanItemRow.kind == "session", ActivityRow.kind.in_(WORK_CATEGORIES))
    )
    if version is not None:
        query = query.where(PlanItemRow.version_id == version.id)
    return list(session.scalars(query.order_by(PlanItemRow.start_at)))


def published_trips(session: Session) -> list[dict[str, Any]]:
    """Journeys of the published plan, as stored."""
    rows = session.scalars(
        select(PlanItemRow).where(PlanItemRow.kind == "travel").order_by(PlanItemRow.start_at)
    )
    return [row.trip for row in rows]


def seed(session: Session) -> ActivityRow:
    session.add_all(
        [
            PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
            PlaceRow(id="campus", name="Campus", latitude=50.85, longitude=4.35),
            PlaceRow(id="club", name="Club", latitude=50.70, longitude=4.60),
        ]
    )
    session.flush()
    session.add(PlaceAliasRow(alias="auditoire a", place_id="campus"))
    residences(session, "home")
    set_setting(session, "horizon_days", 6)
    study_hours(session)
    for d in (7, 8, 9):
        add_class(session, f"class-{d}", at(d, 10), at(d, 12), "Analyse", "Auditoire A.1")
    task = study_task("maths", 300, date(2026, 12, 11))
    session.add(task)
    training = ActivityRow(
        id=uuid.uuid4(),
        kind="training",
        title="Fractionné",
        notes="6 x 800 m",
        duration_minutes=60,
        earliest_start_at=at(8, 0),
        latest_end_at=at(9, 23),
        place_id="club",
    )
    session.add(training)
    session.add(  # its time given on Tuesday (migration 0025)
        ConditionRow(
            wanted=True,
            weight=PREFERRED_WEIGHT,
            activity_id=training.id,
            ranges=[{"days": [1], "start": "14:00", "end": "15:00"}],
        )
    )
    session.add(
        ActivityRow(
            kind="race",
            title="10 km",
            duration_minutes=60,
            earliest_start_at=at(12, 10),
            latest_end_at=at(12, 11),
            place_id="club",
        )
    )
    session.flush()
    daylight(session, training, TZ)  # outdoor: its daylight conditions
    session.flush()
    return task


def test_missing_home_is_reported_not_guessed(session: Session) -> None:
    with pytest.raises(PlanningNotConfiguredError, match=r"^aucune résidence configurée$"):
        replan(session, FakeRouting(), NOW, TZ, reason="test")


def test_replan_persists_an_active_version_with_blocks_travel_and_training(
    session: Session,
) -> None:
    task = seed(session)
    version = replan(session, FakeRouting(), NOW, TZ, reason="test")
    assert version.state == "active"
    assert version.summary["status"] == "complete", version.summary["issues"]
    blocks = study_rows(session, version)
    assert sum((b.end_at - b.start_at).total_seconds() // 60 for b in blocks) == 300
    assert all(b.activity_id == task.id for b in blocks)
    travel = published_trips(session)
    assert any(t["destination"] == "campus" and t["status"] == "routed" for t in travel)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    assert training.start_at == at(8, 14)
    race_trips = [
        t for t in travel if t["destination"] == "club" and t["end"].startswith("2026-12-12")
    ]
    assert race_trips


def test_second_replan_supersedes_and_keeps_blocks_stable(session: Session) -> None:
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="first")
    starts_1 = {b.start_at for b in study_rows(session, first)}
    second = replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="second")
    session.refresh(first)
    assert first.state == "superseded" and second.state == "active"
    starts_2 = {b.start_at for b in study_rows(session, second)}
    assert starts_1 == starts_2


def under_way(session: Session, task: ActivityRow) -> PlanItemRow:
    """A session of ``task`` begun at 05:30, under way at ``NOW``, with a class at 06:30 over
    it (nothing moves either)."""
    held = PlanItemRow(
        kind="session", activity_id=task.id, start_at=at(7, 5, 30), end_at=at(7, 7), state="planned"
    )
    session.add(held)
    add_class(session, "early", at(7, 6, 30), at(7, 8), "Labo")
    session.flush()
    return held


def test_a_conflict_with_a_session_under_way_is_notified_once_and_stays(session: Session) -> None:
    task = seed(session)
    held = under_way(session, task)
    version = replan(session, FakeRouting(), NOW, TZ, reason="test")

    def conflicts() -> list[NotificationRow]:
        query = select(NotificationRow).where(NotificationRow.kind == "fixed_conflict")
        return list(session.scalars(query))

    (conflict,) = conflicts()
    assert conflict.dedupe_key.startswith(f"conflict:block:{held.id}:")
    assert list(session.scalars(select(ProposalRow))) == []
    session.refresh(held)
    assert held.start_at == at(7, 5, 30)
    assert version.state == "active"
    replan(session, FakeRouting(), NOW, TZ, reason="again")
    assert len(conflicts()) == 1  # de-duplicated


def test_a_conflict_names_its_item_and_whether_it_is_a_session_under_way(session: Session) -> None:
    """Issue #36: the subject of a conflict is the item its text names first (a session kept
    as it is, under way, or the earlier commitment) and whether it is that session."""
    task = seed(session)
    held = under_way(session, task)
    add_class(session, "lab-8", at(8, 11), at(8, 13), "Labo")  # over Tuesday's « Analyse »
    session.flush()
    replan(session, FakeRouting(), NOW, TZ, reason="test")
    (analyse,) = class_rows(session, uid="class-8")
    conflicts = select(NotificationRow).where(NotificationRow.kind == "fixed_conflict")
    assert [n.subject for n in session.scalars(conflicts.order_by(NotificationRow.dedupe_key))] == [
        {"type": "conflict", "item": f"activity:{analyse.id}", "held": False},
        {"type": "conflict", "item": f"block:{held.id}", "held": True},
    ]


def test_the_planner_s_questions_have_no_subject(session: Session) -> None:
    """Issue #36: a question of the planner itself (an origin unknown, planned locations
    overlapping) is about no item of its own: published without subject."""
    question = (
        "D'où partez-vous / où rentrez-vous le 08/12 vers 10:00 ? (lieu prévu inconnu ou ambigu)"
    )
    outcome = PlanningOutcome(
        OutcomeStatus.PARTIAL, None, questions=[question], question_due={question: at(8, 10)}
    )
    _publish_notices(session, _notices(outcome, [], NOW), NOW)
    (asked,) = session.scalars(select(NotificationRow))
    assert (asked.message, asked.due_at, asked.subject) == (question, at(8, 10), None)


def test_unknown_location_is_asked_once(session: Session) -> None:
    """The synchronisation asks where a location no alias translates is, once per text (the
    first class named, due at its start); the re-plans never ask it again."""
    from contextlib import nullcontext

    from tests.integration.conftest import sync_classes
    from tests.integration.test_class_characterization import feed, vevent

    seed(session)
    tp = [
        vevent(
            f"tp-{d}",
            f"202612{d}T140000",
            f"202612{d}T160000",
            summary="TP",
            location="Salle inconnue",
        )
        for d in (10, 11)
    ]
    for _ in range(2):
        sync_classes(lambda: nullcontext(session), feed(*tp), NOW, TZ, source_name="tp")  # type: ignore[arg-type]
        replan(session, FakeRouting(), NOW, TZ, reason="a")
    (note,) = [n for n in session.scalars(select(NotificationRow)) if "Salle inconnue" in n.message]
    assert (note.kind, note.due_at, note.resolved_at) == ("question", at(10, 14), None)


def test_an_unknown_location_question_names_its_feed_and_text(session: Session) -> None:
    """#36: the question names what it is about: the feed and the location as written."""
    from contextlib import nullcontext

    from tests.integration.conftest import sync_classes
    from tests.integration.test_class_characterization import feed, vevent

    seed(session)
    tp = vevent(
        "tp-10", "20261210T140000", "20261210T160000", summary="TP", location="Salle inconnue"
    )
    sync_classes(lambda: nullcontext(session), feed(tp), NOW, TZ, source_name="tp")  # type: ignore[arg-type]
    note = session.scalars(select(NotificationRow).where(NotificationRow.kind == "question")).one()
    assert note.message == (
        "Où a lieu « TP » (lieu indiqué : « Salle inconnue ») ? Donnez le lieu ou son adresse "
        "pour que je planifie le trajet."
    )
    assert note.subject == {"type": "location", "feed": "tp", "text": "Salle inconnue"}


def test_cancelled_and_deleted_events_do_not_block(session: Session) -> None:
    seed(session)
    for event in class_rows(session):
        event.status = "cancelled"
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="test")
    assert version.state == "active"
    assert not any(t["destination"] == "campus" for t in published_trips(session))


def test_past_undone_blocks_are_missed_notified_and_replanned(session: Session) -> None:
    task = seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="first")
    blocks = study_rows(session, first)
    later = max(b.end_at for b in blocks[:1]) + timedelta(minutes=1)
    second = replan(session, FakeRouting(), later, TZ, reason="later")
    session.refresh(blocks[0])
    assert blocks[0].state == "missed"
    assert second.summary["missed_blocks"] >= 1
    # Not notified (10/12): the reminder of the new session says it.
    assert not any(n.kind == "missed_block" for n in session.scalars(select(NotificationRow)))
    fresh = study_rows(session, second)
    assert task.duration_minutes is not None
    remaining = task.duration_minutes - logged(session, [task.id]).get(task.id, 0)
    assert sum((b.end_at - b.start_at).total_seconds() // 60 for b in fresh) == remaining
    assert all(b.start_at >= later for b in fresh)


def test_superseded_versions_never_produce_false_missed_sessions(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="a")
    replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="b")
    third = replan(session, FakeRouting(), NOW + timedelta(minutes=10), TZ, reason="c")
    blocks = study_rows(session, third)
    later = min(b.end_at for b in blocks) + timedelta(minutes=1)
    fourth = replan(session, FakeRouting(), later, TZ, reason="d")
    past_in_active = sum(1 for b in blocks if b.end_at <= later)
    assert fourth.summary["missed_blocks"] == past_in_active == 1
    notes = [n for n in session.scalars(select(NotificationRow)) if n.kind == "missed_block"]
    assert notes == []


def test_the_phone_at_another_known_place_ends_a_flexible_session_under_way(
    session: Session,
) -> None:
    """User's decision of 19/12 after the review (issue #21): decision 1 (the phone at another
    known place ends the event under way) applies to a flexible session under way with a place
    too (``build_input`` holds it as a commitment, ``engine._phone_left``). The phone reaches
    home during the training at the club: the training is over for the planning, no way back
    from the club after it; its row stays published as it is (under way:
    ``_publish_sessions``), an accepted consequence. Reached before the training began, it
    stays, with its way back."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    training = session.scalars(
        select(PlanItemRow)
        .join(ActivityRow, PlanItemRow.activity_id == ActivityRow.id)
        .where(PlanItemRow.kind == "session", ActivityRow.kind == "training")
    ).one()
    start, end = training.start_at, training.end_at
    day = start.astimezone(TZ).date()
    during = start + timedelta(minutes=20)

    def back_from_the_club(reached: datetime) -> list[dict[str, Any]]:
        set_setting(session, "phone_place", {"id": "home", "at": reached.isoformat()})
        replan(session, FakeRouting(), during, TZ, reason="phone")
        assert (training.start_at, training.end_at) == (start, end)
        return [
            t
            for t in published_trips(session)
            if t["origin"] == "club"
            and t["returning"]
            and datetime.fromisoformat(t["start"]).astimezone(TZ).date() == day
        ]

    assert back_from_the_club(start - timedelta(minutes=1))
    assert back_from_the_club(start + timedelta(minutes=10)) == []


def test_session_under_way_is_kept_as_is(session: Session) -> None:
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="first")
    block = min(study_rows(session, first), key=lambda b: b.start_at)
    during = block.start_at + timedelta(minutes=10)
    second = replan(session, FakeRouting(), during, TZ, reason="during")
    kept = [b for b in study_rows(session, second) if b.start_at == block.start_at]
    assert len(kept) == 1 and kept[0].end_at == block.end_at
    assert second.summary["missed_blocks"] == 0
    total = sum((b.end_at - b.start_at).total_seconds() // 60 for b in study_rows(session, second))
    assert total == 300  # effort neither lost nor duplicated


def test_far_deadline_is_spread_not_declared_impossible(session: Session) -> None:
    seed(session)  # horizon_days = 6 from 2026-12-07
    far = study_task("mémoire", 3600, date(2027, 3, 7))
    session.add(far)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="far")
    assert version.summary["deadline_misses"] == []
    assert not any(n.kind == "deadline" for n in session.scalars(select(NotificationRow)))
    share = version.summary["spread"][str(far.id)]
    # C13: the share follows the study capacity (classes known in the horizon reduce it)
    assert share == 270
    planned = sum(
        (b.end_at - b.start_at).total_seconds() // 60
        for b in study_rows(session, version)
        if b.activity_id == far.id
    )
    assert planned == share  # beyond the work only by its rounding to the grid (none here)


@pytest.mark.parametrize(
    ("deadline", "far"),
    [(date(2026, 12, 13), False), (date(2026, 12, 14), True)],
    ids=["last-day-of-the-horizon", "the-day-after"],
)
def test_a_deadline_on_the_last_day_of_the_horizon_is_within_it(
    session: Session, deadline: date, far: bool
) -> None:
    """Audit of 21/12, boundary values: work due the horizon's last day (ending as it does) is
    due within it, so what does not fit is a deadline miss, never spread; due the day after, it
    is a far deadline: spread, never declared missed."""
    seed(session)  # horizon_days = 6 from 2026-12-07
    work = study_task("mémoire", 9000, deadline)  # more than the free time of the horizon
    session.add(work)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="boundary")
    assert (str(work.id) in version.summary["spread"]) is far
    assert (str(work.id) in version.summary["deadline_misses"]) is not far


def test_a_far_share_never_leaves_a_remainder_shorter_than_a_session(session: Session) -> None:
    """Review of R1 (M1): 70 min due after the horizon are planned now in full (rounded to the
    grid), not a share of one session leaving 10 min. With no shortest session (issue #47) the
    share is still a session that is not brief, half the longest one: never a quarter of an
    hour now and the rest later."""
    seed(session)  # horizon_days = 6 from 2026-12-07
    far = study_task("lecture", 70, date(2027, 3, 7))
    session.add(far)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="far")
    assert version.summary["spread"][str(far.id)] == 70
    planned = sum(
        (b.end_at - b.start_at) // timedelta(minutes=1)
        for b in study_rows(session, version)
        if b.activity_id == far.id
    )
    assert planned == 75


def test_a_far_share_is_a_session_that_is_not_brief(session: Session) -> None:
    """Issue #47: three hours due after the horizon, with no shortest session, plan one hour
    now (half the longest session), never a quarter of an hour now and the rest later."""
    seed(session)  # horizon_days = 6 from 2026-12-07
    far = study_task("mémoire", 180, date(2027, 1, 20))
    session.add(far)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="far")
    assert version.summary["spread"][str(far.id)] == 60


def test_work_shorter_than_a_session_is_neither_planned_nor_reported(session: Session) -> None:
    """20 min left on a task whose shortest session is 60 min (asked for: none by default, issue
    #47), due this week, or after the horizon behind a task that already lacks time: nothing
    planned, no unplanned work, no deadline miss, no pace alert for it."""
    seed(session)  # horizon_days = 6 from 2026-12-07
    near = study_task("relecture", 20, date(2026, 12, 9))
    # More than the free time of the horizon (7 days of 06:00-22:00, the night aside).
    big = study_task("mémoire", 9000, date(2026, 12, 20))
    small = study_task("annexe", 20, date(2026, 12, 27))
    near.session_min = small.session_min = 60
    session.add_all([near, big, small])
    for day in range(14, 28):  # no study time after the horizon (all but the night)
        add_class(session, f"busy-{day}", at(day, 6), at(day, 22), "Stage", None)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="short")
    short = {near.id, small.id}
    assert not [b for b in study_rows(session, version) if b.activity_id in short]
    reported = {*version.summary["unplanned_minutes"], *version.summary["deadline_misses"]}
    assert not {str(t) for t in short} & reported
    pace = [n for n in session.scalars(select(NotificationRow)) if n.dedupe_key.startswith("pace:")]
    assert pace and not [n for n in pace if "annexe" in n.message]  # the big task's only


def test_after_a_night_out_the_next_morning_leaves_from_there(session: Session) -> None:
    """An evening out until 02:00 (way back not declared « par ses propres moyens »): back home
    at 02:30, leaving for the morning class at 8:20, long enough there (``HOME_STAY``, rule of
    07/12; before, the review of 04/12 kept the club as the origin across midnight)."""
    seed(session)
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting())
    outing = {
        "title": "Sortie au club",
        "scheduling": "fixed",
        "start": "2026-12-08T19:00",
        "end": "2026-12-09T02:00",
        "place_id": "club",
    }
    assert run_operation(ctx, "create_event", outing)["ok"]
    assert run_operation(ctx, "plan_now", {})["result"]["state"] == "active"
    after = [
        (t["origin"], t["destination"], datetime.fromisoformat(t["end"]))
        for t in published_trips(session)
        if at(8, 19) <= datetime.fromisoformat(t["start"]) < at(9, 12)
    ]
    assert [(o, d) for o, d, _ in after] == [("club", "home"), ("home", "campus")]
    assert at(9, 9) <= after[-1][2] <= at(9, 10)


def _study_without_declared_hours(session: Session, **work: Any) -> list[tuple[datetime, int]]:
    """Plan ``work`` once the study has no condition of its own: its sessions (start, minutes)."""
    seed(session)
    session.execute(delete(ConditionRow).where(ConditionRow.category == "study"))
    ctx = OpContext(session, NOW, TZ, "assistant", FakeRouting())
    made = run_operation(ctx, "create_event", {"kind": "study", "splittable": True, **work})
    assert made["ok"], made
    assert run_operation(ctx, "plan_now", {})["result"]["state"] == "active"
    ids = set(session.scalars(select(ActivityRow.id).where(ActivityRow.title == work["title"])))
    rows = [b for b in study_rows(session) if b.activity_id in ids]
    return [(b.start_at, (b.end_at - b.start_at) // timedelta(minutes=1)) for b in rows]


def test_study_without_declared_hours_is_placed_outside_the_night(session: Session) -> None:
    """Review of 04/12 (« 8 heures d'étude cette semaine », no study hours declared): all of it
    before its deadline, outside the night (§6 « Études »)."""
    placed = _study_without_declared_hours(
        session, title="Étude", duration_minutes=480, deadline="2026-12-12"
    )
    assert sum(minutes for _, minutes in placed) == 480
    for start, minutes in placed:
        local, end = start.astimezone(TZ), (start + timedelta(minutes=minutes)).astimezone(TZ)
        assert local >= NOW and end <= at(12, 22)
        assert local.hour >= 6 and (end.hour, end.minute) <= (22, 0) and local.date() == end.date()


def test_a_weekly_study_goal_is_placed_within_its_week(session: Session) -> None:
    """Review of 04/12 (« 8 heures d'étude par semaine »): the goal of the current week, all of
    it within the week of the horizon, outside the night."""
    placed = _study_without_declared_hours(
        session, title="Étude hebdo", duration_minutes=480, per="week"
    )
    assert sum(minutes for _, minutes in placed) == 480
    for start, minutes in placed:
        local, end = start.astimezone(TZ), (start + timedelta(minutes=minutes)).astimezone(TZ)
        assert local >= NOW and end <= at(13, 22)
        assert local.hour >= 6 and (end.hour, end.minute) <= (22, 0) and local.date() == end.date()


@pytest.mark.parametrize("earlier", ["fixed", "session"])
def test_no_flexible_training_on_a_day_with_a_training_over_earlier(
    session: Session, earlier: str
) -> None:
    """Demande du 08/12 : un entraînement fini ce matin (fixé, ou séance faite) prend la journée,
    même s'il n'est plus un engagement : l'entraînement flexible du seed, voulu le mardi 14-15,
    va le mercredi."""
    seed(session)
    morning = {"earliest_start_at": at(8, 7), "latest_end_at": at(8, 8), "duration_minutes": 60}
    if earlier == "fixed":
        session.add(ActivityRow(kind="training", title="Côtes", scheduling="fixed", **morning))
    else:
        done = ActivityRow(kind="training", title="Footing", status="done", **morning)
        session.add(done)
        session.flush()
        session.add(
            PlanItemRow(
                kind="session",
                activity_id=done.id,
                start_at=at(8, 7),
                end_at=at(8, 8),
                state="done",
            )
        )
    session.flush()
    replan(session, FakeRouting(), at(8, 12), TZ, reason="test")
    training = session.scalars(select(ActivityRow).where(ActivityRow.title == "Fractionné")).one()
    assert training.start_at is not None
    assert training.start_at.astimezone(TZ).date() == date(2026, 12, 9)
