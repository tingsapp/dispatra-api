"""A pickup has a ready time only: clear the latest pickup time saved on existing Orders, which no form shows but alerts and route planning enforced."""
from alembic import op

revision = '0082_pickup_ready_time_only'
down_revision = '0081_company_account_recovery'
branch_labels = None
depends_on = None


def upgrade():
    # Operational copies only; the booking snapshot keeps what was originally sent.
    op.execute("""
        UPDATE orders
        SET facts = jsonb_set(facts, '{stops}', (
            SELECT jsonb_agg(CASE WHEN stop->>'kind' = 'PICKUP' THEN stop - 'window_end' ELSE stop END ORDER BY position)
            FROM jsonb_array_elements(facts->'stops') WITH ORDINALITY AS item(stop, position)
        ))
        WHERE EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'stops') AS stop WHERE stop->>'kind' = 'PICKUP' AND stop ? 'window_end')
    """)
    op.execute("UPDATE order_stops SET data = data - 'window_end' WHERE kind = 'PICKUP' AND data ? 'window_end'")


def downgrade():
    # The cleared times were never shown or editable; nothing to restore.
    pass
