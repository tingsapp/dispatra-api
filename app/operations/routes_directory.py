import base64
from uuid import UUID
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from app import auth
from app.models import User
from app.routes import DB, OperationKey
from . import directory, archive
from .common import record, settings, operational_shipper
from .models import Catalog, RateCard, Shipper, Driver, Vehicle
from .schemas import (SettingsView, SettingsUpdate, CatalogCreate, CatalogUpdate, CatalogView,
    RateCreate, RateUpdate, RateView, ShipperData, ShipperUpdate, ShipperView, DriverData,
    DriverUpdate, DriverView, VehicleData, VehicleUpdate, VehicleView, Version, DirectoryPasswordChange, DirectoryPasswordChanged)

router = APIRouter(prefix='/api/v1/companies/{slug}', tags=['Manual setup'])


def page(db, model, actor, after, limit, include_archived=False):
    query = select(model).where(model.organization_id == actor.organization_id).order_by(model.id).limit(limit)
    if hasattr(model, 'archived_at') and not include_archived:
        query = query.where(model.archived_at.is_(None))
    if model is Shipper: query = query.where(Shipper.warehouse.is_not(None))  # skip legacy account-only records
    if after: query = query.where(model.id > after)
    return db.scalars(query).all()


@router.get('/settings', response_model=SettingsView)
def get_settings(slug: str, db: DB, user: User = Depends(auth.dispatcher)):
    return settings(db,user)[0]


