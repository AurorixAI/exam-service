"""ALGO-72 «А-экзамены» (А13, А14 + В3): the heavy place is taken only by a request WITH credentials; the check of a substitution tells «no» from «do not know».

* А13: ``require_exam_staff`` / ``require_heavy_staff`` refuse a request without the credential headers with 401 BEFORE taking a place (a full pool must not
  answer a nameless request 503); a request with headers but without rights is 403 and the place is given back.
* А14 + В3: ``lesson_access`` - 403 ``NOT_LESSON_TEACHER`` and 404 = «he does not substitute» (None); 401 = 401; any other 403 = 403; transport error, timeout,
  5xx (and any other unclear answer) = 503 «Не удалось проверить замену — повторите».  Every reader passes the 503 on instead of a quiet «no».
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool

from src.api import router as router_module
from src.core import auth as core_auth
from src.core.auth import StaffSlots

from tests.conftest import make_actor

pytestmark = pytest.mark.time_limit(60)

GROUP = "11111111-2222-3333-4444-555555555555"
OTHER_GROUP = "11111111-2222-3333-4444-666666666666"
ACCESS = {"id": GROUP, "org_id": "ORG_TEST01", "name": "9-А", "class_level": 9, "teacher_id": "someone-else", "substitution": True,
          "lessons": [{"lessonId": "lesson-l1", "lessonDate": "2026-10-26"}]}
NOT_TEACHER = {"detail": {"code": "NOT_LESSON_TEACHER", "message": "В этой группе у вас нет замены"}}
REPEAT_WORDS = "Не удалось проверить замену — повторите"


# ── А13 ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _pool_app(monkeypatch, *, forbid=False):
    """Both dependencies on one app; BOTH pools are full (one place, taken)."""
    staff, heavy = StaffSlots(1), StaffSlots(1)
    assert staff.try_acquire() and heavy.try_acquire()
    monkeypatch.setattr(core_auth, "_staff_slots", staff)
    monkeypatch.setattr(core_auth, "_heavy_slots", heavy)
    if forbid:
        async def resolved(request):
            raise HTTPException(403, "Нет доступа")

        monkeypatch.setattr(core_auth, "_resolve_staff_actor", resolved)
    app = FastAPI()

    @app.get("/staff")
    async def staff_route(actor=Depends(core_auth.require_exam_staff)):
        return {"ok": True}

    @app.get("/heavy")
    async def heavy_route(actor=Depends(core_auth.require_heavy_staff)):
        return {"ok": True}

    return app, staff, heavy


def _get(app, path, headers=None):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
            return await http.get(path, headers=headers or {})

    return asyncio.run(run())


@pytest.mark.parametrize("path", ["/staff", "/heavy"])
def test_a_request_without_credentials_is_401_even_when_the_pool_is_full(monkeypatch, path):
    app, staff, heavy = _pool_app(monkeypatch)
    response = _get(app, path)
    assert response.status_code == 401, response.text
    assert (staff.in_use, heavy.in_use) == (1, 1)  # it neither took nor gave back a place


@pytest.mark.parametrize("path", ["/staff", "/heavy"])
def test_a_request_with_credentials_still_meets_the_full_pool_503(monkeypatch, path):
    app, _, _ = _pool_app(monkeypatch)
    response = _get(app, path, {"authorization": "Bearer x"})
    assert response.status_code == 503 and "Retry-After" in response.headers


@pytest.mark.parametrize("path,pool", [("/staff", "staff"), ("/heavy", "heavy")])
def test_credentials_without_rights_is_403_and_the_place_is_returned(monkeypatch, path, pool):
    staff, heavy = StaffSlots(2), StaffSlots(2)
    monkeypatch.setattr(core_auth, "_staff_slots", staff)
    monkeypatch.setattr(core_auth, "_heavy_slots", heavy)

    async def resolved(request):
        raise HTTPException(403, "Нет доступа")

    monkeypatch.setattr(core_auth, "_resolve_staff_actor", resolved)
    app = FastAPI()

    @app.get("/staff")
    async def staff_route(actor=Depends(core_auth.require_exam_staff)):
        return {"ok": True}

    @app.get("/heavy")
    async def heavy_route(actor=Depends(core_auth.require_heavy_staff)):
        return {"ok": True}

    before = (staff.in_use, heavy.in_use)
    response = _get(app, path, {"cookie": "algo_auth_token=abc"})
    assert response.status_code == 403
    assert before == (0, 0) and (staff.in_use, heavy.in_use) == before


# ── А14 + В3: lesson_access ───────────────────────────────────────────────────────────────────────────────────
class Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _client_for(answer):
    """``answer``: a Resp / an Exception / a function ``group_id -> Resp | Exception``."""
    class C:
        cookies = httpx.Cookies()   # the pooled client sets the cookie policy on its jar
        def __init__(self, *a, **kw): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None, params=None):
            group = url.split("/groups/")[1].split("/")[0]
            got = answer(group) if callable(answer) else answer
            if isinstance(got, Exception):
                raise got
            return got
    return C


def _cabinet(monkeypatch, answer):
    monkeypatch.setattr(core_auth.httpx, "AsyncClient", _client_for(answer))


@pytest.mark.parametrize("answer,expected", [
    (Resp(404, {"detail": {"code": "GROUP_NOT_FOUND"}}), None),
    (Resp(403, NOT_TEACHER), None),
    (Resp(200, {**ACCESS, "org_id": "OTHER"}), None),
    (Resp(200, {**ACCESS, "substitution": False}), None),
    (Resp(200, dict(ACCESS)), "ok"),
])
def test_lesson_access_no_means_none(monkeypatch, answer, expected):
    _cabinet(monkeypatch, answer)
    got = asyncio.run(core_auth.lesson_access(make_actor("teacher"), GROUP))
    assert (got is not None) == (expected == "ok")


@pytest.mark.parametrize("answer,status_code", [
    (Resp(401, {"detail": "x"}), 401),
    (Resp(403, {"detail": {"code": "MONEY_RIGHT_REQUIRED"}}), 403),   # another code of 403: as it is
    (Resp(403, {}), 403),                                              # no code at all: not the «not his lesson» word, so not «no»
    (Resp(500, {}), 503), (Resp(502, {}), 503), (Resp(503, {}), 503),
    (httpx.ConnectError("down"), 503), (httpx.ReadTimeout("slow"), 503), (httpx.ConnectTimeout("slow"), 503),
    (Resp(429, {}), 503),                                              # not clear = «do not know»
])
def test_lesson_access_does_not_know_is_an_error(monkeypatch, answer, status_code):
    _cabinet(monkeypatch, answer)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(core_auth.lesson_access(make_actor("teacher"), GROUP))
    assert caught.value.status_code == status_code
    if status_code == 503:
        assert REPEAT_WORDS in caught.value.detail


def test_lesson_access_not_a_uuid_is_still_none():
    assert asyncio.run(core_auth.lesson_access(make_actor("teacher"), "GRP_not_a_uuid")) is None


# ── readers ───────────────────────────────────────────────────────────────────────────────────────────────────
def _exam(exam_id, group=GROUP, lesson="lesson-l1", date="2026-10-26"):
    from src.models.exam_models import GeneratedExam

    return GeneratedExam(id=exam_id, org_id="ORG_TEST01", group_id=group, created_by="the-main-teacher", title="x", scheduled_lesson_id=lesson, scheduled_lesson_date=date)


def _refuse_group(monkeypatch):
    async def lookup(actor, group_id):
        raise HTTPException(403, "Нет доступа к этой группе")

    monkeypatch.setattr(core_auth, "require_group_access", lookup)
    monkeypatch.setattr(router_module, "require_group_access", lookup)


def test_list_of_exams_ordinary_teacher_foreign_group_is_200_without_that_card(db, monkeypatch):
    """В3: the cabinet's honest «you do not substitute here» (403 NOT_LESSON_TEACHER) must not drop the whole list; only the foreign card is absent, the own substitute card stays."""
    _refuse_group(monkeypatch)
    _cabinet(monkeypatch, lambda g: Resp(403, NOT_TEACHER) if g == OTHER_GROUP else Resp(200, dict(ACCESS)))
    exams = [_exam("FOREIGN", group=OTHER_GROUP), _exam("MINE")]
    decisions = asyncio.run(run_in_threadpool(router_module._exam_access_decisions, db, exams, make_actor("teacher")))
    assert decisions == {"FOREIGN": False, "MINE": True}


