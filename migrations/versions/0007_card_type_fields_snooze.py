"""cards: per-type fields (traffic recipient/precedence, supply requester link) and snooze

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

import rem.db

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("cards", schema=None) as batch_op:
        batch_op.add_column(sa.Column("recipient", sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column("precedence", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("requester_resource_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("requester_marker_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("snoozed_until", rem.db.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("snoozed_by", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_cards_requester_resource_id",
            "resources",
            ["requester_resource_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_cards_requester_marker_id",
            "markers",
            ["requester_marker_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_cards_snoozed_by", "users", ["snoozed_by"], ["id"], ondelete="SET NULL"
        )
        batch_op.create_index(
            batch_op.f("ix_cards_snoozed_until"), ["snoozed_until"], unique=False
        )
    # Existing traffic cards get the default precedence.
    op.execute("UPDATE cards SET precedence = 'routine' WHERE type = 'traffic'")


def downgrade() -> None:
    with op.batch_alter_table("cards", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_cards_snoozed_until"))
        batch_op.drop_constraint("fk_cards_snoozed_by", type_="foreignkey")
        batch_op.drop_constraint("fk_cards_requester_marker_id", type_="foreignkey")
        batch_op.drop_constraint("fk_cards_requester_resource_id", type_="foreignkey")
        batch_op.drop_column("snoozed_by")
        batch_op.drop_column("snoozed_until")
        batch_op.drop_column("requester_marker_id")
        batch_op.drop_column("requester_resource_id")
        batch_op.drop_column("precedence")
        batch_op.drop_column("recipient")
