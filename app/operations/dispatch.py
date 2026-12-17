from .road_profiles import vehicle_data
from datetime import datetime
from zoneinfo import ZoneInfo
from uuid import UUID
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select, delete, or_
from app.models import User, now
from app.services import audit
from .models import Order, Driver, Vehicle, Route, RouteStop, OrderStop, DutySession, Issue
from .common import record, company_lock, version, changed, command, dump, settings
from .routing import optimize
from . import same_day


def route_map_origin(db, actor, route, vehicle):
    if route.status in {'PLANNED', 'IN_PROGRESS'}:
        from app.dispatch.candidates import position
        driver = record(db, Driver, actor, route.driver_id)
        return position(db, actor, driver, vehicle)
    return None, None


def route_view(db, actor, row):
    stops = db.scalars(select(RouteStop).where(RouteStop.organization_id == actor.organization_id, RouteStop.route_id == row.id).order_by(RouteStop.position)).all()
    result = jsonable_encoder(dump(row))
    result['stops'] = [{**jsonable_encoder(dump(s)), 'stop': record(db, OrderStop, actor, s.stop_id).data} for s in stops]
    if actor.role == 'DRIVER':
        # Explicit projection: no Order pricing, payer, private notes or other drivers.
        vehicle = record(db, Vehicle, actor, row.vehicle_id)
        orders = db.scalars(select(Order).where(Order.organization_id == actor.organization_id, Order.route_id == row.id)).all()
        result['items'] = [item for order in orders for item in order.facts['items']]
        result['vehicle'] = {k: vehicle.data[k] for k in ['name','plate','payload_kg','volume_m3','length_cm','width_cm','height_cm','equipment']}
        parking = vehicle.data.get('parking_address') or {}
        result['vehicle']['parking_address'] = ({'latitude': parking['latitude'], 'longitude': parking['longitude']}
            if parking.get('latitude') is not None and parking.get('longitude') is not None else None)
        result['map_origin'] = None
        result['open_issues'] = open_issues(db, actor, [o.id for o in orders if o.status not in {'COMPLETED', 'CANCELLED'}])
        if row.status in {'PLANNED', 'IN_PROGRESS'}:
            origin, source = route_map_origin(db, actor, row, vehicle)
            if origin and source:
                result['map_origin'] = {k: origin[k] for k in ('latitude', 'longitude')} | {'source': source}
    return result


def open_issues(db, actor, order_ids):
    """Unresolved reports on these Orders, named by their reasons, oldest first."""
    if not order_ids: return []
    from . import stop_reasons
    from .orders import company_scope
    with company_scope(db, actor):
        rows = db.scalars(select(Issue).where(Issue.organization_id == actor.organization_id, Issue.order_id.in_(order_ids),
            Issue.resolved.is_(False)).order_by(Issue.created_at)).all()
    policy = stop_reasons.company_policy(db, actor)
    return [{'order_id': r.order_id, 'stop_id': r.stop_id,
        'summary': '; '.join(policy.label(c) for c in r.reasons or [stop_reasons.LEGACY_KIND.get(r.kind, 'OTHER')])} for r in rows]


BODY_EQUIPMENT = {'refrigeration', 'open deck'}


def equipment_key(value):
    return ' '.join(str(value).replace('_', ' ').casefold().split())


DRIVER_LOAD_SIZES = {'FTL': 'full truckloads', 'LTL': 'LTL loads', 'SMALL_PARCEL': 'small parcels'}


