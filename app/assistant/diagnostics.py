"""Authoritative operational diagnostics for the dispatcher chat assistant.

Surfaces every reason an Order is unassigned, delayed, or blocked — including company work hours/holidays,
scheduled-day gating, pricing/quote/window blockers, recorded DispatchDecision outcomes (road-verified refusals,
morning duty holds, retry cooldown), Dispatch worker health, live candidate checks, route custody/GPS state,
open reported issues, Order Watch incidents + driver replies, Needs Attention flags, and recent order events.
"""
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from sqlalchemy import select
from app.agents.activity import LABELS as EVENT_LABELS, _agent_projection
from app.agents.models import AgentLog, AgentRun
from app.dispatch.candidates import blocker, evaluate
from app.dispatch.geography import morning_zone
from app.dispatch.models import DispatchDecision
from app.dispatch.service import RETRY as DISPATCH_RETRY, resource_changed
from app.events.models import Event
from app.models import Organization
from app.operations import same_day
from app.operations.calendar import DAY_NAMES, closed_reason, day_bounds
from app.operations.models import Driver, DutySession, Evidence, Issue, Location, Order, OrderStop, Route, RouteStop, Settings, Vehicle
from app.operations.schemas import SettingsData
from app.order_watch.models import Incident, Question

WORKER_STALE = timedelta(minutes=3)
WORKER_ERROR_WINDOW = timedelta(minutes=30)
GPS_FRESH = timedelta(minutes=2)
AWAITING_DUTY_MARKER = 'Morning allocation is waiting for the scheduled driver to confirm On Duty.'
BATCH_LIMIT = 5
BATCH_CANDIDATE_LIMIT = 3


def load_config(db, org) -> tuple[SettingsData | None, datetime | None]:
    if db is None: return None, None
    row = db.scalar(select(Settings).where(Settings.organization_id == org))
    data = getattr(row, 'data', None)
    if not isinstance(data, dict): return None, None
    try: return SettingsData.model_validate(data), getattr(row, 'updated_at', None)
    except Exception: return None, getattr(row, 'updated_at', None)


def config_zone(config: SettingsData | None) -> ZoneInfo:
    try: return ZoneInfo((config.time_zone if config else None) or 'UTC')
    except (ZoneInfoNotFoundError, ValueError, TypeError): return ZoneInfo('UTC')


def format_local(dt: datetime | None, zone: ZoneInfo) -> str | None:
    if dt is None: return None
    return dt.astimezone(zone).strftime('%a %b %-d, %Y %-I:%M %p %Z')


def format_time_short(dt: datetime | None, zone: ZoneInfo) -> str | None:
    if dt is None: return None
    return dt.astimezone(zone).strftime('%-I:%M %p %Z')


def _format_hhmm(value: str) -> str:
    if value == '24:00': return '12:00 AM'
    hour, minute = map(int, value.split(':'))
    return f'{hour % 12 or 12}:{minute:02d} {"AM" if hour < 12 else "PM"}'


def today_hours_label(config: SettingsData | None, at: datetime) -> str | None:
    if config is None: return None
    local = at.astimezone(config_zone(config))
    holiday = next((h for h in config.holidays if h.date == local.date()), None)
    if holiday: return f'Closed ({holiday.name})'
    day = config.work_hours[local.weekday()]
    if not day.open: return f'Closed on {DAY_NAMES[day.day]}s'
    end = '24:00' if day.end == '23:59' else day.end
    return f'{_format_hhmm(day.start)}–{_format_hhmm(end)}'


def next_opening(config: SettingsData | None, at: datetime) -> datetime | None:
    """Next company-local opening timestamp after `at` when closed, searching up to 14 days."""
    if config is None: return None
    zone = config_zone(config)
    local = at.astimezone(zone)
    holidays = {h.date for h in config.holidays}
    for offset in range(15):
        day_date = local.date() + timedelta(days=offset)
        if day_date in holidays: continue
        day = config.work_hours[day_date.weekday()]
        if not day.open: continue
        sh, sm = map(int, day.start.split(':'))
        candidate = datetime.combine(day_date, time(sh, sm), zone)
        if offset == 0:
            if local < candidate: return candidate
            continue
        return candidate
    return None


