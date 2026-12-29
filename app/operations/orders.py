"""One Order creation path for dispatchers and authenticated Shippers."""
from contextlib import contextmanager
from uuid import UUID, uuid4
from fastapi import HTTPException
from app.database import context
from sqlalchemy import select, delete
from app.models import now
from app.services import audit
from .models import Catalog, Order, OrderStop, OrderItem, Issue, Driver, Route, RouteStop, Vehicle
from .schemas import Booking, LoadPapers, OrderView
from .common import record, command, version, changed, company_lock, operational_shipper, settings, located
from .pricing import quote, prepare_booking
from .calendar import outside_dispatch_hours
from . import same_day
from .identifiers import issue_number


def authorized_booking(actor, booking, prospect=False):
    if actor.role not in {'DISPATCHER', 'SHIPPER'}: raise HTTPException(403, 'Order access required.')
    if actor.role == 'SHIPPER':
        if booking.shipper_id and booking.shipper_id != actor.shipper_id: raise HTTPException(404, 'Shipper not found.')
        if booking.billing_shipper_id and booking.billing_shipper_id != actor.shipper_id: raise HTTPException(403, 'Billing account cannot be changed.')
        if booking.rate_card_id or booking.adjustments or booking.distance_km is not None or booking.imported_total is not None or booking.imported_tax is not None or booking.internal_notes:
            raise HTTPException(403, 'Commercial overrides require dispatcher access.')
        booking = booking.model_copy(update={'shipper_id': actor.shipper_id, 'billing_shipper_id': actor.shipper_id})
    if not prospect and booking.shipper_id is None: raise HTTPException(422, 'Select a Shipper for the Order.')
    return booking


def check_open_hours(db, actor, booking):
    """Shippers book pickups any day, weekends and holidays included (the HOLIDAY_WEEKEND Accessorial bills them), from
    06:00 to 19:00; dispatchers and intake may schedule outside them. A Same-Day pickup time is a suggestion, so any time fits."""
    if actor.role != 'SHIPPER' or booking.service_id in same_day.service_ids(db, actor.organization_id): return
    reason = outside_dispatch_hours(settings(db, actor)[1], booking.scheduled_at)
    if reason: raise HTTPException(422, f'{reason} Choose a pickup time between 6:00 AM and 7:00 PM.')


@contextmanager
def company_scope(db, actor):
    """RLS hides drivers from Shipper sessions. Widen to company scope only for an explicit id/name projection, then restore."""
    context(db, actor.organization_id)
    try: yield
    finally: context(db, actor.organization_id, actor.role == 'ADMIN', actor.shipper_id, actor.driver_id)


def bookable_drivers(db, actor, identity=None):
    query = select(Driver.id, Driver.name).where(Driver.organization_id == actor.organization_id, Driver.active.is_(True), Driver.archived_at.is_(None))
    if identity: query = query.where(Driver.id == identity)
    with company_scope(db, actor): return [{'id': row.id, 'name': row.name} for row in db.execute(query.order_by(Driver.name))]


def check_preferred_driver(db, actor, booking, current=None):
    """A requested driver is a preference for dispatch, never an assignment; it must be a current active driver when chosen."""
    identity = booking.preferred_driver_id
    if identity is None or str(identity) == current: return
    if not bookable_drivers(db, actor, identity): raise HTTPException(422, 'Choose an available driver or no preference.')


def check_package_types(db, actor, booking, current=None):
    """Each newly chosen Package Type must be an active company entry; an edit may keep one deleted since booking."""
    kept = {item.get('package_type_id') for item in (current or {}).get('items', [])}
    for identity in {item.package_type_id for item in booking.items if item.package_type_id}:
        if str(identity) in kept: continue
        entry = db.scalar(select(Catalog).where(Catalog.organization_id == actor.organization_id, Catalog.id == identity))
        if not entry or entry.kind != 'PACKAGE_TYPE' or not entry.active: raise HTTPException(422, 'Choose an active package type.')


def visible_order(db, actor, identity, lock=False):
    row = record(db, Order, actor, identity, lock)
    if actor.role == 'SHIPPER' and row.shipper_id != actor.shipper_id: raise HTTPException(404, 'Order not found.')
    if actor.role not in {'DISPATCHER', 'SHIPPER'}: raise HTTPException(403, 'Commercial Order access required.')
    return row


