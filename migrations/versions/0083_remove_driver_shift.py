"""Drivers have no shift: clear the shift start and end saved on existing Drivers, which dispatch and route start enforced."""
from alembic import op

revision = '0083_remove_driver_shift'
down_revision = '0082_pickup_ready_time_only'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("UPDATE drivers SET data = data - 'shift_start' - 'shift_end' WHERE data ? 'shift_start' OR data ? 'shift_end'")


def downgrade():
    # Shifts are no longer a driver setting; nothing to restore.
    pass