def worker_health(db, org, observed: datetime) -> dict:
    """Non-PII Dispatch worker health + recent company-scoped error, read safely under `_agent_projection`."""
    default = {'status': 'UNKNOWN', 'last_run_at': None, 'last_run_dt': None, 'last_run_age_seconds': None, 'recent_company_error': None}
    if db is None: return default
    try:
        with _agent_projection(db):
            run = db.scalar(select(AgentRun).where(AgentRun.agent == 'DISPATCH').order_by(AgentRun.created_at.desc()).limit(1))
            err = db.scalar(
                select(AgentLog).join(AgentRun, AgentRun.id == AgentLog.run_id)
                .where(AgentRun.agent == 'DISPATCH', AgentLog.organization_id == org,
                    AgentLog.level == 'ERROR', AgentLog.created_at >= observed - WORKER_ERROR_WINDOW)
                .order_by(AgentLog.created_at.desc(), AgentLog.id.desc()).limit(1)
            )
    except Exception:
        return default
    if run is None: return {**default, 'status': 'NO_RUNS'}
    anchor = run.finished_at or run.heartbeat_at or run.created_at
    age = max(0, int((observed - anchor).total_seconds()))
    if run.status == 'RUNNING' and observed - (run.heartbeat_at or run.created_at) <= WORKER_STALE: status = 'RUNNING'
    elif run.status == 'FAILED': status = 'FAILED'
    elif observed - anchor > WORKER_STALE: status = 'STALE'
    else: status = 'HEALTHY'
    return {
        'status': status, 'last_run_at': anchor.isoformat(), 'last_run_dt': anchor, 'last_run_age_seconds': age,
        'recent_company_error': {'message': err.message, 'at': err.created_at} if err is not None else None,
    }


def company_dispatch_status(db, org, observed: datetime, config: SettingsData | None = None, settings_updated_at: datetime | None = None) -> dict:
    """Authoritative, zero-PII company schedule, dispatch mode, and auto-dispatch worker state."""
    if config is None: config, settings_updated_at = load_config(db, org)
    zone = config_zone(config)
    company_active = True
    if db is not None:
        try:
            org_row = db.get(Organization, org)
            if org_row is not None: company_active = bool(org_row.active)
        except Exception: pass
    closed = closed_reason(config, observed) if config is not None else None
    opens = next_opening(config, observed) if closed is not None else None
    worker = worker_health(db, org, observed)
    err = worker.get('recent_company_error')
    return {
        'dispatch_mode': 'AUTO' if (config and config.dispatch_mode == 'AUTO') else 'MANUAL',
        'company_active': company_active,
        'time_zone': str(zone),
        'local_time': format_local(observed, zone),
        'company_open': closed is None,
        'closed_reason': closed,
        'today_hours': today_hours_label(config, observed),
        'next_open_at': format_local(opens, zone) if opens else None,
        'worker': {
            'status': worker['status'],
            'last_run_at': format_local(worker['last_run_dt'], zone) if worker['last_run_dt'] else None,
            'last_run_age_seconds': worker['last_run_age_seconds'],
            'recent_company_error': {'message': err['message'], 'at': format_local(err['at'], zone)} if err else None,
        },
        '_last_run_dt': worker['last_run_dt'],
        '_settings_updated_at': settings_updated_at,
    }


def public_company_status(status: dict) -> dict:
    return {k: v for k, v in status.items() if not k.startswith('_')}


def _friendly(reason: str, driver_name: str = 'The driver') -> str:
    from . import actions
    return actions.friendly(reason, SimpleNamespace(name=driver_name))


def _latest_decisions(db, org, order_id) -> tuple[DispatchDecision | None, DispatchDecision | None]:
    if db is None: return None, None
    latest = db.scalar(
        select(DispatchDecision).where(DispatchDecision.organization_id == org, DispatchDecision.order_id == order_id)
        .order_by(DispatchDecision.created_at.desc(), DispatchDecision.id.desc()).limit(1)
    )
    if latest is not None and latest.mode == 'AUTO': return latest, latest
    latest_auto = db.scalar(
        select(DispatchDecision).where(DispatchDecision.organization_id == org, DispatchDecision.order_id == order_id, DispatchDecision.mode == 'AUTO')
        .order_by(DispatchDecision.created_at.desc(), DispatchDecision.id.desc()).limit(1)
    )
    return latest, latest_auto