def order_view(row, actor):
    result = OrderView.model_validate(row).model_dump(mode='json')
    if actor.role == 'SHIPPER':
        result['facts']['internal_notes'] = ''
        result['pricing']['context'] = {}
        result['pricing']['extra_time'] = None
        if row.billing_shipper_id != actor.shipper_id:
            result['booking'] = {k: v for k, v in result['booking'].items() if k in {'shipper', 'assigned_driver'}}
    return result


def booking_snapshot(db, actor, booking, previous=None):
    def details(identity):
        profile = customer = operational_shipper(db, actor, identity)
        if customer.status != 'ACTIVE': raise HTTPException(409, 'Shipper account must be active to book.')
        return {'id': str(identity), 'name': customer.name, 'company_name': profile.company_name,
            'email': customer.email, 'phone': customer.phone, 'warehouse': profile.warehouse}
    snapshot = {'shipper': details(booking.shipper_id), 'payer': details(booking.billing_shipper_id or booking.shipper_id)}
    if previous is not None and previous['shipper']['id'] == str(booking.shipper_id):
        # Directory changes apply to future Orders; editing a booking keeps its standing assignment.
        assigned = previous.get('assigned_driver')
    else:
        profile = operational_shipper(db, actor, booking.shipper_id)
        assigned = None
        if profile.assigned_driver_id:
            with company_scope(db, actor):
                driver = record(db, Driver, actor, profile.assigned_driver_id)
                assigned = {'id': str(driver.id), 'name': driver.name}
    if assigned: snapshot['assigned_driver'] = assigned
    if previous and previous.get('outcome'): snapshot['outcome'] = previous['outcome']
    return snapshot


def price_or_review(db, actor, booking):
    try: return quote(db, actor, booking)
    except HTTPException as error:
        if error.status_code not in {409,503}: raise
        return {'status': 'NEEDS_ATTENTION', 'review_reason': error.detail, 'stage': 'ESTIMATE'}


def save_children(db, actor, row, booking):
    for stop in booking.stops:
        db.add(OrderStop(id=stop.id, organization_id=actor.organization_id, order_id=row.id,
            kind=stop.kind, data=stop.model_dump(mode='json')))
    db.flush()
    for item in booking.items:
        db.add(OrderItem(id=item.id, organization_id=actor.organization_id, order_id=row.id,
            pickup_id=item.pickup_id, delivery_id=item.delivery_id, quantity=item.quantity, data=item.model_dump(mode='json')))
    db.flush()


def revise_children(db, actor, row, booking, route):
    """Keep OrderStop identities: Route visits, POD evidence and watch incidents reference them."""
    from .models import Evidence
    from app.order_watch.models import Incident
    tenant = actor.organization_id
    db.execute(delete(OrderItem).where(OrderItem.order_id == row.id, OrderItem.organization_id == tenant))
    current = {stop.id: stop for stop in db.scalars(select(OrderStop).where(
        OrderStop.order_id == row.id, OrderStop.organization_id == tenant).with_for_update())}
    wanted = {stop.id: stop for stop in booking.stops}
    removed = [identity for identity in current if identity not in wanted]
    removed += [stop.id for stop in booking.stops if stop.id in current and current[stop.id].kind != stop.kind]
    if removed:
        if route is not None and route.status == 'PLANNED':
            # The planned Route is rebuilt from the revised Order right after this.
            db.execute(delete(RouteStop).where(RouteStop.organization_id == tenant, RouteStop.route_id == route.id,
                RouteStop.stop_id.in_(removed), RouteStop.status == 'PENDING'))
        for model in (RouteStop, Evidence, Incident):
            if db.scalar(select(model.id).where(model.organization_id == tenant, model.stop_id.in_(removed)).limit(1)):
                raise HTTPException(409, 'Stops already on a Route or with delivery records cannot be removed or change type. Keep those stops, or unassign the Order first.')
        db.execute(delete(OrderStop).where(OrderStop.organization_id == tenant, OrderStop.id.in_(removed)))
        db.flush()
    for stop in booking.stops:
        existing = current.get(stop.id)
        if existing is not None and stop.id not in removed:
            existing.data = stop.model_dump(mode='json')
        else:
            db.add(OrderStop(id=stop.id, organization_id=tenant, order_id=row.id, kind=stop.kind, data=stop.model_dump(mode='json')))
    db.flush()
    for item in booking.items:
        db.add(OrderItem(id=item.id, organization_id=tenant, order_id=row.id,
            pickup_id=item.pickup_id, delivery_id=item.delivery_id, quantity=item.quantity, data=item.model_dump(mode='json')))
    db.flush()


