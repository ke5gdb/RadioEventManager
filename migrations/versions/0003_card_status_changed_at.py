"""cards.status_changed_at (T15)

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

import rem.db

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("cards", schema=None) as batch_op:
        batch_op.add_column(sa.Column("status_changed_at", rem.db.UTCDateTime(), nullable=True))
    op.execute(
        "UPDATE cards SET status_changed_at = COALESCE(completed_at, in_route_at, "
        "assigned_at, created_at)"
    )
    with op.batch_alter_table("cards", schema=None) as batch_op:
        batch_op.alter_column(
            "status_changed_at", existing_type=rem.db.UTCDateTime(), nullable=False
        )


def downgrade() -> None:
    with op.batch_alter_table("cards", schema=None) as batch_op:
        batch_op.drop_column("status_changed_at")
