"""Company settings, catalogues, and transactional profile/account administration."""
import secrets
from uuid import uuid4
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select, delete, func
from app.models import User, LoginSession, Organization, now
from app.security import hash_password
from app.services import audit
from .models import Catalog, RateCard, Shipper, ShipperRateCard, Driver, Vehicle, Route, Settings, DutySession
from .identifiers import issue_number, vehicle_number
from .schemas import SettingsView, CatalogView, RateView
from .common import record, version, company_lock, command, changed, dump, settings, operational_shipper, located

# Older clients omit these lists; keep the saved values instead of resetting them to defaults.
PRESERVED_WHEN_OMITTED = ('work_hours', 'holidays', 'spread_work', 'dispatch_fee_percent', 'invoice_week_ends', 'invoice_due_days')


def save_settings(db, actor, data, key):
    def run():
        company_lock(db, actor)
        row, _ = settings(db, actor)
        version(row, data.version)
        if data.data.default_service_id:
            service = db.get(Catalog, data.data.default_service_id)
            if service is None or service.organization_id != actor.organization_id or service.kind != 'SERVICE' or not service.active:
                raise HTTPException(422, 'Choose an active service level as the default.')
        if data.data.default_package_type_id:
            package = db.get(Catalog, data.data.default_package_type_id)
            if package is None or package.organization_id != actor.organization_id or package.kind != 'PACKAGE_TYPE' or not package.active:
                raise HTTPException(422, 'Choose an active package type as the default.')
        values = data.data.model_dump(mode='json')
        if 'tms_workspace' not in data.data.model_fields_set:
            values['tms_workspace'] = row.data.get('tms_workspace', False)
        if values['dispatch_mode'] == 'AUTO' and row.data.get('dispatch_mode', 'MANUAL') != 'AUTO' and values['tms_workspace']:
            from .dispatch_mode import require_connected_tms
            require_connected_tms(db, actor)
        if 'tms_workspace' in data.data.model_fields_set:
            from .tms_pricing import apply_workspace_rate
            apply_workspace_rate(db, actor, row, values['tms_workspace'])
        for field in PRESERVED_WHEN_OMITTED:
            if field not in data.data.model_fields_set and field in row.data:
                values[field] = row.data[field]
        row.data = values
        db.get(Organization, actor.organization_id).name = data.data.company_name
        changed(db, actor, row, 'settings.updated')
        return SettingsView.model_validate(row).model_dump(mode='json')
    payload = data.model_dump(mode='json')
    if 'tms_workspace' not in data.data.model_fields_set: payload['data'].pop('tms_workspace')
    for field in PRESERVED_WHEN_OMITTED:
        if field not in data.data.model_fields_set: payload['data'].pop(field)
    return command(db, actor, key, 'settings', payload, run)


