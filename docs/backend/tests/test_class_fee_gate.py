"""The monthly fee and the teacher-led class it pays for.

Classes are prepaid: one monthly fee buys one cycle (payments/monthly.py). So a
join request needs a prepaid class still unspent — otherwise it is refused
before it reaches admin, and the card offers the fee instead. The admin queue
shows each requester's standing, and a checkout nobody completed no longer sits
in the payments list looking like a payment.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.db.models import Batch, Payment, PaymentStatus, Subscription
from app.shared import batch_enrolment as enrol
from tests.test_weekly_batch_enrolment import (
    STUDENT,
    _admin_headers,
    _student_headers,
    _weekly_course,
)

pytestmark = pytest.mark.asyncio


async def _gold(client) -> None:
    await client.get("/api/v1/payments/plans")  # seeds PlanConfig (Gold has a monthly fee)


async def _fee(status=PaymentStatus.paid, order="order_test_paid") -> Payment:
    p = Payment(student_id=STUDENT, kind="monthly", plan="Gold", amount=29900,
                due_month="2026-11", razorpay_order_id=order, status=status)
    await p.insert()
    return p


async def _past_seats(n: int) -> None:
    """Seat the student on n classes that already happened, on another course."""
    today = datetime.now(enrol.IST).date()
    for i in range(1, n + 1):
        await Batch(teacher_id="T1", title="Old course",
                    date=(today - timedelta(weeks=i)).isoformat(),
                    student_ids=[STUDENT]).insert()


async def test_no_prepaid_class_left_blocks_a_join_until_the_fee_is_paid(client):
    student = await _student_headers(client)
    _, batch_ids = await _weekly_course()
    await _gold(client)

    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/request-join", headers=student)
    assert r.status_code == 403, r.text
    assert "monthly fee" in r.json()["message"]
    assert not (await Batch.get(batch_ids[0])).pending_ids  # nothing reached admin

    data = (await client.get("/api/v1/teacher/browse-batches", headers=student)).json()["data"]
    assert data["fee_due"]["reason"] == "prepay"
    assert data["can_join"] is False

    # A checkout that was opened and abandoned settles nothing…
    pay = await _fee(status=PaymentStatus.created, order="order_test_abandoned")
    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/request-join", headers=student)
    assert r.status_code == 403

    # …and once the fee is really paid the same request goes through.
    pay.status = PaymentStatus.paid
    await pay.save()
    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/request-join", headers=student)
    assert r.status_code == 200, r.text


async def test_classes_taken_unpaid_block_with_the_overdue_date(client):
    student = await _student_headers(client)
    _, batch_ids = await _weekly_course()
    await _gold(client)
    await _fee()
    await _past_seats(5)  # one class beyond the four paid for

    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/request-join", headers=student)
    assert r.status_code == 403
    assert "was due on" in r.json()["message"]


async def test_a_first_month_bought_at_checkout_lets_them_join(client):
    student = await _student_headers(client)
    _, batch_ids = await _weekly_course()
    await _gold(client)
    await Subscription.find(Subscription.student_id == STUDENT).update(
        {"$set": {"first_month_included": True}})
    r = await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/request-join", headers=student)
    assert r.status_code == 200, r.text


async def test_admin_sees_the_fee_on_the_join_request(client):
    admin = await _admin_headers(client)
    student = await _student_headers(client)
    series_id, batch_ids = await _weekly_course()
    await _gold(client)
    await _fee()
    await client.post(f"/api/v1/teacher/batches/{batch_ids[0]}/request-join", headers=student)
    # Classes taken elsewhere eat the prepaid ones while the request waits.
    await _past_seats(5)

    rows = (await client.get("/api/v1/teacher/admin/batches", headers=admin)).json()["data"]
    course = [r for r in rows if r["series_id"] == series_id][0]
    fee = [p for p in course["pending"] if p["student_id"] == STUDENT][0]["fee_due"]
    assert fee["overdue"] is True and fee["amount"] > 0 and fee["due_date"]

    profile = (await client.get(f"/api/v1/teacher/admin/batches/{batch_ids[0]}/profile",
                                headers=admin)).json()["data"]
    assert profile["pending"][0]["fee_due"]["overdue"] is True


async def test_abandoned_checkouts_stay_out_of_the_default_payments_list(client):
    admin = await _admin_headers(client)
    await Payment(student_id=STUDENT, kind="monthly", plan="Gold", amount=100000,
                  razorpay_order_id="order_test_abandoned").insert()
    await Payment(student_id=STUDENT, kind="monthly", plan="Gold", amount=100000,
                  razorpay_order_id="order_test_paid", status=PaymentStatus.paid).insert()

    listed = (await client.get("/api/v1/payments/admin/all", headers=admin)).json()["data"]
    assert [p["razorpay_order_id"] for p in listed["items"]] == ["order_test_paid"]
    asked = (await client.get("/api/v1/payments/admin/all?status=created",
                              headers=admin)).json()["data"]
    assert [p["razorpay_order_id"] for p in asked["items"]] == ["order_test_abandoned"]
