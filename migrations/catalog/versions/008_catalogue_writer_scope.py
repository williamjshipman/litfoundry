"""Allow catalogue-wide write registrations.

Revision ID: 008_catalogue_writer_scope
Revises: 007_add_barrier_schema
"""

import sqlalchemy as sa
from alembic import op

revision = "008_catalogue_writer_scope"
down_revision = "007_add_barrier_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Permit NULL project_id for a catalogue-wide writer."""
    with op.batch_alter_table("active_writers") as batch:
        batch.alter_column("project_id", existing_type=sa.String(36), nullable=True)


def downgrade() -> None:
    """Reinstate project-only registrations after writers have drained."""
    # The downgrade is a maintenance operation and must not silently discard
    # registered writers. SQLite rejects NULL during the batch copy if any
    # catalogue-wide registrations are still present.
    with op.batch_alter_table("active_writers") as batch:
        batch.alter_column("project_id", existing_type=sa.String(36), nullable=False)