def save_catalog(db, actor, data, key, identity=None):
    def run():
        company_lock(db, actor)
        row = record(db, Catalog, actor, identity, True) if identity else None
        if row:
            version(row, data.version)
            if not row.active: raise HTTPException(409, 'Deleted catalogue entry cannot be edited.')
        kind = row.kind if row else data.kind
        values = data.data.model_dump(mode='json')
        if 'road_profile' not in data.data.model_fields_set:
            values.pop('road_profile', None)
            if row and 'road_profile' in row.data: values['road_profile'] = row.data['road_profile']
        # Clients that do not send load sizes keep the saved ones.
        if 'load_sizes' not in data.data.model_fields_set and row and 'load_sizes' in row.data: values['load_sizes'] = row.data['load_sizes']
        if kind == 'VEHICLE_TYPE' and not values.get('road_profile'):
            raise HTTPException(422, 'Enter outside length, width, height and loaded weight.')
        if values.get('road_profile') and kind != 'VEHICLE_TYPE':
            raise HTTPException(422, 'Truck routing measurements belong to a Vehicle Type.')
        if values.get('road_profile'):
            gross = values['road_profile']['gross_weight_kg']
            payloads = db.scalars(select(Vehicle.data['payload_kg'].astext).where(
                Vehicle.organization_id == actor.organization_id, Vehicle.type_id == identity,
                Vehicle.archived_at.is_(None))).all() if identity else []
            from decimal import Decimal
            if any(Decimal(payload) > gross for payload in payloads) or (values.get('payload_kg') and Decimal(values['payload_kg']) > gross):
                raise HTTPException(422, 'Loaded weight must cover this type’s vehicle payloads.')
        if row:
            profile_changed = values.get('road_profile') != row.data.get('road_profile')
            legacy_disabled = 'road_profile' in values and 'road_profile' not in row.data
            if profile_changed or legacy_disabled:
                active = select(Route.id).join(Vehicle, (Vehicle.id == Route.vehicle_id) &
                    (Vehicle.organization_id == Route.organization_id)).where(Route.organization_id == actor.organization_id,
                    Vehicle.organization_id == actor.organization_id, Vehicle.type_id == row.id,
                    Route.status.in_(['PLANNED', 'IN_PROGRESS']))
                if not profile_changed:
                    active = active.where(Vehicle.data['road_profile'].astext.is_not(None))
                if db.scalar(active.limit(1)):
                    from .travel import dispatch_provider
                    # Initial setup does not replace an existing truck profile or rebuild a Google-planned trip.
                    first_setup = (not row.data.get('road_profile') and bool(values.get('road_profile'))
                        and dispatch_provider() not in {'tomtom', 'openrouteservice'}
                        and not db.scalar(active.where(Vehicle.data['road_profile'].astext.is_not(None)).limit(1)))
                    if not first_setup:
                        raise HTTPException(409, 'Vehicles of this type are on active routes. Finish them before changing sizes.')
        if row:
            row.data = values
            changed(db, actor, row, 'catalog.updated')
        else:
            row = Catalog(organization_id=actor.organization_id, kind=kind, code=data.code, data=values)
            db.add(row); db.flush()
            audit(db, actor, 'catalog.created', row.id, actor.organization_id)
        return CatalogView.model_validate(row).model_dump(mode='json')
    payload = data.model_dump(mode='json')
    if 'road_profile' not in data.data.model_fields_set: payload['data'].pop('road_profile', None)
    return command(db, actor, key, 'catalog:' + str(identity or 'new'), payload, run)


def save_rate(db, actor, data, key, identity=None):
    def run():
        company_lock(db, actor)
        if data.is_default and not getattr(data, 'active', True): raise HTTPException(422, 'Default rate card must be active.')
        if data.is_default:
            for old in db.scalars(select(RateCard).where(RateCard.organization_id == actor.organization_id, RateCard.is_default.is_(True))):
                if old.id != identity:
                    old.is_default = False
                    changed(db, actor, old, 'rate.default_removed')
        if identity:
            row = record(db, RateCard, actor, identity, True)
            version(row, data.version)
            if not row.active: raise HTTPException(409, 'Archived Rate Card cannot be edited.')
            row.data = data.data.model_dump(mode='json')
            row.is_default, row.active = data.is_default, data.active
            changed(db, actor, row, 'rate.updated')
        else:
            row = RateCard(organization_id=actor.organization_id, code=data.code, is_default=data.is_default, data=data.data.model_dump(mode='json'))
            db.add(row); db.flush()
            audit(db, actor, 'rate.created', row.id, actor.organization_id)
        return RateView.model_validate(row).model_dump(mode='json')
    return command(db, actor, key, 'rate:' + str(identity or 'new'), data.model_dump(mode='json'), run)


def remove_catalog(db, actor, identity, data, key):
    def run():
        row = record(db, Catalog, actor, identity, True)
        version(row, data.version)
        if str(row.id) == str(settings(db, actor)[1].default_service_id):
            raise HTTPException(409, 'Set another service level as Default before deleting this one.')
        if str(row.id) == str(settings(db, actor)[1].default_package_type_id):
            raise HTTPException(409, 'Set another package type as Default before deleting this one.')
        row.active = False
        changed(db, actor, row, 'catalog.deleted')
        return {'id': str(row.id), 'version': row.version}
    return command(db, actor, key, 'catalog-delete:' + str(identity), data.model_dump(), run)


def default_rate(db, actor):
    return db.scalar(select(RateCard).where(RateCard.organization_id == actor.organization_id, RateCard.is_default.is_(True), RateCard.active.is_(True)))


