"""R1-B (ALGO-76) 3.1: the teacher's «live» board asks auth-service a FIXED number of questions and shows exactly the cards it showed before.

Before: one ``GET /org/groups/{id}`` (the whole roster of the group) per distinct group of the 100 newest open exams of the centre, then a
``lesson-access`` for every foreign one; the 100-limit was taken BEFORE the rights filter.  After: the teacher's scope (his groups + his
substitute lessons, two calls) is a condition of the SQL query, the limit counts only his exams, a failing scope query is a 503 and not a
shorter board.  Each test names what it kills.  The auth-service here is a table-driven fake (httpx.MockTransport) that answers like the real
one: the list of the groups the user teaches (archived ones too), the group page (403 for a non-teacher), ``lesson-access`` and
``substitutions/mine`` with the same 7-day window.  No real clock: the window is measured in hours the fake auth holds itself.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src import main as main_module
from src.core import auth as core_auth
from src.core.auth import ExamActor, require_exam_staff, require_heavy_staff
from src.core.database import get_db
from src.models.exam_models import ExamSession, GeneratedExam
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.time_limit(120)

API = "/api/v1"
T1, T2, T3, ADMIN = "USR_T1", "USR_T2", "USR_T3", "USR_ADMIN"
G1, G2, G3, G4, GS, G5 = (f"aaaaaaaa-0000-0000-0000-{i:012d}" for i in range(1, 7))
LESSON_DATE = "2026-11-03"
BASE = datetime(2026, 11, 3, 9, 0, 0)  # a fixed instant for ``updated_at``: the order of the board never depends on today


class FakeAuth:
    """The auth-service as the exam board sees it.  ``groups`` {id: (teacher_id, archived)}; ``substitutions`` [(user, group, lesson, hours_ago)]."""

    def __init__(self):
        self.groups: dict[str, tuple] = {}
        self.substitutions: list[tuple] = []
        self.seen: list[str] = []
        self.fail: set[str] = set()  # path suffixes that answer 500

    def _window(self, user, group=None, hours=168):
        return [(g, lesson) for (u, g, lesson, ago) in self.substitutions if u == user and (group is None or g == group) and ago <= hours]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.seen.append(path)
        user, role = request.headers.get("x-user"), request.headers.get("x-role")
        if any(path.endswith(suffix) for suffix in self.fail):
            return httpx.Response(500)
        if path.endswith("/auth/org/groups"):
            mine = [{"id": g} for g, (teacher, _archived) in sorted(self.groups.items()) if teacher == user]
            return httpx.Response(200, json=mine)
        if path.endswith("/auth/org/substitutions/mine"):
            hours = int(request.url.params.get("past_days", 0)) * 24
            return httpx.Response(200, json={"assignedToMe": [
                {"groupId": g, "lessonId": lesson, "lessonDate": LESSON_DATE} for (g, lesson) in self._window(user, None, hours)
            ]})
        if path.endswith("/lesson-access"):
            group = path.split("/")[-2]
            lessons = self._window(user, group)
            if not lessons:
                return httpx.Response(403)
            return httpx.Response(200, json={"org_id": TEST_ORG_ID, "id": group, "substitution": True,
                                             "lessons": [{"lessonId": lesson, "lessonDate": LESSON_DATE} for (_g, lesson) in lessons]})
        group = path.rsplit("/", 1)[-1]
        if group not in self.groups:
            return httpx.Response(404)
        teacher, _archived = self.groups[group]
        if role == "teacher" and teacher != user:
            return httpx.Response(403)
        return httpx.Response(200, json={"id": group, "org_id": TEST_ORG_ID, "teacher_id": teacher, "name": "Группа", "class_level": 8})


@pytest.fixture
def world(db, monkeypatch):
    """The fake auth, a test client with the dependencies of the staff routes replaced by the CURRENT actor (``world.as_(user, role)``)."""
    from src.main import app

    fake = FakeAuth()
    real = httpx.AsyncClient
    monkeypatch.setattr(core_auth.httpx, "AsyncClient", lambda *a, **k: real(*a, transport=httpx.MockTransport(fake.handler), **k))
    current: dict = {}

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[require_exam_staff] = lambda: current["actor"]
    app.dependency_overrides[require_heavy_staff] = lambda: current["actor"]

    with TestClient(app, raise_server_exceptions=True) as client:
        class World:
            auth = fake
            http = client
            session = db

            @staticmethod
            def as_(user, role="teacher"):
                current["actor"] = ExamActor(user_id=user, org_id=TEST_ORG_ID, role=role, auth_headers={"x-user": user, "x-role": role})

            @staticmethod
            def board():
                return client.get(f"{API}/exams/live-summary")

            @staticmethod
            def ids():
                response = client.get(f"{API}/exams/live-summary")
                assert response.status_code == 200, response.text
                return {card["exam_id"] for card in response.json()}

        yield World
    app.dependency_overrides.clear()


def _exam(exam_id, *, group, created_by, lesson=("L-1", LESSON_DATE), status="lobby", minutes=0) -> GeneratedExam:
    return GeneratedExam(
        id=exam_id, title=exam_id, variants=[], settings={}, org_id=TEST_ORG_ID, created_by=created_by, group_id=group,
        group_name="Группа" if group else None, status=status, variants_count=1, tasks_per_variant=1, total_time_minutes=45,
        created_at=BASE, updated_at=BASE + timedelta(minutes=minutes),
        scheduled_lesson_id=lesson[0] if lesson else None, scheduled_lesson_date=lesson[1] if lesson else None,
    )


def _centre(world):
    """The hand-made centre.  T1 teaches G1 and G3 (archived); G4 was T1's and is T2's now; T2 teaches G2, G4, GS; T1 substitutes in GS: lesson
    L-OK 6 days 23 h ago (167 h, inside the 7-day window), L-OLD 7 days 1 h ago (169 h, outside), L-OTHER is not his."""
    world.auth.groups = {G1: (T1, False), G2: (T2, False), G3: (T1, True), G4: (T2, False), GS: (T2, False)}
    world.auth.substitutions = [(T1, GS, "L-OK", 167), (T1, GS, "L-OLD", 169)]
    db = world.session
    db.add_all([
        _exam("E_OWN", group=G1, created_by=T1),
        _exam("E_FOREIGN", group=G2, created_by=T2),
        _exam("E_ARCHIVED", group=G3, created_by=T1),
        _exam("E_REMOVED", group=G4, created_by=T1),          # T1 made it, then was taken off G4: it is T2's
        _exam("E_SUB_OK", group=GS, created_by=T2, lesson=("L-OK", LESSON_DATE)),
        _exam("E_SUB_OLD", group=GS, created_by=T2, lesson=("L-OLD", LESSON_DATE)),
        _exam("E_SUB_OTHER", group=GS, created_by=T2, lesson=("L-OTHER", LESSON_DATE)),
        _exam("E_NOGROUP_T1", group=None, created_by=T1, lesson=None, status="active", minutes=1),   # a historic run with a work, no group: its author's
    ])
    db.flush()
    db.add(ExamSession(id="SES_NOGROUP", exam_id="E_NOGROUP_T1", student_name="w", variant_number=1, answers={}, max_score=10, status="in_progress",
                       session_token="tok-nogroup"))
    db.flush()
    exam = db.get(GeneratedExam, "E_NOGROUP_T1")
    exam.settings = {"started_at": datetime.utcnow().isoformat()}  # started a moment ago: not expired
    db.commit()


# Hand-computed (the rule of ``require_exam_access`` per exam, the same before and after the change):
#   T1 sees: his group G1 -> E_OWN; his archived group G3 -> E_ARCHIVED; the lesson L-OK he substitutes in (167 h) -> E_SUB_OK; the group-less run he authored.
#   T1 does NOT see: E_FOREIGN (T2's group), E_REMOVED (G4 is T2's now, being the author does not count for a group), E_SUB_OLD (169 h, out of the
#   window), E_SUB_OTHER (not his lesson).
#   T2 sees every exam of G2, G4, GS: E_FOREIGN, E_REMOVED, E_SUB_OK, E_SUB_OLD, E_SUB_OTHER; not the group-less run of T1.
#   The administrator sees all 8.
ROLES = [
    (T1, "teacher", {"E_OWN", "E_ARCHIVED", "E_SUB_OK", "E_NOGROUP_T1"}),
    (T2, "teacher", {"E_FOREIGN", "E_REMOVED", "E_SUB_OK", "E_SUB_OLD", "E_SUB_OTHER"}),
    (T3, "teacher", set()),
    (ADMIN, "admin", {"E_OWN", "E_FOREIGN", "E_ARCHIVED", "E_REMOVED", "E_SUB_OK", "E_SUB_OLD", "E_SUB_OTHER", "E_NOGROUP_T1"}),
]


@pytest.mark.parametrize("user,role,expected", ROLES, ids=["own+substitute+archived+no-group", "other teacher", "teacher without anything", "administrator"])
def test_the_cards_of_every_role_are_exactly_what_they_were(world, user, role, expected):
    """Kills a scope that shows more or less than ``require_exam_access`` did: foreign, removed-from-group, archived, window, group-less author."""
    _centre(world)
    world.as_(user, role)
    assert world.ids() == expected


def test_a_centre_without_teachers_shows_nothing_to_a_teacher_and_all_to_the_administrator(world):
    """Kills a scope that treats «a group nobody teaches» as everybody's."""
    world.auth.groups = {G5: (None, False)}
    world.session.add(_exam("E_NOBODY", group=G5, created_by=T2))
    world.session.commit()
    world.as_(T3)
    assert world.ids() == set()
    world.as_(ADMIN, "admin")
    assert world.ids() == {"E_NOBODY"}