def located_stops(booking):
    """Every stop needs a map point for dispatch, routing and the Monitor."""
    return booking.model_copy(update={'stops': [stop.model_copy(update={'address': located(stop.address, 'pickup address' if stop.kind == 'PICKUP' else 'delivery address')})
        for stop in booking.stops]})


def create_order(db, actor, data, key, source=None):
    requested = located_stops(authorized_booking(actor, data))
    def run():
        company_lock(db, actor)
        booking = prepare_booking(db, actor, requested)
        check_preferred_driver(db, actor, booking)
        check_package_types(db, actor, booking)
        check_open_hours(db, actor, booking)
        identity = uuid4()
        row = Order(id=identity, organization_id=actor.organization_id, number=issue_number(db, actor, Order, 'O'),
            shipper_id=booking.shipper_id, billing_shipper_id=booking.billing_shipper_id or booking.shipper_id,
            service_id=booking.service_id, source=source or ('SHIPPER_PORTAL' if actor.role == 'SHIPPER' else 'DISPATCHER'), status='NEW',
            scheduled_at=booking.scheduled_at, facts=booking.model_dump(mode='json'),
            booking=booking_snapshot(db, actor, booking), pricing=price_or_review(db, actor, booking))
        db.add(row); db.flush()
        save_children(db, actor, row, booking)
        audit(db, actor, 'order.created', row.id, actor.organization_id)
        return order_view(row, actor)
    return command(db, actor, key, 'order-create', requested.model_dump(mode='json'), run)


def update_order(db, actor, identity, data, key):
    requested = located_stops(authorized_booking(actor, data.booking))
    def run():
        company_lock(db, actor)
        booking = prepare_booking(db, actor, requested)
        row = visible_order(db, actor, identity, True); version(row, data.version)
        # A cancelled Order stays as it was cancelled; booking it again makes a new Order.
        if row.status == 'CANCELLED': raise HTTPException(409, 'Cancelled orders can’t be changed. Rebook it as a new order.')
        if actor.role == 'SHIPPER' and row.status != 'NEW':
            raise HTTPException(409, 'Only unassigned orders can be edited. Ask the dispatcher to revise this order.')
        revision_route = None
        if actor.role == 'DISPATCHER' and row.route_id and row.status in {'ASSIGNED', 'IN_PROGRESS'}:
            revision_route = record(db, Route, actor, row.route_id, True)
            if revision_route.status == 'PLANNED' and revision_route.locked:
                raise HTTPException(409, 'Locked planned Routes cannot be changed. Unlock or release the Route before editing this Order.')
        check_preferred_driver(db, actor, booking, row.facts.get('preferred_driver_id'))
        check_package_types(db, actor, booking, row.facts)
        if booking.scheduled_at != row.scheduled_at: check_open_hours(db, actor, booking)
        from .pricing import retain_price
        retain_price(db, row)
        # Papers change only through mark_paper, so an edit never drops one that arrived meanwhile.
        booking = booking.model_copy(update={'papers': LoadPapers.model_validate(row.facts.get('papers') or {})})
        row.facts, row.booking = booking.model_dump(mode='json'), booking_snapshot(db, actor, booking, row.booking)
        row.pricing = price_or_review(db, actor, booking)
        row.shipper_id, row.billing_shipper_id = booking.shipper_id, booking.billing_shipper_id or booking.shipper_id
        row.service_id = booking.service_id
        row.scheduled_at = booking.scheduled_at
        revise_children(db, actor, row, booking, revision_route)
        if revision_route is not None:
            route = revision_route
            if route.status == 'PLANNED':
                driver = record(db, Driver, actor, route.driver_id, True)
                vehicle = record(db, Vehicle, actor, route.vehicle_id, True)
                route_orders = list(db.scalars(select(Order).where(
                    Order.organization_id == actor.organization_id, Order.route_id == route.id)))
                from .dispatch import rebuild
                rebuild(db, actor, route, route_orders, driver, vehicle, route.planned_at)
                # Re-sequenced visits are a new Route version, as when an Order joins it.
                changed(db, actor, route, 'route.optimized')
            elif route.status == 'IN_PROGRESS':
                driver = record(db, Driver, actor, route.driver_id, True)
                vehicle = record(db, Vehicle, actor, route.vehicle_id, True)
                route_orders = list(db.scalars(select(Order).where(
                    Order.organization_id == actor.organization_id, Order.route_id == route.id)))
                from .live_dispatch import apply
                apply(db, actor, route, route_orders, driver, vehicle)
        changed(db, actor, row, 'order.updated')
        return order_view(row, actor)
    return command(db, actor, key, 'order-edit:' + str(identity), data.model_dump(mode='json'), run)