def shipper_rate_ids(db, actor, row):
    """Attached Rate Cards in the dispatcher's order; older rows without links fall back to the single card."""
    ids = db.scalars(select(ShipperRateCard.rate_card_id).where(ShipperRateCard.organization_id == actor.organization_id,
        ShipperRateCard.shipper_id == row.id).order_by(ShipperRateCard.position)).all()
    return list(ids) or ([row.rate_card_id] if row.rate_card_id else [])


def shipper_view(db, actor, row):
    """`rate_card_name` is the Shipper's first (default) attached card, else the company Default.
    `rate_card_ids`/`rate_card_names` list every attached card in order; Orders use the one for their load size."""
    card = record(db, RateCard, actor, row.rate_card_id) if row.rate_card_id else default_rate(db, actor)
    ids = shipper_rate_ids(db, actor, row)
    rates = {rate.id: rate.data for rate in db.scalars(select(RateCard).where(
        RateCard.organization_id == actor.organization_id, RateCard.id.in_(ids)))} if ids else {}
    from .orders import company_scope
    driver_name = None
    if row.assigned_driver_id:
        with company_scope(db, actor):
            driver_name = db.scalar(select(Driver.name).where(Driver.organization_id == actor.organization_id,
                Driver.id == row.assigned_driver_id))
    return jsonable_encoder({**{k: v for k, v in dump(row).items() if k not in {'contact_name', 'address'}},
        'rate_card_name': card.data['name'] if card else None, 'rate_card_ids': ids,
        'rate_card_names': [rates[identity]['name'] for identity in ids if identity in rates],
        'rate_card_load_sizes': [rates[identity].get('load_size', 'LTL') for identity in ids if identity in rates], 'assigned_driver_name': driver_name})


def save_shipper(db, actor, data, key, identity=None):
    password = None
    # The warehouse is the shipper's default pickup, so it must be on the map.
    # A freight carrier may have none.
    if identity and data.data.warehouse: data = data.model_copy(update={'data': data.data.model_copy(update={'warehouse': located(data.data.warehouse, 'warehouse address')})})
    elif not identity and data.warehouse: data = data.model_copy(update={'warehouse': located(data.warehouse, 'warehouse address')})
    def run():
        nonlocal password
        company_lock(db, actor)
        payload = data.data if identity else data
        if identity:
            row = customer = operational_shipper(db, actor, identity, True); version(row, data.version)
            if row.archived_at: raise HTTPException(409, 'Archived Shipper cannot be edited.')
            user = db.scalar(select(User).where(User.shipper_id == identity, User.organization_id == actor.organization_id).with_for_update())
        else:
            identity_new = uuid4()
            row = customer = Shipper(id=identity_new, organization_id=actor.organization_id,
                number=issue_number(db, actor, Shipper, 'S'), name=payload.name)
            db.add(row); db.flush()  # the account row references shippers
            password = secrets.token_urlsafe(18)
            user = User(organization_id=actor.organization_id, shipper_id=identity_new, scope=str(actor.organization_id),
                role='SHIPPER', password_hash=hash_password(password), login_id=payload.email)
            db.add(user)
        if identity and data.status is not None:
            customer.status = data.status
            user.active = data.status != 'INACTIVE'
            if not user.active: db.execute(delete(LoginSession).where(LoginSession.user_id == user.id))
        # Older clients that omit the new field preserve the saved assignment.
        selected = payload.assigned_driver_id if 'assigned_driver_id' in payload.model_fields_set or not identity else row.assigned_driver_id
        if selected and (not identity or selected != row.assigned_driver_id):
            driver = db.scalar(select(Driver).where(Driver.organization_id == actor.organization_id, Driver.id == selected,
                Driver.active.is_(True), Driver.archived_at.is_(None)))
            if driver is None: raise HTTPException(422, 'Choose an active company driver or no assigned driver.')
        row.assigned_driver_id = selected
        customer.name, customer.email, customer.phone = payload.name, payload.email, payload.phone
        # No address: an edit keeps the saved one; a new carrier stores `{}` (NULL marks legacy account-only records).
        if payload.warehouse: row.warehouse, customer.address = payload.warehouse.model_dump(mode='json'), payload.warehouse.text
        elif not identity: row.warehouse, customer.address = {}, ''
        row.kind, row.company_name = payload.kind, payload.company_name
        row.discount = payload.discount.model_dump(mode='json')
        attach_rates(db, actor, row, chosen_rates(db, actor, row, payload, identity))
        row.instructions, row.email_updates = payload.instructions, payload.email_updates
        # Older clients omit the freight profile; the saved one stays.
        if payload.freight is not None: row.freight = payload.freight.model_dump(mode='json')
        elif not identity: row.freight = {}
        if user.login_id != payload.email:
            user.login_id = payload.email
            db.execute(delete(LoginSession).where(LoginSession.user_id == user.id))
        if identity: changed(db, actor, row, 'shipper.updated')
        else:
            db.flush(); audit(db, actor, 'shipper.created', row.id, actor.organization_id)
        return shipper_view(db, actor, row)
    values = data.model_dump(mode='json')
    payload = data.data if identity else data
    for field in ('assigned_driver_id', 'rate_card_ids'):
        if field not in payload.model_fields_set: (values['data'] if identity else values).pop(field, None)
    result = command(db, actor, key, 'shipper:' + str(identity or 'new'), values, run)
    return {**result, 'initial_password': password}


