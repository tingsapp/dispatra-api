"""Finds loads on the company's connected load boards near its free trucks and keeps them as Monitor drafts.

Runs when the Monitor reads drafts and the last search is older than `STALE`, or on Refresh. For each active truck with
a driver and no route in progress it searches `RADIUS_MI` around the truck (latest GPS within 12 h, else where it parks,
else the driver's address) for loads of its equipment picking up in the next `WINDOW`, lighter than its payload. A
listing is kept once, for the truck nearest its pickup. Drafts the board no longer lists expire.
"""
import json
from datetime import timedelta
from uuid import uuid4
from sqlalchemy import select
from app.intake import vault
from app.integrations import client
from app.models import User, now
from app.connectors import availability
from app.connectors.catalog import BY_ID, LOAD_BOARDS
from app.connectors.models import Connection
from app.connectors.service import MODULES
from app.operations.models import Catalog, Driver, Location, Route, Vehicle
from .models import BoardLoad

STALE = timedelta(minutes=5)
WINDOW = timedelta(hours=48)
GONE = timedelta(minutes=20)
GPS_FRESH = timedelta(hours=12)
RADIUS_MI = 250
MAX_TRUCKS = 10
KG_PER_LB = 0.45359237

# Board equipment codes (DAT-style) for the platform equipment list; older company types match by name.
PLATFORM = {'DRY_VAN_53FT': 'V', 'REFRIGERATED_TRAILER': 'R', 'FLATBED_TRAILER': 'F', 'STEP_DECK': 'SD', 'BOX_TRUCK': 'SB', 'FLATBED_TRUCK': 'F'}


def board_code(code, name):
    if code in PLATFORM: return PLATFORM[code]
    text = (name or '').lower()
    if 'reefer' in text or 'refrigerat' in text: return None if 'box' in text or 'truck' in text else 'R'
    for word, value in (('step', 'SD'), ('flat', 'F'), ('box', 'SB'), ('van', 'V')):
        if word in text: return value
    return None


def _point(value):
    if not isinstance(value, dict): return None
    lat, lng = value.get('latitude'), value.get('longitude')
    return (float(lat), float(lng)) if lat is not None and lng is not None else None


def trucks(db, organization_id, at):
    """[(vehicle, driver, (lat, lng), board code, payload lbs)] for free trucks the board can be searched for."""
    busy = select(Route.driver_id).where(Route.organization_id == organization_id, Route.status == 'IN_PROGRESS')
    rows = db.execute(select(Vehicle, Driver, Catalog).join(Driver, (Driver.vehicle_id == Vehicle.id) & (Driver.organization_id == Vehicle.organization_id))
        .join(Catalog, (Catalog.id == Vehicle.type_id) & (Catalog.organization_id == Vehicle.organization_id))
        .where(Vehicle.organization_id == organization_id, Vehicle.active.is_(True), Vehicle.archived_at.is_(None),
            Driver.active.is_(True), Driver.archived_at.is_(None), Driver.id.not_in(busy))
        .order_by(Vehicle.number, Vehicle.id)).all()
    found = []
    for vehicle, driver, kind in rows:
        code = board_code(kind.code, (kind.data or {}).get('name'))
        if not code: continue
        gps = db.scalar(select(Location).where(Location.organization_id == organization_id, Location.driver_id == driver.id,
            Location.captured_at >= at - GPS_FRESH).order_by(Location.captured_at.desc()).limit(1))
        point = _point(gps.data if gps else None) or _point((vehicle.data or {}).get('parking_address')) or _point(driver.address)
        if not point: continue
        payload_kg = (kind.data or {}).get('payload_kg')
        payload = float(payload_kg) / KG_PER_LB if payload_kg not in (None, '') else None
        found.append((vehicle, driver, point, code, payload))
    return found[:MAX_TRUCKS]


def connections(db, organization_id, lock=False):
    query = select(Connection).where(Connection.organization_id == organization_id, Connection.provider.in_(LOAD_BOARDS),
        Connection.status == 'CONNECTED', Connection.paused.is_(False)).order_by(Connection.provider)
    if lock: query = query.with_for_update(skip_locked=True)
    return [row for row in db.scalars(query) if availability.enabled(db, row.provider)]


def _time(value):
    from datetime import datetime
    return datetime.fromisoformat(value) if value else None


