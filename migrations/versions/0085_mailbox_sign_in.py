"""A company mailbox signs in with an app password or with Microsoft/Google (OAuth); `secret` then holds the sealed tokens."""
from alembic import op

revision = '0085_mailbox_sign_in'
down_revision = '0084_email_reply_order'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE mailbox_connections ADD COLUMN auth_kind VARCHAR(12) NOT NULL DEFAULT 'PASSWORD'")
    op.execute("ALTER TABLE mailbox_connections ADD CONSTRAINT mailbox_auth_kind CHECK (auth_kind IN ('PASSWORD', 'MICROSOFT', 'GOOGLE'))")


def downgrade():
    op.execute("DELETE FROM mailbox_connections WHERE auth_kind <> 'PASSWORD'")
    op.execute('ALTER TABLE mailbox_connections DROP COLUMN auth_kind')
