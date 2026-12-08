"""Deleting a teacher archives the row and turns off the login.

Classes, attendance and pay stay. The row is kept (no 60-day purge) so those
records can still resolve the teacher's name.
"""
import pytest

from app.core.security import Role, hash_password
from app.db.models import Attendance, Batch, Remuneration, Teacher, User

pytestmark = pytest.mark.asyncio


async def _admin(client) -> dict:
    await User(username="admin@speakedge.in", email="admin@speakedge.in",
               password_hash=hash_password("Admin@12345"), role=Role.super_admin,
               full_name="Super Admin").insert()
    r = await client.post("/api/v1/auth/login",
                          json={"username": "admin@speakedge.in", "password": "Admin@12345"})
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


async def _teacher(name: str, username: str, phone: str) -> Teacher:
    t = Teacher(
        name=name, phone=phone, email=f"{username}@speakedge.in", city="Kolkata",
        qualification="MA English", cefr_level="C1", status="approved",
        certified=True, public_visible=True, username=username,
        teacher_id=f"TCH-{username[-4:].upper()}",
    )
    await t.insert()
    await User(
        username=username, email=t.email, password_hash=hash_password("Teach@12345"),
        role=Role.teacher, full_name=name, is_active=True,
    ).insert()
    return t


async def test_delete_archives_teacher_and_leaves_classes(client):
    ah = await _admin(client)
    gone = await _teacher("Rahul Sen", "rahul", "9998887771")
    kept = await _teacher("Mina Das", "mina", "9998887772")
    batch = Batch(teacher_id=str(gone.id), title="Evening Speaking",
                  class_dates=["2026-12-01"], student_ids=["SPK-1"], teacher_cost_paise=50000)
    await batch.insert()
    att = Attendance(batch_id=str(batch.id), teacher_id=str(gone.id),
                     date="2026-12-01", present_ids=["SPK-1"], status="approved", approved=True)
    await att.insert()
    pay = Remuneration(teacher_id=str(gone.id), period="2026-12-01",
                       attendance_id=str(att.id), amount=50000, status="pending")
    await pay.insert()

    r = await client.delete(f"/api/v1/teacher/{gone.id}", headers=ah)
    assert r.status_code == 200, r.text

    gone = await Teacher.get(gone.id)
    assert gone.is_archived is True
    assert gone.auto_delete_at is None
    assert gone.public_visible is False
    user = await User.find_one(User.username == "rahul")
    assert user.is_active is False

    batch = await Batch.get(batch.id)
    assert batch.is_archived is False
    assert batch.teacher_id == str(gone.id)
    assert batch.student_ids == ["SPK-1"]
    att = await Attendance.get(att.id)
    assert att.is_archived is False and att.status == "approved"
    pay = await Remuneration.get(pay.id)
    assert pay.is_archived is False and pay.amount == 50000

    kept = await Teacher.get(kept.id)
    assert kept.is_archived is False
    mina = await User.find_one(User.username == "mina")
    assert mina.is_active is True

    listed = (await client.get("/api/v1/teacher/applications", headers=ah)).json()["data"]["items"]
    assert [row["name"] for row in listed] == ["Mina Das"]
    directory = (await client.get("/api/v1/teacher/directory")).json()["data"]
    assert [row["name"] for row in directory] == ["Mina Das"]

    profile = (await client.get(f"/api/v1/teacher/{gone.id}/profile", headers=ah)).json()["data"]
    assert profile["teacher"]["name"] == "Rahul Sen"
    assert profile["batches"][0]["title"] == "Evening Speaking"
    assert profile["payments"][0]["amount"] == 50000

    login = await client.post("/api/v1/auth/login",
                              json={"username": "rahul", "password": "Teach@12345"})
    assert login.status_code == 401
    overview = (await client.get("/api/v1/admin/overview", headers=ah)).json()["data"]
    assert overview["teachers"] == 1

    again = await client.delete(f"/api/v1/teacher/{gone.id}", headers=ah)
    assert again.status_code == 404
