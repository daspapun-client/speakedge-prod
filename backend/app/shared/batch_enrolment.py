"""Weekly teacher-led enrolment — a student fixes a class once, not every week.

A course is a ``BatchSeries``: a fixed weekday and time that repeats weekly,
materialised by admin as one dated ``Batch`` per class date. The student picks
that course **once** — one request, one admin decision — and the approval
carries for :data:`SESSIONS_PER_CYCLE` consecutive classes, which is what one
monthly fee buys. Paying the next monthly fee tops the enrolment back up to a
full cycle of upcoming classes, so nothing is ever requested week after week.

Storage stays per-session (``Batch.student_ids`` / ``Batch.pending_ids``):
everything downstream — attendance, meeting links, remuneration, analytics —
already works on a dated batch and must not learn about the series. This module
is only the "one decision, applied across the cycle" layer on top of it.
"""
from datetime import datetime, timedelta, timezone

from app.db.models import Batch, BatchSeries

IST = timezone(timedelta(hours=5, minutes=30))  # product is India-only

#: Classes one monthly fee buys. An approval covers this many consecutive
#: sessions, and each monthly payment restores the enrolment to this many
#: upcoming ones.
SESSIONS_PER_CYCLE = 4


def _today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def session_date(batch: Batch) -> str:
    """The one class date a series child carries. Unscheduled rows sort last."""
    return batch.date or (min(batch.class_dates) if batch.class_dates else "9999-99-99")


def upcoming(rows: list[Batch]) -> list[Batch]:
    """Today's and future sessions, earliest first."""
    today = _today()
    return [b for b in sorted(rows, key=session_date) if session_date(b) >= today]


async def sessions(series_id: str) -> list[Batch]:
    """Every live session of a course, earliest first."""
    rows = await Batch.find(Batch.series_id == series_id,
                            Batch.is_archived == False).to_list()  # noqa: E712
    return sorted(rows, key=session_date)


async def _mark_left(series_id: str, student_id: str, left: bool) -> None:
    """Record (or clear) that the student is off this course by choice/admin.

    Past sittings keep a leaver on their roster as attendance history, which is
    indistinguishable from a lapsed cycle — :func:`extend` reads this marker so
    a monthly payment never seats somebody back in a course they left."""
    series = await BatchSeries.get(series_id)
    if not series or (student_id in series.left_ids) == left:
        return
    if left:
        series.left_ids.append(student_id)
    else:
        series.left_ids.remove(student_id)
    series.touch()
    await series.save()


def is_current(batch: Batch) -> bool:
    """True while a batch still has a class today or later (or is unscheduled).

    A seat on a sitting that has already happened is attendance history, not an
    enrolment: once a student's cycle runs out, those past seats must neither
    keep the course marked "joined" nor eat the plan's batch allowance — that
    left lapsed students unable to rejoin their course or join any other.
    """
    dates = [batch.date] if batch.date else list(batch.class_dates or [])
    return not dates or max(dates) >= _today()


def series_status(rows: list[Batch], student_id: str) -> str:
    """The student's standing in the course as a whole, not in one sitting.

    Only sittings still to come count (see :func:`is_current`)."""
    live = [b for b in rows if is_current(b)]
    if any(student_id in b.student_ids for b in live):
        return "member"
    if any(student_id in b.pending_ids for b in live):
        return "pending"
    return "none"


async def request(series_id: str, student_id: str) -> list[Batch]:
    """Queue the student for a whole cycle at once — the single weekly request."""
    touched = []
    for b in upcoming(await sessions(series_id))[:SESSIONS_PER_CYCLE]:
        if student_id in b.student_ids or student_id in b.pending_ids:
            continue
        b.pending_ids.append(student_id)
        b.touch()
        await b.save()
        touched.append(b)
    if touched:
        await _mark_left(series_id, student_id, False)
    return touched


async def withdraw(series_id: str, student_id: str) -> list[Batch]:
    """Pull the pending request back off every session it was filed against."""
    touched = []
    for b in await sessions(series_id):
        if student_id in b.pending_ids:
            b.pending_ids.remove(student_id)
            b.touch()
            await b.save()
            touched.append(b)
    return touched


