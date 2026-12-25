"""the journal of requests to the REST of Bitrix24 portals

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bitrix24_requests",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("portal", sa.String(255), nullable=False),
        sa.Column("method", sa.String(120), nullable=False),
        sa.Column("status", sa.SmallInteger, nullable=True),
        sa.Column("error", sa.String(60), nullable=True),
        sa.Column("ms", sa.Integer, nullable=False),
        sa.Column("nested", postgresql.JSONB, nullable=True),
    )
    op.create_index("ix_bitrix24_requests_at", "bitrix24_requests", ["at"])


def downgrade() -> None:
    op.drop_table("bitrix24_requests")