def validate_candidate(db, actor, orders, driver, vehicle):
    if vehicle.data.get('availability') == 'UNAVAILABLE': raise HTTPException(409, 'Vehicle is unavailable.')
    if driver.archived_at or vehicle.archived_at: raise HTTPException(409, 'Driver and vehicle must not be archived.')
    if not driver.active or not vehicle.active: raise HTTPException(409, 'Driver and vehicle must be active.')
    account = db.scalar(select(User).where(User.organization_id == actor.organization_id, User.driver_id == driver.id, User.active.is_(True)))
    if not account: raise HTTPException(409, 'Driver account is inactive.')
    if driver.vehicle_id != vehicle.id: raise HTTPException(409, 'Vehicle is not attached to this driver.')
    duty = db.scalar(select(DutySession).where(DutySession.organization_id == actor.organization_id, DutySession.driver_id == driver.id, DutySession.ended_at.is_(None)))
    if not duty: raise HTTPException(409, 'Driver must be On Duty before assignment.')
    # No per-driver order count limit: vehicle Maximum stops, capacity, windows and route work time bound a Route.
    active_orders = [o for o in orders if o.status not in {'COMPLETED', 'CANCELLED'}]
    for order in orders:
        assigned = (order.booking or {}).get('assigned_driver')
        if assigned and assigned['id'] != str(driver.id):
            raise HTTPException(409, 'This Order requires the shipper’s assigned driver: ' + assigned['name'] + '.')
        if order.pricing.get('status') != 'PRICED': raise HTTPException(409, 'Order needs pricing review before assignment.')
        if order.status == 'NEW' and datetime.fromisoformat(order.pricing['expires_at']) < now(): raise HTTPException(409, 'Order quote has expired; reprice it before assignment.')
        if any(i['dangerous_goods'] for i in order.facts['items']) and 'DG' not in driver.data['qualifications']:
            raise HTTPException(409, 'Driver requires a verified DG qualification.')
        size = order.facts.get('load_size')
        if size and size not in driver.data.get('load_sizes', ['FTL', 'LTL', 'SMALL_PARCEL']):
            raise HTTPException(409, f"{driver.name} doesn't handle {DRIVER_LOAD_SIZES[size]}. Choose another driver or add the load size to the driver.")
        context = order.pricing['context']
        # Meets or exceeds: a truck of another type may take the order when it has the required body; route planning checks the load fits it.
        required = context.get('vehicle') if order.facts.get('vehicle_type_id') else None
        if required and order.facts['vehicle_type_id'] != str(vehicle.type_id):
            needs = {equipment_key(item) for item in required.get('equipment', [])} & BODY_EQUIPMENT
            if not needs <= {equipment_key(item) for item in vehicle.data.get('equipment', [])}:
                raise HTTPException(409, 'Vehicle lacks the needed refrigeration or open deck.')
        if order in active_orders and len(active_orders) > 1:
            # A full truckload takes the whole vehicle, like an exclusive service.
            if order.facts.get('load_size') == 'FTL': raise HTTPException(409, 'A full truckload cannot share a Route.')
        for accessory in context['accessorials']:
            if not set(accessory.get('required_equipment',[])).issubset(vehicle.data['equipment']): raise HTTPException(409, 'Vehicle lacks required equipment.')
            crew = accessory.get('required_crew', 1)
            if crew > driver.data['crew_size']:
                raise HTTPException(409, f'This order includes {accessory.get("name") or "an extra"}, which needs a {crew}-person team. Choose a driver set as a {crew}-person team.')


def direct(order):
    """A Direct (exclusive) Order's service, or None. Other Orders may share its truck while it stays on time."""
    service = (order.pricing.get('context') or {}).get('service') or {}
    return service if service.get('exclusive_vehicle') else None


def route_stop(order, original):
    """An Order stop as the planner sees it: Same-Day times untimed, a pickup never before the schedule, a Direct stop marked."""
    # A Same-Day stop's suggested times never constrain the route.
    stop = same_day.untimed(original) if same_day.flexible(order) else dict(original)
    if stop['kind'] == 'PICKUP' and not same_day.flexible(order):
        requested = datetime.fromisoformat(stop['window_start']) if stop.get('window_start') else order.scheduled_at
        stop['window_start'] = max(requested, order.scheduled_at).isoformat()
    if direct(order): stop['direct'] = str(order.id)
    return stop


# A Direct drop-off with no deadline may arrive at most this many minutes later than without the change.
DIRECT_DETOUR_MINUTES = 15


