"""Monthly fees — a prepaid ledger of teacher-led classes.

There is no recurring-billing engine: `PlanConfig.monthly_fee` is quoted on the
plan card and collected separately. One monthly fee buys one cycle of classes
(``SESSIONS_PER_CYCLE`` sittings per weekly class the plan includes), paid in
advance. See the ledger section below: what a student owes is derived live
from their paid monthly payments against the sittings they hold seats on.

The date helpers at the top (``due_dates`` and friends) are only the monthly
*cycle calendar* anchored on ``Subscription.billing_start_at`` — what a Pro
downgrade waits for. Nothing about money reads them.
"""
from datetime import datetime, timedelta, timezone

from app.db.models import PaymentStatus, PlanConfig, Payment, Subscription

# Show the payment reminder this many days before the due date (spec).
REMINDER_DAYS = 3

PAID_STATUSES = [PaymentStatus.paid.value, PaymentStatus.manually_approved.value]

# Cap the derived schedule — a subscription is at most a year, this is a guard
# against a bad expires_at producing an unbounded loop.
_MAX_DUES = 36


def _add_months(start: datetime, n: int) -> datetime:
    """start + n calendar months, clamping the day to the target month's length."""
    month_index = start.month - 1 + n
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    # Step back from the 1st of the following month to find the last valid day.
    next_month = datetime(year + (month == 12), (month % 12) + 1, 1, tzinfo=timezone.utc)
    last_day = (next_month - timedelta(days=1)).day
    return start.replace(year=year, month=month, day=min(start.day, last_day))


def _aware(dt: datetime) -> datetime:
    """Mongo hands back naive datetimes; treat them as UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


#: Public alias of `_aware` for callers outside this module.
as_utc = _aware


def billing_anchor(sub: Subscription) -> datetime:
    """The date the monthly cycle counts from: the first teacher-led class if an
    admin has set one, otherwise the subscription start. ``getattr`` keeps
    subscriptions stored before this field existed working."""
    return _aware(getattr(sub, "billing_start_at", None) or sub.started_at)


def _cycles(sub: Subscription, anchor: datetime) -> list[tuple[datetime, datetime]]:
    """(cycle start, due date) for every monthly cycle, oldest first.

    A buyer who paid their first monthly fee together with the admission fee has
    month 1 settled already, so the schedule starts at month 2 for them."""
    expires = _aware(sub.expires_at)
    first = 2 if getattr(sub, "first_month_included", False) else 1
    out: list[tuple[datetime, datetime]] = []
    for n in range(first, _MAX_DUES + 1):
        due = _add_months(anchor, n)
        if due > expires:
            break
        out.append((_add_months(anchor, n - 1), due))
    return out


def due_dates(sub: Subscription) -> list[datetime]:
    """The monthly cycle's calendar — every due date, attended or not. What is
    actually owed comes from the ledger (``next_due``); this is only the cycle
    boundaries."""
    return [due for _, due in _cycles(sub, billing_anchor(sub))]


def month_key(dt: datetime) -> str:
    return f"{dt.year:04d}-{dt.month:02d}"


def parse_class_start(value: str | None) -> datetime | None:
    """Parse the admin's "YYYY-MM-DD" class start date into a UTC datetime."""
    from app.core.exceptions import ValidationAppError

    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValidationAppError("Class start date must be in YYYY-MM-DD format")


