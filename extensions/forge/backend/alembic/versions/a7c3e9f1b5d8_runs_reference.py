"""runs reference: the run a run's training loss is compared with

Revision ID: a7c3e9f1b5d8
Revises: c5e7a9b1d3f4
Create Date: 2026-11-30 10:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a7c3e9f1b5d8"
down_revision: Union[str, None] = "c5e7a9b1d3f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("reference_run_id", sa.String(length=36), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "reference_run_id")
