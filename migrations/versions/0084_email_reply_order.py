"""An email that replies about an existing Order (by thread or by its number) remembers that Order for dispatch review."""
from alembic import op

revision = '0084_email_reply_order'
down_revision = '0083_remove_driver_shift'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('ALTER TABLE email_intakes ADD COLUMN reply_to_order_id UUID')
    op.execute('''ALTER TABLE email_intakes ADD CONSTRAINT email_intakes_reply_order FOREIGN KEY (organization_id, reply_to_order_id)
        REFERENCES orders (organization_id, id)''')


def downgrade():
    op.execute('ALTER TABLE email_intakes DROP CONSTRAINT email_intakes_reply_order')
    op.execute('ALTER TABLE email_intakes DROP COLUMN reply_to_order_id')