async def suggest_class_start(student_id: str) -> datetime | None:
    """The student's earliest scheduled teacher-led class date, as a suggestion
    for the billing anchor. Looks at every batch they are enrolled in and takes
    the earliest of its class dates (``class_dates``, or the legacy ``date``)."""
    from app.db.models import Batch

    batches = await Batch.find({"student_ids": student_id, "is_archived": False}).to_list()
    dates = sorted(
        d for b in batches for d in (b.class_dates or ([b.date] if b.date else [])) if d
    )
    if not dates:
        return None
    try:
        return datetime.strptime(dates[0], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Prepaid class ledger — what the money is actually owed on.
#
# One monthly fee buys one cycle of teacher-led classes: SESSIONS_PER_CYCLE
# sittings of each weekly class the plan includes (``classes_per_week``). Every
# sitting a student holds a seat on consumes one of those prepaid classes, and
# the ledger is simply  paid-for  -  taken.  It is derived live from the payments
# and the batch rosters, so it needs no stored counter and nothing to migrate —
# and it cannot drift from what actually happened.
#
# The rule this replaced billed in arrears, one month after the first class,
# and only for classes an admin had *approved* attendance for. Attendance
# approval lagged (54 pending to 6 approved on the live site), so in practice
# nobody owed anything and students sat whole courses without paying. A skipped
# month still costs nothing: a student who holds no seat takes nothing.
# ---------------------------------------------------------------------------


def _ist_today() -> str:
    from app.shared.batch_enrolment import _today
    return _today()


def _as_due(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)


async def classes_taken(student_id: str) -> list[str]:
    """Every teacher-led sitting the student holds (or held) a seat on, as
    "YYYY-MM-DD", oldest first.

    A sitting archived *after* its date still ran (a course deleted once it was
    over), so it counts; one archived before its date was called off and does
    not. Nor does one the teacher reported as not held."""
    from app.db.models import Attendance, Batch

    rows = await Batch.find({"student_ids": student_id}).to_list()
    not_held = {
        (a.batch_id, a.date)
        for a in await Attendance.find({"batch_id": {"$in": [str(b.id) for b in rows]},
                                        "class_held": False, "is_archived": False}).to_list()
    }
    out: list[str] = []
    for b in rows:
        archived_on = _aware(b.archived_at).strftime("%Y-%m-%d") if b.archived_at else None
        for day in ([b.date] if b.date else list(b.class_dates or [])):
            if not day:
                continue
            if b.is_archived and (archived_on is None or day >= archived_on):
                continue
            if (str(b.id), day) in not_held:
                continue
            out.append(day)
    return sorted(out)


async def fees_paid(student_id: str) -> int:
    """Monthly fees the student has paid: settled ``kind="monthly"`` payments,
    plus a first month bought together with the admission fee."""
    paid = await Payment.find({"student_id": student_id, "kind": "monthly",
                               "status": {"$in": PAID_STATUSES}}).count()
    bundled = await Payment.find({"student_id": student_id, "first_month_included": True,
                                  "status": {"$in": PAID_STATUSES}}).count()
    if not bundled and await Subscription.find_one({"student_id": student_id,
                                                    "first_month_included": True}):
        bundled = 1  # guest bundle: the payment predates the account
    return paid + bundled


async def _active(student_id: str) -> tuple[Subscription | None, PlanConfig | None]:
    sub = await Subscription.find_one(
        Subscription.student_id == student_id,
        Subscription.is_active == True,  # noqa: E712
    )
    if not sub:
        return None, None
    cfg = await PlanConfig.find_one(PlanConfig.plan == sub.plan)
    if not cfg or cfg.monthly_fee <= 0:
        return sub, None
    return sub, cfg


def classes_per_fee(cfg: PlanConfig) -> int:
    from app.shared.batch_enrolment import SESSIONS_PER_CYCLE
    return SESSIONS_PER_CYCLE * max(1, cfg.classes_per_week or 0)


async def ledger(student_id: str) -> dict | None:
    """Paid-for vs taken, or None when the plan carries no monthly fee."""
    sub, cfg = await _active(student_id)
    if not cfg:
        return None
    taken = await classes_taken(student_id)
    paid = await fees_paid(student_id) * classes_per_fee(cfg)
    return {"sub": sub, "cfg": cfg, "taken": taken, "paid_classes": paid,
            "available": paid - len(taken)}


async def available_classes(student_id: str) -> int | None:
    """Prepaid classes the student has not used yet (negative = taken unpaid);
    None when their plan has no monthly fee."""
    led = await ledger(student_id)
    return led["available"] if led else None


async def _next_class_after_cycle(student_id: str) -> str | None:
    """The first class the student would lose when their seats run out: the
    sitting after their last upcoming seat, earliest across their courses."""
    from app.db.models import Batch, BatchSeries
    from app.shared import batch_enrolment as enrol

    today = _ist_today()
    held = await Batch.find({"is_archived": False, "student_ids": student_id,
                             "series_id": {"$ne": None}}).to_list()
    best: str | None = None
    for series_id in {b.series_id for b in held}:
        mine = [enrol.session_date(b) for b in held if b.series_id == series_id]
        last = max(mine)
        if last < today:
            continue  # cycle already over: they lapsed, a skipped month is free
        series = await BatchSeries.get(series_id)
        if series and student_id in series.left_ids:
            continue
        later = [enrol.session_date(b) for b in await enrol.sessions(series_id)
                 if enrol.session_date(b) > last]
        nxt = min(later) if later else (_as_due(last) + timedelta(days=7)).strftime("%Y-%m-%d")
        best = nxt if best is None or nxt < best else best
    return best


def _due_row(led: dict, day: str, *, reason: str) -> dict:
    sub, cfg = led["sub"], led["cfg"]
    due = _as_due(day)
    today = _as_due(_ist_today())
    days_until = (due.date() - today.date()).days
    return {
        "subscription_id": str(sub.id),
        "plan": sub.plan,
        "plan_label": cfg.label,
        # "unpaid" — classes already taken beyond what was paid for;
        # "next_cycle" — paid up, but the seats run out at the due date;
        # "prepay" — nothing left to spend, so a new class must be paid first.
        "reason": reason,
        "due_month": month_key(due),
        "due_date": due.isoformat(),
        "amount": cfg.monthly_fee,          # paise
        "days_until": days_until,
        "overdue": days_until < 0,
        "reminder_active": days_until <= REMINDER_DAYS,
        "classes_taken": len(led["taken"]),
        "classes_paid": led["paid_classes"],
        "available_classes": led["available"],
    }


async def next_due(student_id: str) -> dict | None:
    """The student's next monthly fee, or None when nothing is owed.

    Owed when they have taken classes beyond what they paid for — due on the
    first unpaid class, so it is overdue the moment that class has passed — or
    when they are paid up exactly and still seated, due on the first class of
    the next cycle. A student holding no seat owes nothing. This is what the
    dashboard pop-up and the scheduler reminder read."""
    led = await ledger(student_id)
    if not led:
        return None
    taken, paid = led["taken"], led["paid_classes"]
    if len(taken) > paid:
        return _due_row(led, taken[paid], reason="unpaid")
    if led["available"] == 0:
        nxt = await _next_class_after_cycle(student_id)
        if nxt:
            return _due_row(led, nxt, reason="next_cycle")
    return None


async def payable(student_id: str) -> dict | None:
    """What the student may pay for right now: the fee ``next_due`` reports,
    else — when no prepaid class is left — the fee that buys their next cycle
    (``reason="prepay"``, due today). None while classes remain prepaid."""
    due = await next_due(student_id)
    if due:
        return due
    led = await ledger(student_id)
    if led and led["available"] <= 0:
        return _due_row(led, _ist_today(), reason="prepay")
    return None


async def class_block(student_id: str) -> dict | None:
    """The fee that keeps this student out of a new teacher-led class, or None
    when they may join. Classes are paid in advance: joining needs a prepaid
    class still unspent, so this is exactly ``payable``."""
    return await payable(student_id)


def due_message(due: dict) -> str:
    """How the fee standing in the way of a class reads to the student."""
    amount = f"₹{due['amount'] / 100:,.0f}"
    if due.get("reason") == "prepay" or not due.get("overdue"):
        return (f"Teacher-led classes are paid monthly in advance. Please pay the monthly "
                f"fee of {amount} to join a class.")
    when = datetime.fromisoformat(due["due_date"]).strftime("%d %b %Y")
    return f"Your monthly fee of {amount} was due on {when}. Please pay it before joining a class."


# ---------------------------------------------------------------------------
# Alignment — every future seat stands on a paid class.
#
# The write paths (admin approval, admin add, the roll-forward on payment) are
# all capped by the ledger, so no new unpaid seat can be created. This pass is
# the backstop for everything else: seats granted before the cap existed, and a
# monthly payment refunded after its seats were handed out. It runs on boot and
# daily, and is idempotent — a student already aligned is left alone.
# ---------------------------------------------------------------------------

async def align_seats(student_id: str, *, dry_run: bool = False) -> list[str]:
    """Release the student's future seats that no paid class covers, latest
    first. Returns the class dates released (or that would be, on a dry run).
    Past classes are never touched: they were taken, so they stay owed."""
    from app.db.models import Batch
    from app.shared import batch_enrolment as enrol

    led = await ledger(student_id)
    if not led or led["available"] >= 0:
        return []
    deficit = -led["available"]
    if dry_run:
        today = _ist_today()
        future = sorted((b.date for b in await Batch.find(
            {"is_archived": False, "student_ids": student_id}).to_list()
            if b.date and b.date > today), reverse=True)
        return sorted(future[:deficit])

    released = await enrol.release_unpaid(student_id, deficit)
    if not released:
        return []
    from app.modules.notification import service as notif
    from app.shared.audit import log_activity

    dates = sorted(enrol.session_date(b) for b in released)
    titles = sorted({b.title for b in released})
    await notif.notify(
        student_id, "Class seat released — monthly fee not paid",
        f"Your seat in {', '.join(titles)} on {', '.join(dates)} was released because it "
        f"is not covered by a paid monthly fee (₹{led['cfg'].monthly_fee / 100:,.0f}). "
        "Pay your monthly fee from Payments and your weekly seat continues.",
        kind="payment", push_url="/dashboard/payments",
    )
    await log_activity("system", "batch.seat_released_unpaid", role="system",
                       target_type="student", target_id=student_id,
                       meta={"student_id": student_id, "dates": dates,
                             "batch_ids": [str(b.id) for b in released],
                             "classes_taken": len(led["taken"]),
                             "classes_paid": led["paid_classes"]})
    return dates


async def align_all(*, dry_run: bool = False) -> dict[str, list[str]]:
    """Run :func:`align_seats` for every student holding a future seat.
    Returns ``{student_id: released dates}`` for the ones that changed."""
    from app.db.models import Batch

    today = _ist_today()
    students = {sid for b in await Batch.find({"is_archived": False, "date": {"$gt": today}}).to_list()
                for sid in b.student_ids}
    out: dict[str, list[str]] = {}
    for sid in sorted(students):
        dates = await align_seats(sid, dry_run=dry_run)
        if dates:
            out[sid] = dates
    return out
