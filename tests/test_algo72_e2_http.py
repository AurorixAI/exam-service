"""ALGO-72 Э2 (Г4): the substitution rules through the HTTP routes of the product, not through helper functions.

* the teacher's LIBRARY ``GET /exams``: an ordinary teacher does not get a foreign lesson exam and the cabinet is never asked ``lesson-access`` for it; a substitute gets the card of his lesson;
  a failing / unclear answer of the substitute list is a 503 with words (never a quietly shorter library) - Э2-1, Э2-2, Э2-3;
* ``GET /exams/{id}``, ``POST open-lobby``, ``POST start-live`` of a substitute with an unreachable cabinet: 503 with words - Э2-6;
* А13 on the real app: a request with only the refresh cookie is 401 before it takes a place of the pool - Э2-6;
* a 403 of the cabinet with another code is passed on with its own words (``detail`` is compared, not only the status) - Э2-6;
* 404 of ``lesson-access`` is «he does not substitute» only with ``GROUP_NOT_FOUND`` (Э2-4); a broken ``/auth/me`` body is 503 (Э2-5).
"""
from __future__ import annotations

import httpx
import pytest
from fastapi import HTTPException

from src.core import auth as core_auth
from src.main import app
from src.core.database import get_db
from fastapi.testclient import TestClient

from tests.conftest import TEST_LESSON_ID, TEST_ORG_ID, TEST_USER_ID, business_today, make_exam_in_db

pytestmark = pytest.mark.time_limit(60)

API = "/api/v1"
FOREIGN_GROUP = "11111111-2222-3333-4444-555555555555"
LESSON_DATE = business_today().isoformat()
ACCESS = {"id": FOREIGN_GROUP, "org_id": TEST_ORG_ID, "name": "9-А", "class_level": 9, "teacher_id": "someone-else", "substitution": True,
          "lessons": [{"lessonId": TEST_LESSON_ID, "lessonDate": LESSON_DATE}]}
SCOPE = {"lessons": [{"groupId": FOREIGN_GROUP, "lessonId": TEST_LESSON_ID, "lessonDate": LESSON_DATE}]}
MINE = {"assignedToMe": SCOPE["lessons"]}
NOT_TEACHER = {"detail": {"code": "NOT_LESSON_TEACHER", "message": "В этой группе у вас нет замены"}}
CHECK_WORDS = "Не удалось проверить замену — повторите"
LIST_WORDS = "Не удалось проверить доступ к урокам замены. Повторите попытку."


class Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class Cabinet:
    """auth-service stand-in by URL; ``calls`` keeps what was asked."""

    def __init__(self, monkeypatch, *, groups=None, scope=None, mine=None, access=None):
        self.answers = {
            "/org/groups": groups if groups is not None else Resp(200, []),
            "/lesson-scope": scope if scope is not None else Resp(200, {"lessons": []}),
            "/mine": mine if mine is not None else Resp(200, {"assignedToMe": []}),
            "/lesson-access": access if access is not None else Resp(403, NOT_TEACHER),
        }
        self.calls: list[str] = []
        cabinet = self

        class C:
            cookies = httpx.Cookies()

            def __init__(self, *a, **kw): ...
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            async def get(self, url, headers=None, params=None):
                key = next(k for k in cabinet.answers if url.endswith(k))
                cabinet.calls.append(key)
                got = cabinet.answers[key]
                if isinstance(got, Exception):
                    raise got
                return got

        monkeypatch.setattr(core_auth.httpx, "AsyncClient", C)

    def asked(self, key: str) -> int:
        return self.calls.count(key)


@pytest.fixture
def refuse_group(monkeypatch):
    """The teacher of the test is NOT the group's teacher: the group page is closed to him (403), as for every substitute."""
    from src.api import router

    async def lookup(actor, group_id):
        raise HTTPException(403, "Нет доступа к этой группе")

    monkeypatch.setattr(core_auth, "require_group_access", lookup)
    monkeypatch.setattr(router, "require_group_access", lookup)


def _foreign_lesson_exam(db, status="lobby"):
    exam = make_exam_in_db(db, status=status)
    exam.group_id, exam.created_by, exam.scheduled_lesson_date = FOREIGN_GROUP, "the-main-teacher", LESSON_DATE
    db.commit()
    return exam


def _ids(response):
    assert response.status_code == 200, response.text
    return [row["exam_id"] for row in response.json()]


# ── the library: ordinary teacher / substitute ───────────────────────────────────────────────────────────────
def test_library_ordinary_teacher_gets_no_foreign_lesson_card_and_no_lesson_access_call(client, db, monkeypatch):
    cabinet = Cabinet(monkeypatch)
    exam = _foreign_lesson_exam(db)
    assert _ids(client.get(f"{API}/exams")) == []
    assert cabinet.asked("/lesson-access") == 0
    assert exam.id  # the exam exists: its absence above is the rule, not an empty table


