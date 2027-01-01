from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field


class BoardPlace(BaseModel):
    city: str
    state: str = ''
    country: str = ''
    lat: float
    lng: float


class BoardWindow(BaseModel):
    earliest: datetime
    latest: datetime | None = None


class BoardEquipment(BaseModel):
    code: str = ''
    name: str = ''


class BoardRate(BaseModel):
    amount: float
    currency: Literal['USD', 'CAD']
    per_mile: float | None = None


class BoardBroker(BaseModel):
    name: str
    contact: str = ''
    phone: str = ''
    email: str = ''
    mc: str = ''


class BoardListing(BaseModel):
    """A board load in Dispatra's shape, as the board listed it when last seen."""
    external_id: str
    posted_at: datetime | None = None
    expires_at: datetime | None = None
    origin: BoardPlace
    destination: BoardPlace
    pickup: BoardWindow
    delivery: BoardWindow | None = None
    equipment: BoardEquipment
    load_type: Literal['FULL', 'PARTIAL']
    length_ft: float | None = None
    weight_lbs: float | None = None
    commodity: str = ''
    trip_miles: float | None = None
    rate: BoardRate
    broker: BoardBroker
    comments: str = ''
    test: bool = False


class DraftTruck(BaseModel):
    vehicle_id: UUID
    unit_number: str
    driver_id: UUID | None = None
    driver_name: str | None = None
    carrier_id: UUID | None = None
    carrier_name: str | None = None


class BoardDraftView(BaseModel):
    id: UUID
    version: int
    status: Literal['NEW', 'DISMISSED', 'EXPIRED']
    provider: str
    board: str
    deadhead_miles: int
    found_at: datetime
    seen_at: datetime
    listing: BoardListing
    truck: DraftTruck


class BoardConnectionState(BaseModel):
    provider: str
    name: str
    status: str
    last_sync_at: datetime | None = None
    error: str | None = None


class LoadBoardView(BaseModel):
    """Drafts for the Monitor, nearest pickup first, and the connected boards' search state."""
    boards: list[BoardConnectionState]
    drafts: list[BoardDraftView]
    added: int = Field(default=0, description='Drafts this request found.')


class DraftAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=1)