@pytest.mark.parametrize("answer,status_code", [
    (httpx.ConnectError("down"), 503), (httpx.ReadTimeout("slow"), 503), (Resp(500, {}), 503), (Resp(502, {}), 503), (Resp(401, {}), 401),
])
def test_list_of_exams_cabinet_failure_is_an_error_not_a_missing_card(db, monkeypatch, answer, status_code):
    _refuse_group(monkeypatch)
    _cabinet(monkeypatch, lambda g: answer)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(run_in_threadpool(router_module._exam_access_decisions, db, [_exam("A", group=OTHER_GROUP), _exam("B")], make_actor("teacher")))
    assert caught.value.status_code == status_code


def test_list_error_is_deterministic_and_does_not_leave_pending_lookups(db, monkeypatch):
    """One failing group among several: the error comes out, no lookup is left running (all were awaited)."""
    _refuse_group(monkeypatch)
    done = []

    def answer(g):
        done.append(g)
        return httpx.ConnectError("down") if g == OTHER_GROUP else Resp(403, NOT_TEACHER)

    _cabinet(monkeypatch, answer)
    exams = [_exam("A", group=OTHER_GROUP)] + [_exam(f"B{i}", group=f"11111111-2222-3333-4444-7777777777{i:02d}") for i in range(5)]
    with pytest.raises(HTTPException) as caught:
        asyncio.run(run_in_threadpool(router_module._exam_access_decisions, db, exams, make_actor("teacher")))
    assert caught.value.status_code == 503 and len(done) == 6