def direct_delay(before, after, orders):
    """Refuse a Route change that makes a Direct Order on a shared Route later than `before` (None: it must be on time).
    A Direct drop-off without a deadline is held to its arrival in `before`, plus at most DIRECT_DETOUR_MINUTES."""
    active = [o for o in orders if o.status not in {'COMPLETED', 'CANCELLED'}]
    if len(active) < 2: return
    visits = lambda plan: {v['stop_id']: v for v in (plan or {}).get('stops', ())}
    was, will = visits(before), visits(after)
    late = lambda plan, order: sum(plan[s['id']].get('late_minutes', 0) for s in order.facts['stops'] if s['id'] in plan)
    for order in active:
        if not (service := direct(order)): continue
        name = f"{service.get('name') or 'Direct'} order {order.number}"
        if late(will, order) > late(was, order) + 0.5:
            raise HTTPException(409, f'{name} would be delivered late. Another order may share its driver only while it stays on time.')
        for stop in order.facts['stops']:
            if stop['kind'] != 'DROPOFF' or stop.get('window_end') or stop['id'] not in was or stop['id'] not in will: continue
            delay = (datetime.fromisoformat(will[stop['id']]['planned_at']) - datetime.fromisoformat(was[stop['id']]['planned_at'])).total_seconds() / 60
            if delay > DIRECT_DETOUR_MINUTES:
                raise HTTPException(409, f'{name} would be delivered {round(delay)} min later. '
                    f'Another order may share its driver only while it adds at most {DIRECT_DETOUR_MINUTES} min to it.')


def plan_route(db, actor, orders, driver, vehicle, planned_at, road=True, origin=None):
    """Validate and sequence a candidate Route without writing. `road=False` uses the built-in estimator (no provider call).
    Assigning an Order beats leaving it waiting: when no sequence meets every time window, the plan with the least
    lateness is returned with its `late_minutes`, and Needs Attention flags the late delivery."""
    validate_candidate(db, actor, orders, driver, vehicle)
    stops = [route_stop(order, original) for order in orders for original in order.facts['stops']]
    items = [i for order in orders for i in order.facts['items']]
    from .travel import matrix, confirm, dispatch_provider
    travel_table = matrix(db, actor, ([{'id': '__driver__', 'address': origin}] if origin else []) + stops,
        vehicle=vehicle_data(db, actor.organization_id, vehicle), departure=planned_at, hazardous=any(i['dangerous_goods'] for i in items)) if road else None
    origins = {s['id']: travel_table.get(('__driver__',s['id'])) for s in stops} if origin and travel_table is not None else None
    result = optimize(stops, items, vehicle.data, planned_at, None, driver.data['maximum_work_minutes'], travel_table, origin=origin, origin_minutes=origins, allow_late=True)
    if travel_table is not None:
        result = confirm(db, actor, stops, result, lambda table, minutes: optimize(stops, items, vehicle.data, planned_at, None,
            driver.data['maximum_work_minutes'], table, origin=origin, origin_minutes=minutes, allow_late=True),
            vehicle=vehicle_data(db, actor.organization_id, vehicle), origin=origin, hazardous=any(i['dangerous_goods'] for i in items))
    if road and dispatch_provider() == 'tomtom': result['travel_basis'] = 'TOMTOM_TRUCK_TRAFFIC'
    if road and dispatch_provider() == 'openrouteservice': result['travel_basis'] = 'ORS_TRUCK_NO_LIVE_TRAFFIC'
    return result


def rebuild(db, actor, route, orders, driver, vehicle, planned_at, added=None):
    """Re-plan a planned Route; when `added` joins a Route with a Direct Order, that Order must stay as on time as before."""
    from app.dispatch.candidates import position
    # A planned Route left from an earlier time cannot begin in the past; re-plan it from now.
    planned_at = max(planned_at, now())
    origin, _ = position(db, actor, driver, vehicle)
    if origin is None: raise HTTPException(409, 'No vehicle location. Set a parking address or get fresh driver GPS.')
    plan = plan_route(db, actor, orders, driver, vehicle, planned_at, origin=origin)
    others = [o for o in orders if o is not added]
    if added is not None and others and any(direct(o) for o in orders):
        direct_delay(plan_route(db, actor, others, driver, vehicle, planned_at, origin=origin), plan, orders)
    existing = {str(s.stop_id): s for s in db.scalars(select(RouteStop).where(RouteStop.route_id == route.id, RouteStop.organization_id == actor.organization_id))}
    # Move positions temporarily to avoid unique collisions while preserving stable visit IDs.
    for stop in existing.values(): stop.position += 10000
    db.flush()
    ids = {s['stop_id'] for s in plan['stops']}
    for key, stop in existing.items():
        if key not in ids: db.delete(stop)
    for index, item in enumerate(plan['stops']):
        row = existing.get(item['stop_id'])
        if row is None:
            row = RouteStop(organization_id=actor.organization_id, route_id=route.id, stop_id=UUID(item['stop_id']), status='PENDING')
            db.add(row)
        row.position, row.planned_at = index, datetime.fromisoformat(item['planned_at'])
    route.plan, route.planned_at = plan, planned_at
    db.flush()


