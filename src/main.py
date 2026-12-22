"""
Exam Service — FastAPI application entry point.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import anyio.to_thread
import httpx
import sqlalchemy
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from prometheus_fastapi_instrumentator import Instrumentator

from src.core import algo_message, business_clock
from src.core.config import get_settings
from src.core.exceptions import ExamServiceError
from src.core.http_pool import close_pools
from src.core.middleware import RequestIDMiddleware, configure_logging
from src.domain import print_runtime
from src.core.origin_guard import OriginGuardMiddleware, check_origin_settings
from src.api.router import CodedHTTPException, _check_and_auto_close_exam, _without_task_json, router
from src.core.database import SessionLocal, transient_db_failure
from src.core.db_timezone import utc_connect_args, verify_database_timezone
from src.models.exam_models import GeneratedExam

settings = get_settings()
configure_logging(is_development=settings.is_development)
log = logging.getLogger("exam_service")
_MIGRATION_LOCK_KEY = 41_027_003
# Readiness probes get their OWN small pool of threads: /health must answer even when every request thread of the
# worker is busy (it is what tells an operator that the service is stuck, so it cannot be stuck with it).
_PROBE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="health-probe")
_PROBE_TIMEOUT_SECONDS = 4.0


def _apply_migrations_safely() -> None:
    """Serialize Alembic across Uvicorn workers and rolling containers.

    Every Uvicorn worker executes the lifespan hook.  Without a database lock
    two workers can issue the same ``CREATE TABLE`` concurrently on startup.
    PostgreSQL advisory locks are scoped to the whole database, unlike an
    in-process mutex, so they also protect a rolling deployment.
    """
    migration_engine = sqlalchemy.create_engine(
        settings.database_url, pool_pre_ping=True, connect_args=utc_connect_args(settings.database_url)
    )
    try:
        with migration_engine.connect() as connection:
            is_postgres = connection.dialect.name == "postgresql"
            if is_postgres:
                connection.execute(sqlalchemy.text("SELECT pg_advisory_lock(:lock_key)"), {"lock_key": _MIGRATION_LOCK_KEY})
            try:
                result = subprocess.run(
                    ["alembic", "upgrade", "head"],
                    capture_output=True,
                    text=True,
                )
            finally:
                if is_postgres:
                    connection.execute(sqlalchemy.text("SELECT pg_advisory_unlock(:lock_key)"), {"lock_key": _MIGRATION_LOCK_KEY})
            if result.returncode == 0:
                log.info("Alembic migrations applied:\n%s", result.stdout)
                return
            raise RuntimeError(result.stderr or "Alembic завершился с ошибкой")
    finally:
        migration_engine.dispose()


def _prune_print_cache() -> None:
    """READY-1 E-3: in the background at start, remove cached PDFs of earlier renderer versions and of voided packages (a plain DELETE, no browser)."""
    from src.domain import print_cache

    db = SessionLocal()
    try:
        print_cache.prune(db)
    finally:
        db.close()


def _start_print_renderer_probe() -> None:
    """READY-1 E1/E6: create the container's print home and draw ONE formula through Chromium in the BACKGROUND (the service is ready at once).

    The probe takes the print lock like a document does, so the two workers' probes run one after the other.  A failure is an ERROR in the log and
    ``print_renderer: degraded`` in /health; it never stops the service."""
    from src.domain import print_pdf, print_runtime

    try:
        print_runtime.print_home()
    except OSError:
        log.exception("cannot create the print home: Chromium will not start")
    if print_runtime.cache_enabled():
        threading.Thread(target=_prune_print_cache, name="print-cache-prune", daemon=True).start()
    if not print_runtime.startup_probe_enabled():
        return
    threading.Thread(target=print_pdf.probe_print_renderer, name="print-probe", daemon=True).start()


# A «poisoned» exam (a print exam without its package, ...) fails on EVERY sweep.  Per exam: how many times in a row,
# when it may be tried again (exponential, 30 s ... 10 min) and when it was last reported.  The first failure logs the
# full stack once; later ones at most a one-line warning every 10 minutes.
_SWEEP_BACKOFF_START_S = 30.0
_SWEEP_BACKOFF_MAX_S = 600.0
_SWEEP_REPORT_EVERY_S = 600.0
_sweep_failures: dict[str, dict] = {}


def _sweep_clock() -> float:
    return time.monotonic()


def _note_sweep_failure(exam_id: str) -> None:
    now = _sweep_clock()
    state = _sweep_failures.get(exam_id)
    if state is None:
        log.exception("Unable to auto-close exam %s; the sweep continues with the others", exam_id)
        _sweep_failures[exam_id] = {"count": 1, "retry_at": now + _SWEEP_BACKOFF_START_S, "reported_at": now}
        return
    state["count"] += 1
    state["retry_at"] = now + min(_SWEEP_BACKOFF_START_S * 2 ** (state["count"] - 1), _SWEEP_BACKOFF_MAX_S)
    if now - state["reported_at"] >= _SWEEP_REPORT_EVERY_S:
        state["reported_at"] = now
        log.warning("Exam %s still cannot be auto-closed (%d failed sweeps in a row)", exam_id, state["count"])


def _close_expired_exams_once() -> None:
    """Run the blocking database sweep in a short-lived, isolated session."""
    db = SessionLocal()
    try:
        active_exams = (
            _without_task_json(db.query(GeneratedExam))  # EX-07: the sweep reads the clock of the exam, not its tasks (twice a minute, every worker)
            .filter(GeneratedExam.status == "active")
            .all()
        )
        # The ids are read first: after a failed exam's rollback every loaded row is expired, and one «poisoned» exam
        # (e.g. a print exam without its package) must neither stop the others from closing nor undo them.
        exam_ids = [exam.id for exam in active_exams]
        for gone in set(_sweep_failures) - set(exam_ids):
            _sweep_failures.pop(gone, None)  # closed meanwhile (by hand), cancelled or deleted
        for exam_id in exam_ids:
            state = _sweep_failures.get(exam_id)
            if state is not None and _sweep_clock() < state["retry_at"]:
                continue  # backing off
            try:
                exam = db.get(GeneratedExam, exam_id)
                if exam is not None:
                    _check_and_auto_close_exam(db, exam)
                _sweep_failures.pop(exam_id, None)
            except Exception:
                db.rollback()
                _note_sweep_failure(exam_id)
    except Exception:
        db.rollback()
        log.exception("Unable to sweep expired exams")
    finally:
        db.close()


async def _close_expired_exams_loop() -> None:
    """Close timed-out live exams even when no browser is polling their API."""
    while True:
        await asyncio.to_thread(_close_expired_exams_once)
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Size the request thread pool, run Alembic migrations on startup."""
    # Every handler that touches the database is a plain ``def`` (or hops to a thread with run_in_threadpool), so the
    # event loop only does I/O.  How many of them may block at once per worker is this limiter.
    anyio.to_thread.current_default_thread_limiter().total_tokens = settings.worker_threads
    check_origin_settings()  # AD-2b: no ``*`` in CORS_ORIGINS on a deployed stack (the source check of mutating requests would refuse nobody)
    from src.domain.gemini_client import warn_if_switch_unrecognised

    warn_if_switch_unrecognised()  # an unknown REPORT_NARRATIVE_ENABLED value keeps paid calls ON: say so at start
    # In the test suite the schema is created by the conftest fixtures against
    # an in-memory SQLite DB; the Postgres-flavored migrations can't run there
    # (and would target a throwaway subprocess DB anyway). Skip them.
    if settings.app_env == "testing":
        try:
            yield
        finally:
            await close_pools()
        return
    # Every database session must run in UTC (ROADMAP #49).  Checked before the first migration: on any other zone the
    # service raises here and does not start, instead of writing shifted timestamps.
    from src.core.database import engine  # looked up at start so the check sees the live engine

    verify_database_timezone(engine)
    try:
        _apply_migrations_safely()
    except RuntimeError as exc:
        log.error("Alembic migration failed:\n%s", exc)
        sys.exit(1)
    except FileNotFoundError:
        log.warning("alembic not found — skipping migrations")
    close_expired_exams_task = asyncio.create_task(_close_expired_exams_loop())
    _start_print_renderer_probe()
    try:
        yield
    finally:
        close_expired_exams_task.cancel()
        try:
            await close_expired_exams_task
        except asyncio.CancelledError:
            pass
        await close_pools()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.is_development else None,
        redoc_url="/redoc" if settings.is_development else None,
    )

    # AD-2b: a POST/PUT/PATCH/DELETE that another site started is 403 before anything is read; the student's routes and /internal are listed one by one in
    # origin_guard.EXEMPT. Added first = innermost: the 403 carries X-Request-ID (RequestID) and CORS headers only for an allowed origin.
    app.add_middleware(OriginGuardMiddleware)
    app.add_middleware(RequestIDMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        # any localhost port (a dev frontend on a free port) only on a developer machine; never on a real domain
        allow_origin_regex=r"http://localhost:\d+" if settings.is_development else None,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Algo-Message"],  # UZ-P0 С10
    )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(req: Request, exc: StarletteHTTPException):
        """The framework's own answer (``{"detail": ...}``, no body for 204 / 304) plus ``X-Algo-Message: 1`` when the text is ours (UZ-P0 С10)."""
        headers = algo_message.with_mark(getattr(exc, "headers", None), exc.detail)
        if exc.status_code in {204, 304}:
            return Response(status_code=exc.status_code, headers=headers)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)

    @app.exception_handler(CodedHTTPException)
    async def coded_http_error_handler(req: Request, exc: CodedHTTPException):
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code}, headers=algo_message.with_mark(getattr(exc, "headers", None), exc.detail)
        )

    @app.exception_handler(ExamServiceError)
    async def exam_error_handler(req: Request, exc: ExamServiceError):
        return JSONResponse(status_code=400, content={"detail": str(exc)}, headers=algo_message.with_mark(None, str(exc)))

    @app.exception_handler(sqlalchemy.exc.DBAPIError)
    @app.exception_handler(sqlalchemy.exc.TimeoutError)
    async def transient_db_error_handler(req: Request, exc: Exception):
        """A lock/statement timeout, a killed idle transaction or an exhausted pool is «try again», never a bare 500."""
        message = transient_db_failure(exc)
        if message is None:
            raise exc
        log.warning("transient database failure on %s %s: %s", req.method, req.url.path, type(exc).__name__)
        return JSONResponse(status_code=503, content={"detail": message}, headers=algo_message.with_mark({"Retry-After": "2"}, message))

    @app.exception_handler(httpx.HTTPError)
    async def upstream_error_handler(req: Request, exc: httpx.HTTPError):
        """EX-28: content-service (or auth-service) down is «try again in a minute»: 503 + Retry-After - for network errors, timeouts and its own 5xx ONLY.

        A 404 of the catalogue is a 404 here too.  Any other 4xx (a wrong service token, a request it refuses) is NOT transient: a plain 502 without
        «повторите» and without Retry-After, and the code is logged for the operator.
        """
        response = getattr(exc, "response", None)
        code = response.status_code if response is not None else None
        if code == 404:
            return JSONResponse(status_code=404, content={"detail": "Не найдено в каталоге задач"}, headers=algo_message.with_mark(None, "Не найдено в каталоге задач"))
        if code is not None and code < 500:
            log.error("upstream refused %s %s with HTTP %s", req.method, req.url.path, code)
            return JSONResponse(status_code=502, content={"detail": "Каталог задач отклонил запрос. Сообщите в поддержку, если ошибка повторяется."}, headers=algo_message.with_mark(None, "Каталог задач отклонил запрос. Сообщите в поддержку, если ошибка повторяется."))
        log.warning("upstream failure on %s %s: %s", req.method, req.url.path, type(exc).__name__)
        return JSONResponse(
            status_code=503,
            content={"detail": "Каталог задач временно недоступен. Повторите попытку через минуту."},
            headers=algo_message.with_mark({"Retry-After": "30"}, "Каталог задач временно недоступен. Повторите попытку через минуту."),
        )

    app.include_router(router, prefix="/api/v1")

    # Prometheus metrics
    Instrumentator(excluded_handlers=["/metrics", "/health/live", "/health/ready"]).instrument(app).expose(app)

    @app.get("/health/live", tags=["System"], summary="Liveness probe")
    async def health_live():
        """Always 200 — no dependency checks, no thread, no database: answered by the event loop itself."""
        return {"status": "alive"}

    @app.get("/version", tags=["System"], summary="Deployed release metadata")
    def release_version():
        """Return non-secret metadata for the exact deployed exam release."""
        return {
            "service": "exam-service",
            "app_version": settings.app_version,
            "release_sha": os.getenv("RELEASE_SHA", "unknown"),
            "release_ref": os.getenv("RELEASE_REF", "unknown"),
            "released_at": os.getenv("RELEASED_AT", "unknown"),
        }

    def _probe_dependencies() -> tuple[bool, bool]:
        from src.core.database import engine
        from src.core.redis_client import get_redis_client

        db_ok = True
        redis_ok = True

        try:
            with engine.connect() as conn:
                conn.execute(sqlalchemy.text("SELECT 1"))
        except Exception as exc:
            log.warning("Readiness DB check failed: %s", exc)
            db_ok = False

        try:
            get_redis_client().ping()
        except Exception as exc:
            log.warning("Readiness Redis check failed: %s", exc)
            redis_ok = False
        return db_ok, redis_ok

    @app.get("/health/ready", tags=["System"], summary="Readiness probe")
    async def health_ready():
        """Returns 200 if DB + Redis reachable, 503 otherwise (also when the check itself does not finish in time)."""
        loop = asyncio.get_running_loop()
        try:
            db_ok, redis_ok = await asyncio.wait_for(
                loop.run_in_executor(_PROBE_EXECUTOR, _probe_dependencies), _PROBE_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            log.warning("Readiness check timed out after %ss", _PROBE_TIMEOUT_SECONDS)
            db_ok = redis_ok = False

        try:
            print_state = await asyncio.wait_for(loop.run_in_executor(_PROBE_EXECUTOR, print_runtime.renderer_health), _PROBE_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - /health always answers; a print state it cannot read is «degraded», never a failed check
            print_state = {"print_renderer": "degraded", "print_fallback_last_hour": 0, "print_chromium": "unknown"}
        ready = db_ok and redis_ok
        payload = {
            "status": "ready" if ready else "not_ready",
            "version": settings.app_version,
            "database": "ok" if db_ok else "error",
            "redis": "ok" if redis_ok else "error",
            **print_state,  # READY-1 contract 5: print_renderer ok|degraded and the fallbacks of the last hour - never change the status code
            "test_clock": business_clock.TEST_CLOCK_MODE,  # TIME-TESTS: true only on the end-to-end stand; the smoke check of stage / prod requires false
        }
        return JSONResponse(status_code=200 if ready else 503, content=payload)

    @app.get("/health", tags=["System"], summary="Health check (legacy)")
    async def health():
        return await health_ready()

    # UZ-C3 В: the Uzbek text of a refusal. The OUTERMOST layer, so it is added LAST; without ALGO_UZ_TEXTS=1 the module is not even imported.
    if os.getenv("ALGO_UZ_TEXTS") == "1":
        try:
            from src.core import uz_answers

            uz_answers.install(app)
        except Exception as exc:  # noqa: BLE001 - the service works in Russian whatever happens to the layer
            log.error("uz_off: the Uzbek texts are not turned on (%s: %s)", type(exc).__name__, exc)

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8003, reload=True)
