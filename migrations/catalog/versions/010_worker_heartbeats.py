"""Record a heartbeat for every worker, including idle ones.

Revision ID: 010_worker_heartbeats
Revises: 009_login_reservations
"""

import sqlalchemy as sa
from alembic import op

revision = "010_worker_heartbeats"
down_revision = "009_login_reservations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the worker heartbeat table."""
    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.String(36), primary_key=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    """Drop worker heartbeats during offline downgrade."""
    op.drop_table("worker_heartbeats")