def _assigning_decision(db, org, order_id) -> DispatchDecision | None:
    if db is None: return None
    return db.scalar(select(DispatchDecision).where(DispatchDecision.organization_id == org, DispatchDecision.order_id == order_id,
        DispatchDecision.status == 'ASSIGNED').order_by(DispatchDecision.created_at.desc(), DispatchDecision.id.desc()).limit(1))


def _decision_view(row: DispatchDecision, order_version: int, zone: ZoneInfo) -> dict:
    excluded = [
        {'driver_name': item.get('driver_name') or 'Driver', 'reason': _friendly(str(item.get('reason', '')), item.get('driver_name') or 'Driver')}
        for item in (row.excluded or [])[:8]
    ]
    chosen = next((c.get('driver_name') for c in row.candidates or [] if row.driver_id and c.get('driver_id') == str(row.driver_id)), None)
    return {
        'mode': row.mode, 'status': row.status, 'matches_current_version': row.order_version == order_version,
        'at': format_local(row.created_at, zone), 'ranked_by': row.ranked_by, 'chosen_driver': chosen,
        'summary': row.summary or '', 'error_code': row.error_code, 'excluded': excluded,
        'ranking_rule': RANKING_RULE, 'ranking': [_ranked_candidate(c, index, row) for index, c in enumerate((row.candidates or [])[:6], 1)],
        'zone_basis': "the Order's first pickup" if row.created_at >= PICKUP_ZONE_SINCE
            else "the Order's first drop-off (rule in force before 2026-12-01; morning zones now come from the first pickup)",
    }


# Decisions saved before this release used the first drop-off's zone; later ones use the first pickup's.
PICKUP_ZONE_SINCE = datetime(2026, 12, 1, 2, 19, tzinfo=timezone.utc)
RANKING_RULE = ('Recorded order, first wins: (1) morning zone pass only - a vehicle parked in the Order\'s morning zone '
    '(see zone_basis) ranks ahead of every vehicle parked outside it, however far; (2) within the same zone tier, joining an existing route '
    'that adds no more time than a new route; (3) lowest score (added driving including the trip to the pickup, wait time, '
    'delivery-area grouping, workload, vehicle type fit). Start positions use live GPS under 2 minutes old, otherwise the '
    'vehicle parking address.')


def _ranked_candidate(candidate: dict, rank: int, row: DispatchDecision) -> dict:
    """One recorded candidate with the facts that decided its place; no addresses or contact details."""
    metrics = candidate.get('metrics') or {}
    zone_match = metrics.get('home_zone_match')
    return {
        'rank': rank, 'driver_name': candidate.get('driver_name'), 'vehicle_name': candidate.get('vehicle_name'),
        'chosen': bool(row.driver_id) and candidate.get('driver_id') == str(row.driver_id),
        'morning_zone': None if zone_match is None else 'parks in the morning zone' if zone_match else 'parks outside the morning zone',
        'score': candidate.get('score'), 'added_driving_minutes': metrics.get('extra_minutes'),
        'distance_to_pickup_km': metrics.get('deadhead_km'),
        'start_position': {'GPS': 'live GPS', 'PARKING': 'vehicle parking address'}.get(metrics.get('position'), metrics.get('position')),
        'joins_route_with_orders': metrics.get('route_orders') or 0, 'reason': (candidate.get('reason') or '')[:200],
        'facts': [str(f)[:160] for f in (candidate.get('facts') or [])[:6]],
    }