def scout(db, organization_id, force=False):
    """Search every connected board if due. Returns the number of new drafts."""
    at, added = now(), []
    for connection in connections(db, organization_id, lock=True):
        if not force and connection.last_attempt_at and at - connection.last_attempt_at < STALE: continue
        connection.last_attempt_at = at
        credentials = json.loads(vault.unseal(connection.credentials, 'connector credentials'))
        module, failed = MODULES[connection.provider], None
        existing = {row.external_id: row for row in db.scalars(select(BoardLoad).where(BoardLoad.organization_id == organization_id,
            BoardLoad.provider == connection.provider, BoardLoad.pickup_at > at - WINDOW))}
        for vehicle, driver, (lat, lng), code, payload in trucks(db, organization_id, at):
            try:
                loads = module.search(credentials, latitude=lat, longitude=lng, radius_mi=RADIUS_MI, equipment=code,
                    pickup_from=at, pickup_to=at + WINDOW)
            except client.TmsError as failure:
                failed = failure.code; break
            for load in loads:
                if payload and load['weight_lbs'] and load['weight_lbs'] > payload: continue
                origin = load['origin']
                deadhead = round(_miles(lat, lng, origin['lat'], origin['lng']))
                pickup = _time(load['pickup']['earliest'])
                if not pickup or pickup <= at: continue
                row = existing.get(load['external_id'])
                if row is None:
                    row = BoardLoad(organization_id=organization_id, connection_id=connection.id, provider=connection.provider,
                        external_id=load['external_id'], status='NEW', vehicle_id=vehicle.id, driver_id=driver.id, deadhead_miles=deadhead,
                        pickup_at=pickup, expires_at=_time(load['expires_at']), seen_at=at, load=load)
                    db.add(row); existing[row.external_id] = row; added.append(row)
                    continue
                row.seen_at, row.load, row.pickup_at, row.expires_at = at, load, pickup, _time(load['expires_at'])
                if row.status == 'EXPIRED': row.status = 'NEW'
                if row.status == 'NEW' and deadhead < row.deadhead_miles and row.vehicle_id != vehicle.id:
                    row.vehicle_id, row.driver_id, row.deadhead_miles = vehicle.id, driver.id, deadhead
                    row.version += 1
        if failed:
            connection.last_error = failed
            if failed in ('UNAUTHORIZED', 'FORBIDDEN'): connection.status = 'RECONNECT_REQUIRED'
        else:
            connection.last_error, connection.last_sync_at = None, at
            for row in existing.values():
                if row.status == 'NEW' and (row.seen_at < at - GONE or row.pickup_at <= at or (row.expires_at and row.expires_at <= at)):
                    row.status = 'EXPIRED'; row.version += 1
        db.flush()
    if added: notify(db, organization_id, added)
    return len(added)


def _miles(a_lat, a_lng, b_lat, b_lng):
    from math import asin, cos, radians, sin, sqrt
    d_lat, d_lng = radians(b_lat - a_lat), radians(b_lng - a_lng)
    h = sin(d_lat / 2) ** 2 + cos(radians(a_lat)) * cos(radians(b_lat)) * sin(d_lng / 2) ** 2
    return 3958.8 * 2 * asin(sqrt(h))


def lane(load):
    def place(p): return ', '.join(part for part in (p.get('city'), p.get('state')) if part)
    return f"{place(load['origin'])} → {place(load['destination'])}"


def notify(db, organization_id, rows):
    """One notification per active dispatcher: how many drafts, and the best-paying one."""
    from app.events.models import Event, Notification
    best = max(rows, key=lambda row: row.load['rate']['amount'])
    board = BY_ID[best.provider].name
    count = len(rows)
    rate = best.load['rate']
    title = f'{count} new load{"s" if count != 1 else ""} from {board}'
    body = f"Top pay: {lane(best.load)}, {rate['currency']} {rate['amount']:,.0f}. Review them on the Monitor."[:500]
    correlation, event_id = uuid4(), uuid4()
    db.add(Event(id=event_id, organization_id=organization_id, type='load_board.drafts_found', actor_type='SYSTEM', actor_id=None,
        entity='board_load', entity_id=best.id, entity_version=best.version, dispatchers=True, correlation_id=correlation))
    users = db.scalars(select(User).where(User.organization_id == organization_id, User.role == 'DISPATCHER', User.active.is_(True)))
    for user in users:
        identity = uuid4()
        db.add(Notification(id=identity, organization_id=organization_id, recipient_user_id=user.id, event_id=event_id,
            kind='load_board.drafts_found', severity='INFO', title=title, body=body, dedupe_key=f'load_board.drafts_found:{event_id}'))
        db.add(Event(id=uuid4(), organization_id=organization_id, type='notification.created', actor_type='SYSTEM', actor_id=None,
            entity='notification', entity_id=identity, entity_version=1, dispatchers=False, user_id=user.id,
            correlation_id=correlation, causation_id=event_id))
    db.flush()