LOAD_SIZE_LABELS = {'FTL': 'Full truckload (FTL)', 'LTL': 'Less than truckload (LTL)', 'SMALL_PARCEL': 'Small parcel'}


def chosen_rates(db, actor, row, payload, identity):
    """Ordered, de-duplicated Rate Cards for a save, default card first, at most one per load size. A legacy single-card
    write that keeps the default card keeps the rest."""
    if payload.rate_card_ids is not None:
        ids = list(dict.fromkeys(payload.rate_card_ids))
        if payload.rate_card_id:
            if payload.rate_card_id not in ids: raise HTTPException(422, 'Choose the default from the attached Rate Cards.')
            ids = [payload.rate_card_id] + [card for card in ids if card != payload.rate_card_id]
    elif payload.rate_card_id and identity and payload.rate_card_id == row.rate_card_id: ids = shipper_rate_ids(db, actor, row)
    else: ids = [payload.rate_card_id] if payload.rate_card_id else []
    sizes = {}
    for card in ids:
        rate = record(db, RateCard, actor, card)
        if not rate.active: raise HTTPException(422, 'Choose active Rate Cards.')
        size = rate.data.get('load_size', 'LTL')
        if size in sizes: raise HTTPException(422, f"{sizes[size]} and {rate.data['name']} are both for {LOAD_SIZE_LABELS[size]}. Attach one card per load size.")
        sizes[size] = rate.data['name']
    # Every shipper carries a Rate Card; without a choice it is the company Default at save time.
    if not ids:
        default = default_rate(db, actor)
        ids = [default.id] if default else []
    return ids


def attach_rates(db, actor, row, ids):
    """The first (default) card mirrors `rate_card_id`; the link rows keep the full ordered list. Orders use the
    attached card for their load size (`pricing.rate_card`)."""
    row.rate_card_id = ids[0] if ids else None
    db.flush()
    db.execute(delete(ShipperRateCard).where(ShipperRateCard.organization_id == actor.organization_id, ShipperRateCard.shipper_id == row.id))
    db.add_all(ShipperRateCard(organization_id=actor.organization_id, shipper_id=row.id, rate_card_id=card, position=index)
        for index, card in enumerate(ids))


def in_use(db, actor, field, identity):
    return db.scalar(select(Route.id).where(Route.organization_id == actor.organization_id,
        getattr(Route, field) == identity, Route.status.in_(['PLANNED', 'IN_PROGRESS']))) is not None


def carrier_owner(db, actor, carrier_id):
    """The owning carrier must be an operational Shipper of this company. A carrier session can only own its records."""
    if actor.role == 'SHIPPER': return actor.shipper_id
    if carrier_id is None: return None
    shipper = db.scalar(select(Shipper).where(Shipper.organization_id == actor.organization_id, Shipper.id == carrier_id, Shipper.archived_at.is_(None)))
    if not shipper: raise HTTPException(422, 'Choose an active carrier.')
    return shipper.id


