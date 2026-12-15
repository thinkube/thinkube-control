# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""model_memory: the memory a served model really took, per load setting

Revision ID: f3a4b5c6d7e8
Revises: e2f3a4b5c6d7
Create Date: 2026-12-15 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f3a4b5c6d7e8'
down_revision: Union[str, None] = 'e2f3a4b5c6d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'model_memory',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('model_id', sa.String(), nullable=False),
        sa.Column('backend_type', sa.String(), nullable=False),
        sa.Column('memory_type', sa.String(), nullable=False),
        sa.Column('context', sa.Integer(), nullable=False),
        sa.Column('tensor_parallel', sa.Integer(), nullable=False),
        sa.Column('share', sa.Float(), nullable=True),
        sa.Column('gpu_bytes', sa.BigInteger(), nullable=False),
        sa.Column('pod_peak_bytes', sa.BigInteger(), nullable=False),
        sa.Column('node', sa.String(), nullable=False),
        sa.Column('measured_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('model_id', 'backend_type', 'memory_type', 'context'),
    )


def downgrade() -> None:
    op.drop_table('model_memory')