def mergeable_route(db, actor, driver, vehicle, lock=False, allow_live=False):
    """The driver's planned, unlocked Route that may take another Order, or None; any other active custody is a 409."""
    query = select(Route).where(Route.organization_id == actor.organization_id, Route.status.in_(['PLANNED', 'IN_PROGRESS']),
        or_(Route.driver_id == driver.id, Route.vehicle_id == vehicle.id))
    active = db.scalar(query.with_for_update() if lock else query)
    if active is None: return None
    if active.driver_id != driver.id or active.vehicle_id != vehicle.id:
        raise HTTPException(409, 'The driver or vehicle already belongs to another active Route.')
    if active.status == 'PLANNED' and not active.locked: return active
    if allow_live and active.status == 'IN_PROGRESS': return active
    raise HTTPException(409, 'Driver’s route is locked or underway. Finish it first.')


def deadline_problem(order, zone):
    """Why no driver can ever take this unassigned Order: a stop deadline set before its scheduled pickup, or None.
    A deadline that has only passed is no refusal: the Order is still assigned, late, and Needs Attention flags it.
    A Same-Day Order's times are suggestions, so it never has one."""
    if same_day.flexible(order): return None
    for stop in (order.facts or {}).get('stops', ()):
        if not stop.get('window_end'): continue
        try: end = datetime.fromisoformat(stop['window_end'])
        except ValueError: continue
        if end >= order.scheduled_at: continue
        kind = 'Pickup' if stop.get('kind') == 'PICKUP' else 'Drop-off'
        return (f'{kind} deadline ({end.astimezone(zone).strftime("%b %-d, %-I:%M %p %Z")}) is earlier than the scheduled pickup '
            f'({order.scheduled_at.astimezone(zone).strftime("%b %-d, %-I:%M %p %Z")}). Change the {kind.lower()} time to assign this order.')
    return None


def company_zone(db, actor):
    return ZoneInfo(settings(db, actor)[1].time_zone)


def assign(db, actor, identity, data, key):
    def run():
        company_lock(db, actor)
        order = record(db, Order, actor, identity, True); version(order, data.version)
        if order.status != 'NEW': raise HTTPException(409, 'Only unassigned Orders can be assigned.')
        if problem := deadline_problem(order, company_zone(db, actor)): raise HTTPException(409, problem)
        driver = record(db, Driver, actor, data.driver_id, True)
        vehicle = record(db, Vehicle, actor, data.vehicle_id, True)
        if data.route_id:
            route = record(db, Route, actor, data.route_id, True)
            if data.route_version is None: raise HTTPException(422, 'Existing Route version is required.')
            version(route, data.route_version)
            if route.status != 'PLANNED' or route.locked:
                if not (data.allow_live and route.status == 'IN_PROGRESS'):
                    raise HTTPException(409, 'Executing or locked Routes require a validated live insertion.')
            if route.driver_id != driver.id or route.vehicle_id != vehicle.id: raise HTTPException(409, 'Route custody does not match the selection.')
        else:
            if mergeable_route(db, actor, driver, vehicle, True):
                raise HTTPException(409, 'Driver has a planned route. Add the order to that route.')
            route = Route(organization_id=actor.organization_id, driver_id=driver.id, vehicle_id=vehicle.id,
                status='PLANNED', planned_at=data.planned_at, plan={})
            db.add(route); db.flush()
        orders = list(db.scalars(select(Order).where(Order.organization_id == actor.organization_id, Order.route_id == route.id))) + [order]
        if route.status == 'IN_PROGRESS':
            from .live_dispatch import apply
            apply(db, actor, route, orders, driver, vehicle)
        else:
            rebuild(db, actor, route, orders, driver, vehicle, data.planned_at, added=order)
        order.route_id, order.status = route.id, 'ASSIGNED'
        changed(db, actor, order, 'order.assigned')
        if data.route_id and route.status == 'PLANNED': changed(db, actor, route, 'route.optimized')
        elif not data.route_id: audit(db, actor, 'route.created', route.id, actor.organization_id)
        return {'order_id': str(order.id), 'order_version': order.version, 'route': route_view(db, actor, route)}
    payload = data.model_dump(mode='json')
    if 'allow_live' not in data.model_fields_set: payload.pop('allow_live')
    return command(db, actor, key, 'assign:' + str(identity), payload, run)


