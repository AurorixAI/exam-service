"""UZ-C3 В: the outer layer ``UzAnswers`` (``src/core/uz_answers.py``) through the real application (``create_app``), no database.

Every test here is red without its own part of the layer: a Russian text in the answer of ``X-Lang: uz`` is the failure.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel

from src.api import router as router_module
from src.api.router import CodedHTTPException
from src.core import abuse_limit, uz_answers
from src.core.exceptions import NoTasksAvailableError
from src.domain import grading
from src.main import create_app

pytestmark = pytest.mark.time_limit(120)

CYRILLIC = re.compile("[А-Яа-яЁё]")
ROOT = Path(__file__).resolve().parent.parent
RU = {row["ru"]: row["uz"] for row in json.loads((ROOT / "src/core/uz_answers.json").read_text(encoding="utf-8"))}


class Body(BaseModel):
    title: str


def _raise(error):
    def route():
        raise error

    return route


def _answer(status, content, headers=None, media_type="application/json"):
    def route():
        return JSONResponse(content, status_code=status, headers=headers) if media_type == "application/json" else Response(content, status_code=status, media_type=media_type)

    return route


NAME = "Группа не найдена"  # a phrase of the dictionary that is ALSO a name, a question, an option and a key
BIG = {"message": "Сессия не активна", "rows": ["x" * 100] * 12_000}
REFUSALS = {
    "/p/401": HTTPException(401, "Требуется аутентификация", headers={"WWW-Authenticate": "Bearer"}),
    "/p/403": HTTPException(403, "Нет доступа к этому экзамену"),
    "/p/404": HTTPException(404, "Экзамен не найден"),
    "/p/409": CodedHTTPException(409, "PASS_THRESHOLD_LOCKED", router_module.PASS_THRESHOLD_STARTED_MESSAGE),
    "/p/410": HTTPException(410, router_module.LESSON_CANCELLED_MESSAGE),
    "/p/422": HTTPException(422, router_module.BINDING_NO_LESSON_MESSAGE),
    "/p/429": HTTPException(429, abuse_limit.MSG_TOO_MANY_ATTEMPTS, headers={"Retry-After": "60"}),
    "/p/500": HTTPException(500, "Сервер временно перегружен. Подождите несколько секунд и повторите."),
    "/p/400-error": NoTasksAvailableError("Параграфы не найдены в textbook_toc"),
    "/p/503-upstream": httpx.ConnectError("down"),
    "/p/nested": HTTPException(409, {"code": "X", "message": "Сессия не найдена", "action": "contact_center", "more": {"message": "Ученик не найден"}}),
}


def build(monkeypatch, uz: bool):
    """The real application (the layer on or off) with the probes added."""
    if uz:
        monkeypatch.setenv("ALGO_UZ_TEXTS", "1")
    else:
        monkeypatch.delenv("ALGO_UZ_TEXTS", raising=False)
    app = create_app()
    for path, error in REFUSALS.items():
        app.add_api_route(path, _raise(error))
    @app.post("/p/field")
    def field(body: Body):
        return {"ok": True}

    app.add_api_route("/p/ok", _answer(200, {"status": "kicked", "message": "Сессия не найдена или удалена преподавателем", "text": NAME, "options": [NAME], "n": 3, "price": 1.50}))
    app.add_api_route("/p/ok-deep", _answer(200, {"data": {"message": NAME}, "list": [{"message": NAME}], "message_text": NAME, "message": {"x": NAME}}))
    app.add_api_route("/p/ok-data", _answer(200, {"question_text": NAME, "options": [NAME, "Экзамен не найден"], "correct_answer": NAME, "student_name": "Ученик не найден", "topic": "Сессия не найдена", "detail": NAME}))
    app.add_api_route("/api/v1/internal/p", _raise(HTTPException(403, "Нет доступа к этому экзамену")))
    app.add_api_route("/p/pdf", _answer(200, ('%PDF {"message":"Сессия не найдена"}').encode("utf-8"), media_type="application/pdf"))
    app.add_api_route("/p/attachment", lambda: JSONResponse({"message": "Сессия не найдена"}, headers={"Content-Disposition": "attachment; filename=a.json"}))
    app.add_api_route("/p/big", _answer(200, BIG))
    app.add_api_route("/p/big-err", _answer(409, {"detail": "Экзамен не найден", "rows": BIG["rows"]}))
    app.add_api_route("/p/ascii", lambda: Response(json.dumps({"message": "Сессия не найдена", "n": 1}), media_type="application/json"))
    app.add_api_route("/p/ascii-compact", lambda: Response(json.dumps({"message": "Сессия не найдена"}, separators=(",", ":")), media_type="application/json"))
    app.add_api_route("/p/bad-json", lambda: Response('{"message": "Сессия не найдена"'.encode("utf-8"), media_type="application/json"))
    app.add_api_route("/p/text", lambda: Response('{"message":"Сессия не найдена"}', media_type="text/plain"))

    @app.get("/p/stream")
    def stream():
        def chunks():
            yield b'{"message":'
            yield '"Сессия не найдена"}'.encode("utf-8")

        return StreamingResponse(chunks(), media_type="application/json")

    @app.get("/p/grade")
    def grade(answer: str):
        task = {"task_id": "T1", "correct_answer": NAME, "answer_type": "open"}
        return {"answer": answer, "right": grading.check_task_answer(task, answer), "message": None}

    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def plain(monkeypatch):
    return build(monkeypatch, uz=False)


@pytest.fixture
def uz_on(monkeypatch):
    return build(monkeypatch, uz=True)


def _headers(response):
    return {k: v for k, v in response.headers.items() if k != "x-request-id"}


def _get(client, path, lang=None, **kw):
    headers = {"X-Lang": lang} if lang else {}
    return client.post(path, json=kw.get("json", {}), headers=headers) if path == "/p/field" else client.get(path, headers=headers, params=kw.get("params"))


def test_the_dictionary_has_the_phrases_these_tests_stand_on():
    for ru in (NAME, "Требуется аутентификация", "Экзамен не найден", "Сессия не найдена", "Ученик не найден", router_module.LESSON_CANCELLED_MESSAGE, abuse_limit.MSG_TOO_MANY_ATTEMPTS):
        assert ru in RU


# ── 1. refusals: Russian request unchanged, Uzbek has no Cyrillic ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", list(REFUSALS) + ["/p/field"])
def test_a_refusal_is_russian_byte_for_byte_without_uz_and_has_no_cyrillic_with_uz(plain, uz_on, path):
    base = _get(plain, path)
    for lang in (None, "ru", "kk", ""):
        mine = _get(uz_on, path, lang)
        assert (mine.status_code, mine.content, _headers(mine)) == (base.status_code, base.content, _headers(base)), (path, lang)
    uz = _get(uz_on, path, " UZ ")
    assert uz.status_code == base.status_code
    assert not CYRILLIC.search(uz.text), uz.text
    assert uz.headers["content-language"] == "uz" if CYRILLIC.search(base.text) else "content-language" not in uz.headers
    assert int(uz.headers["content-length"]) == len(uz.content)
    for name in ("x-algo-message", "retry-after", "www-authenticate", "x-request-id"):
        assert uz.headers.get(name) == base.headers.get(name) or name == "x-request-id"
    a, b = base.json(), uz.json()
    assert list(a) == list(b) and a.get("code") == b.get("code")


def test_the_uzbek_text_is_the_one_of_the_dictionary_and_values_are_carried_over(uz_on):
    for path, ru in (("/p/401", "Требуется аутентификация"), ("/p/404", "Экзамен не найден"), ("/p/429", abuse_limit.MSG_TOO_MANY_ATTEMPTS)):
        assert _get(uz_on, path, "uz").json() == {"detail": RU[ru]}
    nested = _get(uz_on, "/p/nested", "uz").json()["detail"]
    assert nested == {"code": "X", "message": RU["Сессия не найдена"], "action": "contact_center", "more": {"message": RU["Ученик не найден"]}}
    exc = HTTPException(429, "Слишком много попыток. Подождите 7 мин и попробуйте снова.")
    assert uz_answers.load_dictionary().find(exc.detail) == RU["Слишком много попыток. Подождите {0} мин и попробуйте снова."].replace("{0}", "7")


def test_the_framework_field_check_422_keeps_loc_input_and_ctx(plain, uz_on):
    ru = _get(plain, "/p/field", json={"title": 5})
    uz = _get(uz_on, "/p/field", "uz", json={"title": 5})
    assert uz.status_code == 422 and uz.content == ru.content and "content-language" not in uz.headers  # English text of the framework: nothing is ours


def test_the_text_of_a_422_that_is_ours_changes_but_loc_and_input_stay(monkeypatch):
    monkeypatch.setenv("ALGO_UZ_TEXTS", "1")
    app = create_app()
    app.add_api_route("/p/422list", _answer(422, {"detail": [{"type": "x", "loc": ["body", NAME], "msg": NAME, "input": NAME, "ctx": {"error": NAME}}]}))
    got = TestClient(app).get("/p/422list", headers={"X-Lang": "uz"}).json()["detail"][0]
    assert got == {"type": "x", "loc": ["body", NAME], "msg": RU[NAME], "input": NAME, "ctx": {"error": NAME}}


def test_real_route_through_the_whole_stack_of_the_service(monkeypatch, db):
    """An unknown exam by the real route (staff check stubbed, an empty database)."""
    from src.core.auth import require_exam_staff, require_heavy_staff
    from src.core.database import get_db
    from tests.conftest import make_actor

    results = {}
    for uz in (False, True):
        monkeypatch.setenv("ALGO_UZ_TEXTS", "1") if uz else monkeypatch.delenv("ALGO_UZ_TEXTS", raising=False)
        app = create_app()
        app.dependency_overrides[get_db] = lambda: (yield db)
        app.dependency_overrides[require_exam_staff] = make_actor
        app.dependency_overrides[require_heavy_staff] = make_actor
        client = TestClient(app, raise_server_exceptions=False)
        results[uz] = (client.get("/api/v1/exams/NO_SUCH", headers={"X-Lang": "uz"}), client.get("/api/v1/exams/NO_SUCH"))
    off_uz, off_ru = results[False]
    on_uz, on_ru = results[True]
    assert off_uz.status_code == 404 and on_uz.status_code == 404
    assert off_uz.content == off_ru.content == on_ru.content and CYRILLIC.search(off_uz.text)  # without the layer / without the header: Russian, equal
    assert on_uz.json() == {"detail": RU["Экзамен не найден"]} and not CYRILLIC.search(on_uz.text)


# ── 2. names, questions, options, keys equal to a phrase of the dictionary are never touched in an answer 2xx ────────────────────
def test_a_2xx_changes_only_the_top_level_message(plain, uz_on):
    base, uz = _get(plain, "/p/ok").json(), _get(uz_on, "/p/ok", "uz")
    assert uz.json() == {**base, "message": RU["Сессия не найдена или удалена преподавателем"]}
    assert list(uz.json()) == list(base) and uz.json()["price"] == 1.5 and uz.json()["text"] == NAME and uz.json()["options"] == [NAME]
    assert uz.headers["content-language"] == "uz" and int(uz.headers["content-length"]) == len(uz.content)


@pytest.mark.parametrize("path", ["/p/ok-deep", "/p/ok-data"])
def test_a_2xx_without_a_message_string_at_the_top_is_the_same_bytes(plain, uz_on, path):
    base, uz = _get(plain, path), _get(uz_on, path, "uz")
    assert uz.content == base.content and "content-language" not in uz.headers


def test_the_grade_of_an_answer_equal_to_a_phrase_is_the_same_in_both_languages(plain, uz_on):
    for typed in (NAME, "Другое"):
        ru, uz = _get(plain, "/p/grade", params={"answer": typed}), _get(uz_on, "/p/grade", "uz", params={"answer": typed})
        assert uz.content == ru.content
        assert uz.json() == {"answer": typed, "right": typed == NAME, "message": None}


# ── 3. /internal/* is never translated ─────────────────────────────────────────────────────────────────────────────────────────
def test_internal_routes_stay_russian_with_uz(plain, uz_on):
    for path in ("/api/v1/internal/p",):
        ru, uz = _get(plain, path), _get(uz_on, path, "uz")
        assert uz.content == ru.content and CYRILLIC.search(uz.text) and "content-language" not in uz.headers


# ── 4. files, big answers and streams go through ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/p/pdf", "/p/attachment", "/p/big", "/p/big-err", "/p/stream", "/p/text", "/p/bad-json"])
def test_a_file_a_big_answer_or_a_stream_goes_through_byte_for_byte(plain, uz_on, path):
    ru, uz = _get(plain, path), _get(uz_on, path, "uz")
    assert (uz.status_code, uz.content, uz.headers.get("content-type")) == (ru.status_code, ru.content, ru.headers.get("content-type"))
    assert "content-language" not in uz.headers


def test_a_big_answer_is_over_the_limit_and_a_small_one_just_below_it_is_rewritten(uz_on):
    assert len(_get(uz_on, "/p/big", "uz").content) > uz_answers.MAX_BODY
    assert _get(uz_on, "/p/ok", "uz").headers["content-language"] == "uz"


def test_the_style_of_the_json_of_the_answer_is_kept(uz_on):
    spaced = _get(uz_on, "/p/ascii", "uz")
    assert spaced.content == json.dumps({"message": RU["Сессия не найдена"], "n": 1}).encode()  # ensure_ascii=True, default separators: as the answer had them
    compact = _get(uz_on, "/p/ascii-compact", "uz")
    assert compact.content == json.dumps({"message": RU["Сессия не найдена"]}, separators=(",", ":")).encode()


# ── 5. a bad dictionary or an error inside the layer: the service answers in Russian ────────────────────────────────────────────
@pytest.mark.parametrize("kind", ["missing", "broken", "not a list", "a row without uz", "places differ", "twice", "only a place"])
def test_a_bad_dictionary_turns_the_layer_off_and_the_service_answers_in_russian(monkeypatch, tmp_path, caplog, kind):
    bad = tmp_path / "d.json"
    texts = {
        "broken": "[{",
        "not a list": '{"ru": "a", "uz": "b"}',
        "a row without uz": '[{"ru": "Экзамен не найден"}]',
        "places differ": '[{"ru": "Класс {0}", "uz": "Sinf"}]',
        "twice": '[{"ru": "a", "uz": "b"}, {"ru": "a", "uz": "c"}]',
        "only a place": '[{"ru": "{0}", "uz": "{0}"}]',
    }
    if kind != "missing":
        bad.write_text(texts[kind], encoding="utf-8")
    monkeypatch.setattr(uz_answers, "DEFAULT_PATH", bad)
    caplog.set_level(logging.ERROR)
    client = build(monkeypatch, uz=True)
    app_layers = [m.cls.__name__ for m in client.app.user_middleware]
    assert "UzAnswers" not in app_layers
    assert any("uz_off" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    answer = client.get("/p/404", headers={"X-Lang": "uz"})
    assert answer.status_code == 404 and answer.json() == {"detail": "Экзамен не найден"}


def test_an_error_while_an_answer_is_rewritten_sends_the_original_bytes(monkeypatch, plain, caplog):
    client = build(monkeypatch, uz=True)

    def broken(self, scope, status, raw):
        raise RuntimeError("boom")

    monkeypatch.setattr(uz_answers.UzAnswers, "_rewrite", broken)
    got = client.get("/p/404", headers={"X-Lang": "uz"})
    assert got.content == _get(plain, "/p/404").content and "content-language" not in got.headers


# ── 6. without ALGO_UZ_TEXTS the layer is not connected (and not even imported) ───────────────────────────────────────────
def test_without_the_variable_the_layer_is_not_connected(monkeypatch):
    client = build(monkeypatch, uz=False)
    assert "UzAnswers" not in [m.cls.__name__ for m in client.app.user_middleware]
    assert client.get("/p/404", headers={"X-Lang": "uz"}).json() == {"detail": "Экзамен не найден"}


def test_a_service_started_without_the_variable_does_not_import_the_module():
    code = "import sys; import src.main; print('src.core.uz_answers' in sys.modules)"
    env = {"PATH": "/usr/bin:/bin", "DATABASE_URL": "sqlite:///:memory:", "REDIS_URL": "redis://localhost:6379", "APP_ENV": "testing"}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=100)
    assert out.stdout.strip().splitlines()[-1:] == ["False"], out.stderr[-500:]


def test_the_layer_is_the_outermost_one(monkeypatch):
    client = build(monkeypatch, uz=True)
    assert client.app.user_middleware[0].cls.__name__ == "UzAnswers"


# ── the parts of the layer on their own ───────────────────────────────────────────────────────────────────────────────────────
def test_the_template_with_the_longest_constant_text_wins_and_a_value_is_carried_as_it_is():
    d = uz_answers.Dictionary([{"ru": "{0} класс", "uz": "{0}-sinf"}, {"ru": "Ошибка в {0} классе, повторите", "uz": "{0}-sinfda xato"}, {"ru": "Точная", "uz": "Aniq"}])
    assert d.find("Ошибка в 9 классе, повторите") == "9-sinfda xato" and d.find("9 класс") == "9-sinf" and d.find("Точная") == "Aniq"
    assert d.find("точная") is None and d.find("Точная ") is None and d.find("Ошибка") is None
    assert d.find("«А {x}» класс") == "«А {x}»-sinf"  # the value is not looked at, and not formatted


def test_a_phrase_that_is_not_in_the_dictionary_is_logged_once_with_the_route_the_status_and_three_words_and_no_name(caplog):
    layer = uz_answers.UzAnswers(None, uz_answers.Dictionary([{"ru": "Есть", "uz": "Bor"}]))
    caplog.set_level(logging.WARNING, logger="uz_answers")
    for n in range(5):
        layer._text(f"Ученик Иванов {n} не найден в «Группа 7А»", ("/api/v1/exams/*", 404))
    layer._text("English only", ("/x", 400))
    lines = [r.getMessage() for r in caplog.records if "uz_miss" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0] == "uz_miss route=/api/v1/exams/* status=404 text='Ученик {} {}'"
    assert "Иванов" not in lines[0] and "7А" not in lines[0]
    assert all(len(re.search(r"text='(.*)'", x).group(1).split()) <= 3 for x in lines)


def test_the_head_of_a_phrase_for_the_log_is_three_words_at_most_and_a_capitalised_word_after_the_first_is_cut_out():
    assert uz_answers._skeleton("Сначала завершите активный экзамен или дождитесь") == "Сначала завершите активный"
    assert uz_answers._skeleton("Ученик «Иванов Иван» 12 раз") == "Ученик {} {}"
    assert uz_answers._skeleton("Нельзя Иванов Пётр удалить") == "Нельзя {} {}"
    assert uz_answers._skeleton("Один") == "Один"


def test_at_most_200_different_misses_are_remembered(caplog):
    layer = uz_answers.UzAnswers(None, uz_answers.Dictionary([{"ru": "Есть", "uz": "Bor"}]))
    caplog.set_level(logging.WARNING, logger="uz_answers")
    for n in range(300):
        layer._text("Фраза " + "бвгд"[n // 100] + chr(0x430 + n % 26) + chr(0x430 + n // 26 % 26), ("/r", 400))
    assert len([r for r in caplog.records if "uz_miss" in r.getMessage()]) == 200


def test_the_language_header_is_read_without_case_and_spaces_and_only_for_http():
    wants = uz_answers.UzAnswers._wants_uz
    assert wants({"type": "http", "path": "/a", "headers": [(b"x-lang", b" UZ ")]})
    assert not wants({"type": "http", "path": "/a", "headers": [(b"x-lang", b"uz-Cyrl")]})
    assert not wants({"type": "http", "path": "/a", "headers": []})
    assert not wants({"type": "websocket", "path": "/a", "headers": [(b"x-lang", b"uz")]})
    assert not wants({"type": "http", "path": "/api/v1/internal/x", "headers": [(b"x-lang", b"uz")]})


def test_a_scope_that_is_not_http_goes_through():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["type"])

    layer = uz_answers.UzAnswers(inner, uz_answers.Dictionary([{"ru": "Есть", "uz": "Bor"}]))
    asyncio.run(layer({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]
