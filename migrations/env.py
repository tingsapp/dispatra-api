import os
from alembic import context
from sqlalchemy import create_engine
from app.models import Base
from app.support import models as support_models
from app.company_billing import models as company_billing_models
from app.operations import models as operational_models
from app.intake import models as intake_models
from app.integrations import models as integration_models
from app.connectors import models as connector_models
from app.loadboard import models as load_board_models
from app.agents import models as agent_models
from app.order_watch import models as order_watch_models
engine = create_engine(os.environ['MIGRATION_DATABASE_URL'])
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction(): context.run_migrations()
