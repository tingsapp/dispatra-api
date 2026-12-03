"""Service time windows: a service whose code or name states its hours (RUSH_4H, PRIORITY_2H, "Rush Expedited (2-Hour)") gets that window; other services (Same-Day, Direct) stay without one."""
import json
import re

from alembic import op
from sqlalchemy import text

revision = '0079_service_window_hours'
down_revision = '0078_liftgate_dropoff'
branch_labels = None
depends_on = None

CODE = re.compile(r'(?:^|_)(\d{1,2})_?H(?:OURS?|RS?)?$', re.I)
NAME = re.compile(r'\b(\d{1,2})[\s-]?(?:hours?|hrs?|h)\b', re.I)


def stated_hours(code, name):
    match = CODE.search(code or '') or NAME.search(name or '')
    hours = int(match.group(1)) if match else None
    return hours if hours and 1 <= hours <= 12 else None


def upgrade():
    connection = op.get_bind()
    rows = connection.execute(text("SELECT id, code, data FROM catalog_entries WHERE kind = 'SERVICE' AND NOT data ? 'window_hours'"))
    for identity, code, data in rows:
        if hours := stated_hours(code, data.get('name')):
            connection.execute(text('UPDATE catalog_entries SET data = CAST(:data AS jsonb), version = version + 1, updated_at = now() WHERE id = :id'),
                {'id': identity, 'data': json.dumps({**data, 'window_hours': hours})})


def downgrade():
    op.get_bind().execute(text("UPDATE catalog_entries SET data = data - 'window_hours' WHERE kind = 'SERVICE'"))