def _order_problems(db, org, order, zone: ZoneInfo, observed: datetime) -> list[dict]:
    """Every active problem on an Order: reported issues, Order Watch incidents + driver replies, and attention flags."""
    if db is None: return []
    problems = []
    open_issues = db.scalars(
        select(Issue).where(Issue.organization_id == org, Issue.order_id == order.id, Issue.resolved.is_(False))
        .order_by(Issue.created_at.desc(), Issue.id.desc()).limit(8)
    ).all()
    for item in open_issues:
        problems.append({'source': 'reported_issue', 'kind': item.kind.replace('_', ' ').lower(),
            'description': item.description[:300], 'at': format_local(item.created_at, zone)})
    incidents = db.scalars(
        select(Incident).where(Incident.organization_id == org, Incident.order_id == order.id, Incident.status.in_(('OPEN', 'ACKNOWLEDGED')))
        .order_by(Incident.created_at.desc(), Incident.id.desc()).limit(8)
    ).all()
    if incidents:
        questions = {q.incident_id: q for q in db.scalars(
            select(Question).where(Question.organization_id == org, Question.incident_id.in_([inc.id for inc in incidents]))
        ).all()}
        for inc in incidents:
            entry = {'source': 'order_watch', 'kind': inc.kind.replace('_', ' ').lower(), 'severity': inc.severity.lower(),
                'title': inc.title, 'description': inc.description[:300], 'at': format_local(inc.created_at, zone)}
            facts = [f'{f.get("label")}: {f.get("value")}' for f in (inc.evidence or [])[:6] if isinstance(f, dict) and f.get('label')]
            if facts: entry['evidence'] = facts
            q = questions.get(inc.id)
            if q is not None:
                q_info = {'status': q.status.lower(), 'prompt': q.prompt[:200]}
                if q.status == 'ANSWERED':
                    if q.reasons: q_info['reasons'] = list(q.reasons)
                    elif q.reason: q_info['reason'] = q.reason
                    if q.details: q_info['details'] = q.details[:200]
                    if q.estimated_ready_at: q_info['estimated_ready_at'] = format_local(q.estimated_ready_at, zone)
                    if q.answered_at: q_info['answered_at'] = format_local(q.answered_at, zone)
                entry['driver_question'] = q_info
            problems.append(entry)
    try:
        from app.operations.reporting import order_attention
        visits = {str(v.stop_id): v for v in db.scalars(select(RouteStop).where(RouteStop.organization_id == org, RouteStop.route_id == order.route_id)).all()} if order.route_id else {}
        for row in order_attention(db, org, [order], visits, observed).get(order.id, []):
            if row['flag'] == 'OPERATIONAL': continue
            problems.append({'source': 'attention', 'kind': row['flag'].replace('_', ' ').lower(), 'description': row['description'][:240],
                'dismissed': bool(row['hidden']), 'at': format_local(row['at'], zone) if isinstance(row.get('at'), datetime) else None})
    except Exception: pass
    return problems


def _route_status(db, org, order, zone: ZoneInfo, observed: datetime) -> dict | None:
    if db is None or not order.route_id: return None
    route = db.scalar(select(Route).where(Route.organization_id == org, Route.id == order.route_id))
    if route is None: return None
    driver = db.scalar(select(Driver).where(Driver.organization_id == org, Driver.id == route.driver_id))
    vehicle = db.scalar(select(Vehicle).where(Vehicle.organization_id == org, Vehicle.id == route.vehicle_id))
    on_duty = bool(driver and db.scalar(select(DutySession.id).where(
        DutySession.organization_id == org, DutySession.driver_id == driver.id, DutySession.ended_at.is_(None)).limit(1)))
    gps_status, gps_at = 'OFF_DUTY', None
    if driver and on_duty:
        point = db.scalar(select(Location.captured_at).join(DutySession, DutySession.id == Location.duty_id).where(
            Location.organization_id == org, Location.driver_id == driver.id, DutySession.ended_at.is_(None))
            .order_by(Location.captured_at.desc()).limit(1))
        if point is None: gps_status = 'NO_LIVE_GPS'
        else:
            gps_at = format_local(point, zone)
            gps_status = 'FRESH' if (observed - point) < GPS_FRESH else 'STALE'
    visits = db.scalars(select(RouteStop).where(RouteStop.organization_id == org, RouteStop.route_id == route.id).order_by(RouteStop.position)).all()
    plan = route.plan or {}
    return {
        'status': route.status, 'locked': bool(route.locked), 'requires_acknowledgement': bool(plan.get('requires_acknowledgement')),
        'planned_at': format_local(route.planned_at, zone),
        'started_at': format_local(route.started_at, zone) if getattr(route, 'started_at', None) else None,
        'driver_name': driver.name if driver else None, 'driver_on_duty': on_duty,
        'driver_gps_status': gps_status, 'driver_gps_at': gps_at,
        'vehicle_name': (vehicle.data.get('name') or vehicle.number) if vehicle else None,
        'stops_completed': sum(1 for v in visits if v.status == 'COMPLETED'),
        'stops_arrived': sum(1 for v in visits if v.status != 'COMPLETED' and v.arrived_at is not None),
        'stops_pending': sum(1 for v in visits if v.status != 'COMPLETED'),
    }


