"""R1-B (ALGO-76) 3.1: the teacher's «live» board asks auth-service a FIXED number of questions and shows exactly the cards it showed before.

Before: one ``GET /org/groups/{id}`` (the whole roster of the group) per distinct group of the 100 newest open exams of the centre, then a
``lesson-access`` for every foreign one; the 100-limit was taken BEFORE the rights filter.  After: the teacher's scope (his groups + his
substitute lessons, two calls) is a condition of the SQL query, the limit counts only his exams, a failing scope query is a 503 and not a
shorter board.  Each test names what it kills.  The auth-service here is a table-driven fake (httpx.MockTransport) that answers like the real
one: the list of the groups the user teaches (archived ones too), the group page (403 for a non-teacher), ``lesson-access`` and ``lesson-scope``
(BOTH from the ONE function ``lesson_access_rule``: the real rule of auth-service, window = max(7, the centre's window) days, no upper bound, cancelled
assignments out, archived groups in) and the older, narrower ``substitutions/mine`` (past_days, cancelled / archived out, not beyond +30 days).
No real clock: the fake auth holds its own «today» (``TODAY``) and the lessons are dated from it.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta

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
TODAY = date(2026, 11, 10)   # the day of the FAKE auth-service (never the machine's date)
LESSON_DATE = "2026-11-03"   # 7 days before TODAY


def ldate(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()
BASE = datetime(2026, 11, 3, 9, 0, 0)  # a fixed instant for ``updated_at``: the order of the board never depends on today


class FakeAuth:
    """The auth-service as the exam board sees it.  ``groups`` {id: (teacher_id, archived)};
    ``substitutions`` [(user, group, lesson, days_ago[, cancelled])]; ``centre_window`` the centre's window (1/3/7/14/30 days)."""

    def __init__(self):
        self.groups: dict[str, tuple] = {}
        self.substitutions: list[tuple] = []
        self.centre_window = 7
        self.scope_supported = True   # False: an older auth-service, ``lesson-scope`` is 404
        self.seen: list[str] = []
        self.fail: set[str] = set()   # path suffixes that answer 500
        self.status: dict[str, int] = {}   # path suffix -> the status it answers (401 / 403 / 404 ...)

    @staticmethod
    def _row(item):
        user, group, lesson, days_ago, *rest = item
        return user, group, lesson, days_ago, bool(rest and rest[0])

    def lesson_access_rule(self, user, group=None):
        """The rule of auth-service ``lesson_access`` (lesson_substitutions.py 2240-2262), the ONE source of ``lesson-access`` and ``lesson-scope``:
        the actor's assignment, not cancelled, lesson_date >= today - max(7, centre window); the group is of the centre (archived ones too); no upper bound."""
        window = max(7, self.centre_window)
        return [(g, lesson, days_ago) for (u, g, lesson, days_ago, cancelled) in map(self._row, self.substitutions)
                if u == user and (group is None or g == group) and g in self.groups and not cancelled and days_ago <= window]

    def mine_rule(self, user, past_days):
        """The older, narrower ``substitutions/mine``: past_days window, cancelled and archived-group lessons out, nothing beyond +30 days."""
        return [(g, lesson, days_ago) for (u, g, lesson, days_ago, cancelled) in map(self._row, self.substitutions)
                if u == user and g in self.groups and not self.groups[g][1] and not cancelled and -30 <= days_ago <= past_days]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.seen.append(path)
        user, role = request.headers.get("x-user"), request.headers.get("x-role")
        if any(path.endswith(suffix) for suffix in self.fail):
            return httpx.Response(500)
        for suffix, code in self.status.items():
            if path.endswith(suffix):
                return httpx.Response(code)
        if path.endswith("/auth/org/groups"):
            mine = [{"id": g} for g, (teacher, _archived) in sorted(self.groups.items()) if teacher == user]
            return httpx.Response(200, json=mine)
        if path.endswith("/auth/org/substitutions/lesson-scope"):
            if not self.scope_supported:
                return httpx.Response(404)
            return httpx.Response(200, json={"lessons": [{"groupId": g, "lessonId": lesson, "lessonDate": ldate(ago)} for (g, lesson, ago) in self.lesson_access_rule(user)]})
        if path.endswith("/auth/org/substitutions/mine"):
            days = int(request.url.params.get("past_days", 0))
            return httpx.Response(200, json={"assignedToMe": [
                {"groupId": g, "lessonId": lesson, "lessonDate": ldate(ago)} for (g, lesson, ago) in self.mine_rule(user, days)
            ]})
        if path.endswith("/lesson-access"):
            group = path.split("/")[-2]
            lessons = self.lesson_access_rule(user, group)
            if not lessons:
                return httpx.Response(403, json={"detail": {"code": "NOT_LESSON_TEACHER", "message": "В этой группе у вас нет замены"}})   # as the cabinet answers
            return httpx.Response(200, json={"org_id": TEST_ORG_ID, "id": group, "substitution": True,
                                             "lessons": [{"lessonId": lesson, "lessonDate": ldate(ago)} for (_g, lesson, ago) in lessons]})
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
    L-OK 6 days ago (inside the 7-day window), L-OLD 8 days ago (outside), L-OTHER is not his."""
    world.auth.groups = {G1: (T1, False), G2: (T2, False), G3: (T1, True), G4: (T2, False), GS: (T2, False)}
    world.auth.substitutions = [(T1, GS, "L-OK", 6), (T1, GS, "L-OLD", 8)]
    db = world.session
    db.add_all([
        _exam("E_OWN", group=G1, created_by=T1),
        _exam("E_FOREIGN", group=G2, created_by=T2),
        _exam("E_ARCHIVED", group=G3, created_by=T1),
        _exam("E_REMOVED", group=G4, created_by=T1),          # T1 made it, then was taken off G4: it is T2's
        _exam("E_SUB_OK", group=GS, created_by=T2, lesson=("L-OK", ldate(6))),
        _exam("E_SUB_OLD", group=GS, created_by=T2, lesson=("L-OLD", ldate(8))),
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
#   T1 sees: his group G1 -> E_OWN; his archived group G3 -> E_ARCHIVED; the lesson L-OK he substitutes in (6 days) -> E_SUB_OK; the group-less run he authored.
#   T1 does NOT see: E_FOREIGN (T2's group), E_REMOVED (G4 is T2's now, being the author does not count for a group), E_SUB_OLD (8 days, out of the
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


# (centre window, days ago) -> is the lesson of a substitute visible?  Hand-computed by the rule of lesson-access: lesson_date >= today - max(7, window),
# no upper bound; so 0 and -40 (in 40 days) are always in; a cancelled assignment is never in; an archived group does not matter.
WINDOW_CASES = [
    (7, 6, True), (7, 7, True), (7, 10, False), (7, 15, False), (7, 31, False), (7, 0, True), (7, -40, True),
    (14, 6, True), (14, 10, True), (14, 14, True), (14, 15, False), (14, 31, False), (14, 0, True), (14, -40, True),
    (30, 6, True), (30, 10, True), (30, 15, True), (30, 30, True), (30, 31, False), (30, 0, True), (30, -40, True),
    (3, 6, True), (3, 8, False),   # a centre window below 7 days never narrows the substitute: max(7, 3)
]


@pytest.mark.parametrize("window,days_ago,visible", WINDOW_CASES, ids=[f"w{w}/{d}d" for w, d, _v in WINDOW_CASES])
def test_the_substitute_card_follows_the_rule_of_lesson_access_not_a_second_one(world, window, days_ago, visible):
    """Kills a scope narrower (7 days of ``mine``, the 14-day centre loses the 10-day lesson) or wider than ``lesson-access``: the card is there iff the
    hand-computed rule says so AND iff the previous check (lesson-access of the group) gives that lesson."""
    world.auth.centre_window = window
    world.auth.groups = {GS: (T2, False)}
    world.auth.substitutions = [(T1, GS, "L-X", days_ago)]
    world.session.add(_exam("E_WINDOW", group=GS, created_by=T2, lesson=("L-X", ldate(days_ago))))
    world.session.commit()
    world.as_(T1)
    assert world.ids() == ({"E_WINDOW"} if visible else set())


def _old_check_ids(world, user):
    """The cards the PREVIOUS check gives: for every group of an exam, ``lesson-access`` of that group and the lesson of the exam in its list."""
    actor = ExamActor(user_id=user, org_id=TEST_ORG_ID, role="teacher", auth_headers={"x-user": user, "x-role": "teacher"})
    ids = set()
    for exam in world.session.query(GeneratedExam).filter(GeneratedExam.group_id.isnot(None)).all():
        lessons = asyncio.run(core_auth.substitute_lessons(actor, exam.group_id))
        if lessons and (exam.scheduled_lesson_id, exam.scheduled_lesson_date) in lessons:
            ids.add(exam.id)
    return ids


@pytest.mark.parametrize("window", [7, 14, 30])
def test_the_substitute_cards_equal_the_set_of_the_previous_lesson_access_check(world, window):
    """Kills any difference between the board and the old per-group ``lesson-access``: all lessons of the table at once, one group each, plus a cancelled
    assignment and an archived group, in a centre of the given window."""
    world.auth.centre_window = window
    days = [6, 10, 15, 31, 0, -40]
    groups = {f"cccccccc-0000-0000-0000-{i:012d}": (T2, False) for i in range(len(days))}
    ids = list(groups)
    archived, cancelled = "cccccccc-0000-0000-0000-000000000090", "cccccccc-0000-0000-0000-000000000091"
    world.auth.groups = {**groups, archived: (T2, True), cancelled: (T2, False)}
    world.auth.substitutions = [(T1, g, "L-X", d) for g, d in zip(ids, days)] + [(T1, archived, "L-X", 3), (T1, cancelled, "L-X", 3, True)]
    world.session.add_all([_exam(f"E_{g[-2:]}", group=g, created_by=T2, lesson=("L-X", ldate(d))) for g, d in zip(ids, days)])
    world.session.add_all([_exam("E_ARCH", group=archived, created_by=T2, lesson=("L-X", ldate(3))),
                           _exam("E_CANC", group=cancelled, created_by=T2, lesson=("L-X", ldate(3)))])
    world.session.commit()
    world.as_(T1)
    shown = world.ids()
    assert shown == _old_check_ids(world, T1)
    expected = {f"E_{g[-2:]}" for g, d in zip(ids, days) if d <= max(7, window)} | {"E_ARCH"}
    assert shown == expected          # hand-computed: the cancelled assignment is out, the archived group's lesson is in


def test_an_auth_service_without_lesson_scope_falls_back_to_mine_and_logs_once_a_minute(world, caplog, monkeypatch):
    """Kills a board that is a 503 during the roll-out (old auth answers 404 on ``lesson-scope``), and a log line per request."""
    _centre(world)
    monkeypatch.setattr(core_auth, "_last_scope_fallback_log", None)
    world.auth.scope_supported = False
    world.as_(T1)
    with caplog.at_level(logging.INFO, logger=core_auth.log.name):
        assert "E_SUB_OK" in world.ids() and "E_SUB_OLD" not in world.ids()
        assert world.ids()
    assert any(path.endswith("/substitutions/mine") for path in world.auth.seen)
    lines = [r for r in caplog.records if r.name == core_auth.log.name and "lesson-scope" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.WARNING


@pytest.mark.parametrize("broken", ["/auth/org/groups", "/auth/org/substitutions/lesson-scope", "/auth/org/substitutions/mine"])
@pytest.mark.parametrize("code", [401, 403])
def test_auth_refusing_the_scope_query_is_the_same_status_for_the_client(world, broken, code):
    """Kills «a teacher taken off the centre sees an endless 503 'busy'»: 401 / 403 of auth on the scope question go to the client as they are."""
    _centre(world)
    world.as_(T1)
    world.auth.scope_supported = broken != "/auth/org/substitutions/mine"   # ``mine`` is asked only when ``lesson-scope`` is 404
    world.auth.status = {broken: code} if broken != "/auth/org/substitutions/mine" else {broken: code, "/auth/org/substitutions/lesson-scope": 404}
    response = world.board()
    assert response.status_code == code, response.text
    world.auth.status = {}
    world.auth.scope_supported = True
    assert "E_SUB_OK" in world.ids()                       # the same request, auth healthy again: the full board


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


@pytest.mark.parametrize("broken", ["/auth/org/substitutions/lesson-scope", "/auth/org/groups"])
def test_a_failing_scope_query_is_a_503_with_retry_after_not_a_shorter_board(world, broken):
    """Kills «the failed substitute list is simply empty» (the library's best effort) on the board: a substitute would see his card vanish."""
    _centre(world)
    world.as_(T1)
    world.auth.fail = {broken}
    response = world.board()
    assert response.status_code == 503, response.text
    assert response.headers.get("retry-after") == "2"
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


def test_without_lesson_scope_a_failing_mine_is_still_a_503(world):
    """Kills a fallback that swallows its own failure into a shorter board."""
    _centre(world)
    world.as_(T1)
    world.auth.scope_supported = False
    world.auth.fail = {"/auth/org/substitutions/mine"}
    response = world.board()
    assert response.status_code == 503 and response.headers.get("retry-after") == "2"
