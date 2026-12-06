"""Every teacher-led seat stands on a paid class.

Reported 2026-12-06: a student paid one monthly fee and was approved for two
courses. The ledger now says what is owed (tests/test_monthly_due.py); this
covers the rest of the fix — no write path can seat a student beyond what they
paid for, admin records an offline/waived fee instead of overriding, and the
alignment pass releases unpaid future seats left over from before (or after a
refund).
"""
from datetime import datetime, timedelta

import pytest

from app.db.models import ActivityLog, Batch, Notification, Payment, PaymentStatus, PlanConfig
from app.modules.payments import monthly
from app.shared import batch_enrolment as enrol
from app.shared.scheduler import align_unpaid_seats
from tests.test_weekly_batch_enrolment import (
    STUDENT,
    _admin_headers,
    _seats,
    _student_headers,
    _weekly_course,
)

pytestmark = pytest.mark.asyncio


async def _gold(client) -> None:
    await client.get("/api/v1/payments/plans")  # seeds PlanConfig: Gold has a monthly fee


async def _fee(status=PaymentStatus.paid) -> Payment:
    p = Payment(student_id=STUDENT, kind="monthly", plan="Gold", amount=29900,
                due_month="2026-11", status=status)
    await p.insert()
    return p


def _day(offset: int) -> str:
    return (datetime.now(enrol.IST).date() + timedelta(days=offset)).isoformat()


async def _request(client, student, batch_id) -> None:
    r = await client.post(f"/api/v1/teacher/batches/{batch_id}/request-join", headers=student)
    assert r.status_code == 200, r.text


async def test_admin_cannot_approve_a_student_with_no_paid_class(client):
    """The override that let the reported student into a second course."""
    admin = await _admin_headers(client)
    student = await _student_headers(client)
    series_id, batch_ids = await _weekly_course()
    await _gold(client)
    paid = await _fee()
    await _request(client, student, batch_ids[0])
    # The fee is refunded while the request waits.
    paid.status = PaymentStatus.refunded
    await paid.save()

    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/approve-join",
                          json={"student_id": STUDENT}, headers=admin)
    assert r.status_code == 409, r.text
    assert "Record their monthly fee" in r.json()["message"]
    assert await _seats(STUDENT, series_id) == []


async def test_approval_seats_only_the_classes_paid_for(client):
    admin = await _admin_headers(client)
    student = await _student_headers(client)
    series_id, batch_ids = await _weekly_course()
    await _gold(client)
    await _fee()
    await _request(client, student, batch_ids[0])
    # Two of the four prepaid classes get used elsewhere before admin decides.
    for off in (-14, -7):
        await Batch(teacher_id="T1", title="Old", date=_day(off), student_ids=[STUDENT]).insert()

    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/approve-join",
                          json={"student_id": STUDENT}, headers=admin)
    assert r.status_code == 200, r.text
    assert len(await _seats(STUDENT, series_id)) == 2
    assert await monthly.available_classes(STUDENT) == 0
    # The rest of the request is not left dangling in the queue.
    assert not any(STUDENT in b.pending_ids for b in await enrol.sessions(series_id))


async def test_admin_cannot_add_a_student_with_no_paid_class(client):
    admin = await _admin_headers(client)
    await _student_headers(client)
    series_id, batch_ids = await _weekly_course()
    await _gold(client)

    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/students",
                          json={"student_ids": [STUDENT]}, headers=admin)
    assert r.status_code == 409, r.text
    assert await _seats(STUDENT, series_id) == []

    # With one fee recorded, the add seats exactly the four it paid for.
    await _fee()
    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/students",
                          json={"student_ids": [STUDENT]}, headers=admin)
    assert r.status_code == 200, r.text
    assert len(await _seats(STUDENT, series_id)) == 4


async def test_admin_records_an_offline_fee_and_the_seat_rolls_on(client):
    admin = await _admin_headers(client)
    await _student_headers(client)
    series_id, _ = await _weekly_course()
    await _gold(client)
    await _fee()
    await enrol.top_up(series_id, STUDENT)
    # The four paid sittings are behind them now (moved into the past).
    rows = await enrol.sessions(series_id)
    for i, b in enumerate(rows[:4]):
        b.date = _day(-28 + i * 7)
        await b.save()

    url = f"/api/v1/payments/admin/monthly/{STUDENT}"
    # Less than the fee needs a reason.
    r = await client.post(url, json={"amount": 0, "payment_mode": "waived"}, headers=admin)
    assert r.status_code == 422, r.text

    r = await client.post(url, json={"payment_mode": "cash", "transaction_ref": "R-1"},
                          headers=admin)
    assert r.status_code == 200, r.text
    cfg = await PlanConfig.find_one(PlanConfig.plan == "Gold")
    assert r.json()["data"]["amount"] == cfg.monthly_fee  # defaults to the plan's fee
    assert len([d for d in await _seats(STUDENT, series_id) if d > _day(0)]) == 4

    r = await client.post(url, json={"amount": 0, "payment_mode": "waived",
                                     "remarks": "scholarship"}, headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["classes_available"] == 4
    assert await ActivityLog.find({"action": "payment.monthly_recorded"}).count() == 2


async def test_alignment_releases_unpaid_future_seats_and_is_idempotent(client):
    """What the deploy does to existing data: seats beyond what was paid for
    are released from the latest class back; past classes stay owed."""
    await _student_headers(client)
    series_id, _ = await _weekly_course()
    await _gold(client)
    await _fee()  # 4 classes paid
    for off in (-21, -14, -7):  # 3 already taken
        await Batch(teacher_id="T1", title="Old", date=_day(off), student_ids=[STUDENT]).insert()
    await enrol.top_up(series_id, STUDENT)  # 4 more seated, unpaid beyond the first

    assert await monthly.align_all(dry_run=True) == {STUDENT: (await _seats(STUDENT, series_id))[1:]}
    assert len(await _seats(STUDENT, series_id)) == 4  # a dry run changes nothing

    await align_unpaid_seats()
    await align_unpaid_seats()
    assert len(await _seats(STUDENT, series_id)) == 1
    assert await monthly.available_classes(STUDENT) == 0
    released = await Notification.find({"recipient": STUDENT,
                                        "title": {"$regex": "^Class seat released"}}).count()
    assert released == 1


async def test_a_refunded_fee_takes_its_future_seats_back(client):
    await _student_headers(client)
    series_id, _ = await _weekly_course()
    await _gold(client)
    paid = await _fee()
    await enrol.top_up(series_id, STUDENT)
    paid.status = PaymentStatus.refunded
    await paid.save()

    await align_unpaid_seats()
    assert await _seats(STUDENT, series_id) == []
    # …and the student is told what is owed to get back in.
    assert await monthly.payable(STUDENT) is not None


async def test_a_plan_without_a_monthly_fee_is_never_touched(client):
    await _student_headers(client)
    series_id, _ = await _weekly_course()
    # No catalogue seeded: Gold has no PlanConfig here, so no monthly fee applies.
    await enrol.top_up(series_id, STUDENT)
    await align_unpaid_seats()
    assert len(await _seats(STUDENT, series_id)) == 4