def _recent_events(db, org, order_id, zone: ZoneInfo) -> list[dict]:
    if db is None: return []
    rows = db.scalars(select(Event).where(Event.organization_id == org, Event.order_id == order_id, Event.dispatchers.is_(True))
        .order_by(Event.created_at.desc(), Event.seq.desc()).limit(6)).all()
    return [{'event': EVENT_LABELS.get(row.type, row.type.replace('.', ' ')), 'actor': row.actor_type.lower(), 'at': format_local(row.created_at, zone)} for row in rows]


def _unassigned_gate_reasons(order, observed: datetime, config: SettingsData | None, company_status: dict, zone: ZoneInfo) -> tuple[list[str], str | None, str | None]:
    """Order-level blockers plus company schedule/mode/future-day auto-dispatch gates."""
    from .search import stop_window_problem
    reasons: list[str] = []
    block = blocker(order)
    window_issue = stop_window_problem(order, zone, observed) if getattr(order, 'scheduled_at', None) and getattr(order, 'facts', None) else None
    if getattr(order, 'archived_at', None) is not None:
        reasons.append('Order is archived, so it is no longer active for dispatch.')
    if block:
        review = (order.pricing or {}).get('review_reason')
        if (order.pricing or {}).get('status') != 'PRICED' and review:
            reasons.append(f'Order needs pricing review before assignment ({review}).')
        else:
            reasons.append(_friendly(block))
    if window_issue:
        reasons.append(window_issue)

    mode = company_status['dispatch_mode']
    if not company_status['company_active']:
        reasons.append('Company account is inactive, so auto dispatch does not run.')
    elif mode != 'AUTO':
        reasons.append('Auto dispatch is off (dispatch mode is set to Manual). Orders wait for manual assignment.')
    else:
        if not company_status['company_open']:
            msg = f'Auto dispatch is paused because the company is closed right now ({company_status["closed_reason"]} Current company time is {company_status["local_time"]}).'
            if company_status['next_open_at']:
                msg += f' It will resume when the company opens at {company_status["next_open_at"]}.'
            reasons.append(msg)
        if config is not None and getattr(order, 'scheduled_at', None) is not None:
            _, end_of_today = day_bounds(config, observed)
            if order.scheduled_at >= end_of_today:
                reasons.append(
                    f'Scheduled pickup is on a future day ({format_local(order.scheduled_at, zone)}). '
                    'Auto dispatch only assigns orders scheduled for today or earlier; this order will wait until its pickup day.'
                )
    return reasons, block, window_issue


