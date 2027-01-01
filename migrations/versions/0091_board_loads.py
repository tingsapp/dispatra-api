"""Load board drafts and the Test Load Board connector.

`board_loads` keeps one row per board listing found near a company's truck; dispatchers read them on the Monitor. The
`testboard` provider is enabled so companies can connect the stand-in board.
"""
from alembic import op

revision = '0091_board_loads'
down_revision = '0090_equipment_fee_mail'
branch_labels = None
depends_on = None

COMPANY = """(organization_id::text = nullif(current_setting('app.organization_id', true), '') OR current_setting('app.platform', true) = 'true')
AND coalesce(current_setting('app.shipper_id', true), '') = '' AND coalesce(current_setting('app.driver_id', true), '') = ''"""


OLD_PROVIDERS = "'rose-rocket','cartoncloud','truckmate','mcleod','aljex','turvo','samsara'"


def upgrade():
    op.execute('ALTER TABLE connector_connections DROP CONSTRAINT connector_connections_provider_check')
    op.execute(f"ALTER TABLE connector_connections ADD CONSTRAINT connector_connections_provider_check CHECK(provider IN ({OLD_PROVIDERS},'testboard'))")
    op.execute("""CREATE TABLE board_loads (
        id uuid PRIMARY KEY,
        organization_id uuid NOT NULL REFERENCES organizations(id),
        version integer NOT NULL,
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        connection_id uuid NOT NULL,
        provider varchar(30) NOT NULL,
        external_id varchar(120) NOT NULL,
        status varchar(12) NOT NULL CONSTRAINT board_loads_status CHECK (status IN ('NEW','DISMISSED','EXPIRED')),
        vehicle_id uuid NOT NULL,
        driver_id uuid,
        deadhead_miles integer NOT NULL,
        pickup_at timestamptz NOT NULL,
        expires_at timestamptz,
        seen_at timestamptz NOT NULL,
        load jsonb NOT NULL,
        UNIQUE (organization_id, id),
        CONSTRAINT board_loads_one_per_listing UNIQUE (organization_id, provider, external_id),
        FOREIGN KEY (organization_id, connection_id) REFERENCES connector_connections(organization_id, id),
        FOREIGN KEY (organization_id, vehicle_id) REFERENCES vehicles(organization_id, id),
        FOREIGN KEY (organization_id, driver_id) REFERENCES drivers(organization_id, id)
    )""")
    op.execute('CREATE INDEX ix_board_loads_organization_id ON board_loads (organization_id)')
    op.execute("CREATE INDEX ix_board_loads_new ON board_loads (organization_id, pickup_at) WHERE status = 'NEW'")
    op.execute('ALTER TABLE board_loads ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE board_loads FORCE ROW LEVEL SECURITY')
    op.execute(f'CREATE POLICY tenant_isolation ON board_loads USING ({COMPANY}) WITH CHECK ({COMPANY})')
    op.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON board_loads TO dispatra_app')
    op.execute("INSERT INTO connector_providers(id,provider,enabled,version,updated_at) VALUES ('d5150000-0000-4000-8000-000000000011','testboard',true,1,now()) ON CONFLICT(provider) DO NOTHING")


def downgrade():
    # Refuses while a Test Load Board connection exists instead of deleting it.
    op.execute('DROP TABLE board_loads')
    op.execute('ALTER TABLE connector_connections DROP CONSTRAINT connector_connections_provider_check')
    op.execute(f"ALTER TABLE connector_connections ADD CONSTRAINT connector_connections_provider_check CHECK(provider IN ({OLD_PROVIDERS}))")
    op.execute("DELETE FROM connector_providers WHERE provider = 'testboard'")
