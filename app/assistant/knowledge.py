"""Workspace-wide operational knowledge projections for the dispatcher chat assistant.

Gives Dispatra fresh, tenant-scoped, bounded facts across company settings, fleet capabilities,
schedule/performance totals, catalog/rate cards, integrations,
unread notifications/messages, archived order fallback, and entity deep-dives — without leaking
secrets, credentials, or raw JSON.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from sqlalchemy import and_, func, or_, select
from app.agents.activity import _agent_projection
from app.agents.models import AgentLog, AgentRun
from app.chat.models import Conversation, Message, ReadPosition
from app.connectors.catalog import BY_ID as CONNECTOR_INFO
from app.connectors.models import Connection
from app.events.models import Notification
from app.intake.models import MailboxConnection
from app.operations.calendar import DAY_NAMES, day_bounds
from app.operations.models import (
    Catalog, Driver, DutySession, Evidence, Location,
    Order, OrderStop, Route, RouteStop, Shipper, Vehicle,
)
from app.operations.schemas import SettingsData
from .diagnostics import (
    GPS_FRESH, WORKER_ERROR_WINDOW, WORKER_STALE, _format_hhmm,
    format_local,
)

AGENT_NAMES = ('DISPATCH', 'ORDER', 'OPERATIONAL')


def agents_health(db, org, observed: datetime) -> dict:
    """Zero-PII health status for DISPATCH, ORDER (intake), and OPERATIONAL (Order Watch) workers."""
    default_entry = {'status': 'UNKNOWN', 'last_run_at': None, 'last_run_dt': None, 'recent_company_error': None}
    if db is None:
        return {name: dict(default_entry) for name in AGENT_NAMES}
    result = {}
    try:
        with _agent_projection(db):
            for name in AGENT_NAMES:
                run = db.scalar(select(AgentRun).where(AgentRun.agent == name).order_by(AgentRun.created_at.desc()).limit(1))
                err = db.scalar(
                    select(AgentLog).join(AgentRun, AgentRun.id == AgentLog.run_id)
                    .where(AgentRun.agent == name, AgentLog.organization_id == org,
                        AgentLog.level == 'ERROR', AgentLog.created_at >= observed - WORKER_ERROR_WINDOW)
                    .order_by(AgentLog.created_at.desc(), AgentLog.id.desc()).limit(1)
                )
                if run is None:
                    result[name] = {**default_entry, 'status': 'NO_RUNS'}
                    continue
                anchor = run.finished_at or run.heartbeat_at or run.created_at
                if run.status == 'RUNNING' and observed - (run.heartbeat_at or run.created_at) <= WORKER_STALE:
                    st = 'RUNNING'
                elif run.status == 'FAILED':
                    st = 'FAILED'
                elif observed - anchor > WORKER_STALE:
                    st = 'STALE'
                else:
                    st = 'HEALTHY'
                result[name] = {
                    'status': st, 'last_run_at': anchor.isoformat(), 'last_run_dt': anchor,
                    'recent_company_error': {'message': err.message, 'at': err.created_at} if err else None,
                }
    except Exception:
        return {name: dict(default_entry) for name in AGENT_NAMES}
    return result


def public_agents_health(health: dict, zone: ZoneInfo) -> dict:
    out = {}
    for name, item in health.items():
        err = item.get('recent_company_error')
        out[name.lower()] = {
            'status': item['status'],
            'last_run_at': format_local(item.get('last_run_dt'), zone) if item.get('last_run_dt') else None,
            'recent_company_error': {'message': err['message'], 'at': format_local(err['at'], zone)} if err else None,
        }
    return out


def company_settings_summary(config: SettingsData | None, observed: datetime, zone: ZoneInfo) -> dict:
    """Zero-PII company rules: full weekly hours, upcoming holidays, taxes, fuel, extra time, units, TMS mode."""
    if config is None:
        return {}
    today = observed.astimezone(zone).date()
    hours = {}
    for day in config.work_hours:
        end = '24:00' if day.end == '23:59' else day.end
        hours[DAY_NAMES[day.day]] = f'{_format_hhmm(day.start)}–{_format_hhmm(end)}' if day.open else 'Closed'
    upcoming_holidays = [
        {'date': h.date.isoformat(), 'name': h.name}
        for h in sorted(config.holidays, key=lambda row: row.date)
        if h.date >= today
    ][:10]
    return {
        'dispatch_mode': config.dispatch_mode,
        'time_zone': config.time_zone,
        'currency': config.currency,
        'units': {'weight': config.weight_unit, 'dimension': config.dimension_unit, 'distance': config.distance_unit},
        'weekly_work_hours': hours,
        'upcoming_holidays': upcoming_holidays,
        'gst_percent': str(config.gst_percent) if config.gst_enabled else None,
        'provincial_tax_percent': str(config.provincial_percent) if config.provincial_enabled else None,
        'dispatch_fee_percent': str(config.dispatch_fee_percent) if config.dispatch_fee_percent is not None else None,
    }


def schedule_and_performance(db, org, observed: datetime, config: SettingsData | None, zone: ZoneInfo) -> dict:
    """Zero-PII schedule horizon counts (tomorrow, next 7 days, prior-day open) and today's priced totals."""
    if db is None: return {}
    if config is not None:
        today_start, today_end = day_bounds(config, observed)
    else:
        from app.operations.monitor_day import day_bounds as zone_bounds
        today_start, today_end = zone_bounds(observed, zone)
    tomorrow_end = today_end + timedelta(days=1)
    week_end = today_end + timedelta(days=7)
    base = (Order.organization_id == org, Order.archived_at.is_(None), Order.status != 'CANCELLED')
    tomorrow = db.scalar(select(func.count()).select_from(Order).where(*base, Order.scheduled_at >= today_end, Order.scheduled_at < tomorrow_end)) or 0
    upcoming_7 = db.scalar(select(func.count()).select_from(Order).where(*base, Order.scheduled_at >= today_end, Order.scheduled_at < week_end)) or 0
    prior_open = db.scalar(select(func.count()).select_from(Order).where(
        Order.organization_id == org, Order.archived_at.is_(None),
        Order.status.in_(('NEW', 'ASSIGNED', 'IN_PROGRESS')), Order.scheduled_at < today_start,
    )) or 0
    today_rows = db.scalars(select(Order).where(*base, Order.scheduled_at >= today_start, Order.scheduled_at < today_end)).all()
    priced_total, currency, priced_count, needs_review_count = Decimal(0), (config.currency if config else ''), 0, 0
    for row in today_rows:
        pricing = row.pricing or {}
        if pricing.get('status') == 'PRICED' and pricing.get('total') is not None:
            try:
                priced_total += Decimal(str(pricing['total']))
                priced_count += 1
                if not currency and pricing.get('currency'): currency = pricing['currency']
            except Exception: pass
        elif pricing.get('status') != 'PRICED':
            needs_review_count += 1
    return {
        'tomorrow_orders': tomorrow, 'upcoming_7_days_orders': upcoming_7, 'prior_days_still_open': prior_open,
        'today_priced_orders': priced_count, 'today_pricing_needs_review': needs_review_count,
        'today_priced_total': f'{currency} {priced_total:.2f}'.strip() if priced_count else None,
    }


