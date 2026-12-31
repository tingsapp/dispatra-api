"""Platform equipment types (decided 2026-12-31, client/DESIGN.md "Equipment types"): one list the platform owner manages.

Dispatchers and carriers only pick from it. Trucks reference a company `catalog_entries` VEHICLE_TYPE row, so `sync`
copies each platform type into the company's catalogue by `code` when the company reads its list. A company row whose
code is not on the platform list (made before 2026-12-31) stays readable for its trucks but is not offered again.
"""
import re
from datetime import datetime
from uuid import UUID, uuid4
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from app.models import now
from app.routes import DB, OperationKey
from app.services import audit, once
from app.operations.models import Catalog, EquipmentType
from app.operations.schemas import CatalogData
from .routes import Owner


class EquipmentTypeView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version: int
    code: str
    position: int
    active: bool
    data: CatalogData
    updated_at: datetime


class EquipmentTypeSave(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int | None = Field(default=None, description='Required when editing; omit when adding.')
    active: bool = True
    data: CatalogData


def platform_types(db, active_only=False) -> list[EquipmentType]:
    query = select(EquipmentType).order_by(EquipmentType.position, EquipmentType.created_at)
    if active_only: query = query.where(EquipmentType.active.is_(True))
    return list(db.scalars(query))


def sync(db, organization_id) -> set[str]:
    """Copies the platform list into the company's catalogue and returns the platform codes.
    Runs inside the company's own transaction, so tenant row security still applies to the catalogue rows."""
    types = platform_types(db)
    rows = {row.code: row for row in db.scalars(select(Catalog).where(Catalog.organization_id == organization_id, Catalog.kind == 'VEHICLE_TYPE'))}
    for item in types:
        row = rows.get(item.code)
        if row is None:
            db.add(Catalog(organization_id=organization_id, kind='VEHICLE_TYPE', code=item.code, active=item.active, data=item.data))
        elif row.data != item.data or row.active != item.active:
            row.data, row.active = item.data, item.active
            row.version += 1
    db.flush()
    return {item.code for item in types}


def code_for(name: str, taken: set[str]) -> str:
    base = re.sub(r'[^A-Z0-9]+', '_', name.upper()).strip('_')[:50] or 'EQUIPMENT'
    code, n = base, 2
    while code in taken: code, n = f'{base}_{n}', n + 1
    return code


def validate(data: CatalogData):
    if not data.road_profile: raise HTTPException(422, 'Enter outside length, width, height and loaded weight.')


def save(db, actor, data: EquipmentTypeSave, key, identity: UUID | None = None):
    def run():
        validate(data.data)
        values = data.data.model_dump(mode='json')
        if identity:
            row = db.scalar(select(EquipmentType).where(EquipmentType.id == identity).with_for_update())
            if row is None: raise HTTPException(404, 'Equipment type not found.')
            if data.version != row.version: raise HTTPException(409, 'This equipment type changed. Reload before saving.')
            row.data, row.active, row.version, row.updated_at = values, data.active, row.version + 1, now()
            audit(db, actor, 'equipment_type.updated', row.id, None)
        else:
            existing = platform_types(db)
            row = EquipmentType(id=uuid4(), code=code_for(data.data.name, {item.code for item in existing}),
                position=max((item.position for item in existing), default=-1) + 1, active=data.active, data=values)
            db.add(row)
            audit(db, actor, 'equipment_type.created', row.id, None)
        db.flush()
        return EquipmentTypeView.model_validate(row).model_dump(mode='json')
    return once(db, actor, key, 'equipment-type:' + str(identity or 'new'), data.model_dump(mode='json'), run)


router = APIRouter(prefix='/api/v1/platform/equipment-types', tags=['Platform equipment types'])


@router.get('', response_model=list[EquipmentTypeView])
def list_types(db: DB, user: Owner):
    return platform_types(db)


@router.post('', response_model=EquipmentTypeView, status_code=201)
def create_type(data: EquipmentTypeSave, db: DB, idempotency_key: OperationKey, user: Owner):
    return save(db, user, data, idempotency_key)


@router.put('/{identity}', response_model=EquipmentTypeView)
def edit_type(identity: UUID, data: EquipmentTypeSave, db: DB, idempotency_key: OperationKey, user: Owner):
    return save(db, user, data, idempotency_key, identity)