@pytest.mark.parametrize("scope", [Resp(200, SCOPE), Resp(404, {"detail": "Not Found"})])
def test_library_substitute_gets_the_card_of_his_lesson(client, db, monkeypatch, scope):
    """The scope of the cabinet, or (an older cabinet without ``lesson-scope``: 404) the ``mine`` list: the same card."""
    cabinet = Cabinet(monkeypatch, scope=scope, mine=Resp(200, MINE))
    exam = _foreign_lesson_exam(db)
    assert _ids(client.get(f"{API}/exams")) == [exam.id]
    assert cabinet.asked("/lesson-access") == 0


def test_library_substitute_of_another_lesson_does_not_get_the_card(client, db, monkeypatch):
    other = {"lessons": [{"groupId": FOREIGN_GROUP, "lessonId": "LSN_OTHER", "lessonDate": LESSON_DATE}]}
    Cabinet(monkeypatch, scope=Resp(200, other), mine=Resp(200, {"assignedToMe": other["lessons"]}))
    _foreign_lesson_exam(db)
    assert _ids(client.get(f"{API}/exams")) == []


def test_library_substitute_sees_only_the_exam_of_his_lesson(client, db, monkeypatch):
    """The exam of the substituted lesson is listed; another lesson of the group, the same lesson on another date, an unbound exam of the group are not."""
    Cabinet(monkeypatch, scope=Resp(200, SCOPE), mine=Resp(200, MINE))
    own = _foreign_lesson_exam(db)
    others = []
    for i, (lesson, date) in enumerate([("LSN_OTHER", LESSON_DATE), (TEST_LESSON_ID, "2099-01-01"), (None, None)]):
        row = type(own)(id=f"OTHER{i}", org_id=TEST_ORG_ID, group_id=FOREIGN_GROUP, created_by="the-main-teacher", title="x", status="lobby",
                        source_mode="topics", variants=own.variants, settings=own.settings, skills_covered=[], toc_ids_used=[], total_time_minutes=45,
                        variants_count=1, tasks_per_variant=1, scheduled_lesson_id=lesson, scheduled_lesson_date=date)
        db.add(row)
        others.append(row.id)
    db.commit()
    assert _ids(client.get(f"{API}/exams")) == [own.id]


def test_library_costs_two_cabinet_calls_whatever_the_number_of_foreign_groups_and_never_lesson_access(client, db, monkeypatch):
    cabinet = Cabinet(monkeypatch)
    own = _foreign_lesson_exam(db)
    for i in range(12):
        db.add(type(own)(id=f"F{i}", org_id=TEST_ORG_ID, group_id=f"00000000-0000-0000-0000-{i:012d}", created_by="other", title="x", status="lobby",
                         source_mode="topics", variants=own.variants, settings=own.settings, skills_covered=[], toc_ids_used=[], total_time_minutes=45,
                         variants_count=1, tasks_per_variant=1, scheduled_lesson_id=TEST_LESSON_ID if i % 2 else None, scheduled_lesson_date=LESSON_DATE if i % 2 else None))
    db.commit()
    assert _ids(client.get(f"{API}/exams")) == []
    assert (cabinet.asked("/org/groups"), cabinet.asked("/lesson-scope"), cabinet.asked("/mine"), cabinet.asked("/lesson-access")) == (1, 1, 0, 0)


def test_library_of_an_admin_needs_no_cabinet_lookup_and_a_foreign_centre_exam_is_never_listed(client, db, monkeypatch):
    """The administrator sees the whole centre without a single question to the cabinet; the exam of another centre is listed to nobody."""
    from src.main import app
    from src.core.auth import require_exam_staff
    from tests.conftest import make_actor

    cabinet = Cabinet(monkeypatch, groups=Resp(500, {}), scope=Resp(500, {}), mine=Resp(500, {}), access=Resp(500, {}))
    own = _foreign_lesson_exam(db)
    foreign = type(own)(id="OTHER_CENTRE", org_id="ORG_ANOTHER", group_id=FOREIGN_GROUP, created_by="x", title="x", status="lobby", source_mode="topics",
                        variants=own.variants, settings=own.settings, skills_covered=[], toc_ids_used=[], total_time_minutes=45, variants_count=1, tasks_per_variant=1)
    db.add(foreign)
    db.commit()
    app.dependency_overrides[require_exam_staff] = lambda: make_actor("admin")
    assert _ids(client.get(f"{API}/exams")) == [own.id]
    assert cabinet.calls == []