def fleet_summary(db, org, observed: datetime, zone: ZoneInfo) -> dict:
    """Compact summary of active drivers (up to 20): duty, free/busy, vehicle, equipment, qualifications, load sizes."""
    if db is None: return {}
    drivers = db.scalars(
        select(Driver).where(Driver.organization_id == org, Driver.archived_at.is_(None), Driver.active.is_(True))
        .order_by(Driver.name).limit(20)
    ).all()
    if not drivers: return {'active_drivers': 0, 'on_duty_free': [], 'drivers': []}
    ids = [d.id for d in drivers]
    on_duty = set(db.scalars(select(DutySession.driver_id).where(
        DutySession.organization_id == org, DutySession.driver_id.in_(ids), DutySession.ended_at.is_(None))).all())
    routes = {r.driver_id: r for r in db.scalars(select(Route).where(
        Route.organization_id == org, Route.driver_id.in_(ids), Route.status.in_(('PLANNED', 'IN_PROGRESS')))).all()}
    veh_ids = {d.vehicle_id for d in drivers if d.vehicle_id}
    vehicles = {v.id: v for v in db.scalars(select(Vehicle).where(
        Vehicle.organization_id == org, Vehicle.id.in_(veh_ids), Vehicle.archived_at.is_(None))).all()} if veh_ids else {}
    entries, free_on_duty = [], []
    for drv in drivers:
        veh, route, is_on_duty = vehicles.get(drv.vehicle_id) if drv.vehicle_id else None, routes.get(drv.id), drv.id in on_duty
        veh_ok = bool(veh and veh.active and (veh.data or {}).get('availability') != 'UNAVAILABLE')
        if is_on_duty and route is None and veh_ok: free_on_duty.append(drv.name)
        data, vdata = drv.data or {}, (veh.data or {}) if veh else {}
        entries.append({
            'name': drv.name, 'on_duty': is_on_duty,
            'route_status': ('in progress' if route.status == 'IN_PROGRESS' else ('planned (locked)' if route.locked else 'planned')) if route else 'free',
            'vehicle': (vdata.get('name') or veh.number) if veh else None, 'vehicle_available': veh_ok,
            'equipment': list(vdata.get('equipment') or []), 'qualifications': list(data.get('qualifications') or []),
            'load_sizes': list(data.get('load_sizes') or ['FTL', 'LTL', 'SMALL_PARCEL']), 'crew_size': data.get('crew_size', 1),
        })
    return {'active_drivers': len(drivers), 'on_duty_free': free_on_duty, 'drivers': entries}


