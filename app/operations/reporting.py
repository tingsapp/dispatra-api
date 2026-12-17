from collections import Counter, defaultdict
from datetime import datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, or_, func
from app import auth
from app.models import User, now
from app.routes import DB
from app.dispatch.service import no_driver
from .models import Order, Shipper, Driver, Vehicle, Catalog, Route, Location, DutySession, Issue, RouteStop, OrderStop, Evidence, AttentionDismissal
from .schemas import AnalyticsView, DriverActivityView, MonitorView, OrderAttentionView
from .common import record, settings as company_settings
from .attention import flags as attention_flags
from . import same_day

router = APIRouter(prefix='/api/v1/companies/{slug}', tags=['Operations reporting'])


def add_no_driver_attention(attention, candidates, explained=frozenset()):
    """Add a dispatch alert unless an overdue-assignment incident already explains it."""
    for order_id, (description, at) in candidates.items():
        # The overdue-assignment incident already includes the no-candidate result;
        # a separate NO_DRIVER row would repeat the same issue in the Monitor.
        if order_id in explained: continue
        attention[order_id].append(('NO_DRIVER', description, at))


SEVERITY = {None: 0, 'WARNING': 1, 'CRITICAL': 2}


def order_attention(db, org, orders, visits_by_stop, observed_at):
    """Computed Needs Attention rows of open Orders: {order_id: [{key, flag, description, at, severity, hidden}]}.

    `key` names a row the dispatcher can hide: the warning kind, or `OPERATIONAL:<incident kind>`. A hidden row stays
    hidden while its Order keeps the version it had when hidden and an incident does not become more severe."""
    from .monitor_day import due_pickup
    from app.order_watch.models import Incident as OperationalIncident
    attention = {}
    for order in orders:
        rows = [(flag, text, order.created_at) for flag, text in attention_flags(order, visits_by_stop, observed_at)]
        if getattr(order, 'status', None) in ('NEW', 'ASSIGNED') and getattr(order, 'scheduled_at', None) is not None and getattr(order, 'facts', None):
            if reminder := due_pickup(order, visits_by_stop, observed_at):
                rows.append(('DUE', reminder['description'], reminder['at']))
        attention[order.id] = rows
    watched = db.scalars(select(OperationalIncident).where(OperationalIncident.organization_id == org,
        OperationalIncident.status.in_(('OPEN','ACKNOWLEDGED')), OperationalIncident.source_issue_id.is_(None))).all()
    explained, incidents = set(), {}
    for incident in watched:
        if incident.order_id not in attention: continue
        text = incident.title + ': ' + incident.description
        attention[incident.order_id].append(('OPERATIONAL', text, incident.created_at))
        incidents[(incident.order_id, text)] = ('OPERATIONAL:' + incident.kind, incident.severity)
        if incident.kind == 'UNASSIGNED': explained.add(incident.order_id)
    add_no_driver_attention(attention, no_driver(db, org, orders), explained)
    versions = {order.id: order.version for order in orders}
    hidden = {(row.order_id, row.key): row for row in db.scalars(select(AttentionDismissal).where(
        AttentionDismissal.organization_id == org, AttentionDismissal.order_id.in_(list(versions))))} if versions else {}
    result = {}
    for order_id, rows in attention.items():
        result[order_id] = []
        for flag, text, at in rows:
            key, severity = incidents.get((order_id, text), (flag, None))
            dismissal = hidden.get((order_id, key))
            result[order_id].append({'key': key, 'flag': flag, 'description': text, 'at': at, 'severity': severity,
                'hidden': bool(dismissal and dismissal.order_version == versions[order_id] and SEVERITY[severity] <= SEVERITY[dismissal.severity])})
    return result


def open_attention(db, org, observed_at):
    """Open Orders by id and their computed Needs Attention rows, with stop visits from active routes."""
    orders = list(db.scalars(select(Order).where(Order.organization_id == org, Order.status.in_(['NEW','ASSIGNED','IN_PROGRESS']))))
    visits = db.scalars(select(RouteStop).join(Route, Route.id == RouteStop.route_id).where(RouteStop.organization_id == org,
        Route.organization_id == org, Route.status.in_(['PLANNED','IN_PROGRESS']))).all()
    return {order.id: order for order in orders}, order_attention(db, org, orders, {str(visit.stop_id): visit for visit in visits}, observed_at)


