from datetime import datetime
from uuid import UUID
from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.models import Base
from app.operations.models import TenantRecord


class BoardLoad(TenantRecord, Base):
    """One load a connected board listed near one of the company's trucks (0091). NEW drafts show on the Monitor until the
    dispatcher dismisses them or the board stops listing them (EXPIRED)."""
    __tablename__ = 'board_loads'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        UniqueConstraint('organization_id', 'provider', 'external_id', name='board_loads_one_per_listing'),
        ForeignKeyConstraint(['organization_id', 'connection_id'], ['connector_connections.organization_id', 'connector_connections.id']),
        ForeignKeyConstraint(['organization_id', 'vehicle_id'], ['vehicles.organization_id', 'vehicles.id']),
        ForeignKeyConstraint(['organization_id', 'driver_id'], ['drivers.organization_id', 'drivers.id']),
        CheckConstraint("status IN ('NEW','DISMISSED','EXPIRED')", name='board_loads_status'))
    connection_id: Mapped[UUID]
    provider: Mapped[str] = mapped_column(String(30))
    external_id: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(12), default='NEW')
    vehicle_id: Mapped[UUID]
    driver_id: Mapped[UUID | None]
    deadhead_miles: Mapped[int]
    pickup_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    load: Mapped[dict] = mapped_column(JSONB)
