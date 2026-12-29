"""Freight: each carrier (a Shipper account) owns its drivers and trucks. Desk-owned rows keep carrier_id NULL."""
from alembic import op

revision = '0086_carrier_fleet'
down_revision = '0085_mailbox_sign_in'
branch_labels = None
depends_on = None


def upgrade():
    for table in ('drivers', 'vehicles'):
        op.execute(f'ALTER TABLE {table} ADD COLUMN carrier_id uuid')
        op.execute(f'ALTER TABLE {table} ADD CONSTRAINT {table}_carrier_company FOREIGN KEY (organization_id, carrier_id) REFERENCES shippers(organization_id, id)')
        op.execute(f'CREATE INDEX {table}_carrier ON {table}(organization_id, carrier_id) WHERE carrier_id IS NOT NULL')


def downgrade():
    for table in ('drivers', 'vehicles'):
        op.execute(f'DROP INDEX {table}_carrier')
        op.execute(f'ALTER TABLE {table} DROP COLUMN carrier_id')
