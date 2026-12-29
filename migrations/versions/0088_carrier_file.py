"""Freight carrier file: the carrier's freight profile (authority numbers, fee, factoring, rates, lanes) on `shippers`,
and its paperwork in `carrier_documents`. Files are stored as bounded base64 under tenant/carrier row-level security."""
from alembic import op

revision = '0088_carrier_file'
down_revision = '0087_fee_invoices'
branch_labels = None
depends_on = None

TENANT = "organization_id::text = nullif(current_setting('app.organization_id', true), '') OR current_setting('app.platform', true) = 'true'"


def upgrade():
    op.execute("ALTER TABLE shippers ADD COLUMN freight jsonb NOT NULL DEFAULT '{}'::jsonb")
    op.execute("""CREATE TABLE carrier_documents (
        id uuid PRIMARY KEY,
        organization_id uuid NOT NULL REFERENCES organizations(id),
        version integer NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        carrier_id uuid NOT NULL,
        kind varchar(30) NOT NULL,
        file_name varchar(200) NOT NULL,
        media_type varchar(80) NOT NULL,
        size integer NOT NULL,
        digest varchar(64) NOT NULL,
        content text NOT NULL,
        expires_on date,
        UNIQUE (organization_id, id),
        FOREIGN KEY (organization_id, carrier_id) REFERENCES shippers(organization_id, id) ON DELETE CASCADE
    )""")
    op.execute('CREATE INDEX ix_carrier_documents_carrier ON carrier_documents (organization_id, carrier_id)')
    op.execute('ALTER TABLE carrier_documents ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE carrier_documents FORCE ROW LEVEL SECURITY')
    expression = f'({TENANT}) AND carrier_id IN (SELECT id FROM shippers)'
    op.execute(f'CREATE POLICY tenant_isolation ON carrier_documents USING ({expression}) WITH CHECK ({expression})')
    op.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON carrier_documents TO dispatra_app')


def downgrade():
    op.execute('DROP TABLE carrier_documents')
    op.execute('ALTER TABLE shippers DROP COLUMN freight')
