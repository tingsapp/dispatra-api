"""Keep what a company account deletion switched off so the platform owner can recover it."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0081_company_account_recovery'
down_revision = '0080_company_account_deletion'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('organizations', sa.Column('deletion_restore', JSONB()))


def downgrade():
    op.drop_column('organizations', 'deletion_restore')