def _decision_and_worker_reasons(db, org, order, observed: datetime, config: SettingsData | None, company_status: dict, zone: ZoneInfo, auto_for_ver) -> tuple[list[str], str | None]:
    """Explain recorded AUTO DispatchDecision outcomes, retry cooldown, or Dispatch worker state."""
    reasons: list[str] = []
    retry_until = None
    if auto_for_ver is not None:
        if auto_for_ver.status == 'NO_CANDIDATE':
            excluded_list = auto_for_ver.excluded or []
            if any(item.get('reason') == AWAITING_DUTY_MARKER for item in excluded_list):
                reasons.append('Morning roster allocation is waiting for the scheduled driver to confirm On Duty.')
            else:
                reasons.append(
                    f'Auto dispatch checked this order at {format_local(auto_for_ver.created_at, zone)} with road-verified routing '
                    f'and found no eligible driver ({len(excluded_list)} driver check(s) failed).'
                )
            if observed - auto_for_ver.created_at < DISPATCH_RETRY:
                if not (db is not None and resource_changed(db, org, auto_for_ver.created_at)):
                    retry_until = format_time_short(auto_for_ver.created_at + DISPATCH_RETRY, zone)
                    reasons.append(
                        f'Auto dispatch is in its 5-minute retry cooldown (next automatic check around {retry_until}, '
                        'or sooner if a driver, vehicle, duty status, route, or setting changes).'
                    )
        elif auto_for_ver.status == 'ASSIGNED':
            reasons.append(
                'A previous auto-dispatch decision is still recorded as assigned for this order version, '
                'so auto dispatch is skipping re-evaluation until the order is updated.'
            )
        return reasons, retry_until

    is_due_today = config is None or getattr(order, 'scheduled_at', None) is None or order.scheduled_at < day_bounds(config, observed)[1]
    if company_status['company_open'] and is_due_today:
        worker = company_status['worker']
        last_run_dt = company_status.get('_last_run_dt')
        if worker['status'] in {'STALE', 'NO_RUNS'}:
            suffix = f' (last run {worker["last_run_at"]}).' if worker['last_run_at'] else ' (no runs recorded).'
            reasons.append('The auto-dispatch worker has not completed a cycle recently' + suffix)
        elif worker['recent_company_error']:
            err = worker['recent_company_error']
            reasons.append(f'The auto-dispatch worker hit an error for this company at {err["at"]}: {err["message"]}')
        elif worker['status'] == 'FAILED':
            reasons.append('The latest auto-dispatch worker cycle failed.')
        elif last_run_dt is not None and getattr(order, 'updated_at', None) is not None and order.updated_at > last_run_dt:
            reasons.append('Order was just created or updated after the last auto-dispatch cycle; it is waiting for the next 30-second cycle.')
        elif last_run_dt is not None and company_status.get('_settings_updated_at') is not None and company_status['_settings_updated_at'] > last_run_dt:
            reasons.append('Company dispatch settings were just updated after the last auto-dispatch cycle; this order is waiting for the next 30-second cycle.')
    return reasons, retry_until


def _evaluate_unassigned(db, actor, order, observed: datetime, config: SettingsData | None, company_status: dict, zone: ZoneInfo, include_candidates: bool) -> dict:
    """Combine gate, decision, worker, and live candidate screening for a NEW Order."""
    org = actor.organization_id
    reasons, block, window_issue = _unassigned_gate_reasons(order, observed, config, company_status, zone)
    latest_decision, latest_auto = _latest_decisions(db, org, order.id)
    decision_view = _decision_view(latest_decision, order.version, zone) if latest_decision is not None else None
    auto_for_ver = latest_auto if (latest_auto is not None and latest_auto.order_version == order.version) else None

    retry_until = None
    if company_status['dispatch_mode'] == 'AUTO' and not block and getattr(order, 'archived_at', None) is None:
        extra_reasons, retry_until = _decision_and_worker_reasons(db, org, order, observed, config, company_status, zone, auto_for_ver)
        reasons.extend(extra_reasons)

    candidates_snapshot = None
    if block:
        candidates_snapshot = {'order_number': order.number, 'blocker': _friendly(block), 'eligible': [], 'excluded': [], 'estimated_only': True}
    elif include_candidates:
        cands, excl = evaluate(db, actor, order, road=False)
        candidates_snapshot = {
            'order_number': order.number, 'blocker': window_issue if not cands else None, 'estimated_only': True,
            'eligible': [{'driver_name': c['driver_name'], 'vehicle_name': c['vehicle_name'],
                'extra_minutes': c['metrics']['extra_minutes'], 'deadhead_km': c['metrics']['deadhead_km'],
                'live_insertion': c['metrics']['live_insertion'], 'summary': c['facts'][:3]} for c in cands[:5]],
            'excluded': [{'driver_name': e['driver_name'], 'reason': _friendly(e['reason'], e['driver_name'])} for e in excl[:8]],
        }
        if not cands:
            if not any('no eligible driver' in r.lower() or 'deadline' in r.lower() for r in reasons):
                reasons.append(f'No active driver is currently eligible for this order ({len(excl)} driver(s) checked).' if excl else 'No active drivers are available in the company.')
        elif auto_for_ver is not None and auto_for_ver.status == 'NO_CANDIDATE':
            reasons.append('Straight-line screening shows driver(s) that look close, but road-verified travel/traffic or live route rules refused them during the recorded auto-dispatch attempt.')

    return {'unassigned_reasons': reasons, 'last_dispatch_decision': decision_view,
        'retry_cooldown_until': retry_until, 'candidates': candidates_snapshot}


