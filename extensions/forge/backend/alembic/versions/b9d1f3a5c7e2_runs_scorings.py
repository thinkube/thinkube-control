"""runs scorings: a finished choice run scored on a split of a dataset

Revision ID: b9d1f3a5c7e2
Revises: a7c3e9f1b5d8
Create Date: 2026-12-11 12:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b9d1f3a5c7e2"
down_revision: Union[str, None] = "a7c3e9f1b5d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("scorings", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "scorings")
