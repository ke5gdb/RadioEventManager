"""portal_links.status_seq + repeat_of_submission_id (T22 follow-up)

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("portal_links", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("status_seq", sa.Integer(), nullable=False, server_default="0")
        )
        batch_op.add_column(sa.Column("repeat_of_submission_id", sa.String(64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("portal_links", schema=None) as batch_op:
        batch_op.drop_column("repeat_of_submission_id")
        batch_op.drop_column("status_seq")
