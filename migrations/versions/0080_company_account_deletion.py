"""Record a dispatcher's company account deletion and its reason."""
from alembic import op
import sqlalchemy as sa

revision = '0080_company_account_deletion'
down_revision = '0079_service_window_hours'
branch_labels = None
depends_on = None

REASONS = "('NOT_NEEDED','TOO_EXPENSIVE','MISSING_FEATURES','SWITCHING','BUSINESS_CLOSED','OTHER')"


def upgrade():
    op.add_column('organizations', sa.Column('deleted_at', sa.DateTime(timezone=True)))
    op.add_column('organizations', sa.Column('deletion_reason', sa.String(length=40)))
    op.add_column('organizations', sa.Column('deletion_note', sa.Text(), nullable=False, server_default=''))
    op.create_check_constraint('organization_deletion', 'organizations',
        f"(deleted_at IS NULL AND deletion_reason IS NULL) OR (deleted_at IS NOT NULL AND NOT active AND deletion_reason IN {REASONS})")


def downgrade():
    op.drop_constraint('organization_deletion', 'organizations', type_='check')
    op.drop_column('organizations', 'deletion_note')
    op.drop_column('organizations', 'deletion_reason')
    op.drop_column('organizations', 'deleted_at')
