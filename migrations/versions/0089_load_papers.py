"""Freight load paper files (rate con, BOL, POD) and carrier invoices emailed with them.

`load_papers` keeps one file per load and kind as bounded base64, visible to the company's dispatchers only. A carrier
invoice is an `email_deliveries` row with `order_id`, a copy-to address and its attachments frozen when it is queued;
`requested_by` is NULL when the company's automatic sending queued it.
"""
from alembic import op

revision = '0089_load_papers'
down_revision = '0088_carrier_file'
branch_labels = None
depends_on = None

COMPANY = """(organization_id::text = nullif(current_setting('app.organization_id', true), '') OR current_setting('app.platform', true) = 'true')
AND coalesce(current_setting('app.shipper_id', true), '') = '' AND coalesce(current_setting('app.driver_id', true), '') = ''"""


def upgrade():
    op.execute("""CREATE TABLE load_papers (
        id uuid PRIMARY KEY,
        organization_id uuid NOT NULL REFERENCES organizations(id),
        version integer NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        order_id uuid NOT NULL,
        kind varchar(20) NOT NULL CONSTRAINT load_papers_kind CHECK (kind IN ('rate_con','bol','pod')),
        file_name varchar(200) NOT NULL,
        media_type varchar(80) NOT NULL,
        size integer NOT NULL,
        digest varchar(64) NOT NULL,
        content text NOT NULL,
        UNIQUE (organization_id, id),
        CONSTRAINT load_papers_one_per_kind UNIQUE (organization_id, order_id, kind),
        FOREIGN KEY (organization_id, order_id) REFERENCES orders(organization_id, id) ON DELETE CASCADE
    )""")
    op.execute('CREATE INDEX ix_load_papers_organization_id ON load_papers (organization_id)')
    op.execute('ALTER TABLE load_papers ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE load_papers FORCE ROW LEVEL SECURITY')
    op.execute(f'CREATE POLICY tenant_isolation ON load_papers USING ({COMPANY}) WITH CHECK ({COMPANY})')
    op.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON load_papers TO dispatra_app')

    op.execute("ALTER TABLE email_deliveries ADD COLUMN order_id uuid, ADD COLUMN cc varchar(254) NOT NULL DEFAULT '', ADD COLUMN attachments jsonb NOT NULL DEFAULT '[]'::jsonb")
    op.execute('ALTER TABLE email_deliveries ADD CONSTRAINT email_delivery_order FOREIGN KEY (organization_id, order_id) REFERENCES orders(organization_id, id) ON DELETE CASCADE')
    op.execute('CREATE INDEX ix_email_deliveries_order ON email_deliveries (organization_id, order_id) WHERE order_id IS NOT NULL')
    op.execute('ALTER TABLE email_deliveries ALTER COLUMN requested_by DROP NOT NULL')
    op.execute('ALTER TABLE email_deliveries DROP CONSTRAINT email_delivery_source')
    op.execute('ALTER TABLE email_deliveries ADD CONSTRAINT email_delivery_source CHECK (num_nonnulls(quote_id, notification_id, intake_id, order_id) = 1)')


def downgrade():
    # Keep sent mail history: an older binary cannot represent invoices emailed with load papers.
    op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM email_deliveries WHERE order_id IS NOT NULL OR requested_by IS NULL) THEN RAISE EXCEPTION 'Carrier invoice email history must be archived before downgrade'; END IF; END $$")
    op.execute('ALTER TABLE email_deliveries DROP CONSTRAINT email_delivery_source')
    op.execute('ALTER TABLE email_deliveries ADD CONSTRAINT email_delivery_source CHECK (num_nonnulls(quote_id, notification_id, intake_id) = 1)')
    op.execute('ALTER TABLE email_deliveries ALTER COLUMN requested_by SET NOT NULL')
    op.execute('DROP INDEX ix_email_deliveries_order')
    op.execute('ALTER TABLE email_deliveries DROP CONSTRAINT email_delivery_order')
    op.execute('ALTER TABLE email_deliveries DROP COLUMN order_id, DROP COLUMN cc, DROP COLUMN attachments')
    op.execute('DROP TABLE load_papers')