def save_vehicle(db, actor, data, key, identity=None):
    def run():
        company_lock(db, actor)
        payload = data.data if identity else data
        vehicle_type = record(db, Catalog, actor, payload.type_id)
        if vehicle_type.kind != 'VEHICLE_TYPE' or not vehicle_type.active: raise HTTPException(422, 'Choose an active vehicle type.')
        if identity:
            row = record(db, Vehicle, actor, identity, True); version(row, data.version)
            if actor.role == 'SHIPPER' and row.carrier_id != actor.shipper_id: raise HTTPException(404, 'Vehicle not found.')
            if row.archived_at: raise HTTPException(409, 'Archived Vehicle cannot be edited.')
            if in_use(db, actor, 'vehicle_id', identity): raise HTTPException(409, 'Vehicle has an active Route; finish or cancel it before editing.')
        else:
            row = Vehicle(organization_id=actor.organization_id)
        duplicate = select(Vehicle.id).where(Vehicle.organization_id == actor.organization_id,
            func.upper(func.btrim(Vehicle.data['unit_number'].astext)) == payload.unit_number)
        if identity: duplicate = duplicate.where(Vehicle.id != identity)
        if db.scalar(duplicate) is not None: raise HTTPException(409, 'Unit number is already used (archived vehicles included).')
        company = db.get(Organization, actor.organization_id)
        row.number = vehicle_number(payload.unit_number, company.name, company.slug, row.number if identity else None)
        # Look the carrier up before adding the row: the query would flush a new truck that has no data yet.
        owner = carrier_owner(db, actor, payload.carrier_id)
        if not identity: db.add(row)
        type_changed = identity and row.type_id != payload.type_id
        row.type_id, row.plate, row.province = payload.type_id, payload.plate.upper(), payload.province.upper()
        row.carrier_id = owner
        values = payload.model_dump(mode='json', exclude={'carrier_id'})
        if identity and 'parking_address' not in payload.model_fields_set:
            values['parking_address'] = row.data.get('parking_address')
        elif payload.parking_address is None:
            raise HTTPException(422, 'Start and return address is required.')
        elif payload.parking_address.latitude is None:
            from app.intake.geocode import verify
            located = verify(payload.parking_address.text, payload.parking_address.postal_code)
            if not located:
                raise HTTPException(422, 'Address not found. Pick one from the suggestions.')
            values['parking_address'] = {**values['parking_address'], 'latitude': located['latitude'], 'longitude': located['longitude']}
        if identity and 'road_profile' not in payload.model_fields_set:
            values['road_profile'] = None if type_changed else row.data.get('road_profile')
            if values['road_profile'] and values['road_profile']['gross_weight_kg'] < payload.payload_kg:
                raise HTTPException(422, 'Update loaded gross weight before increasing payload capacity.')
        if vehicle_type.data.get('road_profile') and vehicle_type.data['road_profile']['gross_weight_kg'] < payload.payload_kg:
            raise HTTPException(422, 'Raise the loaded weight in Vehicle Types first.')
        row.active, row.data = payload.active, values
        if identity: changed(db, actor, row, 'vehicle.updated')
        else:
            db.flush(); audit(db, actor, 'vehicle.created', row.id, actor.organization_id)
        from app.company_billing.models import CompanyBilling
        from app.company_billing.recurring import request_sync
        billing = db.get(CompanyBilling, actor.organization_id)
        if billing: request_sync(billing)
        return jsonable_encoder(dump(row))
    values = data.model_dump(mode='json')
    payload = data.data if identity else data
    if 'road_profile' not in payload.model_fields_set:
        (values['data'] if identity else values).pop('road_profile', None)
    if 'parking_address' not in payload.model_fields_set:
        (values['data'] if identity else values).pop('parking_address', None)
    return command(db, actor, key, 'vehicle:' + str(identity or 'new'), values, run)


def driver_view(db, actor, row):
    on_duty = db.scalar(select(DutySession.id).where(
        DutySession.organization_id == actor.organization_id,
        DutySession.driver_id == row.id, DutySession.ended_at.is_(None))) is not None
    return jsonable_encoder({**dump(row), 'on_duty': on_duty})


