"""Persist pending login admission reservations.

Revision ID: 009_login_reservations
Revises: 008_catalogue_writer_scope
"""

import sqlalchemy as sa
from alembic import op

revision = "009_login_reservations"
down_revision = "008_catalogue_writer_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create durable pending sign-in reservations."""
    op.create_table(
        "login_reservations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("ip_key", sa.String(128), nullable=False),
        sa.Column("identifier_key", sa.String(128), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    for name in ("ip_key", "identifier_key", "expires_at"):
        op.create_index(f"ix_login_reservations_{name}", "login_reservations", [name])


def downgrade() -> None:
    """Drop reservations during offline downgrade."""
    op.drop_table("login_reservations")
