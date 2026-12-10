"""Finished print PDFs in the exam database (READY-1 R1-A, E5).

The key is ``snapshot_sha256`` + kind (student / teacher-key) + variant number + the version of the renderer; the package is immutable, so its PDF is.
Reading is the route's LAST step before drawing (after every access check) and is repeated by the renderer right after it takes the browser, so a
second request for the same file does not draw it again.  Writing is ``INSERT .. ON CONFLICT DO NOTHING``: two equal requests leave one row.
The cache never makes a print fail: a read or write error is logged and the document is simply drawn / returned.
"""
from __future__ import annotations

import logging

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from src.models.exam_models import ExamPrintPackage, ExamPrintPdf

from . import print_runtime

log = logging.getLogger(__name__)


def read(db: Session, snapshot_sha256: str, kind: str, variant_number: int) -> bytes | None:
    if not print_runtime.cache_enabled():
        return None
    try:
        row = db.execute(
            select(ExamPrintPdf.pdf).where(
                ExamPrintPdf.snapshot_sha256 == snapshot_sha256,
                ExamPrintPdf.kind == kind,
                ExamPrintPdf.variant_number == int(variant_number),
                ExamPrintPdf.render_rev == print_runtime.RENDER_REV,
            )
        ).first()
    except Exception:  # noqa: BLE001 - a broken cache must cost a rendering, never the print
        log.exception("print PDF cache: read failed, the document will be drawn")
        db.rollback()
        return None
    return bytes(row[0]) if row is not None else None


def write(db: Session, package_id: str, snapshot_sha256: str, kind: str, variant_number: int, pdf: bytes) -> None:
    if not print_runtime.cache_enabled():
        return
    values = {
        "snapshot_sha256": snapshot_sha256,
        "kind": kind,
        "variant_number": int(variant_number),
        "render_rev": print_runtime.RENDER_REV,
        "package_id": package_id,
        "pdf": pdf,
    }
    try:
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        db.execute(insert(ExamPrintPdf).values(**values).on_conflict_do_nothing())
        db.commit()
    except Exception:  # noqa: BLE001 - not stored: the next request draws it again
        log.exception("print PDF cache: write failed (the PDF is still returned)")
        db.rollback()


def drop_package(db: Session, package_id: str) -> None:
    """A voided package is never printed again (a new delivery is a clone with its own package): its PDFs go in the same transaction.
    The caller commits.  A twin package with the same snapshot only draws its file once more."""
    db.execute(delete(ExamPrintPdf).where(ExamPrintPdf.package_id == package_id))


def prune(db: Session) -> int:
    """At start: rows of earlier renderer versions (their key is never asked for again) and rows of voided packages (voided before ``drop_package``
    existed).  One DELETE; two workers doing it at once is harmless (the second finds nothing).  Never raises: the cache is not worth a start.
    Returns the number of rows removed."""
    try:
        voided = select(ExamPrintPackage.id).where(ExamPrintPackage.status == "voided")
        result = db.execute(
            delete(ExamPrintPdf).where(
                (ExamPrintPdf.render_rev != print_runtime.RENDER_REV) | ExamPrintPdf.package_id.in_(voided)
            )
        )
        db.commit()
        removed = int(result.rowcount or 0)
        if removed:
            log.info("print PDF cache: %d rows of earlier renderer versions or voided packages removed", removed)
        return removed
    except Exception:  # noqa: BLE001
        log.exception("print PDF cache: cleaning failed (nothing is lost, it is tried again at the next start)")
        db.rollback()
        return 0
