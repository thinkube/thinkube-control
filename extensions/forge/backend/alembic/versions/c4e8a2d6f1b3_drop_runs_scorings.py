"""drop runs scorings: a run is no longer scored by Forge

Revision ID: c4e8a2d6f1b3
Revises: b9d1f3a5c7e2
Create Date: 2026-12-12 09:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c4e8a2d6f1b3"
down_revision: Union[str, None] = "b9d1f3a5c7e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("runs", "scorings")


def downgrade() -> None:
    op.add_column("runs", sa.Column("scorings", sa.JSON(), nullable=True))