def _order_cargo_and_pricing(order, observed: datetime, zone: ZoneInfo) -> tuple[dict, dict]:
    """Structured cargo summary and pricing breakdown for an Order."""
    facts, pricing = order.facts or {}, order.pricing or {}
    items = facts.get('items') or []
    total_pieces = sum(int(i.get('quantity') or 0) for i in items)
    total_weight_kg = round(sum(float(i.get('weight_kg') or 0) * int(i.get('quantity') or 0) for i in items), 2)
    total_pallets = sum(int(i.get('pallets') or 0) * int(i.get('quantity') or 0) for i in items)
    cargo = {
        'pieces': total_pieces, 'total_weight_kg': total_weight_kg, 'total_pallets': total_pallets,
        'dangerous_goods': any(i.get('dangerous_goods') for i in items),
        'fragile': any(i.get('fragile') for i in items),
        'items': [{'description': (i.get('description') or '')[:80], 'quantity': i.get('quantity'),
            'weight_kg': i.get('weight_kg'), 'dimensions_cm': [i.get('length_cm'), i.get('width_cm'), i.get('height_cm')]} for i in items[:6]],
    }
    if facts.get('internal_notes'): cargo['internal_notes'] = str(facts['internal_notes'])[:240]
    ctx = pricing.get('context') or {}
    expires = pricing.get('expires_at')
    expired, expires_text = False, None
    if expires:
        try:
            exp_dt = datetime.fromisoformat(expires)
            expired, expires_text = exp_dt < observed, format_local(exp_dt, zone)
        except ValueError: pass
    lines = [{'label': l.get('label') or l.get('kind'), 'amount': l.get('amount')} for l in (pricing.get('lines') or [])[:10] if isinstance(l, dict)]
    price_info = {
        'status': pricing.get('status'), 'review_reason': pricing.get('review_reason'),
        'currency': pricing.get('currency'), 'total': pricing.get('total'),
        'method': pricing.get('method'), 'rate_card': (ctx.get('card') or {}).get('name'),
        'service': (ctx.get('service') or {}).get('name'),
        'expires_at': expires_text, 'quote_expired': expired,
        'charge_lines': lines, 'extra_time': pricing.get('extra_time'),
    }
    return cargo, price_info


def _order_stops_and_pod(db, org, order, zone: ZoneInfo) -> list[dict]:
    """Per-stop addresses, windows, execution timestamps, and POD/evidence summary."""
    stops = (order.facts or {}).get('stops') or []
    visits, evidence_by_stop = {}, {}
    if db is not None and order.route_id:
        for v in db.scalars(select(RouteStop).where(RouteStop.organization_id == org, RouteStop.route_id == order.route_id)).all():
            visits[str(v.stop_id)] = v
    if db is not None and stops and order.status in {'ASSIGNED', 'IN_PROGRESS', 'COMPLETED'}:
        stop_uuids = [UUID(s['id']) for s in stops if s.get('id')]
        if stop_uuids:
            for kind, stop_id in db.execute(select(Evidence.kind, Evidence.stop_id).where(
                Evidence.organization_id == org, Evidence.stop_id.in_(stop_uuids))).all():
                evidence_by_stop.setdefault(str(stop_id), set()).add(kind)
    out = []
    for s in stops[:8]:
        sid = str(s.get('id') or '')
        visit = visits.get(sid)
        entry = {
            'kind': 'pickup' if s.get('kind') == 'PICKUP' else 'drop-off',
            'address': (s.get('address') or {}).get('text', '')[:120],
            'contact_name': s.get('contact_name') or None,
            'window_start': format_local(datetime.fromisoformat(s['window_start']), zone) if s.get('window_start') else None,
            'window_end': format_local(datetime.fromisoformat(s['window_end']), zone) if s.get('window_end') else None,
            'instructions': (s.get('instructions') or '')[:160] or None,
        }
        if visit is not None:
            mv = visit.movements or {}
            entry['visit_status'] = visit.status.lower()
            entry['planned_at'] = format_local(visit.planned_at, zone)
            entry['arrived_at'] = format_local(visit.arrived_at, zone)
            entry['completed_at'] = format_local(visit.completed_at, zone)
            if visit.status == 'COMPLETED':
                entry['pod'] = {
                    'completed_by': mv.get('completed_by', 'DRIVER').lower(),
                    'recipient_name': mv.get('recipient_name'),
                    'unattended': bool(mv.get('unattended')),
                    'evidence': sorted(evidence_by_stop.get(sid, set())),
                }
                if s.get('window_end') and visit.completed_at and not same_day.flexible(order):
                    try: entry['on_time'] = visit.completed_at <= datetime.fromisoformat(s['window_end'])
                    except ValueError: pass
        out.append(entry)
    return out