def equipment(db, org) -> dict:
    """The company's active equipment (vehicle types). Loads are billed at the broker's agreed rate, so there are no rate cards."""
    if db is None: return {}
    rows = db.scalars(select(Catalog).where(Catalog.organization_id == org, Catalog.kind == 'VEHICLE_TYPE', Catalog.active.is_(True)).order_by(Catalog.code)).all()
    return {'vehicle_types': [{'name': (row.data or {}).get('name') or row.code, 'code': row.code,
        'equipment': list((row.data or {}).get('equipment') or [])} for row in rows]}

def integrations_health(db, org, zone: ZoneInfo) -> dict:
    """Company mailbox and connector connection statuses and errors (zero secrets)."""
    if db is None: return {}
    mailbox = db.scalar(select(MailboxConnection).where(MailboxConnection.organization_id == org))
    conns = db.scalars(select(Connection).where(Connection.organization_id == org).order_by(Connection.provider)).all()
    return {
        'company_mailbox': (
            {'configured': True, 'last_error': mailbox.last_error}
            if mailbox is not None else {'configured': False}
        ),
        'connectors': [
            {'name': CONNECTOR_INFO[c.provider].name if c.provider in CONNECTOR_INFO else c.provider,
             'status': c.status.replace('_', ' ').lower(), 'paused': bool(c.paused),
             'last_sync_at': format_local(c.last_sync_at, zone), 'last_error': c.last_error}
            for c in conns
        ],
    }


def inbox_summary(db, actor, zone: ZoneInfo) -> dict:
    """Unread dispatcher notifications (latest 5) and unread driver/shipper chat count."""
    if db is None or not getattr(actor, 'id', None): return {}
    org, user_id = actor.organization_id, actor.id
    unread_notif_count = db.scalar(select(func.count()).select_from(Notification).where(
        Notification.organization_id == org, Notification.recipient_user_id == user_id, Notification.read_at.is_(None))) or 0
    recent_notifs = db.scalars(select(Notification).where(
        Notification.organization_id == org, Notification.recipient_user_id == user_id, Notification.read_at.is_(None))
        .order_by(Notification.created_at.desc()).limit(5)).all()
    unread_chats = 0
    try:
        convs = db.scalars(select(Conversation).where(Conversation.organization_id == org, Conversation.last_message_at.is_not(None))
                           .order_by(Conversation.last_message_at.desc()).limit(50)).all()
        if convs:
            cids = [c.id for c in convs]
            reads = {r.conversation_id: r.last_read_seq for r in db.scalars(select(ReadPosition).where(
                ReadPosition.organization_id == org, ReadPosition.user_id == user_id, ReadPosition.conversation_id.in_(cids))).all()}
            latest_seqs = dict(db.execute(select(Message.conversation_id, func.max(Message.seq)).where(
                Message.organization_id == org, Message.conversation_id.in_(cids), Message.sender_user_id != user_id)
                .group_by(Message.conversation_id)).all())
            unread_chats = sum(1 for cid, seq in latest_seqs.items() if seq and seq > reads.get(cid, 0))
    except Exception:
        unread_chats = 0
    return {
        'unread_notifications_count': unread_notif_count,
        'unread_notifications': [{'title': n.title, 'body': n.body[:160], 'at': format_local(n.created_at, zone)} for n in recent_notifs],
        'unread_chat_conversations': unread_chats,
    }


