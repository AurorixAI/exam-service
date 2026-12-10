"""Cache of finished print PDFs (READY-1 R1-A, E5).

Revision ID: 019_exam_print_pdfs
Revises: 018_drop_task_templates

A printed paper is drawn from an immutable snapshot, and drawing it costs ~15 s of a browser.  The finished PDF is kept by
(snapshot_sha256, kind, variant_number, render_rev) and goes away with its package (and so with its exam) by the foreign key.
Only a NEW table: nothing existing is touched; ``upgrade`` is idempotent, ``downgrade`` drops it (a cache - nothing to restore).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "019_exam_print_pdfs"
down_revision = "018_drop_task_templates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "exam_print_pdfs" in sa.inspect(bind).get_table_names():
        return
    op.create_table(
        "exam_print_pdfs",
        sa.Column("snapshot_sha256", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("variant_number", sa.Integer(), nullable=False),
        sa.Column("render_rev", sa.String(length=32), nullable=False),
        sa.Column(
            "package_id",
            sa.String(length=36),
            sa.ForeignKey("exam_print_packages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("pdf", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("snapshot_sha256", "kind", "variant_number", "render_rev", name="pk_exam_print_pdfs"),
    )
    op.create_index("ix_exam_print_pdfs_package_id", "exam_print_pdfs", ["package_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if "exam_print_pdfs" in sa.inspect(bind).get_table_names():
        op.drop_index("ix_exam_print_pdfs_package_id", table_name="exam_print_pdfs")
        op.drop_table("exam_print_pdfs")