def save_driver(db, actor, data, key, identity=None):
    password = None
    def run():
        nonlocal password
        company_lock(db, actor)
        payload = data.data if identity else data
        carrier = carrier_owner(db, actor, payload.carrier_id)
        if payload.vehicle_id:
            vehicle = record(db, Vehicle, actor, payload.vehicle_id, True)
            if not vehicle.active: raise HTTPException(422, 'Choose an active vehicle.')
            if vehicle.carrier_id != carrier: raise HTTPException(422, "Choose one of this carrier's trucks.")
        if identity:
            row = record(db, Driver, actor, identity, True); version(row, data.version)
            if actor.role == 'SHIPPER' and row.carrier_id != actor.shipper_id: raise HTTPException(404, 'Driver not found.')
            if row.archived_at: raise HTTPException(409, 'Archived Driver cannot be edited.')
            if in_use(db, actor, 'driver_id', identity): raise HTTPException(409, 'Driver has an active Route; finish or cancel it before editing.')
            user = db.scalar(select(User).where(User.driver_id == identity, User.organization_id == actor.organization_id).with_for_update())
            if data.duty_status is not None:
                current_duty = db.scalar(select(DutySession.id).where(
                    DutySession.organization_id == actor.organization_id,
                    DutySession.driver_id == row.id, DutySession.ended_at.is_(None))) is not None
                if current_duty != data.expected_on_duty:
                    raise HTTPException(409, 'Driver duty changed. Reload and try again.')
        else:
            row = Driver(id=uuid4(), organization_id=actor.organization_id, number=issue_number(db, actor, Driver, 'D')); db.add(row)
            password = secrets.token_urlsafe(18)
            user = User(organization_id=actor.organization_id, driver_id=row.id, scope=str(actor.organization_id),
                role='DRIVER', password_hash=hash_password(password), login_id=payload.email)
        row.name, row.email, row.phone = payload.name, payload.email, payload.phone
        row.address = payload.address.model_dump(mode='json')
        row.service_city = ' '.join(payload.address.city.casefold().split())
        row.vehicle_id, row.active, row.carrier_id = payload.vehicle_id, payload.active, carrier
        values = payload.model_dump(mode='json', exclude={'name', 'email', 'phone', 'address', 'vehicle_id', 'active', 'carrier_id'})
        # Older clients that omit load sizes keep the saved ones.
        if identity and 'load_sizes' not in payload.model_fields_set and 'load_sizes' in (row.data or {}): values['load_sizes'] = row.data['load_sizes']
        row.data = values
        db.flush()
        if not identity: db.add(user)
        if user.login_id != payload.email or user.active != payload.active:
            user.login_id, user.active = payload.email, payload.active
            db.execute(delete(LoginSession).where(LoginSession.user_id == user.id))
            if not payload.active:
                from .execution import close_duty_on_logout
                close_duty_on_logout(db,user,actor)
        if identity and data.duty_status is not None:
            if data.duty_status == 'ON_DUTY' and not payload.active:
                raise HTTPException(409, 'Activate the driver account before setting On Duty.')
            duty = db.scalar(select(DutySession).where(
                DutySession.organization_id == actor.organization_id,
                DutySession.driver_id == row.id, DutySession.ended_at.is_(None)).with_for_update())
            if data.duty_status == 'ON_DUTY' and duty is None:
                duty = DutySession(organization_id=actor.organization_id, driver_id=row.id, started_at=now())
                db.add(duty); db.flush()
                audit(db, actor, 'duty.started_by_dispatcher', duty.id, actor.organization_id)
            elif data.duty_status == 'OFF_DUTY' and duty is not None:
                duty.ended_at = now()
                changed(db, actor, duty, 'duty.ended_by_dispatcher')
        if identity: changed(db, actor, row, 'driver.updated')
        else:
            db.flush(); audit(db, actor, 'driver.created', row.id, actor.organization_id)
        return driver_view(db, actor, row)
    hashed = data.model_dump(mode='json')
    driver_payload = data.data if identity else data
    if 'load_sizes' not in driver_payload.model_fields_set: (hashed['data'] if identity else hashed).pop('load_sizes', None)
    result = command(db, actor, key, 'driver:' + str(identity or 'new'), hashed, run)
    return {**result, 'initial_password': password}


