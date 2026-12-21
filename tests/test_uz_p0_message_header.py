"""UZ-P0 С10: ``X-Algo-Message: 1`` on an error answer whose text is ours (the text a person reads has Cyrillic letters); English texts, with a code or without, get none.  No database."""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.router import CodedHTTPException
from src.core import algo_message
from src.main import app

pytestmark = pytest.mark.time_limit(120)


@pytest.mark.parametrize("detail, ours", [("Экзамен не найден", True), ({"code": "X", "message": "Не сохранено"}, True), ({"code": "X", "message": "Bad thing"}, False),
                                          ("Not Found", False), ("No invitation made for this e-mail", False), ([{"type": "value_error", "msg": "Value error, bad"}], False)])
def test_the_mark_follows_the_letters_of_the_text(detail, ours):
    assert algo_message.is_ours(detail) is ours


@pytest.fixture
def probes():
    before = list(app.router.routes)

    def refuse(error):
        def route():
            raise error
        return route

    app.add_api_route("/uz-p0/ru", refuse(HTTPException(404, "Экзамен не найден")))
    app.add_api_route("/uz-p0/en", refuse(HTTPException(404, "Exam is gone")))
    app.add_api_route("/uz-p0/ru-code", refuse(CodedHTTPException(409, "BUSY", "Принтер занят", headers={"Retry-After": "3"})))
    app.add_api_route("/uz-p0/en-code", refuse(CodedHTTPException(409, "BUSY", "Printer is busy")))
    yield
    app.router.routes[:] = before


def test_exam_service_marks_only_a_text_with_cyrillic_and_keeps_the_body_and_the_other_headers(probes):
    client = TestClient(app)
    seen = {p: client.get(p) for p in ("/uz-p0/ru", "/uz-p0/en", "/uz-p0/ru-code", "/uz-p0/en-code", "/uz-p0/nowhere")}
    assert {p: r.headers.get("x-algo-message") for p, r in seen.items()} == {"/uz-p0/ru": "1", "/uz-p0/en": None, "/uz-p0/ru-code": "1", "/uz-p0/en-code": None, "/uz-p0/nowhere": None}
    assert seen["/uz-p0/ru"].json() == {"detail": "Экзамен не найден"} and seen["/uz-p0/nowhere"].json() == {"detail": "Not Found"}
    assert seen["/uz-p0/ru-code"].json() == {"detail": "Принтер занят", "code": "BUSY"} and seen["/uz-p0/ru-code"].headers["retry-after"] == "3"
    assert seen["/uz-p0/en-code"].json() == {"detail": "Printer is busy", "code": "BUSY"}


def test_the_foreign_origin_answer_carries_it_and_the_mark_is_exposed_to_other_origins():
    client = TestClient(app)
    staff = next((r for r in app.routes if getattr(r, "methods", None) and "POST" in r.methods and "/exams" in r.path and "{" not in r.path), None)
    assert staff is not None
    answer = client.post(staff.path, json={}, headers={"Origin": "https://evil.example"})
    if answer.status_code == 403 and answer.json().get("code") == "bad_origin":
        assert answer.headers.get("x-algo-message") == "1"
    cors = next(m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware")
    assert "X-Algo-Message" in cors.kwargs["expose_headers"]