def dated_orders(db, user, date_from, date_to):
    if (date_from and date_from.tzinfo is None) or (date_to and date_to.tzinfo is None):
        raise HTTPException(422,'Date filters must include a time zone.')
    if date_from and date_to and date_from >= date_to: raise HTTPException(422,'Date range must end after it starts.')
    query = select(Order).where(Order.organization_id == user.organization_id)
    if date_from: query = query.where(Order.scheduled_at >= date_from)
    if date_to: query = query.where(Order.scheduled_at < date_to)
    return list(db.scalars(query))


def verified_proof(stop, visit, evidence, driver_id):
    """Count only the evidence actually accepted by a driver completion."""
    movement = visit.movements or {}
    if movement.get('completed_by') == 'DISPATCHER': return False
    accepted = set(movement.get('evidence_ids') or [])
    kinds = {e.kind for e in evidence if str(e.id) in accepted and e.driver_id == driver_id}
    if movement.get('unattended'):
        valid = movement.get('safe_placement') and 'PHOTO' in kinds
    else:
        valid = bool(movement.get('recipient_name')) and 'SIGNATURE' in kinds
    return bool(valid and (not stop.data.get('photo_required') or 'PHOTO' in kinds))


@router.get('/analytics', response_model=AnalyticsView)
def analytics(slug: str, db: DB, date_from: datetime | None = None, date_to: datetime | None = None, user: User = Depends(auth.dispatcher)):
    from zoneinfo import ZoneInfo
    from .common import settings
    orders = dated_orders(db, user, date_from, date_to)
    _, config = settings(db, user)
    zone = ZoneInfo(config.time_zone)
    ids = [o.id for o in orders]
    statuses = Counter(o.status for o in orders)
    issues = Counter(db.scalars(select(Issue.order_id).where(Issue.organization_id == user.organization_id,
        Issue.order_id.in_(ids), Issue.resolved.is_(False)))) if ids else Counter()
    shipper_ids, service_ids = {o.shipper_id for o in orders}, {o.service_id for o in orders}
    route_ids = {o.route_id for o in orders if o.route_id}
    shippers = {r.id: r for r in db.scalars(select(Shipper).where(Shipper.organization_id == user.organization_id, Shipper.id.in_(shipper_ids)))} if shipper_ids else {}
    services = {r.id: r for r in db.scalars(select(Catalog).where(Catalog.organization_id == user.organization_id, Catalog.id.in_(service_ids)))} if service_ids else {}
    routes = {r.id: r for r in db.scalars(select(Route).where(Route.organization_id == user.organization_id, Route.id.in_(route_ids)))} if route_ids else {}
    drivers = {r.id: r for r in db.scalars(select(Driver).where(Driver.organization_id == user.organization_id, Driver.id.in_({r.driver_id for r in routes.values()})))} if routes else {}
    vehicles = {r.id: r for r in db.scalars(select(Vehicle).where(Vehicle.organization_id == user.organization_id, Vehicle.id.in_({r.vehicle_id for r in routes.values()})))} if routes else {}
    finished_ids = [o.id for o in orders if o.status == 'COMPLETED']
    visits = db.execute(select(RouteStop, OrderStop).join(OrderStop, OrderStop.id == RouteStop.stop_id).where(
        RouteStop.organization_id == user.organization_id, OrderStop.order_id.in_(finished_ids),
        OrderStop.kind == 'DROPOFF', RouteStop.status == 'COMPLETED')).all() if finished_ids else []
    observed = {str(stop.id): (visit, stop) for visit, stop in visits}
    evidence = defaultdict(list)
    if observed:
        for row in db.execute(select(Evidence.id, Evidence.stop_id, Evidence.driver_id, Evidence.kind).where(Evidence.organization_id == user.organization_id, Evidence.stop_id.in_([stop.id for _, stop in visits]), Evidence.kind.in_(('PHOTO', 'SIGNATURE')))):
            evidence[str(row.stop_id)].append(row)
    daily = defaultdict(lambda: {'orders': 0, 'completed': 0, 'on_time': 0, 'late': 0, 'not_measured': 0})
    rows = []
    for order in sorted(orders, key=lambda o: (o.scheduled_at, str(o.id)), reverse=True):
        drops = [s for s in order.facts['stops'] if s['kind'] == 'DROPOFF']
        completed = order.status == 'COMPLETED'
        # A Not delivered Order is closed but never scored on time, late or proven.
        delivered = completed and (order.booking or {}).get('outcome') != 'NOT_DELIVERED'
        # A Same-Day Order's times are suggestions, so it is never scored on time or late.
        known = delivered and bool(drops) and not same_day.flexible(order) and all(s.get('window_end') and s['id'] in observed and observed[s['id']][0].completed_at and observed[s['id']][0].arrived_at and observed[s['id']][0].movements.get('completed_by') != 'DISPATCHER' for s in drops)
        outcome = ('ON_TIME' if all(observed[s['id']][0].completed_at <= datetime.fromisoformat(s['window_end']) for s in drops) else 'LATE') if known else 'NOT_MEASURED'
        route = routes.get(order.route_id)
        driver = drivers.get(route.driver_id) if route else None
        vehicle = vehicles.get(route.vehicle_id) if route else None
        # Accepted evidence belongs to the published assignment; uploaded-but-unused files do not qualify.
        proof = delivered and bool(drops) and all(s['id'] in observed and route and
            verified_proof(observed[s['id']][1], observed[s['id']][0], evidence[s['id']], route.driver_id) for s in drops)
        day = daily[order.scheduled_at.astimezone(zone).date().isoformat()]
        day['orders'] += 1
        if completed:
            day['completed'] += 1
            day[{'ON_TIME': 'on_time', 'LATE': 'late', 'NOT_MEASURED': 'not_measured'}[outcome]] += 1
        rows.append({'id': str(order.id), 'number': order.number, 'scheduled_at': order.scheduled_at.isoformat(),
            'status': order.status, 'source': order.source, 'delivered_at': order.completed_at,
            'shipper_id': str(order.shipper_id), 'driver_id': str(route.driver_id) if route else None,
            'shipper_name': shippers[order.shipper_id].name if order.shipper_id in shippers else '',
            'driver_name': driver.name if driver else '', 'driver_number': driver.number if driver else '',
            'vehicle_unit': vehicle.data.get('unit_number', '') if vehicle else '',
            'service_name': services[order.service_id].data.get('name', '') if order.service_id in services else '',
            'load_size': order.facts.get('load_size'),
            'delivery_outcome': outcome, 'pod_verified': bool(proof), 'open_issues': issues[order.id]})
    on_time = sum(r['delivery_outcome'] == 'ON_TIME' for r in rows)
    measured = sum(r['delivery_outcome'] != 'NOT_MEASURED' for r in rows)
    return {'orders': len(orders), 'statuses': dict(statuses), 'completed_orders': statuses['COMPLETED'],
        'open_issues': sum(issues.values()), 'source_counts': dict(Counter(o.source for o in orders)),
        'pod_verified_orders': sum(r['pod_verified'] for r in rows), 'on_time_orders': on_time,
        'sla_known_orders': measured, 'on_time_percent': round(on_time / measured * 100, 1) if measured else None,
        'daily': [{'date': date, **values} for date, values in sorted(daily.items())], 'rows': rows}


