"""Platform equipment types, and fee invoices emailed to the carrier (decided 2026-12-31, client/DESIGN.md).

`equipment_types` is one platform list (Dry van, Reefer, Flatbed…) the platform owner manages in the admin console. Every
company reads it; only the owner writes it. Each company keeps its own `catalog_entries` VEHICLE_TYPE rows because trucks
reference them: the API copies each platform type into the company's catalogue by `code` when a dispatcher or carrier
reads the list. Company rows with other codes stay readable for the trucks that use them but are not offered again.

A fee invoice email is an `email_deliveries` row with `fee_invoice_id`, the invoice PDF attached, sent by the email worker
from the company mailbox.
"""
import json
from alembic import op

revision = '0090_equipment_fee_mail'
down_revision = '0089_load_papers'
branch_labels = None
depends_on = None

OWNER = ("current_setting('app.platform',true) = 'true' AND coalesce(current_setting('app.organization_id',true),'') = '' "
    "AND coalesce(current_setting('app.shipper_id',true),'') = '' AND coalesce(current_setting('app.driver_id',true),'') = ''")


def kind(name, description, length_cm, width_cm, height_cm, payload_kg, pallets, road, equipment=()):
    volume = round(float(length_cm) * float(width_cm) * float(height_cm) / 1_000_000, 2)
    return {'name': name, 'description': description, 'amount': '0', 'taxable': True, 'fuel_eligible': True, 'exclusive_vehicle': False,
        'length_cm': length_cm, 'width_cm': width_cm, 'height_cm': height_cm, 'volume_m3': str(volume), 'payload_kg': payload_kg,
        'pallet_capacity': pallets, 'equipment': list(equipment), 'required_equipment': [], 'required_crew': 1, 'load_sizes': ['FTL', 'LTL'],
        'road_profile': {'length_m': road[0], 'width_m': road[1], 'height_m': road[2], 'gross_weight_kg': road[3], 'axle_weight_kg': None}}


TRAILER = ('22.86', '2.5908', '4.1148', 36288)
SEED = [
    ('DRY_VAN_53FT', kind('Dry van', 'Enclosed 53 ft semi-trailer for full truckload freight.', '1600.2', '254', '279.4', '20411.66', 26, TRAILER)),
    ('REFRIGERATED_TRAILER', kind('Reefer', 'Insulated 53 ft semi-trailer with a refrigeration unit.', '1584.96', '246.38', '259.08', '18506.57', 26, TRAILER, ['REFRIGERATION'])),
    ('FLATBED_TRAILER', kind('Flatbed', 'Open-deck 48–53 ft semi-trailer for steel, lumber and machinery.', '1615.44', '259.08', '259.08', '21772.43', 26, TRAILER, ['OPEN_DECK'])),
    ('STEP_DECK', kind('Step deck', 'Drop-deck semi-trailer for tall freight that will not fit a flatbed.', '1615.44', '259.08', '304.8', '21772.43', 26, TRAILER, ['OPEN_DECK'])),
    ('BOX_TRUCK', kind('Box truck', 'Straight truck with an enclosed 26 ft dry box.', '789.94', '246.38', '261.62', '4535.92', 12, ('10.9728', '2.5908', '4.2', 11794), ['LIFTGATE'])),
    ('REFRIGERATED_TRUCK', kind('Reefer box truck', 'Straight truck with an insulated box and reefer unit.', '487.68', '220.98', '205.74', '1646.54', 8, ('8.2296', '2.4384', '3.6576', 7938), ['REFRIGERATION'])),
    ('FLATBED_TRUCK', kind('Flatbed truck', 'Straight truck with an open deck.', '731.52', '243.84', '259.08', '4535.92', 12, ('10.9728', '2.5908', '4.2', 11794), ['OPEN_DECK'])),
]


def upgrade():
    op.execute("""CREATE TABLE equipment_types (
        id uuid PRIMARY KEY,
        code varchar(60) NOT NULL UNIQUE,
        position integer NOT NULL DEFAULT 0,
        active boolean NOT NULL DEFAULT true,
        data jsonb NOT NULL,
        version integer NOT NULL DEFAULT 1,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )""")
    for position, (code, data) in enumerate(SEED):
        op.execute(f"INSERT INTO equipment_types (id, code, position, data) VALUES (gen_random_uuid(), '{code}', {position}, '{json.dumps(data)}'::jsonb)")
    op.execute('ALTER TABLE equipment_types ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE equipment_types FORCE ROW LEVEL SECURITY')
    op.execute('CREATE POLICY everyone_reads ON equipment_types FOR SELECT USING (true)')
    op.execute(f'CREATE POLICY owner_inserts ON equipment_types FOR INSERT WITH CHECK ({OWNER})')
    op.execute(f'CREATE POLICY owner_updates ON equipment_types FOR UPDATE USING ({OWNER}) WITH CHECK ({OWNER})')
    op.execute('GRANT SELECT, INSERT, UPDATE ON equipment_types TO dispatra_app')

    op.execute('ALTER TABLE email_deliveries ADD COLUMN fee_invoice_id uuid')
    op.execute('ALTER TABLE email_deliveries ADD CONSTRAINT email_delivery_fee_invoice FOREIGN KEY (organization_id, fee_invoice_id) REFERENCES fee_invoices(organization_id, id) ON DELETE CASCADE')
    op.execute('CREATE INDEX ix_email_deliveries_fee_invoice ON email_deliveries (organization_id, fee_invoice_id) WHERE fee_invoice_id IS NOT NULL')
    op.execute('ALTER TABLE email_deliveries DROP CONSTRAINT email_delivery_source')
    op.execute('ALTER TABLE email_deliveries ADD CONSTRAINT email_delivery_source CHECK (num_nonnulls(quote_id, notification_id, intake_id, order_id, fee_invoice_id) = 1)')


def downgrade():
    # Keep sent mail history: an older binary cannot represent emailed fee invoices.
    op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM email_deliveries WHERE fee_invoice_id IS NOT NULL) THEN RAISE EXCEPTION 'Fee invoice email history must be archived before downgrade'; END IF; END $$")
    op.execute('ALTER TABLE email_deliveries DROP CONSTRAINT email_delivery_source')
    op.execute('ALTER TABLE email_deliveries ADD CONSTRAINT email_delivery_source CHECK (num_nonnulls(quote_id, notification_id, intake_id, order_id) = 1)')
    op.execute('DROP INDEX ix_email_deliveries_fee_invoice')
    op.execute('ALTER TABLE email_deliveries DROP CONSTRAINT email_delivery_fee_invoice')
    op.execute('ALTER TABLE email_deliveries DROP COLUMN fee_invoice_id')
    # Company catalogue copies stay; only the platform list goes.
    op.execute('DROP TABLE equipment_types')