def test_library_unreachable_group_list_is_503_not_a_missing_group(client, db, monkeypatch):
    Cabinet(monkeypatch, groups=httpx.ConnectError("down"))
    _foreign_lesson_exam(db)
    response = client.get(f"{API}/exams")
    assert response.status_code == 503 and response.json()["detail"] == "Не удалось проверить доступ к группам. Повторите попытку."


SCOPE_FAILURES = [
    pytest.param(Resp(500, {}), id="5xx"),
    pytest.param(Resp(502, {}), id="502"),
    pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
    pytest.param(httpx.ConnectError("down"), id="down"),
    pytest.param(Resp(200, ValueError("not json")), id="not-json"),
    pytest.param(Resp(200, []), id="json-list"),
    pytest.param(Resp(200, "text"), id="json-string"),
    pytest.param(Resp(200, {"lessons": "abc"}), id="lessons-string"),
    pytest.param(Resp(200, {"lessons": ["x", 3]}), id="lessons-not-dicts"),
    pytest.param(Resp(200, {}), id="no-lessons-key"),
]


@pytest.mark.parametrize("scope", SCOPE_FAILURES)
def test_library_failing_substitute_list_is_503_with_words_not_a_shorter_library(client, db, monkeypatch, scope):
    Cabinet(monkeypatch, scope=scope, mine=scope)
    _foreign_lesson_exam(db)
    response = client.get(f"{API}/exams")
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == LIST_WORDS
    assert "Retry-After" not in response.headers  # Э2-7: deliberately none, the screen repeats a read itself


def test_library_old_cabinet_scope_404_and_mine_failing_is_503(client, db, monkeypatch):
    Cabinet(monkeypatch, scope=Resp(404, {"detail": "Not Found"}), mine=Resp(500, {}))
    _foreign_lesson_exam(db)
    response = client.get(f"{API}/exams")
    assert response.status_code == 503 and response.json()["detail"] == LIST_WORDS


def test_library_scope_401_is_401(client, db, monkeypatch):
    Cabinet(monkeypatch, scope=Resp(401, {}))
    assert client.get(f"{API}/exams").status_code == 401


# ── the exam page and the run of a substitute: the cabinet is down ─────────────────────────────────────────────
ROUTES = [
    pytest.param("get", "/exams/{id}", None, id="get-exam"),
    pytest.param("post", "/exams/{id}/open-lobby", {"lesson_id": TEST_LESSON_ID, "lesson_date": LESSON_DATE}, id="open-lobby"),
    pytest.param("post", "/exams/{id}/start-live", None, id="start-live"),
]


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), httpx.ReadTimeout("slow"), Resp(500, {}), Resp(502, {}), Resp(200, ["junk"]), Resp(200, ValueError("x"))],
                         ids=["down", "timeout", "500", "502", "json-list", "not-json"])
@pytest.mark.parametrize("method,path,body", ROUTES)
def test_substitute_routes_with_unreachable_cabinet_are_503_with_words(client, db, refuse_group, monkeypatch, failure, method, path, body):
    Cabinet(monkeypatch, access=failure)
    exam = _foreign_lesson_exam(db)
    kwargs = {"json": body} if body is not None else {}
    response = getattr(client, method)(API + path.format(id=exam.id), **kwargs)
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == CHECK_WORDS
    assert "Retry-After" not in response.headers  # Э2-7
    db.refresh(exam)
    assert exam.status == "lobby" and exam.group_id == FOREIGN_GROUP  # nothing was changed by the refused call


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_ordinary_teacher_on_the_exam_of_a_foreign_lesson_is_403_with_the_group_words(client, db, refuse_group, monkeypatch, method, path, body):
    Cabinet(monkeypatch, access=Resp(403, NOT_TEACHER))
    exam = _foreign_lesson_exam(db)
    kwargs = {"json": body} if body is not None else {}
    response = getattr(client, method)(API + path.format(id=exam.id), **kwargs)
    assert response.status_code == 403 and response.json()["detail"] == "Нет доступа к этой группе"


def test_cabinet_403_with_another_code_is_answered_with_the_exam_service_words_not_the_cabinet_code(client, db, refuse_group, monkeypatch):
    Cabinet(monkeypatch, access=Resp(403, {"detail": {"code": "MONEY_RIGHT_REQUIRED"}}))
    exam = _foreign_lesson_exam(db)
    response = client.get(f"{API}/exams/{exam.id}")
    assert response.status_code == 403
    assert response.json()["detail"] == "Нет доступа к проверке замены. Войдите заново или обратитесь к администратору центра."


