"""Add the worker heartbeat table.

One row per worker name, rewritten in place. It lives here rather than in Redis because
readiness verifies PostgreSQL only, and a liveness signal in Redis could not be read during
the outage it most needs to be read in.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-26 17:00:21.728190+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "worker_heartbeats",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("worker_name", sa.String(length=64), nullable=False),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("dispatcher_alive", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_heartbeats")),
        sa.UniqueConstraint("worker_name", name=op.f("uq_worker_heartbeats_worker_name")),
    )


def downgrade() -> None:
    op.drop_table("worker_heartbeats")