def mark_paper(db, actor, identity, data, key):
    """Record that a load's rate con, BOL or POD arrived, or clear it. Allowed at every stage: the POD comes after delivery."""
    def run():
        row = visible_order(db, actor, identity, True); version(row, data.version)
        if row.status == 'CANCELLED': raise HTTPException(409, 'Cancelled loads keep the papers they had.')
        papers = {**(row.facts.get('papers') or {}), data.paper: now().isoformat() if data.received else None}
        row.facts = {**row.facts, 'papers': LoadPapers.model_validate(papers).model_dump(mode='json')}
        changed(db, actor, row, 'order.updated')
        return order_view(row, actor)
    return command(db, actor, key, 'order-paper:' + str(identity), data.model_dump(mode='json'), run)


def cancel_order(db, actor, identity, data, key):
    """Dispatchers cancel any open Order, taking it off its Route; Shippers cancel only unassigned ones."""
    def run():
        company_lock(db, actor)
        row = visible_order(db, actor, identity, True); version(row, data.version)
        if row.status in {'COMPLETED', 'CANCELLED'}: raise HTTPException(409, f'This order is already {row.status.lower()}.')
        if row.status != 'NEW' and actor.role != 'DISPATCHER': raise HTTPException(409, 'Only unassigned orders can be cancelled. Contact dispatch to cancel it.')
        if row.route_id and db.scalar(select(RouteStop.id).join(OrderStop, OrderStop.id == RouteStop.stop_id).where(
                RouteStop.organization_id == actor.organization_id, OrderStop.order_id == row.id, RouteStop.status == 'COMPLETED').limit(1)):
            raise HTTPException(409, 'The driver already completed a stop of this order. Close it as not delivered instead of cancelling.')
        if row.route_id: leave_route(db, actor, row)
        row.status = 'CANCELLED'; changed(db, actor, row, 'order.cancelled')
        return order_view(row, actor)
    return command(db, actor, key, 'order-cancel:' + str(identity), data.model_dump(), run)


def leave_route(db, actor, row, action='route.order_cancelled'):
    """A cancelled or unassigned Order's visits leave its Route; the others keep their sequence and a Route with no open Order closes."""
    tenant = actor.organization_id
    route = record(db, Route, actor, row.route_id, True)
    stop_ids = set(db.scalars(select(OrderStop.id).where(OrderStop.organization_id == tenant, OrderStop.order_id == row.id)))
    db.execute(delete(RouteStop).where(RouteStop.organization_id == tenant, RouteStop.route_id == route.id, RouteStop.stop_id.in_(stop_ids)))
    row.route_id = None
    db.flush()
    visits = list(db.scalars(select(RouteStop).where(RouteStop.organization_id == tenant, RouteStop.route_id == route.id).order_by(RouteStop.position)))
    for visit in visits: visit.position += 10000
    db.flush()
    for position, visit in enumerate(visits): visit.position = position
    removed = {str(identity) for identity in stop_ids}
    plan = {**route.plan, 'stops': [s for s in route.plan.get('stops', []) if s['stop_id'] not in removed], 'revision': int(route.plan.get('revision', 1)) + 1}
    others = set(db.scalars(select(Order.status).where(Order.organization_id == tenant, Order.route_id == route.id)))
    if others & {'NEW', 'ASSIGNED', 'IN_PROGRESS'}:
        # The driver reviews a live Route before the next visit, as after a live insertion.
        if route.status == 'IN_PROGRESS' and plan.get('live_updates_supported'): plan['requires_acknowledgement'] = True
    elif 'COMPLETED' in others: route.status, route.completed_at = 'COMPLETED', now()
    else: route.status, route.locked = 'CANCELLED', False
    route.plan, route.generation = plan, route.generation + 1
    changed(db, actor, route, action)
    if route.status == 'COMPLETED': changed(db, actor, route, 'route.completed')