def archived_order_lookup(db, org, query: str, zone: ZoneInfo) -> list[dict]:
    """Check archived Orders when an active-order search for a specific term returned 0 matches."""
    if db is None or not (query or '').strip(): return []
    from .records import clean_order_term
    from .search import pattern
    term = clean_order_term(query)
    if not term: return []
    like = pattern(term)
    rows = db.scalars(
        select(Order).where(Order.organization_id == org, Order.archived_at.is_not(None),
            or_(Order.number.ilike(like, escape='\\'), Order.booking['shipper']['name'].astext.ilike(like, escape='\\')))
        .order_by(Order.archived_at.desc()).limit(5)
    ).all()
    return [
        {'order_number': row.number, 'status': row.status.replace('_', ' ').capitalize(),
         'shipper': (row.booking or {}).get('shipper', {}).get('name', ''),
         'scheduled_at': format_local(row.scheduled_at, zone),
         'archived_at': format_local(row.archived_at, zone)}
        for row in rows
    ]


def _iso_local(value, zone: ZoneInfo) -> str | None:
    if not value: return None
    try: return format_local(datetime.fromisoformat(value), zone)
    except ValueError: return str(value)


def diagnose_driver(db, org, driver, observed: datetime, zone: ZoneInfo) -> dict:
    """Full operational picture for one Driver: capabilities, duty/GPS/app health, vehicle specs, and route stops."""
    data = driver.data or {}
    duty = db.scalar(select(DutySession).where(
        DutySession.organization_id == org, DutySession.driver_id == driver.id, DutySession.ended_at.is_(None)).limit(1)) if db is not None else None
    gps_status, gps_at = 'OFF_DUTY', None
    if duty is not None and db is not None:
        point = db.scalar(select(Location.captured_at).where(
            Location.organization_id == org, Location.driver_id == driver.id, Location.duty_id == duty.id)
            .order_by(Location.captured_at.desc()).limit(1))
        if point is None: gps_status = 'NO_LIVE_GPS'
        else:
            gps_at = format_local(point, zone)
            gps_status = 'FRESH' if (observed - point) < GPS_FRESH else 'STALE'
    app_conn = 'UNKNOWN' if driver.last_seen_at is None else ('CONNECTED' if (observed - driver.last_seen_at) < GPS_FRESH else 'STALE')
    veh = db.scalar(select(Vehicle).where(Vehicle.organization_id == org, Vehicle.id == driver.vehicle_id, Vehicle.archived_at.is_(None))) if (db is not None and driver.vehicle_id) else None
    veh_info = None
    if veh is not None:
        vd = veh.data or {}
        vtype = db.scalar(select(Catalog.data['name'].astext).where(Catalog.organization_id == org, Catalog.id == veh.type_id)) if veh.type_id else None
        veh_info = {
            'name': vd.get('name') or veh.number, 'plate': veh.plate, 'type': vtype,
            'active': bool(veh.active), 'availability': vd.get('availability'),
            'payload_kg': vd.get('payload_kg'), 'volume_m3': vd.get('volume_m3'), 'pallets': vd.get('pallets'),
            'maximum_stops': vd.get('maximum_stops'), 'equipment': list(vd.get('equipment') or []),
            'parking_address': (vd.get('parking_address') or {}).get('text'),
        }
    route_info = None
    if db is not None:
        route = db.scalar(select(Route).where(Route.organization_id == org, Route.driver_id == driver.id, Route.status.in_(('PLANNED', 'IN_PROGRESS'))))
        if route is not None:
            visits = db.scalars(select(RouteStop).where(RouteStop.organization_id == org, RouteStop.route_id == route.id).order_by(RouteStop.position)).all()
            stops_map = {s.id: s for s in db.scalars(select(OrderStop).where(OrderStop.organization_id == org, OrderStop.id.in_([v.stop_id for v in visits]))).all()} if visits else {}
            ord_ids = {s.order_id for s in stops_map.values()}
            ord_nums = dict(db.execute(select(Order.id, Order.number).where(Order.organization_id == org, Order.id.in_(ord_ids))).all()) if ord_ids else {}
            route_info = {
                'status': route.status, 'locked': bool(route.locked),
                'requires_acknowledgement': bool((route.plan or {}).get('requires_acknowledgement')),
                'planned_at': format_local(route.planned_at, zone),
                'started_at': format_local(route.started_at, zone) if route.started_at else None,
                'stops': [
                    {'position': v.position + 1, 'order_number': ord_nums.get(stops_map[v.stop_id].order_id, '') if v.stop_id in stops_map else '',
                     'kind': stops_map[v.stop_id].kind.lower() if v.stop_id in stops_map else '',
                     'address': (stops_map[v.stop_id].data.get('address') or {}).get('text', '')[:100] if v.stop_id in stops_map else '',
                     'status': v.status.lower(), 'planned_at': format_local(v.planned_at, zone),
                     'arrived_at': format_local(v.arrived_at, zone), 'completed_at': format_local(v.completed_at, zone)}
                    for v in visits[:12]
                ],
            }
    return {
        'name': driver.name, 'number': driver.number, 'active': bool(driver.active), 'service_city': driver.service_city,
        'on_duty': duty is not None, 'duty_started_at': format_local(duty.started_at, zone) if duty else None,
        'maximum_work_minutes': data.get('maximum_work_minutes'), 'crew_size': data.get('crew_size', 1),
        'qualifications': list(data.get('qualifications') or []),
        'load_sizes': list(data.get('load_sizes') or ['FTL', 'LTL', 'SMALL_PARCEL']),
        'app_connectivity': app_conn, 'app_last_seen': format_local(driver.last_seen_at, zone),
        'location_permission': driver.location_permission, 'gps_status': gps_status, 'gps_captured_at': gps_at,
        'vehicle': veh_info, 'active_route': route_info,
    }