@pytest.mark.parametrize("hours,visible", [(167, True), (168, True), (169, False)], ids=["6d23h", "7d exactly", "7d1h"])
def test_the_substitute_window_is_seven_days(world, hours, visible):
    """Kills a window shorter / longer than the 7 days auth-service's ``lesson-access`` gives a substitute (6 d 23 h in, 7 d 1 h out)."""
    world.auth.groups = {GS: (T2, False)}
    world.auth.substitutions = [(T1, GS, "L-X", hours)]
    world.session.add(_exam("E_WINDOW", group=GS, created_by=T2, lesson=("L-X", LESSON_DATE)))
    world.session.commit()
    world.as_(T1)
    assert world.ids() == ({"E_WINDOW"} if visible else set())


@pytest.mark.parametrize("groups", [1, 10, 50])
def test_the_board_costs_auth_service_at_most_three_calls_whatever_the_number_of_groups(world, groups):
    """Kills a lookup per group: 50 groups with an open exam each used to be 50 group pages (whole rosters) + a lesson-access for each foreign one."""
    ids = [f"bbbbbbbb-0000-0000-0000-{i:012d}" for i in range(groups)]
    world.auth.groups = {g: (T1 if i == 0 else T2, False) for i, g in enumerate(ids)}
    world.session.add_all([_exam(f"E_G{i:02d}", group=g, created_by=T2 if i else T1) for i, g in enumerate(ids)])
    world.session.commit()
    world.as_(T1)
    world.auth.seen.clear()
    assert world.ids() == {"E_G00"}
    assert len(world.auth.seen) <= 3, world.auth.seen
    assert not any(path.rsplit("/", 1)[-1] in ids for path in world.auth.seen)   # no «whole group» page from the board