def test_exam_page_of_the_ordinary_teacher_stays_403(monkeypatch):
    _refuse_group(monkeypatch)
    _cabinet(monkeypatch, Resp(403, NOT_TEACHER))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(core_auth.require_exam_access(_exam("E1"), make_actor("teacher"), "get"))
    assert caught.value.status_code == 403 and caught.value.detail == "Нет доступа к этой группе"


@pytest.mark.parametrize("answer,status_code", [
    (httpx.ConnectError("down"), 503), (httpx.ReadTimeout("slow"), 503), (Resp(500, {}), 503), (Resp(502, {}), 503), (Resp(401, {}), 401),
    (Resp(403, {"detail": {"code": "MONEY_RIGHT_REQUIRED"}}), 403),
])
def test_exam_page_cabinet_failure_is_not_403_no_access(monkeypatch, answer, status_code):
    _refuse_group(monkeypatch)
    _cabinet(monkeypatch, answer)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(core_auth.require_exam_access(_exam("E1"), make_actor("teacher"), "get"))
    assert caught.value.status_code == status_code
    if status_code == 503:
        assert REPEAT_WORDS in caught.value.detail


def test_exam_page_of_the_substitute_is_open(monkeypatch):
    _refuse_group(monkeypatch)
    _cabinet(monkeypatch, Resp(200, dict(ACCESS)))
    access = asyncio.run(core_auth.require_exam_access(_exam("E1"), make_actor("teacher"), "get"))
    assert access.is_substitute


def test_lesson_start_gate_cabinet_failure_is_503_and_not_substitute_is_the_original_403(monkeypatch):
    _refuse_group(monkeypatch)
    kwargs = dict(group_id=GROUP, lesson_id="lesson-l1", lesson_date="2099-10-26", require_current_or_future=False, substitute_bound_lesson=("lesson-l1", "2099-10-26"))
    _cabinet(monkeypatch, httpx.ReadTimeout("slow"))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(router_module._resolve_lesson_occurrence(make_actor("teacher"), **kwargs))
    assert caught.value.status_code == 503
    _cabinet(monkeypatch, Resp(403, NOT_TEACHER))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(router_module._resolve_lesson_occurrence(make_actor("teacher"), **kwargs))
    assert caught.value.status_code == 403 and caught.value.detail == "Нет доступа к этой группе"