def diagnose_vehicle(db, org, vehicle, zone: ZoneInfo) -> dict:
    """Full specs and assignment state for one Vehicle."""
    vd = vehicle.data or {}
    vtype = db.scalar(select(Catalog.data['name'].astext).where(Catalog.organization_id == org, Catalog.id == vehicle.type_id)) if (db is not None and vehicle.type_id) else None
    driver = db.scalar(select(Driver).where(Driver.organization_id == org, Driver.vehicle_id == vehicle.id, Driver.archived_at.is_(None))) if db is not None else None
    return {
        'name': vd.get('name') or vehicle.number, 'number': vehicle.number, 'unit_number': vd.get('unit_number'),
        'plate': vehicle.plate, 'province': vehicle.province, 'type': vtype,
        'active': bool(vehicle.active), 'availability': vd.get('availability'),
        'payload_kg': vd.get('payload_kg'), 'volume_m3': vd.get('volume_m3'),
        'dimensions_cm': [vd.get('length_cm'), vd.get('width_cm'), vd.get('height_cm')],
        'pallets': vd.get('pallets'), 'maximum_stops': vd.get('maximum_stops'),
        'equipment': list(vd.get('equipment') or []), 'parking_address': (vd.get('parking_address') or {}).get('text'),
        'attached_driver': driver.name if driver else None,
    }


def diagnose_shipper(db, org, shipper, zone: ZoneInfo) -> dict:
    """Standing driver and open order counts for one carrier (Shipper account)."""
    standing = db.scalar(select(Driver.name).where(Driver.organization_id == org, Driver.id == shipper.assigned_driver_id)) if (db is not None and shipper.assigned_driver_id) else None
    open_orders = db.scalars(select(Order.number).where(
        Order.organization_id == org, Order.shipper_id == shipper.id, Order.archived_at.is_(None),
        Order.status.in_(('NEW', 'ASSIGNED', 'IN_PROGRESS'))).order_by(Order.scheduled_at.desc()).limit(6)).all() if db is not None else []
    return {
        'name': shipper.name, 'company_name': shipper.company_name, 'number': shipper.number,
        'status': shipper.status, 'kind': shipper.kind, 'email_updates': bool(shipper.email_updates),
        'standing_assigned_driver': standing,
        'warehouse_address': (shipper.warehouse or {}).get('text'),
        'instructions': (shipper.instructions or '')[:240] or None,
        'open_orders': list(open_orders),
    }





