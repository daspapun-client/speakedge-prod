"""Can a teacher actually reach the classes assigned to them?

The teacher dashboard finds its record by ``Teacher.username == <login>``. A
record whose link names no login, an inactive login, or a non-teacher login is
invisible to everybody: its classes never show, so no meeting link is ever set
and the students cannot enter. (Reported: a one-letter typo left 288 classes on
such a record while the teacher signed in to an empty duplicate.)
"""
from app.core.security import Role
from app.db.models import Batch, Teacher, User
from app.shared.batch_enrolment import is_current


async def login_problem(t: Teacher) -> str | None:
    """Why this teacher cannot sign in to their classes, or None if they can."""
    if t.is_archived:
        return f"{t.name} has been deleted"
    if not t.username:
        return f"{t.name} has no login linked"
    u = await User.find_one(User.username == t.username)
    if not u or u.role != Role.teacher:
        return f"{t.name}'s login '{t.username}' does not exist"
    if not u.is_active:
        return f"{t.name}'s login '{t.username}' is blocked or not yet approved"
    return None


async def unreachable_teachers() -> list[tuple[Teacher, str, int]]:
    """(teacher, problem, upcoming classes) for every teacher who has classes
    still to come but no working login — the state that must never sit unseen."""
    out = []
    for t in await Teacher.find(Teacher.is_archived == False).to_list():  # noqa: E712
        problem = await login_problem(t)
        if not problem:
            continue
        rows = await Batch.find(Batch.teacher_id == str(t.id),
                                Batch.is_archived == False).to_list()  # noqa: E712
        upcoming = sum(1 for b in rows if is_current(b))
        if upcoming:
            out.append((t, problem, upcoming))
    return out
