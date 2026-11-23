"""resources: driver name and vehicle description (shown to riders, alongside the callsign)

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("resources", schema=None) as batch_op:
        batch_op.add_column(sa.Column("driver_name", sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column("vehicle_desc", sa.String(length=200), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("resources", schema=None) as batch_op:
        batch_op.drop_column("vehicle_desc")
        batch_op.drop_column("driver_name")