def test_substitute_get_exam_is_open_for_his_lesson_only(client, db, refuse_group, monkeypatch):
    Cabinet(monkeypatch, access=Resp(200, dict(ACCESS)))
    exam = _foreign_lesson_exam(db)
    assert client.get(f"{API}/exams/{exam.id}").status_code == 200
    exam.scheduled_lesson_id = "LSN_OTHER"
    db.commit()
    response = client.get(f"{API}/exams/{exam.id}")
    assert response.status_code == 403 and response.json()["detail"] == "Нет доступа к этой группе"


# ── Э2-3 / Э2-4: lesson-access shapes ───────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("body", [["x"], "text", 7,
                                  {**ACCESS, "lessons": "abc"}, {**ACCESS, "lessons": ["x", 3]}, {**ACCESS, "lessons": None}, {**ACCESS, "lessons": [{"lessonId": 1}, "x"]}],
                         ids=["list", "string", "number", "lessons-string", "lessons-not-dicts", "lessons-null", "lessons-mixed"])
def test_lesson_access_json_of_the_wrong_shape_is_503_not_a_quiet_no(client, db, refuse_group, monkeypatch, body):
    Cabinet(monkeypatch, access=Resp(200, body))
    exam = _foreign_lesson_exam(db)
    response = client.get(f"{API}/exams/{exam.id}")
    assert response.status_code == 503 and response.json()["detail"] == CHECK_WORDS


@pytest.mark.parametrize("answer,code,detail", [
    (Resp(404, {"detail": {"code": "GROUP_NOT_FOUND"}}), 403, "Нет доступа к этой группе"),     # he does not substitute: the group answer stays
    (Resp(404, {"detail": "Not Found"}), 503, CHECK_WORDS),                                       # no route / a proxy: «do not know»
    (Resp(404, ValueError("html")), 503, CHECK_WORDS),
    (Resp(404, ["x"]), 503, CHECK_WORDS),
], ids=["group-not-found", "plain-404", "404-not-json", "404-list"])
def test_lesson_access_404_is_no_only_with_group_not_found(client, db, refuse_group, monkeypatch, answer, code, detail):
    Cabinet(monkeypatch, access=answer)
    exam = _foreign_lesson_exam(db)
    response = client.get(f"{API}/exams/{exam.id}")
    assert response.status_code == code and response.json()["detail"] == detail


# ── А13 on the real app, Э2-5 ───────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def real_app(db):
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, raise_server_exceptions=True) as http:
        yield http
    app.dependency_overrides.clear()


def _full_pools(monkeypatch):
    staff, heavy = core_auth.StaffSlots(1), core_auth.StaffSlots(1)
    assert staff.try_acquire() and heavy.try_acquire()
    monkeypatch.setattr(core_auth, "_staff_slots", staff)
    monkeypatch.setattr(core_auth, "_heavy_slots", heavy)
    return staff, heavy


@pytest.mark.parametrize("path", ["/exams", "/exams/live-summary"])
def test_only_a_refresh_cookie_is_401_before_the_pool(real_app, monkeypatch, path):
    staff, heavy = _full_pools(monkeypatch)
    for cookies in ({}, {"algo_refresh_token": "r"}, {"__Host-algo_refresh_token": "r", "other": "x"}):
        response = real_app.get(API + path, cookies=cookies)
        assert response.status_code == 401, (cookies, response.text)
    assert (staff.in_use, heavy.in_use) == (1, 1)  # nothing was taken, nothing given back
    assert real_app.get(API + path, headers={"authorization": "Bearer x"}).status_code == 503  # the full pool is met only with a credential


@pytest.mark.parametrize("body", [["x"], "text", None], ids=["list", "string", "null"])
def test_auth_me_200_with_a_broken_body_is_503_not_500(real_app, monkeypatch, body):
    Cabinet(monkeypatch)
    core_auth.reset_staff_slots()
    cabinet_answers = Resp(200, body)

    class C:
        cookies = httpx.Cookies()
        def __init__(self, *a, **kw): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None, params=None): return cabinet_answers

    monkeypatch.setattr(core_auth.httpx, "AsyncClient", C)
    response = real_app.get(f"{API}/exams", headers={"authorization": "Bearer x"})
    assert response.status_code == 503, response.text
    core_auth.reset_staff_slots()


def test_auth_me_200_with_a_body_that_is_not_json_is_503(real_app, monkeypatch):
    core_auth.reset_staff_slots()

    class C:
        cookies = httpx.Cookies()
        def __init__(self, *a, **kw): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None, params=None): return Resp(200, ValueError("html"))

    monkeypatch.setattr(core_auth.httpx, "AsyncClient", C)
    assert real_app.get(f"{API}/exams", headers={"authorization": "Bearer x"}).status_code == 503
    core_auth.reset_staff_slots()