def release(db, actor, identity, data, key):
    def run():
        company_lock(db, actor)
        route = record(db, Route, actor, identity, True); version(route, data.version)
        if route.generation != data.generation: raise HTTPException(409, 'Assignment generation changed.')
        if route.status != 'PLANNED' or route.locked: raise HTTPException(409, 'Only an unlocked planned Route can be released.')
        orders = list(db.scalars(select(Order).where(Order.organization_id == actor.organization_id, Order.route_id == identity).with_for_update()))
        if any(order.status != 'ASSIGNED' for order in orders):
            raise HTTPException(409, 'Routes containing started or closed Orders cannot be released.')
        for order in orders:
            order.route_id, order.status = None, 'NEW'; changed(db, actor, order, 'order.unassigned')
        db.execute(delete(RouteStop).where(RouteStop.organization_id == actor.organization_id, RouteStop.route_id == identity))
        route.status, route.locked = 'CANCELLED', False
        route.generation += 1
        changed(db, actor, route, 'route.released')
        return route_view(db, actor, route)
    return command(db, actor, key, 'release:' + str(identity), data.model_dump(), run)


def unassign_order(db, actor, identity, data, key):
    """Take one Order off its unlocked planned Route. The Route's other Orders stay and are re-planned; a Route left empty is released.
    On a Route already underway (a vehicle breakdown, say) an Order none of whose stops is done leaves it the same way and is New again."""
    def run():
        company_lock(db, actor)
        order = record(db, Order, actor, identity, True); version(order, data.version)
        if order.status not in {'ASSIGNED', 'IN_PROGRESS'} or not order.route_id: raise HTTPException(409, 'Only assigned Orders that have not started can be unassigned.')
        route = record(db, Route, actor, order.route_id, True)
        if route.status == 'IN_PROGRESS':
            done = db.scalar(select(RouteStop.id).join(OrderStop, OrderStop.id == RouteStop.stop_id).where(RouteStop.organization_id == actor.organization_id,
                RouteStop.route_id == route.id, OrderStop.order_id == order.id, RouteStop.status == 'COMPLETED').limit(1))
            if done: raise HTTPException(409, 'The driver already picked up this order. Close it as not delivered, then duplicate it for another driver.')
            from .orders import leave_route
            leave_route(db, actor, order, 'route.order_removed')
            order.status = 'NEW'
            changed(db, actor, order, 'order.unassigned')
            return {'order_id': str(order.id), 'order_version': order.version, 'route': route_view(db, actor, route)}
        if order.status != 'ASSIGNED': raise HTTPException(409, 'Only assigned Orders that have not started can be unassigned.')
        if route.status != 'PLANNED' or route.locked: raise HTTPException(409, 'Driver’s route is locked or underway, so this order can’t be unassigned now.')
        others = list(db.scalars(select(Order).where(Order.organization_id == actor.organization_id, Order.route_id == route.id,
            Order.id != order.id).with_for_update()))
        order.route_id, order.status = None, 'NEW'
        db.flush()
        if others:
            driver = record(db, Driver, actor, route.driver_id, True)
            vehicle = record(db, Vehicle, actor, route.vehicle_id, True)
            rebuild(db, actor, route, others, driver, vehicle, route.planned_at)
        else:
            db.execute(delete(RouteStop).where(RouteStop.organization_id == actor.organization_id, RouteStop.route_id == route.id))
            route.status, route.locked = 'CANCELLED', False
        route.generation += 1
        changed(db, actor, order, 'order.unassigned')
        changed(db, actor, route, 'route.order_removed' if others else 'route.released')
        return {'order_id': str(order.id), 'order_version': order.version, 'route': route_view(db, actor, route)}
    return command(db, actor, key, 'unassign:' + str(identity), data.model_dump(), run)