def reset_driver_password(db, actor, identity, key):
    password = None
    def run():
        nonlocal password
        driver = record(db, Driver, actor, identity, True)
        account = db.scalar(select(User).where(User.organization_id == actor.organization_id, User.driver_id == driver.id).with_for_update())
        if not account: raise HTTPException(404, 'Driver account not found.')
        password = secrets.token_urlsafe(18)
        account.password_hash = hash_password(password)
        db.execute(delete(LoginSession).where(LoginSession.user_id == account.id))
        audit(db, actor, 'driver.password_reset', driver.id, actor.organization_id)
        return {'driver_id':str(driver.id),'login_id':account.login_id}
    result = command(db,actor,key,'driver-reset:' + str(identity),{},run)
    return {**result,'initial_password':password}


def change_directory_password(db, actor, identity, data, key, kind):
    """Dispatcher-supplied credentials; replay results contain only public record revisions."""
    if actor.role != 'DISPATCHER' or actor.id is None:
        raise HTTPException(403, 'Dispatcher account access required.')
    def run():
        company_lock(db, actor)
        row = operational_shipper(db, actor, identity, True) if kind == 'shipper' else record(db, Driver, actor, identity, True)
        version(row, data.version)
        if row.archived_at: raise HTTPException(409, 'Archived account cannot be changed.')
        link = User.shipper_id if kind == 'shipper' else User.driver_id
        account = db.scalar(select(User).where(User.organization_id == actor.organization_id,
            link == row.id, User.role == kind.upper()).with_for_update())
        if account is None: raise HTTPException(404, 'Account not found.')
        account.password_hash = hash_password(data.new_password)
        account.version += 1
        account.updated_at = now()
        # Sessions are revoked; driver duty is availability and stays as the dispatcher left it.
        db.execute(delete(LoginSession).where(LoginSession.user_id == account.id))
        changed(db, actor, row, f'{kind}.password_reset')
        return {'id': str(row.id), 'version': row.version}
    return command(db, actor, key, f'{kind}-password:{identity}', data.model_dump(mode='json'), run)


def update_shipper_profile(db, actor, data, key):
    data = data.model_copy(update={'warehouse': located(data.warehouse, 'warehouse address')})
    def run():
        row = customer = operational_shipper(db,actor,actor.shipper_id,True); version(row,data.version)
        if 'logo_url' in data.model_fields_set:
            row.logo_url = data.logo_url
        row.warehouse = data.warehouse.model_dump(mode='json')
        customer.phone, customer.address = data.phone, data.warehouse.text
        if data.contact_name is not None:
            customer.name = data.contact_name.strip()
            customer.contact_name = customer.name
        changed(db,actor,row,'shipper.profile_updated')
        return shipper_view(db,actor,row)
    payload = data.model_dump(mode='json')
    if 'logo_url' not in data.model_fields_set:
        payload.pop('logo_url', None)
    return command(db,actor,key,'shipper-profile',payload,run)


def carrier_fleet(db, actor, model):
    """A carrier session lists only its own drivers or trucks. RLS hides drivers from Shipper sessions, so the read
    widens to company scope with an explicit carrier filter, as order tracking does."""
    from .orders import company_scope
    with company_scope(db, actor):
        rows = db.scalars(select(model).where(model.organization_id == actor.organization_id, model.carrier_id == actor.shipper_id,
            model.archived_at.is_(None)).order_by(model.number)).all()
        return [driver_view(db, actor, row) if model is Driver else jsonable_encoder(dump(row)) for row in rows]


def carrier_save(db, actor, model, data, key, identity=None):
    """A carrier adds or edits its own driver or truck through the same validated command as the desk."""
    from .orders import company_scope
    with company_scope(db, actor):
        return (save_driver if model is Driver else save_vehicle)(db, actor, data, key, identity)


def carrier_vehicle_types(db, actor):
    return [{'id': row.id, 'name': row.data.get('name', '')} for row in db.scalars(select(Catalog).where(
        Catalog.organization_id == actor.organization_id, Catalog.kind == 'VEHICLE_TYPE', Catalog.active.is_(True)))]
