"""Migration 019 (``exam_print_pdfs``, READY-1 E5) and the cache on a real, EMPTY throwaway PostgreSQL.

    docker run -d --name r1e-pg -e POSTGRES_USER=exam -e POSTGRES_PASSWORD=exam -e POSTGRES_DB=exam_r1a -p 127.0.0.1:55471:5432 postgres:15-alpine
    EXAM_R1A_URL=postgresql://exam:exam@127.0.0.1:55471/exam_r1a pytest tests/test_r1a_migration_019.py -q

The schema is dropped back to nothing afterwards.  The same test runs ``ON CONFLICT DO NOTHING`` with two sessions at once on the real engine."""
from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import sessionmaker

URL = os.getenv("EXAM_R1A_URL")
pytestmark = [pytest.mark.skipif(not URL, reason="set EXAM_R1A_URL (a throwaway Postgres) to run"), pytest.mark.time_limit(120)]
ROOT = Path(__file__).resolve().parents[1]


def _config() -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    return config


def _wipe(engine) -> None:
    with engine.begin() as conn:
        conn.execute(sa.text("DROP SCHEMA public CASCADE"))
        conn.execute(sa.text("CREATE SCHEMA public"))


def test_019_creates_the_cache_keeps_one_row_per_key_and_goes_with_its_package(monkeypatch):
    from src.domain import print_cache

    monkeypatch.setenv("DATABASE_URL", URL)
    engine = sa.create_engine(URL)
    config = _config()
    try:
        command.upgrade(config, "018_drop_task_templates")
        assert "exam_print_pdfs" not in sa.inspect(engine).get_table_names()
        command.upgrade(config, "019_exam_print_pdfs")
        command.upgrade(config, "019_exam_print_pdfs")                        # idempotent
        inspector = sa.inspect(engine)
        assert {c["name"] for c in inspector.get_columns("exam_print_pdfs")} == {"snapshot_sha256", "kind", "variant_number", "render_rev", "package_id", "pdf", "created_at"}
        assert inspector.get_pk_constraint("exam_print_pdfs")["constrained_columns"] == ["snapshot_sha256", "kind", "variant_number", "render_rev"]
        with engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO generated_exams (id, title, variants, settings, org_id, status) VALUES ('EXAM_R1A', 't', '[]', '{}', 'ORG1', 'draft')"))
            conn.execute(sa.text(
                "INSERT INTO exam_print_packages (id, exam_id, org_id, version, status, snapshot, snapshot_sha256, created_by) "
                "VALUES ('PKG_R1A', 'EXAM_R1A', 'ORG1', 1, 'ready', '{}', :d, 'u')"), {"d": "a" * 64})
        factory = sessionmaker(bind=engine, autoflush=False)
        errors = []

        def write(body: bytes):
            session = factory()
            try:
                print_cache.write(session, "PKG_R1A", "a" * 64, "student", 1, body)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                session.close()

        threads = [threading.Thread(target=write, args=(b"%PDF-" + bytes([65 + i]),), daemon=True) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not errors
        with factory() as session:
            assert session.execute(sa.text("SELECT count(*) FROM exam_print_pdfs")).scalar() == 1      # four writers, one row
            assert print_cache.read(session, "a" * 64, "student", 1).startswith(b"%PDF-")
            assert print_cache.read(session, "a" * 64, "teacher-key", 1) is None
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM generated_exams WHERE id = 'EXAM_R1A'"))                  # the exam goes -> the package -> the cache
            assert conn.execute(sa.text("SELECT count(*) FROM exam_print_pdfs")).scalar() == 0
        command.downgrade(config, "018_drop_task_templates")
        assert "exam_print_pdfs" not in sa.inspect(engine).get_table_names()
        command.upgrade(config, "head")
        assert "exam_print_pdfs" in sa.inspect(engine).get_table_names()
    finally:
        _wipe(engine)
        engine.dispose()
