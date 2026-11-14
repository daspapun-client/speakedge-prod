"""End-to-end orientation flow: admin schedules a self-paced session and enrols a
student; the student self-completes it, unlocking the dashboard."""
import pytest

from app.core.security import Role, create_access_token
from app.db.models import MembershipStatus, Student, Teacher


def _auth(role: Role, subject: str) -> dict:
    return {"Authorization": f"Bearer {create_access_token(subject, role.value)}"}


@pytest.mark.asyncio
async def test_orientation_self_complete(client):
    sid = "SPK-26-TEST01"
    await Student(student_id=sid, full_name="Test Learner",
                  membership_status=MembershipStatus.active).insert()

    admin = _auth(Role.admin, "admin@test")
    student = _auth(Role.student, sid)

    # Admin creates a recorded (self-paced) session and enrols the student.
    r = await client.post("/api/v1/orientation/batches", headers=admin, json={
        "title": "July Orientation", "mode": "recorded",
        "recording_url": "https://example.com/vid", "student_ids": [sid],
    })
    assert r.status_code == 200, r.text
    batch_id = r.json()["data"]["id"]

    # Enrolment linked the student to the batch.
    me = (await client.get("/api/v1/orientation/me", headers=student)).json()["data"]
    assert me["status"] == "pending"
    assert me["batch"]["id"] == batch_id
    assert me["can_self_complete"] is True
    # There is no reading walkthrough any more — only the booking and the session.
    assert "steps" not in me

    r = await client.post("/api/v1/orientation/me/complete", headers=student)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "completed"

    # Batch auto-closes once every enrolled student is done.
    detail = (await client.get(f"/api/v1/orientation/batches/{batch_id}", headers=admin)).json()["data"]
    assert detail["status"] == "completed"
    assert detail["completed_count"] == 1


@pytest.mark.asyncio
async def test_live_session_blocks_self_complete(client):
    sid = "SPK-26-TEST02"
    await Student(student_id=sid, full_name="Live Learner",
                  membership_status=MembershipStatus.active).insert()
    admin = _auth(Role.admin, "admin@test")
    student = _auth(Role.student, sid)

    r = await client.post("/api/v1/orientation/batches", headers=admin, json={
        "title": "Live Orientation", "mode": "live", "student_ids": [sid],
    })
    batch_id = r.json()["data"]["id"]

    me = (await client.get("/api/v1/orientation/me", headers=student)).json()["data"]
    assert me["can_self_complete"] is False

    # Student cannot self-complete a live session.
    r = await client.post("/api/v1/orientation/me/complete", headers=student)
    assert r.status_code == 403

    # Admin marks the student complete instead.
    r = await client.post(f"/api/v1/orientation/batches/{batch_id}/complete", headers=admin, json={"student_ids": [sid]})
    assert r.status_code == 200
    me = (await client.get("/api/v1/orientation/me", headers=student)).json()["data"]
    assert me["status"] == "completed"


@pytest.mark.asyncio
async def test_teacher_shares_join_link(client):
    """The assigned teacher publishes the meeting link themselves; the enrolled
    student reads it off their own orientation page."""
    sid = "SPK-26-TEST03"
    await Student(student_id=sid, full_name="Link Learner",
                  membership_status=MembershipStatus.active).insert()
    mine = await Teacher(name="Assigned", email="t1@test.com", phone="9000000001",
                         status="approved", username="teacher1").insert()
    other = await Teacher(name="Other", email="t2@test.com", phone="9000000002",
                          status="approved", username="teacher2").insert()

    admin = _auth(Role.admin, "admin@test")
    student = _auth(Role.student, sid)
    teacher = _auth(Role.teacher, "teacher1")

    r = await client.post("/api/v1/orientation/batches", headers=admin, json={
        "title": "Live Orientation", "mode": "live",
        "teacher_id": str(mine.id), "student_ids": [sid],
    })
    batch_id = r.json()["data"]["id"]

    # A bare link is rejected — students need a clickable URL.
    r = await client.post(f"/api/v1/orientation/teacher/batches/{batch_id}/meeting-link",
                          headers=teacher, json={"meeting_url": "meet.google.com/abc"})
    assert r.status_code == 422

    r = await client.post(f"/api/v1/orientation/teacher/batches/{batch_id}/meeting-link",
                          headers=teacher, json={"meeting_url": "https://meet.google.com/abc"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["meeting_url"] == "https://meet.google.com/abc"

    me = (await client.get("/api/v1/orientation/me", headers=student)).json()["data"]
    assert me["batch"]["meeting_url"] == "https://meet.google.com/abc"

    # Another teacher cannot touch a session that isn't theirs.
    assert other.id
    r = await client.post(f"/api/v1/orientation/teacher/batches/{batch_id}/meeting-link",
                          headers=_auth(Role.teacher, "teacher2"),
                          json={"meeting_url": "https://evil.example/abc"})
    assert r.status_code == 403

    # Clearing it removes the link.
    r = await client.post(f"/api/v1/orientation/teacher/batches/{batch_id}/meeting-link",
                          headers=teacher, json={"meeting_url": ""})
    assert r.status_code == 200
    assert r.json()["data"]["meeting_url"] is None


@pytest.mark.asyncio
async def test_teacher_sees_upcoming_first_and_is_told_of_bookings(client):
    """Regression: the teacher's list was ordered by created_at, so a weekly
    rule's eight sessions interleaved past and future dates and a fresh booking
    was buried among sessions that had already happened. Upcoming now come
    first (soonest at the top), past ones follow only while they have students,
    and the teacher is notified the moment a student books."""
    from datetime import timedelta

    from app.db.base import utcnow
    from app.db.models import Notification, OrientationBatch

    sid = "SPK-26-TEST09"
    await Student(student_id=sid, full_name="Booking Learner",
                  membership_status=MembershipStatus.active).insert()
    t = await Teacher(name="Jay", email="j@test.com", phone="9000000009",
                      status="approved", username="jay").insert()
    tid = str(t.id)
    now = utcnow()

    def live(title, delta, students=()):
        return OrientationBatch(title=title, mode="live", teacher_id=tid,
                                scheduled_at=now + delta, duration_min=60,
                                student_ids=list(students))

    # Inserted far-future first, so created_at order would be wrong.
    for b in [live("later", timedelta(days=14)), live("past-empty", timedelta(days=-3)),
              live("past-taught", timedelta(days=-10), ["SPK-OLD"]),
              live("soon", timedelta(days=1)), live("past-recent", timedelta(days=-2), ["SPK-OLD"])]:
        await b.insert()

    teacher = _auth(Role.teacher, "jay")
    rows = (await client.get("/api/v1/orientation/teacher/batches", headers=teacher)).json()["data"]
    assert [(r["title"], r["is_past"]) for r in rows] == [
        ("soon", False), ("later", False), ("past-recent", True), ("past-taught", True)]

    soon_id = rows[0]["id"]
    r = await client.post("/api/v1/orientation/me/join", headers=_auth(Role.student, sid),
                          json={"batch_id": soon_id})
    assert r.status_code == 200, r.text

    note = await Notification.find_one(Notification.recipient == "jay")
    assert note and "Booking Learner" in note.body
    rows = (await client.get("/api/v1/orientation/teacher/batches", headers=teacher)).json()["data"]
    assert rows[0]["student_count"] == 1