@pytest.mark.parametrize("broken", ["/auth/org/substitutions/mine", "/auth/org/groups"])
def test_a_failing_scope_query_is_a_503_with_retry_after_not_a_shorter_board(world, broken):
    """Kills «the failed substitute list is simply empty» (the library's best effort) on the board: a substitute would see his card vanish."""
    _centre(world)
    world.as_(T1)
    world.auth.fail = {broken}
    response = world.board()
    assert response.status_code == 503, response.text
    assert response.headers.get("retry-after")
    world.auth.fail = set()
    assert "E_SUB_OK" in world.ids()                       # the same request, auth healthy again: the full board


def test_more_than_100_open_exams_in_the_centre_the_teacher_still_sees_his_own(world):
    """Kills «the 100 newest of the centre, then the rights»: 120 newer open exams of T2 hide the 5 older ones of T1.  The limit of 100 stays, after the rights."""
    world.auth.groups = {G1: (T1, False), G2: (T2, False)}
    rows = [_exam(f"E_T2_{i:03d}", group=G2, created_by=T2, minutes=100 + i) for i in range(120)]
    rows += [_exam(f"E_T1_{i}", group=G1, created_by=T1, minutes=i) for i in range(5)]
    world.session.add_all(rows)
    world.session.commit()
    world.as_(T1)
    assert world.ids() == {f"E_T1_{i}" for i in range(5)}
    world.as_(T2)
    assert len(world.ids()) == 100                                              # the limit counts his own exams only


def _expired(exam_id, group, created_by):
    exam = _exam(exam_id, group=group, created_by=created_by, status="active")
    exam.settings = {"started_at": (datetime.utcnow() - timedelta(minutes=90)).isoformat()}   # 90 minutes into a 45-minute exam
    return exam


def test_a_view_closes_only_the_exams_in_the_viewers_scope(world):
    """Kills a board that closes (writes) the exams of other teachers while it only looks at them."""
    world.auth.groups = {G1: (T1, False), G2: (T2, False)}
    world.session.add_all([_expired("E_MINE_EXPIRED", G1, T1), _expired("E_THEIRS_EXPIRED", G2, T2)])
    world.session.commit()
    world.as_(T1)
    assert world.board().status_code == 200
    world.session.expire_all()
    assert world.session.get(GeneratedExam, "E_MINE_EXPIRED").status == "closed"
    assert world.session.get(GeneratedExam, "E_THEIRS_EXPIRED").status == "active"


def test_the_background_loop_closes_an_expired_exam_nobody_looks_at(world, monkeypatch):
    """The foreign exams are no longer closed by a stranger's view: the sweep of ``main`` closes them with nobody on the board."""
    world.auth.groups = {G2: (T2, False)}
    world.session.add(_expired("E_UNSEEN", G2, T2))
    world.session.commit()
    sweep_db = sessionmaker(bind=world.session.get_bind(), autoflush=False, autocommit=False, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(main_module, "SessionLocal", sweep_db)
    assert world.session.get(GeneratedExam, "E_UNSEEN").status == "active"
    main_module._close_expired_exams_once()
    world.session.expire_all()
    assert world.session.get(GeneratedExam, "E_UNSEEN").status == "closed"
