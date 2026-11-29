"""portals where the Bitrix24 application is installed

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bitrix24_installs",
        sa.Column("member_id", sa.String(64), primary_key=True),
        sa.Column("portal", sa.String(255), nullable=False),
        sa.Column("app_token_hash", sa.String(64), nullable=False),
        sa.Column("installed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("bitrix24_installs")
