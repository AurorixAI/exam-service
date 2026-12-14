"""Authentication and authorisation for non-public exam endpoints.

The exam service intentionally does not decode JWTs itself: auth-service is
the single source of truth for token validity, organisation membership and
role.  This avoids keeping a second copy of the signing secret in every
service and makes token revocation / role changes take effect immediately.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import AsyncIterator, Mapping, Optional
from uuid import UUID

import httpx
from fastapi import HTTPException, Request, status

from src.core.config import get_settings
from src.core.http_pool import pooled_client


log = logging.getLogger("exam_service.auth")

_STAFF_ROLES = {"owner", "admin", "teacher"}


class StaffSlots:
    """A bounded number of staff requests in flight in this worker; a full house is refused at once, never queued.

    Teacher and admin routes wait on auth-service (hundreds of ms, seconds when it is loaded) holding a worker thread.
    Without a cap of their own, a burst of dashboard polls takes every thread of the pool and the students of a
    running exam queue behind them (ROADMAP #95 R3: students' p95 2.7 s under 80 polls).  Thread-safe and independent
    of any event loop; the cap is per worker process.
    """

    def __init__(self, size: int, write_reserve: int = 0) -> None:
        self._size = max(int(size), 1)
        # reads stop `write_reserve` slots earlier: the last ones are for requests that change something
        self._read_limit = max(self._size - max(int(write_reserve), 0), 1)
        self._used = 0
        self._lock = threading.Lock()

    def try_acquire(self, write: bool = True) -> bool:
        with self._lock:
            if self._used >= (self._size if write else self._read_limit):
                return False
            self._used += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._used = max(self._used - 1, 0)

    @property
    def in_use(self) -> int:
        return self._used

    @property
    def size(self) -> int:
        return self._size


_last_refusal_log = 0.0
_staff_slots: Optional[StaffSlots] = None
_heavy_slots: Optional[StaffSlots] = None
_staff_slots_lock = threading.Lock()


def staff_slots() -> StaffSlots:
    global _staff_slots
    if _staff_slots is None:
        with _staff_slots_lock:
            if _staff_slots is None:
                settings = get_settings()
                _staff_slots = StaffSlots(settings.teacher_slots, settings.teacher_write_reserve)
    return _staff_slots


def heavy_slots() -> StaffSlots:
    """The cap of the long staff calls (LLM report, PDF rendering): separate from the staff slots, never shared with them."""
    global _heavy_slots
    if _heavy_slots is None:
        with _staff_slots_lock:
            if _heavy_slots is None:
                _heavy_slots = StaffSlots(get_settings().heavy_slots)
    return _heavy_slots


def reset_staff_slots() -> None:
    """Tests: forget the limiters so the next request builds them from the current settings."""
    global _staff_slots, _heavy_slots
    _staff_slots = None
    _heavy_slots = None


@dataclass(frozen=True)
class ExamActor:
    """Authenticated staff member, scoped to one organisation."""

    user_id: str
    org_id: str
    role: str
    auth_headers: Mapping[str, str]

    @property
    def is_org_admin(self) -> bool:
        return self.role in {"owner", "admin"}


# K2-1 (m3): the browser's cabinet cookies are the access cookie AND the refresh cookie (the refresh cookie is ``Path=/`` since the ``__Host-`` rule, so it
# reaches every service). auth-service needs only the access cookie to answer ``/auth/me``; the refresh token (14 days) must not travel through this process,
# its logs or its error reports.
_ACCESS_COOKIE_NAMES = frozenset({"__Host-algo_auth_token", "algo_auth_token"})


def _access_cookies_only(cookie_header: str) -> str:
    """The ``Cookie`` header reduced to the access-token cookie(s): everything else (the refresh cookie, any other cookie of the site) is dropped."""
    kept = []
    for pair in cookie_header.split(";"):
        name = pair.split("=", 1)[0].strip()
        if name in _ACCESS_COOKIE_NAMES and "=" in pair:
            kept.append(pair.strip())
    return "; ".join(kept)


def _forwarded_auth_headers(request: Request) -> dict[str, str]:
    """Forward only the credentials auth-service needs: the access cookie and ``Authorization`` (never the refresh cookie)."""
    headers: dict[str, str] = {}
    if cookie := _access_cookies_only(request.headers.get("cookie") or ""):
        headers["cookie"] = cookie
    if authorization := request.headers.get("authorization"):
        headers["authorization"] = authorization
    return headers


def _require_credentials(request: Request) -> None:
    """ALGO-72 А13: a request with no credential headers is 401 BEFORE it takes a place of a pool - a nameless request must not use up (or be told «busy» by) the places that
    protect the calls to auth-service.  The full check of the rights stays after the place (it is the very call the pool limits)."""
    if getattr(request.state, "exam_actor", None) is None and not _forwarded_auth_headers(request):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется аутентификация")


async def require_exam_staff(request: Request) -> AsyncIterator[ExamActor]:
    """Take a staff slot (503 + Retry-After when the worker is full), resolve the actor, hold the slot until the end
    of the request.  A yield-dependency: FastAPI releases the slot when the response is done, whatever happened."""
    _require_credentials(request)
    slots = staff_slots()
    if not slots.try_acquire(write=request.method not in {"GET", "HEAD", "OPTIONS"}):
        global _last_refusal_log
        if time.monotonic() - _last_refusal_log > 10:  # one line per ten seconds, not one per refused poll
            _last_refusal_log = time.monotonic()
            log.warning("staff slots exhausted (%d of %d in use): refusing %s", slots.in_use, slots.size, request.url.path)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Сервер сейчас обслуживает много запросов преподавателей. Подождите несколько секунд и повторите.",
            headers={"Retry-After": "2"},
        )
    try:
        yield await _resolve_staff_actor(request)
    finally:
        slots.release()


async def require_heavy_staff(request: Request) -> AsyncIterator[ExamActor]:
    """``require_exam_staff`` for a LONG call (LLM report, PDF rendering): a slot of the small heavy pool instead of a
    staff slot, so a handful of 2-minute reports cannot starve the dashboards; beyond the pool 503 + Retry-After 10."""
    _require_credentials(request)
    slots = heavy_slots()
    if not slots.try_acquire():
        log.warning("heavy slots exhausted (%d of %d in use): refusing %s", slots.in_use, slots.size, request.url.path)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Сейчас формируются другие отчёты и печатные файлы. Подождите немного и повторите.",
            headers={"Retry-After": "10"},
        )
    try:
        yield await _resolve_staff_actor(request)
    finally:
        slots.release()


async def _resolve_staff_actor(request: Request) -> ExamActor:
    """Resolve a staff actor through auth-service and fail closed on errors."""
    cached = getattr(request.state, "exam_actor", None)
    if cached is not None:
        return cached

    headers = _forwarded_auth_headers(request)
    if not headers:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется аутентификация")

    auth_url = f"{get_settings().auth_service_url.rstrip('/')}/api/v1/auth/me"
    try:
        async with pooled_client(timeout=5.0) as client:
            response = await client.get(auth_url, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Сервис авторизации временно недоступен. Повторите попытку.",
        ) from exc

    if response.status_code in {401, 403}:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется действующая авторизация")
    if response.status_code != 200:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось подтвердить права доступа")

    try:
        data = response.json()
    except ValueError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось подтвердить права доступа") from exc
    if not isinstance(data, dict):  # ALGO-72 Э2-5: a 200 with a body of the wrong shape is «do not know», not a 500
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось подтвердить права доступа")
    role = data.get("org_role") or data.get("role")
    user_id = data.get("id")
    org_id = data.get("default_org_id")
    if not user_id or not org_id or role not in _STAFF_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Недостаточно прав для работы с экзаменами")

    actor = ExamActor(
        user_id=str(user_id),
        org_id=str(org_id),
        role=str(role),
        auth_headers=headers,
    )
    request.state.exam_actor = actor
    return actor


async def require_group_access(actor: ExamActor, group_id: str) -> dict:
    """Return a group only when it belongs to the actor's organisation.

    A teacher may work only with their own group; owner and admin may work with
    every group in their organisation.  The group name and grade must always
    come from this response, never from a client request.
    """
    # ``groups.id`` is a UUID in auth-service.  Historical exam rows may
    # contain a pre-migration placeholder (for example ``GRP_test``).  Do not
    # call auth-service with such a value: its UUID route would return 500 and
    # one obsolete row would make the whole teacher library unavailable.
    # Treat it exactly as a missing group; the caller will simply hide that
    # inaccessible legacy exam from a teacher.
    try:
        UUID(str(group_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Группа не найдена") from exc

    auth_url = (
        f"{get_settings().auth_service_url.rstrip('/')}/api/v1/auth/org/groups/{group_id}"
    )
    try:
        async with pooled_client(timeout=5.0) as client:
            response = await client.get(auth_url, headers=dict(actor.auth_headers))
    except httpx.HTTPError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Не удалось проверить доступ к группе. Повторите попытку.",
        ) from exc

    if response.status_code == 404:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Группа не найдена")
    if response.status_code in {401, 403}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нет доступа к этой группе")
    if response.status_code != 200:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось проверить группу")

    group = response.json()
    if actor.role == "teacher" and str(group.get("teacher_id") or "") != actor.user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Учитель может работать только со своей группой")
    return group


async def require_student_history_access(actor: ExamActor, student_id: str) -> dict:
    """Verify current staff visibility of a student in auth-service.

    Exam attempts are stored in this service, but student ownership and the
    teacher's current group scope belong to auth-service. Reusing its student
    route prevents a direct history endpoint from becoming an organisation or
    former-group data leak.
    """
    try:
        UUID(str(student_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ученик не найден") from exc

    auth_url = (
        f"{get_settings().auth_service_url.rstrip('/')}/api/v1/auth/org/students/{student_id}"
    )
    try:
        async with pooled_client(timeout=5.0) as client:
            response = await client.get(auth_url, headers=dict(actor.auth_headers))
    except httpx.HTTPError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Не удалось проверить доступ к ученику. Повторите попытку.",
        ) from exc

    if response.status_code in {401, 403, 404}:
        # Do not disclose whether a student exists outside the actor's scope.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нет доступа к ученику")
    if response.status_code != 200:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Не удалось проверить доступ к ученику",
        )
    return response.json()


def exam_access_group(exam: object, actor: ExamActor) -> Optional[str]:
    """Everything ``require_exam_access`` decides WITHOUT the network.

    Raises the refusal, or returns the id of the group whose access auth-service must still confirm (``None``: access
    is already granted).  Split out so a list of exams can be checked with one lookup per distinct group.

    Legacy rows without ``org_id`` are intentionally not exposed.  Showing
    them to an arbitrary staff member would reintroduce the data-leak this
    guard prevents; they must first be explicitly migrated to an organisation.
    """
    exam_org_id = getattr(exam, "org_id", None)
    if not exam_org_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Экзамен создан до внедрения изоляции организаций и требует привязки к организации",
        )
    if str(exam_org_id) != actor.org_id:
        # Deliberately indistinguishable from a missing exam.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Экзамен не найден")

    if actor.is_org_admin:
        return None

    group_id = getattr(exam, "group_id", None)
    if group_id:
        # A classroom run belongs to the current group scope. Its original
        # author loses access immediately when the group is reassigned.
        return str(group_id)
    # Unassigned library templates still belong to their author.
    if getattr(exam, "created_by", None) == actor.user_id:
        return None
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Нет доступа к этому экзамену")


def exam_lesson_key(exam: object) -> Optional[tuple]:
    """``(lesson_id, lesson_date)`` the exam is bound to, or ``None`` for an exam that is not tied to one lesson."""
    lesson_id = getattr(exam, "scheduled_lesson_id", None)
    lesson_date = getattr(exam, "scheduled_lesson_date", None)
    return (str(lesson_id), str(lesson_date)) if lesson_id and lesson_date else None


SUBSTITUTION_CHECK_FAILED = "Не удалось проверить замену — повторите"


def _cabinet_code(response: httpx.Response) -> Optional[str]:
    """The ``code`` of a coded refusal of auth-service (``{"detail": {"code": ..., "message": ...}}``), or ``None``."""
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


async def lesson_access(actor: ExamActor, group_id: str) -> Optional[dict]:
    """LOGIC-B2 (D-1): auth-service's ``lesson-access`` of ``group_id`` for the actor: the group (id, name, class_level, ...) and ONLY the lessons he SUBSTITUTES in
    (``lessons: [{lessonId, lessonDate}]``).  A substitute has no access to the group page (no roster, no journal); what he may touch is the exam of the lesson he leads.

    ALGO-72 А14 + В3: «no» and «do not know» are told apart.  ``None`` = he does not substitute there: 200 of another centre or without a substitution, 404, 403 with the code
    ``NOT_LESSON_TEACHER`` (the usual answer to every ordinary teacher).  401 and any other 403 are passed on as they are.  A transport error, a time-out, 5xx, or any other
    answer that is not clear is a 503 «Не удалось проверить замену — повторите»: never a quiet «no».  There is no «last known state» (no cache).

    Э2-4: a 404 is «no» ONLY with the code ``GROUP_NOT_FOUND``; any other 404 (no route, a proxy) is «do not know».  Э2-3: a 200 whose JSON is of the wrong shape
    (not an object; ``lessons`` not a list of objects) is «do not know» too.

    Э2-7 (deliberate): this 503 carries NO ``Retry-After``.  A read is repeated by the screen itself; for a write the person sees the exact words of the server and presses again."""
    try:
        UUID(str(group_id))
    except (TypeError, ValueError, AttributeError):
        return None
    url = f"{get_settings().auth_service_url.rstrip('/')}/api/v1/auth/org/groups/{group_id}/lesson-access"
    try:
        async with pooled_client(timeout=5.0) as client:
            response = await client.get(url, headers=dict(actor.auth_headers))
    except httpx.HTTPError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, SUBSTITUTION_CHECK_FAILED) from exc
    code = response.status_code
    if code == status.HTTP_404_NOT_FOUND:
        if _cabinet_code(response) == "GROUP_NOT_FOUND":
            return None
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, SUBSTITUTION_CHECK_FAILED)
    if code == status.HTTP_401_UNAUTHORIZED:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется аутентификация")
    if code == status.HTTP_403_FORBIDDEN:
        if _cabinet_code(response) == "NOT_LESSON_TEACHER":
            return None
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нет доступа к проверке замены. Войдите заново или обратитесь к администратору центра.")
    if code != 200:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, SUBSTITUTION_CHECK_FAILED)
    try:
        data = response.json()
    except ValueError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, SUBSTITUTION_CHECK_FAILED) from exc
    if not isinstance(data, dict):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, SUBSTITUTION_CHECK_FAILED)
    if str(data.get("org_id") or actor.org_id) != actor.org_id or not data.get("substitution"):
        return None
    lessons = data.get("lessons")
    if not isinstance(lessons, list) or not all(isinstance(item, dict) for item in lessons):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, SUBSTITUTION_CHECK_FAILED)
    return data


def _refused(response: httpx.Response) -> Optional[HTTPException]:
    """Auth-service's 401 / 403 on the board's scope question: the client gets the SAME status (a teacher taken off the centre is refused, not told «busy» forever)."""
    if response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
        return HTTPException(response.status_code, "Нет доступа к проверке групп и уроков. Войдите заново или обратитесь к администратору центра.")
    return None


async def teacher_group_ids(actor: ExamActor) -> set[str]:
    """ONE call: the ids of the groups the actor TEACHES (``GET /org/groups?teacher_id=<self>``; a teacher's list is his own groups, a substitute's lessons are not groups).

    Unavailable auth-service is a 503: without this list nobody can tell which exams are his, and a silently shorter library is worse than «try again».
    Auth's 401 / 403 is passed on as it is (board and library alike): a teacher taken off the centre is refused, not told «try again» forever.
    """
    url = f"{get_settings().auth_service_url.rstrip('/')}/api/v1/auth/org/groups"
    try:
        async with pooled_client(timeout=5.0) as client:
            response = await client.get(url, params={"teacher_id": actor.user_id}, headers=dict(actor.auth_headers))
    except httpx.HTTPError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось проверить доступ к группам. Повторите попытку.") from exc
    if (refusal := _refused(response)) is not None:
        raise refusal
    if response.status_code != 200:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось проверить доступ к группам. Повторите попытку.")
    try:
        rows = response.json()
    except ValueError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось проверить доступ к группам. Повторите попытку.") from exc
    return {str(row["id"]) for row in rows if isinstance(row, dict) and row.get("id")}


SUBSTITUTE_PAST_DAYS = 7  # the days back an older cabinet (no ``lesson-scope`` yet: 404) is asked for the lessons of a substitute (``substitutions/mine``)
_SCOPE_FALLBACK_LOG_EVERY = 60.0
_last_scope_fallback_log: Optional[float] = None
_last_substitution_check_log: Optional[float] = None


def _lessons_by_group(items: object, group_key: str = "groupId") -> dict[str, set]:
    lessons: dict[str, set] = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get(group_key) and item.get("lessonId") and item.get("lessonDate"):
            lessons.setdefault(str(item[group_key]), set()).add((str(item["lessonId"]), str(item["lessonDate"])))
    return lessons


async def assigned_substitution_lessons(actor: ExamActor) -> dict[str, set]:
    """ONE call: ``{group_id: {(lesson_id, lesson_date)}}`` of the lessons the actor is the SUBSTITUTE in (the live board AND the library of a teacher).

    ``GET /org/substitutions/lesson-scope`` -> ``lessons``: ALL the actor's standing assignments by the rule of auth-service's ``lesson-access`` (the window of the centre, no
    ``+30 days`` cut, archived groups too), so the screens show the cards the lesson page opens.  An auth-service that does not have it yet (404, mid roll-out) is asked
    ``GET /org/substitutions/mine?past_days=7`` -> ``assignedToMe`` as before (one WARNING line a minute).  401 / 403 is passed on.

    ALGO-72 Э2-1: strict everywhere - any other failure (transport, time-out, not 200, not JSON, JSON of the wrong shape) is a 503 «Не удалось проверить доступ к урокам
    замены. Повторите попытку.»: a substitute is never given a quietly shorter library or board.  Э2-7 (deliberate): no ``Retry-After`` on this 503 from here (a read is
    repeated by the screen itself); the board adds its own.
    """
    global _last_scope_fallback_log, _last_substitution_check_log
    failed = HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось проверить доступ к урокам замены. Повторите попытку.")
    base = f"{get_settings().auth_service_url.rstrip('/')}/api/v1/auth/org/substitutions"
    try:
        async with pooled_client(timeout=5.0) as client:
            response = await client.get(f"{base}/lesson-scope", headers=dict(actor.auth_headers))
            scope = True
            if response.status_code == status.HTTP_404_NOT_FOUND:
                now = time.monotonic()
                if _last_scope_fallback_log is None or now - _last_scope_fallback_log >= _SCOPE_FALLBACK_LOG_EVERY:
                    _last_scope_fallback_log = now
                    log.warning("auth-service has no substitutions/lesson-scope yet: the lessons of a substitute are asked from substitutions/mine")
                response = await client.get(f"{base}/mine", params={"past_days": SUBSTITUTE_PAST_DAYS}, headers=dict(actor.auth_headers))
                scope = False
        if (refusal := _refused(response)) is not None:
            raise refusal
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        body = response.json()
        items = body.get("lessons" if scope else "assignedToMe")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("the list of lessons is of the wrong shape")
        return _lessons_by_group(items)
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        now = time.monotonic()
        if _last_substitution_check_log is None or now - _last_substitution_check_log >= _SCOPE_FALLBACK_LOG_EVERY:  # one line a minute, no personal data
            _last_substitution_check_log = now
            log.warning("auth-service: the check of the lessons of a substitute failed (%s): 503 to the client", type(exc).__name__)
        raise failed from exc


async def library_scope(actor: ExamActor) -> tuple[set[str], dict[str, set]]:
    """The two questions of the library / board scope, asked AT ONCE (each is up to 5 s): ``(groups he teaches, lessons he substitutes in)``.

    Same outcome as asking one after the other: any failure of either is its own refusal (503 with its words; 401 / 403 as they are), and if both fail it is the refusal of the group
    list.  Nothing is left running after a refusal: the other request is cancelled (the group list failed) or has already ended (it is awaited before the answer).
    """
    groups_task = asyncio.ensure_future(teacher_group_ids(actor))
    lessons_task = asyncio.ensure_future(assigned_substitution_lessons(actor))
    try:
        try:
            groups = await groups_task
        except BaseException:
            lessons_task.cancel()
            raise
        return groups, await lessons_task
    finally:
        for task in (groups_task, lessons_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(groups_task, lessons_task, return_exceptions=True)


async def substitute_lessons(actor: ExamActor, group_id: str) -> Optional[set]:
    """``{(lesson_id, lesson_date)}`` of the group the actor substitutes in, or ``None`` (he does not)."""
    data = await lesson_access(actor, group_id)
    if data is None:
        return None
    return {(str(l.get("lessonId")), str(l.get("lessonDate"))) for l in data.get("lessons") or [] if l.get("lessonId") and l.get("lessonDate")}


# LOGIC-B2 (D-1, lead's ruling 21.10): a substitute RUNS the exam of the lesson he substitutes in and nothing else.  Capability list, per route: every route
# that reaches an exam through ``require_exam_access`` names its operation; a substitute passes only the operations below, any other (or unnamed) one is 403.
SUBSTITUTE_EXAM_OPS = frozenset({
    "get",             # GET  /exams/{id}                 read the exam
    "open-lobby",      # POST /exams/{id}/open-lobby      (only for the lesson the exam is already bound to)
    "lobby-status",    # GET  /exams/{id}/lobby-status
    "start-live",      # POST /exams/{id}/start-live
    "close",           # POST /exams/{id}/close
    "sessions",        # GET  /exams/{id}/sessions        list of the attempts
    "kick",            # DELETE /exams/{id}/sessions/{sid}
    "cancel-delivery", # POST /exams/{id}/delivery/cancel
    "report",          # GET  /exams/{id}/report          the SAVED results report, read-only (generating one, analytics, keys, PDFs are not his)
})


@dataclass(frozen=True)
class ExamAccess:
    """The decision of ``require_exam_access``: ``kind`` is ``"full"`` (org admin / the group's teacher / the author) or ``"substitute"``
    (granted only by auth-service's lesson-access for the lesson this exam is bound to)."""

    kind: str = "full"

    @property
    def is_substitute(self) -> bool:
        return self.kind == "substitute"

    def allows(self, op: Optional[str]) -> bool:
        return not self.is_substitute or op in SUBSTITUTE_EXAM_OPS


async def _substitutes_exam_lesson(actor: ExamActor, group_id: str, exam: object) -> bool:
    """A teacher refused on the group may still work the exam that is bound to the lesson he substitutes in (read / run, nothing else of the group)."""
    key = exam_lesson_key(exam)
    if actor.role != "teacher" or key is None:
        return False
    lessons = await substitute_lessons(actor, group_id)
    return bool(lessons) and key in lessons


async def require_exam_access(exam: object, actor: ExamActor, op: Optional[str] = None) -> ExamAccess:
    """Enforce organisation and teacher ownership for one exam; return the access decision.

    ``op`` names the operation (see ``SUBSTITUTE_EXAM_OPS``).  A substitute is refused (403) on every operation that is not in the allow-list,
    including an unnamed one (default deny); the group's teacher and the managers are not affected by ``op``.
    """
    group_id = exam_access_group(exam, actor)
    if group_id:
        try:
            await require_group_access(actor, group_id)
        except HTTPException as exc:
            if exc.status_code == 403 and await _substitutes_exam_lesson(actor, group_id, exam):
                access = ExamAccess("substitute")
                if not access.allows(op):
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "Заменяющий преподаватель может только проводить экзамен своего урока") from exc
                return access
            raise
    return ExamAccess("full")