@router.put('/settings', response_model=SettingsView)
def put_settings(slug: str, data: SettingsUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_settings(db,user,data,idempotency_key)


@router.post('/pricing/seed', response_model=dict[str,int])
def seed(slug: str, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    from .seeding import seed_pricing
    from .common import command
    return command(db,user,idempotency_key,'pricing-seed',{},lambda: seed_pricing(db,user))


@router.get('/catalog', response_model=list[CatalogView])
def catalog(slug: str, db: DB, after: UUID | None = None, limit: int = Query(100,ge=1,le=200), user: User = Depends(auth.dispatcher)):
    return page(db,Catalog,user,after,limit)


@router.post('/catalog', response_model=CatalogView, status_code=201)
def create_catalog(slug: str, data: CatalogCreate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_catalog(db,user,data,idempotency_key)


@router.put('/catalog/{identity}', response_model=CatalogView)
def edit_catalog(slug: str, identity: UUID, data: CatalogUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_catalog(db,user,data,idempotency_key,identity)


@router.delete('/catalog/{identity}', response_model=dict)
def delete_catalog(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.remove_catalog(db,user,identity,data,idempotency_key)


@router.get('/rate-cards', response_model=list[RateView])
def rates(slug: str, db: DB, after: UUID | None = None, limit: int = Query(100,ge=1,le=200), user: User = Depends(auth.dispatcher)):
    return page(db,RateCard,user,after,limit)


@router.post('/rate-cards', response_model=RateView, status_code=201)
def create_rate(slug: str, data: RateCreate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_rate(db,user,data,idempotency_key)


@router.put('/rate-cards/{identity}', response_model=RateView)
def edit_rate(slug: str, identity: UUID, data: RateUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_rate(db,user,data,idempotency_key,identity)


@router.post('/rate-cards/{identity}/archive', response_model=dict[str, str | int])
def archive_rate(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return archive.archive_rate(db, user, identity, data, idempotency_key)


@router.get('/shippers', response_model=list[ShipperView])
def shippers(slug: str, db: DB, after: UUID | None = None, limit: int = Query(50,ge=1,le=200), include_archived: bool = False, user: User = Depends(auth.dispatcher)):
    return [directory.shipper_view(db,user,row) for row in page(db,Shipper,user,after,limit,include_archived)]


@router.post('/shippers', response_model=ShipperView, status_code=201)
def create_shipper(slug: str, data: ShipperData, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_shipper(db,user,data,idempotency_key)


@router.put('/shippers/{identity}', response_model=ShipperView)
def edit_shipper(slug: str, identity: UUID, data: ShipperUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_shipper(db,user,data,idempotency_key,identity)


@router.post('/shippers/{identity}/archive', response_model=dict[str, str | int])
def archive_shipper(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return archive.archive_shipper(db, user, identity, data, idempotency_key)


@router.get('/vehicles', response_model=list[VehicleView])
def vehicles(slug: str, db: DB, after: UUID | None = None, limit: int = Query(50,ge=1,le=200), include_archived: bool = False, user: User = Depends(auth.dispatcher)):
    return page(db,Vehicle,user,after,limit,include_archived)


@router.post('/vehicles', response_model=VehicleView, status_code=201)
def create_vehicle(slug: str, data: VehicleData, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_vehicle(db,user,data,idempotency_key)


@router.put('/vehicles/{identity}', response_model=VehicleView)
def edit_vehicle(slug: str, identity: UUID, data: VehicleUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_vehicle(db,user,data,idempotency_key,identity)


@router.post('/vehicles/{identity}/archive', response_model=dict[str, str | int])
def archive_vehicle(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return archive.archive_vehicle(db, user, identity, data, idempotency_key)


@router.get('/drivers', response_model=list[DriverView])
def drivers(slug: str, db: DB, after: UUID | None = None, limit: int = Query(50,ge=1,le=200), include_archived: bool = False, user: User = Depends(auth.dispatcher)):
    return [directory.driver_view(db,user,row) for row in page(db,Driver,user,after,limit,include_archived)]


@router.post('/drivers', response_model=DriverView, status_code=201)
def create_driver(slug: str, data: DriverData, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_driver(db,user,data,idempotency_key)


@router.put('/drivers/{identity}', response_model=DriverView)
def edit_driver(slug: str, identity: UUID, data: DriverUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.save_driver(db,user,data,idempotency_key,identity)


@router.post('/drivers/{identity}/archive', response_model=dict[str, str | int])
def archive_driver(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return archive.archive_driver(db, user, identity, data, idempotency_key)


@router.get('/shippers/{identity}', response_model=ShipperView)
def shipper(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    return directory.shipper_view(db,user,operational_shipper(db,user,identity))


@router.get('/drivers/{identity}', response_model=DriverView)
def driver(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    return directory.driver_view(db,user,record(db,Driver,user,identity))


@router.get('/vehicles/{identity}', response_model=VehicleView)
def vehicle(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    return record(db,Vehicle,user,identity)


@router.post('/drivers/{identity}/reset-password', response_model=dict)
def reset_driver(slug: str, identity: UUID, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.reset_driver_password(db,user,identity,idempotency_key)


@router.post('/shippers/{identity}/password', response_model=DirectoryPasswordChanged)
def change_shipper_password(slug: str, identity: UUID, data: DirectoryPasswordChange, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.change_directory_password(db, user, identity, data, idempotency_key, 'shipper')


@router.post('/drivers/{identity}/password', response_model=DirectoryPasswordChanged)
def change_driver_password(slug: str, identity: UUID, data: DirectoryPasswordChange, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return directory.change_directory_password(db, user, identity, data, idempotency_key, 'driver')


@router.get('/shipper/profile', response_model=ShipperView)
def own_shipper(slug: str, db: DB, user: User = Depends(auth.customer)):
    return directory.shipper_view(db,user,operational_shipper(db,user,user.shipper_id))


from .schemas import ShipperProfileUpdate


@router.patch('/shipper/profile', response_model=ShipperView)
def own_shipper_update(slug: str, data: ShipperProfileUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.customer)):
    return directory.update_shipper_profile(db,user,data,idempotency_key)


@router.get('/shipper/drivers', response_model=list[DriverView], tags=['Carrier fleet'])
def carrier_drivers(slug: str, db: DB, user: User = Depends(auth.customer)):
    """Freight: the signed-in carrier's own drivers."""
    return directory.carrier_fleet(db, user, Driver)


@router.post('/shipper/drivers', response_model=DriverView, status_code=201, tags=['Carrier fleet'])
def carrier_create_driver(slug: str, data: DriverData, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.customer)):
    return directory.carrier_save(db, user, Driver, data, idempotency_key)


@router.put('/shipper/drivers/{identity}', response_model=DriverView, tags=['Carrier fleet'])
def carrier_edit_driver(slug: str, identity: UUID, data: DriverUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.customer)):
    return directory.carrier_save(db, user, Driver, data, idempotency_key, identity)


@router.get('/shipper/vehicles', response_model=list[VehicleView], tags=['Carrier fleet'])
def carrier_vehicles(slug: str, db: DB, user: User = Depends(auth.customer)):
    """Freight: the signed-in carrier's own trucks."""
    return directory.carrier_fleet(db, user, Vehicle)


@router.post('/shipper/vehicles', response_model=VehicleView, status_code=201, tags=['Carrier fleet'])
def carrier_create_vehicle(slug: str, data: VehicleData, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.customer)):
    return directory.carrier_save(db, user, Vehicle, data, idempotency_key)


@router.put('/shipper/vehicles/{identity}', response_model=VehicleView, tags=['Carrier fleet'])
def carrier_edit_vehicle(slug: str, identity: UUID, data: VehicleUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.customer)):
    return directory.carrier_save(db, user, Vehicle, data, idempotency_key, identity)


@router.get('/shipper/vehicle-types', response_model=list[dict], tags=['Carrier fleet'])
def carrier_vehicle_types(slug: str, db: DB, user: User = Depends(auth.customer)):
    return directory.carrier_vehicle_types(db, user)


from fastapi.responses import Response
from . import carrier_documents
from fastapi import HTTPException
from .schemas import CarrierDocumentInput, CarrierDocumentView, FeeInvoiceView


@router.get('/shippers/{identity}/documents', response_model=list[CarrierDocumentView])
def list_carrier_documents(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    """A carrier's paperwork, newest first, without the file bytes."""
    return carrier_documents.list_documents(db,user,identity)


@router.post('/shippers/{identity}/documents', response_model=CarrierDocumentView, status_code=201)
def upload_carrier_document(slug: str, identity: UUID, data: CarrierDocumentInput, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Upload a PDF, JPG or PNG up to 5 MB. A new file of the same kind replaces the old one, except Other."""
    return carrier_documents.upload_document(db,user,identity,data,idempotency_key)


@router.get('/carrier-documents/{identity}/file')
def carrier_document_file(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    """The file itself, shown inline in the browser."""
    row = carrier_documents.document_file(db,user,identity)
    name = ''.join(char for char in row.file_name if char.isalnum() or char in ' .-_')[:120] or 'document'
    return Response(base64.b64decode(row.content), media_type=row.media_type,
        headers={'Content-Disposition': f'inline; filename="{name}"', 'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/shipper/documents', response_model=list[CarrierDocumentView], tags=['Carrier fleet'])
def own_carrier_documents(slug: str, db: DB, user: User = Depends(auth.customer)):
    """Freight: the signed-in carrier's own paperwork, newest first, without the file bytes."""
    return carrier_documents.list_documents(db, user, user.shipper_id)


@router.post('/shipper/documents', response_model=CarrierDocumentView, status_code=201, tags=['Carrier fleet'])
def own_carrier_upload(slug: str, data: CarrierDocumentInput, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.customer)):
    """The carrier uploads its own paper (PDF, JPG or PNG up to 5 MB); a new file of the same kind replaces the old one."""
    return carrier_documents.upload_document(db, user, user.shipper_id, data, idempotency_key)


@router.get('/shipper/documents/{identity}/file', tags=['Carrier fleet'])
def own_carrier_document_file(slug: str, identity: UUID, db: DB, user: User = Depends(auth.customer)):
    row = carrier_documents.document_file(db, user, identity)
    if row.carrier_id != user.shipper_id: raise HTTPException(404, 'Record not found.')
    name = ''.join(char for char in row.file_name if char.isalnum() or char in ' .-_')[:120] or 'document'
    return Response(base64.b64decode(row.content), media_type=row.media_type,
        headers={'Content-Disposition': f'inline; filename="{name}"', 'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/shipper/fee-invoices', response_model=list[FeeInvoiceView], tags=['Carrier fleet'])
def own_fee_invoices(slug: str, db: DB, user: User = Depends(auth.customer)):
    """Freight: the signed-in carrier's weekly dispatch fee invoices."""
    from . import fee_invoices
    return fee_invoices.own_invoices(db, user)


@router.delete('/carrier-documents/{identity}', response_model=dict)
def delete_carrier_document(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return carrier_documents.delete_document(db,user,identity,data,idempotency_key)