async def decide(series_id: str, student_id: str, *, approve: bool,
                 budget: int | None = None) -> list[Batch]:
    """Apply the admin's one decision to every session the request covers.

    ``budget`` caps how many sittings an approval may seat — the prepaid
    classes the student has left (payments/monthly.py). The earliest sittings
    are seated; the rest of the request is dropped, and the next monthly fee
    rolls the seat forward onto them (:func:`extend`). Returns the sittings the
    student was seated on (approve) or taken off the queue of (reject)."""
    touched = []
    for b in await sessions(series_id):
        if student_id not in b.pending_ids:
            continue
        b.pending_ids.remove(student_id)
        seat = approve and (budget is None or len(touched) < budget)
        if seat and student_id not in b.student_ids:
            b.student_ids.append(student_id)
        b.touch()
        await b.save()
        if seat or not approve:
            touched.append(b)
    if approve and touched:
        await _mark_left(series_id, student_id, False)
    return touched


async def release_unpaid(student_id: str, count: int) -> list[Batch]:
    """Take the student off their ``count`` latest *future* sittings — seats
    held beyond what their monthly fees paid for. Past sittings and today's are
    left alone (history, and a class that may already be under way); the course
    is not marked as left, so paying the fee seats them straight back
    (:func:`extend`)."""
    today = _today()
    rows = await Batch.find({"is_archived": False, "student_ids": student_id}).to_list()
    future = sorted((b for b in rows if b.date and b.date > today),
                    key=session_date, reverse=True)
    out = []
    for b in future[:max(0, count)]:
        b.student_ids.remove(student_id)
        b.touch()
        await b.save()
        out.append(b)
    return out


async def top_up(series_id: str, student_id: str, cap: int | None = None) -> list[Batch]:
    """Seat the student in upcoming sittings until they hold a full cycle.

    The unit of enrolment is the cycle one monthly fee buys, never a single
    sitting — so this is what an admin adding somebody to a course does, and
    what a settled monthly payment does. Additive and idempotent: a student
    already holding a full cycle of upcoming classes gains nothing, so a re-run
    or a duplicate webhook cannot over-enrol them. ``cap`` limits how many
    seats this call may add (the prepaid classes the student has left).
    """
    await _mark_left(series_id, student_id, False)
    rows = upcoming(await sessions(series_id))
    held = sum(1 for b in rows if student_id in b.student_ids)
    touched = []
    for b in rows:
        if held >= SESSIONS_PER_CYCLE or (cap is not None and len(touched) >= cap):
            break
        if student_id in b.student_ids:
            continue
        b.student_ids.append(student_id)
        if student_id in b.pending_ids:
            b.pending_ids.remove(student_id)
        b.touch()
        await b.save()
        held += 1
        touched.append(b)
    return touched


async def remove(series_id: str, student_id: str) -> list[Batch]:
    """Take the student off the course from here on.

    Only upcoming sittings are touched: a past one is attendance history and
    must keep the roster it was taught with.
    """
    touched = []
    for b in upcoming(await sessions(series_id)):
        if student_id not in b.student_ids and student_id not in b.pending_ids:
            continue
        if student_id in b.student_ids:
            b.student_ids.remove(student_id)
        if student_id in b.pending_ids:
            b.pending_ids.remove(student_id)
        b.touch()
        await b.save()
        touched.append(b)
    if touched:
        await _mark_left(series_id, student_id, True)
    return touched


def enrolled_dates(rows: list[Batch], student_id: str) -> list[str]:
    """The upcoming class dates this student holds a seat for in the course."""
    return [session_date(b) for b in upcoming(rows) if student_id in b.student_ids]


async def extend(student_id: str, budget: int | None = None) -> dict[str, int]:
    """Top every course the student holds a seat in back up to a full cycle.

    Called when a monthly fee settles: the classes it buys are the next
    :data:`SESSIONS_PER_CYCLE` upcoming sessions of each course they are already
    enrolled in — no fresh request, no second approval.

    A course the student left (or was removed from) is skipped: its past
    sittings still list them as history, but they are no longer enrolled.

    ``budget`` is the prepaid classes the student has unspent after this
    payment (payments/monthly.py ledger). No seat is added beyond it, so a fee
    that settles classes already taken unpaid buys no new ones.

    Returns ``{series_id: sessions_added}`` for the ones that grew.
    """
    joined = await Batch.find({"is_archived": False, "student_ids": student_id,
                               "series_id": {"$ne": None}}).to_list()
    added: dict[str, int] = {}
    for series_id in {b.series_id for b in joined if b.series_id}:
        series = await BatchSeries.get(series_id)
        if series and student_id in series.left_ids:
            continue
        if budget is not None and budget <= 0:
            break
        n = len(await top_up(series_id, student_id, cap=budget))
        if n:
            added[series_id] = n
            if budget is not None:
                budget -= n
    return added
