"""ALGO-72 Э3 (Г6): the two scope questions of the library (groups he teaches / lessons he substitutes in) go AT ONCE.

Through ``GET /exams`` of a teacher, on a cabinet stand-in with a delay.  Pinned: the two requests really overlap (total time of one delay, not two); every failure
of either is the same refusal as when they were asked one after the other (both fail -> the group list's words; 401 / 403 as they are); nothing is left running after a
refusal; the 503 of the substitute check is one WARNING line a minute without personal data.
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx
import pytest

from src.core import auth as core_auth

from tests.test_algo72_e2_http import API, LIST_WORDS, SCOPE, Resp

pytestmark = pytest.mark.time_limit(60)

DELAY = 0.25
GROUP_WORDS = "Не удалось проверить доступ к группам. Повторите попытку."
REFUSED_WORDS = "Нет доступа к проверке групп и уроков. Войдите заново или обратитесь к администратору центра."


class SlowCabinet:
    """auth-service stand-in: every answer comes after ``delay``; counts requests in flight, their peak, and the ones cut short."""

    def __init__(self, monkeypatch, *, groups=None, scope=None, delays=None):
        self.answers = {"/org/groups": groups or Resp(200, []), "/lesson-scope": scope or Resp(200, {"lessons": []})}
        self.delays = {"/org/groups": DELAY, "/lesson-scope": DELAY, **(delays or {})}
        self.active = self.peak = self.cancelled = 0
        self.asked: list[str] = []
        cabinet = self

        class C:
            cookies = httpx.Cookies()

            def __init__(self, *a, **kw): ...
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            async def get(self, url, headers=None, params=None):
                key = next(k for k in cabinet.answers if url.endswith(k))
                cabinet.asked.append(key)
                cabinet.active += 1
                cabinet.peak = max(cabinet.peak, cabinet.active)
                try:
                    await asyncio.sleep(cabinet.delays[key])
                except asyncio.CancelledError:
                    cabinet.cancelled += 1
                    raise
                finally:
                    cabinet.active -= 1
                got = cabinet.answers[key]
                if isinstance(got, Exception):
                    raise got
                return got

        monkeypatch.setattr(core_auth.httpx, "AsyncClient", C)


def _library(client):
    started = time.monotonic()
    response = client.get(f"{API}/exams")
    return response, time.monotonic() - started


def test_groups_and_substitute_lessons_are_asked_at_once(client, db, monkeypatch):
    cabinet = SlowCabinet(monkeypatch)
    response, elapsed = _library(client)
    assert response.status_code == 200, response.text
    assert sorted(cabinet.asked) == ["/lesson-scope", "/org/groups"]
    assert cabinet.peak == 2                      # both were in flight together
    assert elapsed < 1.5 * DELAY + 0.3, elapsed   # about one delay, not two (two would be >= 2 * DELAY plus the work of the route)
    assert cabinet.active == 0


FAILURES = {"down": httpx.ConnectError("down"), "500": Resp(500, {}), "junk": Resp(200, ValueError("x"))}


@pytest.mark.parametrize("kind", list(FAILURES))
def test_groups_failing_first_is_the_group_refusal_and_the_other_request_is_cut_short(client, db, monkeypatch, kind):
    cabinet = SlowCabinet(monkeypatch, groups=FAILURES[kind], scope=Resp(200, SCOPE), delays={"/org/groups": 0.02, "/lesson-scope": 5.0})
    response, elapsed = _library(client)
    assert response.status_code == 503 and response.json()["detail"] == GROUP_WORDS
    assert cabinet.cancelled == 1 and cabinet.active == 0   # the slow substitute request is not left running
    assert elapsed < 2.0, elapsed                           # and the answer did not wait for its 5 s


@pytest.mark.parametrize("kind", list(FAILURES))
def test_substitute_list_failing_first_is_its_own_503(client, db, monkeypatch, kind):
    cabinet = SlowCabinet(monkeypatch, groups=Resp(200, []), scope=FAILURES[kind], delays={"/lesson-scope": 0.02, "/org/groups": DELAY})
    response, _ = _library(client)
    assert response.status_code == 503 and response.json()["detail"] == LIST_WORDS
    assert cabinet.active == 0 and cabinet.cancelled == 0   # the group request was let to end


@pytest.mark.parametrize("groups_first", [True, False], ids=["groups-first", "substitutes-first"])
def test_both_failing_is_the_group_refusal_in_either_order(client, db, monkeypatch, groups_first):
    fast, slow = 0.02, DELAY
    cabinet = SlowCabinet(monkeypatch, groups=Resp(500, {}), scope=Resp(500, {}),
                          delays={"/org/groups": fast if groups_first else slow, "/lesson-scope": slow if groups_first else fast})
    response, _ = _library(client)
    assert response.status_code == 503 and response.json()["detail"] == GROUP_WORDS
    assert cabinet.active == 0


@pytest.mark.parametrize("code", [401, 403])
@pytest.mark.parametrize("which", ["/org/groups", "/lesson-scope"])
def test_cabinet_401_403_of_either_request_goes_to_the_client_as_it_is(client, db, monkeypatch, which, code):
    cabinet = SlowCabinet(monkeypatch, **{"groups" if which == "/org/groups" else "scope": Resp(code, {"detail": "x"})})
    response, _ = _library(client)
    assert response.status_code == code and response.json()["detail"] == REFUSED_WORDS
    assert cabinet.active == 0


def test_refusal_of_the_groups_wins_over_a_503_of_the_substitutes_and_the_other_way_round(client, db, monkeypatch):
    SlowCabinet(monkeypatch, groups=Resp(401, {}), scope=Resp(500, {}), delays={"/org/groups": DELAY, "/lesson-scope": 0.02})
    response, _ = _library(client)
    assert response.status_code == 401
    SlowCabinet(monkeypatch, groups=Resp(500, {}), scope=Resp(403, {}), delays={"/org/groups": 0.02, "/lesson-scope": DELAY})
    response, _ = _library(client)
    assert response.status_code == 503 and response.json()["detail"] == GROUP_WORDS   # as when asked one after the other: the group list failed first


def test_substitute_check_503_is_one_warning_line_a_minute_without_personal_data(client, db, monkeypatch, caplog):
    monkeypatch.setattr(core_auth, "_last_substitution_check_log", None)
    SlowCabinet(monkeypatch, scope=Resp(500, {}), delays={"/org/groups": 0.01, "/lesson-scope": 0.01})
    with caplog.at_level(logging.INFO, logger=core_auth.log.name):
        for _ in range(3):
            assert _library(client)[0].status_code == 503
    lines = [r for r in caplog.records if r.name == core_auth.log.name and "substitute failed" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.WARNING
    from tests.conftest import TEST_USER_ID, TEST_ORG_ID
    assert TEST_USER_ID not in lines[0].getMessage() and TEST_ORG_ID not in lines[0].getMessage()
