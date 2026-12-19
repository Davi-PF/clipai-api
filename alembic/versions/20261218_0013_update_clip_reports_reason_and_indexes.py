"""Add hate_speech reason and reporter/created_at indexes to clip_reports

Revision ID: 20261218_0013
Revises: 20261211_0012
Create Date: 2026-12-18 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "20261218_0013"
down_revision: str | Sequence[str] | None = "20261211_0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE_NAME = "clip_reports"
REASON_CONSTRAINT = "ck_clip_reports_reason_valid"
REPORTER_INDEX = "ix_clip_reports_reporter_id"
CREATED_AT_INDEX = "ix_clip_reports_created_at"

NEW_REASON_CHECK = (
    "reason IN ('spam', 'harassment', 'hate_speech', 'inappropriate_content', 'copyright', 'other')"
)
OLD_REASON_CHECK = "reason IN ('spam', 'inappropriate_content', 'harassment', 'copyright', 'other')"


def upgrade() -> None:
    """Allow hate_speech in clip_reports.reason and index reporter_id and created_at."""
    is_offline = context.is_offline_mode()
    inspector = None if is_offline else sa.inspect(op.get_bind())

    if inspector is None:
        op.drop_constraint(op.f(REASON_CONSTRAINT), TABLE_NAME, type_="check")
        op.create_check_constraint(op.f(REASON_CONSTRAINT), TABLE_NAME, NEW_REASON_CHECK)
        op.create_index(REPORTER_INDEX, TABLE_NAME, ["reporter_id"], unique=False)
        op.create_index(CREATED_AT_INDEX, TABLE_NAME, [sa.text("created_at DESC")], unique=False)
        return

    existing_checks = {ck["name"] for ck in inspector.get_check_constraints(TABLE_NAME)}
    if REASON_CONSTRAINT in existing_checks:
        op.drop_constraint(op.f(REASON_CONSTRAINT), TABLE_NAME, type_="check")
    op.create_check_constraint(op.f(REASON_CONSTRAINT), TABLE_NAME, NEW_REASON_CHECK)

    existing_indexes = {idx["name"] for idx in inspector.get_indexes(TABLE_NAME)}
    if REPORTER_INDEX not in existing_indexes:
        op.create_index(REPORTER_INDEX, TABLE_NAME, ["reporter_id"], unique=False)
    if CREATED_AT_INDEX not in existing_indexes:
        op.create_index(CREATED_AT_INDEX, TABLE_NAME, [sa.text("created_at DESC")], unique=False)


def downgrade() -> None:
    """Remove reporter_id/created_at indexes and restore previous clip_reports.reason check."""
    op.drop_index(CREATED_AT_INDEX, table_name=TABLE_NAME)
    op.drop_index(REPORTER_INDEX, table_name=TABLE_NAME)
    op.drop_constraint(op.f(REASON_CONSTRAINT), TABLE_NAME, type_="check")
    op.create_check_constraint(op.f(REASON_CONSTRAINT), TABLE_NAME, OLD_REASON_CHECK)
