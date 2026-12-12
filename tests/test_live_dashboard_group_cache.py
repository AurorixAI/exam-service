"""Live dashboard: a teacher's own grouped exams cost no group lookup at all - his scope (two list calls) is a condition of the query (R1-B 3.1)."""
import asyncio
from unittest.mock import AsyncMock

from fastapi.concurrency import run_in_threadpool

from src.api import router
from src.core import auth
from tests.conftest import TEST_GROUP, TEST_GROUP_ID, make_actor, make_exam_in_db


def _own_exams(db, n):
    exams = []
    for i in range(n):
        exam = make_exam_in_db(db)
        exam.id = f"EXAM_OWN_{i}"
        db.commit()
        exams.append(exam)
    return exams


def _scope(monkeypatch, groups):
    async def teacher_groups(actor):
        return set(groups)

    async def no_substitution(actor, strict=False):
        return {}

    monkeypatch.setattr(auth, "teacher_group_ids", teacher_groups)
    monkeypatch.setattr(auth, "assigned_substitution_lessons", no_substitution)


def test_own_grouped_exams_do_not_trigger_per_exam_auth_call(db, monkeypatch):
    # Reuse the fixture-built exam, then clone it into 3 own exams of one group.
    first = make_exam_in_db(db)
    db.delete(first)
    db.commit()
    _own_exams(db, 3)

    actor = make_actor("teacher")
    assert not actor.is_org_admin
    guard = AsyncMock(return_value=dict(TEST_GROUP))
    monkeypatch.setattr(auth, "require_group_access", guard)
    _scope(monkeypatch, {TEST_GROUP_ID})

    result = asyncio.run(run_in_threadpool(router.get_live_exam_dashboard_summary, db=db, actor=actor))

    assert len(result) == 3  # own exams still visible
    assert guard.await_count == 0  # no per-exam and no per-group lookup: the whole group page is never asked for from the board


def test_own_exam_still_hidden_when_group_access_is_lost(db, monkeypatch):
    first = make_exam_in_db(db)
    db.delete(first)
    db.commit()
    _own_exams(db, 2)

    actor = make_actor("teacher")
    guard = AsyncMock(return_value=dict(TEST_GROUP))
    monkeypatch.setattr(auth, "require_group_access", guard)
    _scope(monkeypatch, set())  # the group has another teacher now: it is not in the list of HIS groups

    result = asyncio.run(run_in_threadpool(router.get_live_exam_dashboard_summary, db=db, actor=actor))

    assert result == []  # authorization semantics unchanged: author loses access
    assert guard.await_count == 0
