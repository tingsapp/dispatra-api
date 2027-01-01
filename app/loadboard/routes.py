"""Dispatcher endpoints for load board drafts. Reading drafts runs a search when the last one is older than five minutes."""
from typing import Annotated
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from app import auth
from app.models import User
from app.routes import DB
from app.security import rate_limit
from app.connectors.catalog import BY_ID, LOAD_BOARDS
from app.connectors.models import Connection
from app.operations.models import Driver, Shipper, Vehicle
from app.services import audit
from . import scout
from .models import BoardLoad
from .schemas import BoardDraftView, DraftAction, LoadBoardView

router = APIRouter(prefix='/api/v1/companies/{slug}/load-board', tags=['Load board'])
Dispatcher = Annotated[User, Depends(auth.dispatcher)]

MESSAGES = {
    'UNAUTHORIZED': 'The board refused the saved API key. Reconnect it under Integration.',
    'FORBIDDEN': 'The board refused the saved API key. Reconnect it under Integration.',
    'RATE_LIMITED': 'The board is limiting requests. Dispatra will search again in a few minutes.',
}


def _draft(row, vehicles, drivers, carriers):
    vehicle, driver = vehicles.get(row.vehicle_id), drivers.get(row.driver_id)
    carrier = carriers.get(vehicle.carrier_id) if vehicle and vehicle.carrier_id else None
    return BoardDraftView(id=row.id, version=row.version, status=row.status, provider=row.provider, board=BY_ID[row.provider].name,
        deadhead_miles=row.deadhead_miles, found_at=row.created_at, seen_at=row.seen_at, listing=row.load,
        truck={'vehicle_id': row.vehicle_id, 'unit_number': (vehicle.data or {}).get('unit_number') or vehicle.number if vehicle else '',
            'driver_id': row.driver_id, 'driver_name': driver.name if driver else None,
            'carrier_id': carrier.id if carrier else None, 'carrier_name': carrier.name if carrier else None})


def views(db, organization_id, rows):
    def by_id(model, ids):
        ids = {i for i in ids if i}
        return {item.id: item for item in db.scalars(select(model).where(model.organization_id == organization_id, model.id.in_(ids)))} if ids else {}
    vehicles = by_id(Vehicle, [row.vehicle_id for row in rows])
    drivers = by_id(Driver, [row.driver_id for row in rows])
    carriers = by_id(Shipper, [v.carrier_id for v in vehicles.values()])
    return [_draft(row, vehicles, drivers, carriers) for row in rows]


def state(db, user, added=0):
    boards = db.scalars(select(Connection).where(Connection.organization_id == user.organization_id, Connection.provider.in_(LOAD_BOARDS),
        Connection.status != 'DISCONNECTED').order_by(Connection.provider)).all()
    rows = db.scalars(select(BoardLoad).where(BoardLoad.organization_id == user.organization_id, BoardLoad.status == 'NEW')
        .order_by(BoardLoad.pickup_at, BoardLoad.deadhead_miles, BoardLoad.id).limit(100)).all()
    return LoadBoardView(added=added, drafts=views(db, user.organization_id, rows), boards=[{'provider': row.provider, 'name': BY_ID[row.provider].name,
        'status': row.status, 'last_sync_at': row.last_sync_at,
        'error': MESSAGES.get(row.last_error, 'Could not reach the board. Dispatra will try again in a few minutes.') if row.last_error else None}
        for row in boards])


@router.get('', response_model=LoadBoardView)
def drafts(slug: str, db: DB, user: Dispatcher):
    return state(db, user, scout.scout(db, user.organization_id))


@router.post('/refresh', response_model=LoadBoardView)
def refresh(slug: str, db: DB, user: Dispatcher):
    rate_limit(f'load-board-refresh:{user.organization_id}', 6)
    return state(db, user, scout.scout(db, user.organization_id, force=True))


@router.post('/drafts/{draft_id}/dismiss', response_model=BoardDraftView)
def dismiss(slug: str, draft_id: UUID, data: DraftAction, db: DB, user: Dispatcher):
    row = db.scalar(select(BoardLoad).where(BoardLoad.organization_id == user.organization_id, BoardLoad.id == draft_id).with_for_update())
    if row is None: raise HTTPException(404, 'Draft not found.')
    if row.version != data.version: raise HTTPException(409, 'This draft changed. Reload before continuing.')
    if row.status != 'NEW': raise HTTPException(409, 'This draft is no longer open.')
    row.status = 'DISMISSED'; row.version += 1
    audit(db, user, 'board_load.dismissed', row.id, user.organization_id)
    db.flush()
    return views(db, user.organization_id, [row])[0]
