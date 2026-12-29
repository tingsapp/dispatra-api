"""Freight desk: weekly dispatch fee invoices, one per carrier and week. A row exists once the invoice is sent; drafts are
worked out from delivered loads on read. The amounts and load list are frozen at send time."""
from alembic import op

revision = '0087_fee_invoices'
down_revision = '0086_carrier_fleet'
branch_labels = None
depends_on = None

TENANT = "organization_id::text = nullif(current_setting('app.organization_id', true), '') OR current_setting('app.platform', true) = 'true'"


def upgrade():
    op.execute("""CREATE TABLE fee_invoices (
        id uuid PRIMARY KEY,
        organization_id uuid NOT NULL REFERENCES organizations(id),
        version integer NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        number varchar(50) NOT NULL,
        carrier_id uuid NOT NULL,
        week_start date NOT NULL,
        week_end date NOT NULL,
        status varchar(10) NOT NULL CHECK (status IN ('SENT','PAID')),
        fee_percent numeric(5,2) NOT NULL,
        gross numeric(14,2) NOT NULL,
        fee numeric(14,2) NOT NULL,
        tax numeric(14,2) NOT NULL,
        total numeric(14,2) NOT NULL,
        loads jsonb NOT NULL,
        sent_at timestamptz NOT NULL,
        due_on date NOT NULL,
        paid_at timestamptz,
        UNIQUE (organization_id, id),
        CONSTRAINT fee_invoices_company_number UNIQUE (organization_id, number),
        CONSTRAINT fee_invoices_carrier_week UNIQUE (organization_id, carrier_id, week_start),
        FOREIGN KEY (organization_id, carrier_id) REFERENCES shippers(organization_id, id)
    )""")
    op.execute('CREATE INDEX ix_fee_invoices_organization_id ON fee_invoices (organization_id)')
    op.execute('ALTER TABLE fee_invoices ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE fee_invoices FORCE ROW LEVEL SECURITY')
    expression = f'({TENANT}) AND carrier_id IN (SELECT id FROM shippers)'
    op.execute(f'CREATE POLICY tenant_isolation ON fee_invoices USING ({expression}) WITH CHECK ({expression})')
    op.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON fee_invoices TO dispatra_app')


def downgrade():
    op.execute('DROP TABLE fee_invoices')