def diagnose_order(db, actor, order, observed: datetime, *, config: SettingsData | None = None, company_status: dict | None = None, include_candidates: bool = True) -> dict:
    """Comprehensive, factual diagnostic report for any single Order."""
    org = actor.organization_id
    settings_updated_at = None
    if config is None: config, settings_updated_at = load_config(db, org)
    if company_status is None: company_status = company_dispatch_status(db, org, observed, config, settings_updated_at)
    zone = config_zone(config)
    facts, booking = order.facts or {}, order.booking or {}
    standing = booking.get('assigned_driver')
    preferred_name = (
        db.scalar(select(Driver.name).where(Driver.organization_id == org, Driver.id == facts['preferred_driver_id']))
        if db is not None and facts.get('preferred_driver_id') else None
    )
    home = None
    if config is not None and order.status == 'NEW':
        try: home = morning_zone(order, config, observed)
        except Exception: home = None

    cargo, price_info = _order_cargo_and_pricing(order, observed, zone)
    report = {
        'order_number': order.number, 'status': order.status, 'archived': getattr(order, 'archived_at', None) is not None,
        'source': getattr(order, 'source', None),
        'scheduled_at': format_local(getattr(order, 'scheduled_at', None), zone),
        'created_at': format_local(getattr(order, 'created_at', None), zone),
        'updated_at': format_local(getattr(order, 'updated_at', None), zone),
        'completed_at': format_local(getattr(order, 'completed_at', None), zone),
        'cargo': cargo, 'pricing': price_info,
        'stops': _order_stops_and_pod(db, org, order, zone),
        'requirements': {
            'standing_driver': standing.get('name') if isinstance(standing, dict) else None,
            'preferred_driver': preferred_name, 'load_size': facts.get('load_size'),
            'dangerous_goods': any(item.get('dangerous_goods') for item in facts.get('items', ())),
            'morning_zone': home.name if home is not None else None,
        },
        'problems': _order_problems(db, org, order, zone, observed),
        'recent_events': _recent_events(db, org, order.id, zone),
    }
    if order.status == 'NEW':
        report.update(_evaluate_unassigned(db, actor, order, observed, config, company_status, zone, include_candidates))
    else:
        route_info = _route_status(db, org, order, zone, observed)
        if route_info is not None: report['route_status'] = route_info
        # Why this driver: the saved decision that assigned it, with every ranked candidate.
        decision = _assigning_decision(db, org, order.id)
        if decision is not None: report['assignment_decision'] = _decision_view(decision, order.version, zone)
    return report


def diagnose_unassigned_batch(db, actor, refs, observed: datetime, *, config: SettingsData | None = None, company_status: dict | None = None) -> list[dict]:
    """Diagnose up to BATCH_LIMIT unassigned Orders for general unassigned/auto-dispatch questions."""
    if db is None: return []
    org = actor.organization_id
    settings_updated_at = None
    if config is None: config, settings_updated_at = load_config(db, org)
    if company_status is None: company_status = company_dispatch_status(db, org, observed, config, settings_updated_at)
    order_ids = [UUID(ref.id) for ref in refs if ref.kind == 'ORDER']
    base = select(Order).where(Order.organization_id == org, Order.status == 'NEW', Order.archived_at.is_(None))
    if order_ids: base = base.where(Order.id.in_(order_ids))
    orders = list(db.scalars(base.order_by(Order.scheduled_at, Order.id).limit(BATCH_LIMIT)))
    if not orders: return []
    include_cands = len(orders) <= BATCH_CANDIDATE_LIMIT
    return [diagnose_order(db, actor, row, observed, config=config, company_status=company_status, include_candidates=include_cands) for row in orders]