def archive_order(db, actor, identity, data, key):
    """Dispatcher removal: an unassigned Order is cancelled, then a closed Order leaves the Orders lists. History stays."""
    def run():
        company_lock(db, actor)
        if actor.role != 'DISPATCHER': raise HTTPException(403, 'Dispatcher access required.')
        row = visible_order(db, actor, identity, True); version(row, data.version)
        if row.archived_at is not None: raise HTTPException(409, 'Order is already archived.')
        if row.status in {'ASSIGNED', 'IN_PROGRESS'}: raise HTTPException(409, 'Unassign or complete the order before archiving it.')
        if row.status == 'NEW':
            row.status = 'CANCELLED'; changed(db, actor, row, 'order.cancelled')
        row.archived_at = now(); changed(db, actor, row, 'order.archived')
        return order_view(row, actor)
    return command(db, actor, key, 'order-archive:' + str(identity), data.model_dump(), run)


def restore_order(db, actor, identity, data, key):
    """Return an archived Order to the Orders lists with its closed status unchanged."""
    def run():
        company_lock(db, actor)
        if actor.role != 'DISPATCHER': raise HTTPException(403, 'Dispatcher access required.')
        row = visible_order(db, actor, identity, True); version(row, data.version)
        if row.archived_at is None: raise HTTPException(409, 'Order is not archived.')
        row.archived_at = None; changed(db, actor, row, 'order.restored')
        return order_view(row, actor)
    return command(db, actor, key, 'order-restore:' + str(identity), data.model_dump(), run)


def complete_order(db, actor, identity, data, key):
    """Dispatcher override: close an assigned Order's remaining visits without driver POD, as delivered or as not delivered."""
    def run():
        company_lock(db, actor)
        row = visible_order(db, actor, identity, True); version(row, data.version)
        if actor.role != 'DISPATCHER': raise HTTPException(403, 'Dispatcher access required.')
        if row.status not in {'ASSIGNED', 'IN_PROGRESS'} or not row.route_id: raise HTTPException(409, 'Only an assigned or in-progress Order can be completed.')
        route = record(db, Route, actor, row.route_id, True)
        completed_at = now()
        visits = list(db.scalars(select(RouteStop).join(OrderStop, OrderStop.id == RouteStop.stop_id).where(RouteStop.organization_id == actor.organization_id,
            RouteStop.route_id == route.id, OrderStop.order_id == row.id, RouteStop.status != 'COMPLETED').with_for_update(of=RouteStop)))
        for visit in visits:
            visit.status, visit.completed_at = 'COMPLETED', completed_at
            visit.movements = {**(visit.movements or {}), 'completed_by': 'DISPATCHER', 'outcome': data.outcome}
            changed(db, actor, visit, 'stop.completed')
        if data.outcome == 'NOT_DELIVERED':
            from .execution import mark_not_delivered
            mark_not_delivered(row)
        from .issues import complete
        complete(db, actor, row, completed_at)
        remaining = db.scalar(select(Order.id).where(Order.organization_id == actor.organization_id, Order.route_id == route.id,
            Order.status.in_(['NEW', 'ASSIGNED', 'IN_PROGRESS'])))
        if not remaining and route.status in {'PLANNED', 'IN_PROGRESS'}:
            route.status, route.completed_at = 'COMPLETED', completed_at
            changed(db, actor, route, 'route.completed')
        else: changed(db, actor, route, 'route.progress')
        return order_view(row, actor)
    return command(db, actor, key, 'order-complete:' + str(identity), data.model_dump(), run)