@router.get('/drivers/{identity}/activity', response_model=DriverActivityView)
def driver_activity(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    driver = record(db,Driver,user,identity)
    completed = list(db.scalars(select(Order).join(Route,Route.id == Order.route_id).where(Order.organization_id == user.organization_id,
        Route.driver_id == identity,Order.status.in_(['COMPLETED']))))
    current = db.scalar(select(Route).where(Route.organization_id == user.organization_id,Route.driver_id == identity,Route.status.in_(['PLANNED','IN_PROGRESS'])))
    point = db.scalar(select(Location).join(DutySession,DutySession.id == Location.duty_id).where(Location.organization_id == user.organization_id,
        Location.driver_id == identity,or_(DutySession.ended_at.is_(None),Location.captured_at <= DutySession.ended_at)).order_by(Location.captured_at.desc()).limit(1))
    return {'completed_orders':len(completed),
        'app_connectivity': 'UNKNOWN' if driver.last_seen_at is None else 'CONNECTED' if now()-driver.last_seen_at < timedelta(minutes=2) else 'STALE',
        'app_last_seen':driver.last_seen_at,'gps_captured':point.captured_at if point else None,
        'location_permission':driver.location_permission,'current_route':str(current.id) if current else None}


def attention_order_ids(orders, attention, issue_ids, visits, observed):
    from .monitor_day import due_pickup
    return {order.id for order in orders if order.archived_at is None
        and order.status in ('NEW','ASSIGNED','IN_PROGRESS') and
        (order.id in issue_ids or any(not row['hidden'] for row in attention.get(order.id, []))
         or (not any(row.get('key') == 'DUE' for row in attention.get(order.id, [])) and due_pickup(order, visits, observed)))}


def open_order_attention(db, org, observed, zone=None):
    """Unresolved work per open Order, matching the Orders badge: [(order, [{kind, description, deadline}])].

    A passed pickup window or delivery deadline carries that time, worded in `zone` (the company time zone)."""
    from .monitor_day import due_pickup, passed_deadline
    orders = list(db.scalars(select(Order).where(Order.organization_id == org,
        Order.archived_at.is_(None), Order.status.in_(['NEW','ASSIGNED','IN_PROGRESS'])).order_by(Order.scheduled_at, Order.id)))
    visits = db.scalars(select(RouteStop).join(Route, Route.id == RouteStop.route_id).where(
        RouteStop.organization_id == org, Route.organization_id == org,
        Route.status.in_(['PLANNED','IN_PROGRESS']))).all()
    by_stop = {str(visit.stop_id): visit for visit in visits}
    attention = order_attention(db, org, orders, by_stop, observed)
    issues = list(db.scalars(select(Issue).where(Issue.organization_id == org, Issue.resolved.is_(False))))
    ids = attention_order_ids(orders, attention, {issue.order_id for issue in issues}, by_stop, observed)
    result = []
    for order in orders:
        if order.id not in ids: continue
        reasons = []
        for row in attention[order.id]:
            if row['hidden']: continue
            deadline = passed_deadline(order, row['flag'], observed, by_stop) if row['flag'] in ('LATE_START', 'AT_RISK') else None
            text = row['description']
            if deadline and zone:
                when = deadline.astimezone(zone).strftime('%b %-d, %-I:%M %p %Z')
                text = f'Pickup window ended {when}; no pickup recorded.' if row['flag'] == 'LATE_START' else f'Delivery deadline {when} passed; not delivered.'
            reasons.append({'kind': row['flag'], 'description': text, 'deadline': deadline})
        if not any(row['key'] == 'DUE' for row in attention[order.id]) and (reminder := due_pickup(order, by_stop, observed)):
            reasons.append({'kind': 'DUE', 'description': reminder['description']})
        reasons += [{'kind': 'ISSUE', 'description': issue.description} for issue in issues if issue.order_id == order.id]
        result.append((order, reasons))
    return result


@router.get('/order-attention-count', response_model=dict[str, int])
def order_attention_count(slug: str, db: DB, user: User = Depends(auth.dispatcher)):
    return {'count': len(open_order_attention(db, user.organization_id, now()))}


@router.get('/order-attention', response_model=list[OrderAttentionView])
def order_attention_list(slug: str, db: DB, user: User = Depends(auth.dispatcher)):
    """Why each open Order needs a dispatcher, including Orders whose pickup or delivery time has passed."""
    _, config = company_settings(db, user)
    return [{'order_id': order.id, 'reasons': reasons} for order, reasons in open_order_attention(db, user.organization_id, now(), ZoneInfo(config.time_zone))]


@router.get('/monitor', response_model=MonitorView)
def monitor(slug: str, db: DB, user: User = Depends(auth.dispatcher)):
    from .monitor_day import day_bounds, due_pickup, alert_time, overdue, OPEN_STATES
    observed_at = now()
    _, company_config = company_settings(db, user)
    zone = ZoneInfo(company_config.time_zone)
    start, end = day_bounds(observed_at, zone)
    today = (Order.organization_id == user.organization_id, Order.archived_at.is_(None),
        Order.scheduled_at >= start, Order.scheduled_at < end, Order.status != 'CANCELLED')
    today_ids = select(Order.id).where(*today)
    today_routes = select(Order.route_id).where(*today, Order.route_id.is_not(None))
    routes = list(db.scalars(select(Route).where(Route.organization_id == user.organization_id,
        Route.id.in_(today_routes), Route.status.in_(['PLANNED','IN_PROGRESS']))))
    orders = list(db.scalars(select(Order).where(*today, Order.status.in_(['NEW','ASSIGNED','IN_PROGRESS'])).order_by(Order.created_at.desc(), Order.id.desc())))
    issues = list(db.scalars(select(Issue).where(Issue.organization_id == user.organization_id,
        Issue.order_id.in_(today_ids), Issue.resolved.is_(False))))
    drivers = list(db.scalars(select(Driver).where(Driver.organization_id == user.organization_id,Driver.active.is_(True))))
    route_ids = [route.id for route in routes]
    visits = db.scalars(select(RouteStop).where(RouteStop.organization_id == user.organization_id,
        RouteStop.route_id.in_(route_ids))).all() if route_ids else []
    visits_by_stop = {str(visit.stop_id): visit for visit in visits}
    latest = select(Location.id.label('id'), func.row_number().over(
        partition_by=Location.driver_id,
        order_by=(Location.captured_at.desc(), Location.id.desc())).label('rank')).join(
        DutySession, DutySession.id == Location.duty_id).where(
        Location.organization_id == user.organization_id,
        DutySession.organization_id == user.organization_id,
        DutySession.ended_at.is_(None)).subquery()
    points = {point.driver_id: point for point in db.scalars(select(Location).join(
        latest, Location.id == latest.c.id).where(latest.c.rank == 1))}
    active_duty_ids = set(db.scalars(select(DutySession.driver_id).where(
        DutySession.organization_id == user.organization_id,
        DutySession.ended_at.is_(None))))
    from app.order_watch.estimates import collect as collect_estimates
    estimates = collect_estimates(db, user.organization_id, routes, observed_at)
    attention = order_attention(db, user.organization_id, orders, visits_by_stop, observed_at)
    # Newest first, matching every other Monitor list; hidden warnings leave the list but keep the Order's flags.
    needs_attention = [{'id':str(i.id),'version':i.version,'order_id':str(i.order_id),'kind':i.kind,'description':i.description,'at':i.created_at,'photo_ids':i.photo_ids or []} for i in issues]
    needs_attention.extend({'id':None,'order_id':str(o.id),'kind':row['flag'],'description':row['description'],'at':alert_time(o, row['flag'], observed_at, visits_by_stop) if row['flag'] in ('LATE_START','AT_RISK') else row['at']}
        for o in orders for row in attention[o.id] if not row['hidden'])
    for order in orders:
        if not any(row.get('key') == 'DUE' for row in attention.get(order.id, ())) and (reminder := due_pickup(order, visits_by_stop, observed_at)):
            needs_attention.append(reminder)
    # Open Orders from earlier company days stay off the map but remain dispatcher work.
    needs_attention.extend(overdue(o, zone) for o in db.scalars(select(Order).where(Order.organization_id == user.organization_id,
        Order.archived_at.is_(None), Order.scheduled_at < start, Order.status.in_(list(OPEN_STATES))).order_by(Order.scheduled_at, Order.id).limit(100)))
    needs_attention.sort(key=lambda item: (item['at'], str(item.get('id') or item['order_id']) + item['kind']), reverse=True)
    return {'drivers':[{'id':str(d.id),'name':d.name,'vehicle_id':str(d.vehicle_id) if d.vehicle_id else None,
        'on_duty':d.id in active_duty_ids,
        'location':points[d.id].data if d.id in points else None,
        'gps_status':'UNKNOWN' if d.id not in points else 'FRESH' if observed_at-points[d.id].captured_at < timedelta(minutes=2) else 'STALE',
        'app_last_seen':d.last_seen_at,'location_permission':d.location_permission} for d in drivers],
        'routes':[{'id':str(r.id),'driver_id':str(r.driver_id),'vehicle_id':str(r.vehicle_id),'status':r.status,'plan':r.plan,
                   'estimate':estimates.get(r.id)} for r in routes],
        'orders':[{'id':str(o.id),'number':o.number,'status':o.status,'route_id':str(o.route_id) if o.route_id else None,
                   'pricing_status':o.pricing.get('status'),'review_reason':o.pricing.get('review_reason'),
                   'attention_flags':[row['flag'] for row in attention[o.id] if row['flag'] != 'DUE']} for o in orders],
        'needs_attention':needs_attention}



@router.get('/analytics/export.csv')
def export_analytics(slug: str, db: DB, date_from: datetime | None = None, date_to: datetime | None = None, user: User = Depends(auth.dispatcher)):
    import csv
    import io
    from fastapi.responses import Response
    data=analytics(slug,db,date_from,date_to,user)
    buffer=io.StringIO()
    writer=csv.writer(buffer)
    writer.writerow(['Order', 'Scheduled at', 'Status', 'Source', 'Shipper', 'Driver', 'Delivered at', 'Delivery outcome', 'POD verified', 'Open issues'])
    for row in data['rows']:
        values = [row[key] for key in ['number', 'scheduled_at', 'status', 'source', 'shipper_name', 'driver_name', 'delivered_at', 'delivery_outcome', 'pod_verified', 'open_issues']]
        writer.writerow(["'" + value if isinstance(value, str) and value.startswith(('=', '+', '-', '@')) else value for value in values])
    return Response(buffer.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="analytics.csv"'})
