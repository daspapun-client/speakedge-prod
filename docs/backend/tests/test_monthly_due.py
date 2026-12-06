"""Monthly fees as a prepaid class ledger.

One monthly fee buys one cycle of teacher-led classes (4 sittings per weekly
class on the plan), paid in advance. Every sitting a student holds a seat on
uses one. Reported bug: a student paid one fee, was approved for two courses,
and was never asked to pay again — billing only counted classes whose
attendance an admin had approved, and admin approvals lagged, so nothing was
ever owed.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core.security import Role, hash_password
from app.db.models import (
    Attendance, Batch, BatchSeries, Notification, Payment, PaymentStatus, PlanConfig,
    Subscription, User,
)
from app.modules.payments import monthly
from app.modules.payments import service as pay
from app.shared import batch_enrolment as enrol

pytestmark = pytest.mark.asyncio

STUDENT = "SPK-26-MONTH1"


def _span(started: datetime, expires: datetime) -> SimpleNamespace:
    """due_dates() only reads the two dates — no Beanie init needed here."""
    return SimpleNamespace(started_at=started, expires_at=expires)


async def test_due_dates_clamp_to_short_months():
    """The monthly *cycle* calendar (what a Pro downgrade waits for): a 31st
    start day lands on the last day of shorter months, then recovers."""
    span = _span(datetime(2026, 1, 31, tzinfo=timezone.utc),
                 datetime(2026, 5, 31, tzinfo=timezone.utc))
    assert [d.date().isoformat() for d in monthly.due_dates(span)] == [
        "2026-02-28", "2026-03-31", "2026-04-30", "2026-05-31",
    ]


async def test_no_dues_past_expiry():
    span = _span(datetime(2026, 1, 10, tzinfo=timezone.utc),
                 datetime(2026, 2, 5, tzinfo=timezone.utc))
    assert monthly.due_dates(span) == []


# --- helpers ---------------------------------------------------------------

def _day(offset: int) -> str:
    return (datetime.now(enrol.IST).date() + timedelta(days=offset)).isoformat()


async def _login(client) -> dict:
    await User(username=STUDENT, password_hash=hash_password("Student@123"),
               role=Role.student, student_id=STUDENT).insert()
    r = await client.post("/api/v1/auth/login",
                          json={"username": STUDENT, "password": "Student@123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


async def _subscribe(client, plan: str = "Silver", **kw) -> Subscription:
    await client.get("/api/v1/payments/plans")  # seeds PlanConfig
    now = datetime.now(timezone.utc)
    sub = Subscription(student_id=STUDENT, plan=plan, started_at=now - timedelta(days=90),
                       expires_at=now + timedelta(days=300), is_active=True, **kw)
    await sub.insert()
    return sub


async def _course(offsets: list[int], seated: list[int]) -> tuple[str, list[Batch]]:
    """A weekly course with one sitting per offset (days from today); the
    student holds a seat on the sittings whose offsets are in `seated`."""
    series = BatchSeries(title="Evening Speaking", frequency="weekly", start_date="", end_date="")
    await series.insert()
    rows = []
    for off in offsets:
        b = Batch(series_id=str(series.id), teacher_id="T1", title="Evening Speaking",
                  date=_day(off), student_ids=[STUDENT] if off in seated else [])
        await b.insert()
        rows.append(b)
    return str(series.id), rows


async def _paid_fees(n: int, plan: str = "Silver") -> None:
    for i in range(n):
        await Payment(student_id=STUDENT, kind="monthly", plan=plan, amount=34900,
                      due_month=f"2026-{i + 1:02d}", status=PaymentStatus.paid).insert()


async def _due(client, h) -> dict | None:
    return (await client.get("/api/v1/payments/monthly-due", headers=h)).json()["data"]


# --- the ledger --------------------------------------------------------------

async def test_the_reported_case_two_courses_on_one_fee(client):
    """One fee paid, eight classes taken: the fee for classes 5-8 is owed, due
    on class 5 — overdue, because that class has already happened."""
    h = await _login(client)
    await _subscribe(client)
    await _paid_fees(1)
    weeks = [-49, -42, -35, -28, -21, -14, -7, 7]
    await _course(weeks, seated=weeks)

    due = await _due(client, h)
    assert due["reason"] == "unpaid"
    assert due["due_date"][:10] == _day(-21)
    assert due["overdue"] is True and due["reminder_active"] is True
    assert (due["classes_taken"], due["classes_paid"]) == (8, 4)
    cfg = await PlanConfig.find_one(PlanConfig.plan == "Silver")
    assert due["amount"] == cfg.monthly_fee


async def test_attendance_approval_has_no_say_in_what_is_owed(client):
    """The old rule waited on admin approving attendance. A seat is a seat."""
    h = await _login(client)
    await _subscribe(client)
    _, rows = await _course([-14, -7], seated=[-14, -7])
    await Attendance(batch_id=str(rows[0].id), date=_day(-14), present_ids=[STUDENT],
                     status="pending").insert()
    assert (await _due(client, h))["reason"] == "unpaid"


async def test_tribe_has_no_monthly_fee(client):
    h = await _login(client)
    await _subscribe(client, "Tribe")
    await _course([-7], seated=[-7])
    assert await _due(client, h) is None


async def test_a_member_holding_no_seat_owes_nothing(client):
    h = await _login(client)
    await _subscribe(client)
    await _course([-7, 7], seated=[])
    assert await _due(client, h) is None


async def test_a_class_called_off_or_not_held_uses_nothing(client):
    """Archived *before* its date = cancelled; archived after = it ran (a
    course deleted once over). A class the teacher reported not held is free."""
    h = await _login(client)
    await _subscribe(client)
    await _paid_fees(1)
    _, rows = await _course([-35, -28, -21, -14, -7], seated=[-35, -28, -21, -14, -7])
    # Ran, then the course was deleted: still counts.
    rows[0].is_archived, rows[0].archived_at = True, datetime.now(timezone.utc)
    await rows[0].save()
    # Called off ahead of time: does not.
    rows[1].is_archived = True
    rows[1].archived_at = datetime.now(timezone.utc) - timedelta(days=40)
    await rows[1].save()
    # Teacher reported it did not happen: does not.
    await Attendance(batch_id=str(rows[2].id), date=_day(-21), class_held=False).insert()

    led = await monthly.ledger(STUDENT)
    assert led["taken"] == [_day(-35), _day(-14), _day(-7)]
    assert led["available"] == 1
    assert await _due(client, h) is None


async def test_paid_up_and_still_seated_is_reminded_before_the_next_cycle(client):
    """Four classes paid, four seats, more sittings on the course: the next
    fee falls due on the first class the seats do not cover."""
    h = await _login(client)
    await _subscribe(client)
    await _paid_fees(1)
    await _course([-14, -7, 1, 2, 9], seated=[-14, -7, 1, 2])

    due = await _due(client, h)
    assert due["reason"] == "next_cycle"
    assert due["due_date"][:10] == _day(9)
    assert due["overdue"] is False and due["reminder_active"] is False

    # Further out than REMINDER_DAYS it does not nag; inside it, it does.
    await Batch.find(Batch.date == _day(9)).update({"$set": {"date": _day(3)}})
    assert (await _due(client, h))["reminder_active"] is True


async def test_a_skipped_month_is_never_billed(client):
    """Paid up, and the last seat is in the past: they lapsed. Nothing is owed
    until they take a class again."""
    h = await _login(client)
    await _subscribe(client)
    await _paid_fees(1)
    await _course([-28, -21, -14, -7, 7], seated=[-28, -21, -14, -7])
    assert await _due(client, h) is None


async def test_first_month_bought_at_checkout_counts_as_a_fee(client):
    h = await _login(client)
    await _subscribe(client, first_month_included=True)
    await _course([-14, -7, 7, 14], seated=[-14, -7, 7, 14])
    assert await monthly.available_classes(STUDENT) == 0
    # Paid up; with no later sitting generated yet, the next cycle is a week on.
    due = await _due(client, h)
    assert due["reason"] == "next_cycle" and due["due_date"][:10] == _day(21)


async def test_paying_the_owed_fee_clears_it(client):
    h = await _login(client)
    await _subscribe(client)
    await _course([-35, -28, -21, -14], seated=[-35, -28, -21, -14])
    first = await _due(client, h)
    assert first["overdue"] is True

    # An abandoned checkout settles nothing.
    r = await client.post("/api/v1/payments/monthly-order", headers=h)
    assert r.status_code == 200, r.text
    assert (await _due(client, h))["due_date"] == first["due_date"]

    payment = await Payment.find_one(Payment.student_id == STUDENT, Payment.kind == "monthly")
    payment.status = PaymentStatus.paid
    await payment.save()
    assert await _due(client, h) is None


async def test_a_fee_settling_unpaid_classes_buys_no_new_seats(client):
    """Paying against classes already taken must close the gap, not seat the
    student in yet more classes nobody paid for."""
    await _subscribe(client)
    weeks = [-49, -42, -35, -28, -21, -14, -7, 7, 14, 21, 28]
    series_id, _ = await _course(weeks, seated=[-49, -42, -35, -28, -21, -14, -7, 7])

    payment = Payment(student_id=STUDENT, kind="monthly", amount=34900,
                      status=PaymentStatus.paid, plan="Silver", due_month="2026-11")
    await payment.insert()
    await pay._fulfil(payment)
    assert len([d for d in await _seats(series_id) if d > _day(0)]) == 1

    # The second fee clears the ledger; only a fee beyond that buys seats, and
    # then the course rolls forward as usual.
    for month in ("2026-12", "2027-01"):
        nxt = Payment(student_id=STUDENT, kind="monthly", amount=34900,
                      status=PaymentStatus.paid, plan="Silver", due_month=month)
        await nxt.insert()
        await pay._fulfil(nxt)
        upcoming = [d for d in await _seats(series_id) if d > _day(0)]
        assert len(upcoming) == (1 if month == "2026-12" else 4)


async def _seats(series_id: str) -> list[str]:
    return sorted(enrol.session_date(b) for b in await enrol.sessions(series_id)
                  if STUDENT in b.student_ids)


async def test_nothing_left_means_the_fee_is_paid_before_joining(client):
    """No prepaid class left: no pop-up (they owe nothing yet), but the
    monthly-order endpoint takes the fee in advance so they can join."""
    h = await _login(client)
    await _subscribe(client)
    assert await _due(client, h) is None
    owed = await monthly.payable(STUDENT)
    assert owed["reason"] == "prepay" and owed["overdue"] is False

    r = await client.post("/api/v1/payments/monthly-order", headers=h)
    assert r.status_code == 200, r.text
    payment = await Payment.find_one(Payment.student_id == STUDENT, Payment.kind == "monthly")
    payment.status = PaymentStatus.paid
    await payment.save()
    assert await monthly.payable(STUDENT) is None
    assert await monthly.available_classes(STUDENT) == 4


async def test_reminder_is_sent_once_per_fee(client):
    from app.shared.scheduler import send_monthly_payment_reminders

    await _login(client)
    await _subscribe(client)
    await _course([-14, -7], seated=[-14, -7])
    await send_monthly_payment_reminders()
    await send_monthly_payment_reminders()
    sent = await Notification.find({"recipient": STUDENT,
                                    "title": "Monthly payment overdue"}).to_list()
    assert len(sent) == 1
    assert "2 class(es) beyond what is paid for" in sent[0].body
