"""Chat record changes: the assistant drafts a change, the dispatcher confirms it, and the workspace command saves it.

A proposal's body is exactly that command's request, and confirmation runs the command as the signed-in dispatcher, so a
chat change can do nothing their own workspace session could not. The command re-checks company, version, state,
idempotency, audit and events; provider text never reaches a write without the dispatcher's confirmation."""
import json
import re
from datetime import datetime
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from app.models import now
from app.services import audit
from app.operations import dispatch, orders
from app.operations.common import command, record, settings
from app.operations.models import Order, OrderStop, Route, RouteStop, Driver, DutySession, Catalog, RateCard
from app.order_watch.models import Incident
from app.operations.schemas import RouteCommand, Version
from . import cleanup, drafting, provider, records, workspace
from .cards import reply, ask, proposal, reference
from .search import company_zone

UNAVAILABLE = 'I can’t prepare changes right now. Try again in a moment, or make the change in the workspace.'
REFUSED = 'I can’t make that change from chat. Dispatcher accounts and billing are handled in the workspace.'
STATUS = {'NEW': 'Unassigned', 'ASSIGNED': 'Assigned', 'IN_PROGRESS': 'On the road', 'COMPLETED': 'Completed', 'CANCELLED': 'Cancelled'}
PLURAL_TARGETS = {'all', 'both', 'them', 'these', 'those', 'all of them', 'both of them', 'the two of them', 'two of them', 'all orders', 'both orders'}
ORDER_BATCH_EDIT_LIMIT = 10
ORDER_BATCH_CLOSE_LIMIT = 50
UNASSIGN_BATCH_LIMIT = 50
# 'all', 'all orders', 'all orders in the system', 'every order', 'everything': the whole company, not the orders last named in chat.
UNASSIGN_EVERYTHING = re.compile(r'^(?:all|every|everything|everyone)\b(?!\s+of\s+them\b|\s+(?:these|those)\b)', re.I)
ORDER_NUMBER_PATTERN = re.compile(r'\b[A-Z]{2,6}-[A-Z0-9-]{2,20}\b')
ORDER_STATUS_TARGET = re.compile(r'\b(?:to|as|back\s+to)\s+(new|unassigned|assigned|in[\s_-]?progress|on\s+the\s+road|completed?|done|delivered|cancel(?:led|ed)?)\b', re.I)
ORDER_BOOKING_WORDS = re.compile(r'\b(pickup|pick\s*up|drop[\s-]?off|delivery|address|time|date|today|tomorrow|window|item|weight|size|pallet|note|contact|phone|service|shipper|rate|price|quantity)\b', re.I)


def _selected_row(db, org, entity, context):
    """Resolve the active Monitor selection inside the company when the user omitted an explicit target."""
    if db is None or context is None: return None
    if entity in {'ORDER', 'ISSUE'} and getattr(context, 'selected_order_id', None):
        return db.scalar(select(Order).where(Order.organization_id == org, Order.id == context.selected_order_id, Order.archived_at.is_(None)))
    if entity == 'DRIVER' and getattr(context, 'selected_driver_id', None):
        return db.scalar(select(Driver).where(Driver.organization_id == org, Driver.id == context.selected_driver_id, Driver.archived_at.is_(None)))
    return None


def _split_targets(term):
    """Split comma/and-separated targets like 'DDO-3967, DDO-2067' or 'DDO-3967 and DDO-2067'."""
    parts = [part.strip() for part in re.split(r'\s*(?:,|;|&|\band\b)\s*', term.strip(), flags=re.I) if part.strip()]
    return list(dict.fromkeys(parts))


def _history_orders(db, org, history, archived=False):
    """Resolve orders mentioned in the most recent conversation turn that named company orders."""
    if db is None or not history: return []
    for turn in reversed(history):
        text = turn.content if hasattr(turn, 'content') else str(turn.get('content', ''))
        candidates = list(dict.fromkeys(ORDER_NUMBER_PATTERN.findall(text)))
        if not candidates: continue
        base = select(Order).where(Order.organization_id == org,
            Order.archived_at.is_not(None) if archived else Order.archived_at.is_(None),
            Order.number.in_(candidates))
        found = {row.number: row for row in db.scalars(base).all()}
        ordered = [found[num] for num in candidates if num in found]
        if ordered: return ordered
    return []


def _resolve_order_targets(db, org, term, verb, context, history):
    """Return `(rows, error_reply)` for one or many Orders, using conversation history for 'both'/'them'."""
    archived = verb == 'RESTORE'
    parts = _split_targets(term)
    if len(parts) > 1:
        rows, seen = [], set()
        for part in parts:
            found = records.find(db, org, 'ORDER', part, archived=archived)
            if not found:
                return [], reply(f'I couldn’t find {"an archived" if archived else "an"} order matching “{part}”.')
            if len(found) > 1:
                names = ', '.join(records.label('ORDER', row) for row in found)
                return [], reply(f'More than one order matches “{part}”: {names}. Which one do you mean?',
                    [ref for row in found for ref in reference('ORDER', row)])
            if found[0].id not in seen:
                seen.add(found[0].id); rows.append(found[0])
        return rows, None
    if not term or term.lower() in PLURAL_TARGETS:
        from_history = _history_orders(db, org, history, archived=archived)
        if from_history: return from_history, None
        if term.lower() in {'all', 'all orders', 'all of them'} and db is not None:
            limit = ORDER_BATCH_EDIT_LIMIT if verb == 'UPDATE' else ORDER_BATCH_CLOSE_LIMIT
            base = select(Order).where(Order.organization_id == org,
                Order.archived_at.is_not(None) if archived else Order.archived_at.is_(None))
            if verb == 'UPDATE': base = base.where(Order.status.in_(['NEW', 'ASSIGNED', 'IN_PROGRESS']))
            elif verb == 'CANCEL': base = base.where(Order.status == 'NEW')
            elif verb == 'COMPLETE': base = base.where(Order.status.in_(['ASSIGNED', 'IN_PROGRESS']))
            rows = list(db.scalars(base.order_by(Order.updated_at.desc(), Order.id).limit(limit + 1)).all())
            if rows: return rows, None
        selected = _selected_row(db, org, 'ORDER', context)
        if selected is not None: return [selected], None
        return [], reply('Which order? Tell me its number.')
    found = records.find(db, org, 'ORDER', term, archived=archived)
    if not found:
        return [], reply(f'I couldn’t find {"an archived" if archived else "a"} order matching “{term}”.')
    if len(found) > 1:
        names = ', '.join(records.label('ORDER', row) for row in found)
        return [], reply(f'More than one order matches “{term}”: {names}. Which one do you mean?',
            [ref for row in found for ref in reference('ORDER', row)])
    return found, None


def prepare(db, actor, plan, context=None, history=None):
    """Resolve the record the dispatcher named and draft the change without saving anything."""
    if plan.entity == 'MESSAGE' and plan.operation == 'SEND':
        return workspace.message_proposal(db, actor, plan, records.operation, context)
    if plan.entity == 'REQUEST':
        try: return workspace.requests(db, actor, plan, records.operation)
        except drafting.Incomplete as error: return ask(error.problems, 'order')
    if plan.operation == 'UNASSIGN' and plan.entity in {'ORDER', 'DRIVER'}:
        name, op = records.operation('ORDER', 'UNASSIGN')
        return unassign_request(db, actor, name, op, plan, context, history)
    found = records.operation(plan.entity, plan.operation)
    if not found: return reply(REFUSED)
    name, op = found
    entity, verb = name.split('.')
    noun = records.NOUNS[entity]
    try:
        if name == 'ORDER.CREATE': return new_order(db, actor, plan, op)
        if name == 'ISSUE.CREATE': return report_issue(db, actor, name, op, plan, context)
        if name == 'ORDER.EXTRA_TIME': return decide_extra_time(db, actor, name, op, plan, context)
        if name == 'INCIDENT.ACKNOWLEDGE': return acknowledge_incident(db, actor, name, op, plan, context)
        if verb == 'CREATE': return create(db, actor, entity, name, op, plan)
        if entity == 'SETTINGS': return update(db, actor, entity, name, op, plan, settings(db, actor)[0], 'company settings')
        if entity == 'NOTIFICATION': return cleanup.notifications(db, actor, name, op)
        if name == 'ISSUE.RESOLVE_ALL': return cleanup.resolve_issues(db, actor, name, op, plan)
        if name == 'ALERT.CLEAR_ALL': return cleanup.clear_alerts(db, actor, name, op, plan)
        if name == 'QUOTE.SEND': return workspace.send_quote(db, actor, name, op, plan)
        if entity == 'CONNECTOR': return workspace.connector(db, actor, name, op, plan)
        if entity in {'TMS', 'MAILBOX'}:
            row = records.company_record(db, actor.organization_id, entity)
            if row is None: return reply(f'The {noun} isn’t set up yet. Set it up in Integrations first; its password or key can’t be entered in chat.')
            if verb == 'SYNC': return proposal(name, op, f'the {noun}', {}, [{'field': 'Drivers and vehicles', 'after': 'Imported from the TMS now'}])
            return update(db, actor, entity, name, op, plan, row, f'the {noun}')
        if entity == 'ISSUE': return resolve_issue(db, actor, name, op, plan, context)
        term = plan.target.strip()
        if entity == 'ORDER' and verb in {'UPDATE', 'CANCEL', 'ARCHIVE', 'COMPLETE', 'RESTORE'}:
            rows, refusal = _resolve_order_targets(db, actor.organization_id, term, verb, context, history)
            if refusal: return refusal
            if len(rows) > 1:
                return update_many(db, actor, op, plan, rows) if verb == 'UPDATE' else close_many(db, actor, verb, rows)
            row = rows[0]
            return update(db, actor, entity, name, op, plan, row, records.label(entity, row)) if verb == 'UPDATE' else close(db, actor, entity, name, op, row)
        if not term:
            selected = _selected_row(db, actor.organization_id, entity, context)
            if selected is None: return reply(f'Which {noun}? Tell me its {"number" if entity == "ORDER" else "name"}.')
            rows = [selected]
        else:
            rows = records.find(db, actor.organization_id, entity, term, archived=verb == 'RESTORE')
        if not rows: return reply(f'I couldn’t find {"an archived" if verb == "RESTORE" else "a"} {noun} matching “{term}”.')
        if len(rows) > 1:
            names = ', '.join(records.label(entity, row) for row in rows)
            return reply(f'More than one {noun} matches “{term}”: {names}. Which one do you mean?',
                [ref for row in rows for ref in reference(entity, row)])
        row = rows[0]
        if verb == 'UPDATE': return update(db, actor, entity, name, op, plan, row, records.label(entity, row))
        if verb == 'UNASSIGN': return unassign(db, actor, name, op, row)
        if verb == 'RESET_PASSWORD': return workspace.reset_password(db, actor, entity, name, op, row)
        return close(db, actor, entity, name, op, row)
    except drafting.Incomplete as error: return ask(error.problems, noun)
    except provider.Unavailable: return reply(UNAVAILABLE)


def context(db, actor):
    _, config = settings(db, actor)
    zone = company_zone(db, actor.organization_id)
    catalog = db.execute(select(Catalog.kind, Catalog.code, Catalog.data['name'].astext).where(
        Catalog.organization_id == actor.organization_id, Catalog.active.is_(True))).all()
    cards = db.scalars(select(RateCard.data['name'].astext).where(RateCard.organization_id == actor.organization_id, RateCard.active.is_(True))).all()
    return zone, {'company_time_zone': str(zone), 'company_local_now': datetime.now(zone).replace(microsecond=0, tzinfo=None).isoformat(),
        'company_units': {'weight': config.weight_unit, 'dimension': config.dimension_unit, 'distance': config.distance_unit},
        'catalogue': {kind.lower(): [name or code for k, code, name in catalog if k == kind] for kind in records.CATALOG},
        'rate_cards': list(cards)}


def schema(op):
    """The request schema as the AI should write it: names for linked records and one-line addresses, no version or secrets."""
    shape = op.body.model_json_schema()
    for field in ('version', *workspace.SECRETS): shape.get('properties', {}).pop(field, None)
    shape['required'] = [field for field in shape.get('required', []) if field != 'version' and field not in workspace.SECRETS]
    for name, definition in [('', shape), *shape.get('$defs', {}).items()]:
        for key, field in definition.get('properties', {}).items():
            entity = 'ACCESSORIAL' if name == 'AccessorialSelection' and key == 'id' else drafting.REFERENCES.get(key)
            if entity:
                optional = 'null' in json.dumps(field)
                field.clear(); field.update(type=['string', 'null'] if optional else 'string',
                    description=f'Name or code of the {records.NOUNS[entity]}, exactly as listed or written')
            elif key in drafting.ADDRESSES and 'Address' in json.dumps(field):
                field.clear(); field.update(type='string', description='One line: street, city, province, postal code')
    return shape


def normalized(db, actor, op, body, zone):
    """Body as the workspace schema would save it, with names and company-local times for display; raw when legacy data
    no longer validates."""
    try: body = drafting.validate(op.body, body)
    except drafting.Incomplete: pass
    return drafting.local(drafting.humanize(db, actor.organization_id, {k: v for k, v in body.items() if k != 'version'}), zone)


def _resolve_and_validate(db, actor, entity, op, plan, shown, facts, zone, before=None, row=None):
    """Draft, resolve names/addresses and validate; allow one bounded repair pass on validation/resolution errors."""
    repair = None
    for attempt in range(2):
        drafted = drafting.draft(plan.request, shown, schema(op), facts, repair=repair)
        if row is not None:
            drafted = workspace.strip_secrets({k: v for k, v in drafted.items() if k != 'version'})
        elif entity in records.CATALOG:
            drafted['kind'] = entity
        try:
            body = drafting.resolve(db, actor.organization_id, drafted, zone, before, free_text_address=entity == 'SETTINGS')
            payload = {**body, 'version': row.version} if row is not None else body
            return drafting.validate(op.body, payload)
        except drafting.Incomplete as error:
            if attempt == 1: raise
            repair = error.problems


def _order_status_redirect(db, actor, row, request_text):
    """If an ORDER.UPDATE request only asks to change status, route to the real lifecycle command or explain plainly."""
    text = (request_text or '').strip()
    if not text or ORDER_BOOKING_WORDS.search(text): return None
    match = ORDER_STATUS_TARGET.search(text)
    if not match and 'status' not in text.lower(): return None
    if not match:
        return reply(f'Order {row.number}’s status can’t be edited directly. Ask me to assign, unassign, complete or cancel it instead.', reference('ORDER', row))
    wanted = re.sub(r'[\s_-]+', '', match.group(1).lower())
    if wanted in {'new', 'unassigned'}:
        if row.status == 'NEW':
            return reply(f'Order {row.number} is already unassigned.', reference('ORDER', row))
        return unassign(db, actor, 'ORDER.UNASSIGN', records.OPERATIONS['ORDER']['UNASSIGN'], row)
    if wanted.startswith('cancel'):
        return close(db, actor, 'ORDER', 'ORDER.CANCEL', records.OPERATIONS['ORDER']['CANCEL'], row)
    if wanted in {'complete', 'completed', 'done', 'delivered'}:
        return close(db, actor, 'ORDER', 'ORDER.COMPLETE', records.OPERATIONS['ORDER']['COMPLETE'], row)
    if wanted == 'assigned':
        return reply(f'To assign order {row.number}, tell me which driver should take it (or ask me to assign the best driver).', reference('ORDER', row))
    return reply(f'Order {row.number} moves to on the road only when the driver starts the route in the driver app.', reference('ORDER', row))


def _edit_blocker(db, actor, row):
    """Why the workspace edit would refuse this Order's route, said before drafting: a locked planned Route can't change, and an edit on a
    Route underway re-plans it live, which needs the driver On Duty (the command's own refusal reads as an assignment error)."""
    if db is None or not row.route_id or row.status not in {'ASSIGNED', 'IN_PROGRESS'}: return None
    route = db.scalar(select(Route).where(Route.organization_id == actor.organization_id, Route.id == row.route_id))
    if route is None: return None
    if route.status == 'PLANNED' and route.locked:
        return f'Order {row.number}’s route is locked. Unlock or unassign it before editing.'
    if route.status == 'IN_PROGRESS' and db.scalar(select(DutySession.id).where(DutySession.organization_id == actor.organization_id,
            DutySession.driver_id == route.driver_id, DutySession.ended_at.is_(None)).limit(1)) is None:
        driver = db.scalar(select(Driver).where(Driver.organization_id == actor.organization_id, Driver.id == route.driver_id))
        who = driver.name if driver else 'The driver'
        return (f'Order {row.number} is on {who}’s route, which is underway, so changing it re-plans that route live. {who} is off duty, '
            f'so it can’t be re-planned now. Ask them to start their shift in the driver app first. If this order won’t be delivered as booked, '
            f'close it as not delivered and duplicate it with the new dates.')
    return None


def update(db, actor, entity, name, op, plan, row, subject):
    if entity == 'ORDER':
        if redirected := _order_status_redirect(db, actor, row, plan.request): return redirected
        if row.status in {'COMPLETED', 'CANCELLED'}:
            return reply(f'Order {row.number} is {STATUS[row.status].lower()}, so it can’t be edited.', reference(entity, row))
        if blocked := _edit_blocker(db, actor, row): return reply(blocked, reference(entity, row))
    before = records.editable(db, actor, entity, row)
    zone, facts = context(db, actor)
    # Stored instants are UTC; the AI reads and writes company-local wall time, so it must see that form to copy it.
    shown = drafting.local(drafting.humanize(db, actor.organization_id, before), zone)
    body = _resolve_and_validate(db, actor, entity, op, plan, shown, facts, zone, before=before, row=row)
    lines = drafting.lines(normalized(db, actor, op, {**before, 'version': row.version}, zone), normalized(db, actor, op, body, zone))
    if not lines: return reply(f'{subject[:1].upper()}{subject[1:]} already looks like that. Nothing to change.', reference(entity, row))
    return proposal(name, op, subject, body, lines, None if op.whole else row.id, reference(entity, row))


def create(db, actor, entity, name, op, plan):
    zone, facts = context(db, actor)
    body = _resolve_and_validate(db, actor, entity, op, plan, {}, facts, zone)
    data = body.get('data', body)
    subject = data.get('company_name') or data.get('name') or body.get('code') or f'a new {records.NOUNS[entity]}'
    lines = drafting.lines(None, normalized(db, actor, op, body, zone))
    if entity == 'QUOTE':
        # A quote is for a prospect: priced by a chosen rate card, never for an existing shipper.
        if body.get('shipper_id') or not body.get('rate_card_id'):
            return reply('Which rate card should the quote use? Quotes are for new customers; existing shippers get orders.')
        lines.insert(0, price_line(db, actor, op, body))
    return proposal(name, op, subject, body, lines)


def price_line(db, actor, op, body):
    try: price = orders.price_or_review(db, actor, orders.authorized_booking(actor, op.body.model_validate(body), prospect=True))
    except HTTPException as error: return {'field': 'Price', 'after': f'Not priced: {error.detail}'}
    total = price.get('total')
    return {'field': 'Price', 'after': f'{price.get("currency", "")} {total}'.strip() if total is not None
        else f'Needs price review: {price.get("review_reason") or "not priced"}'}


def new_order(db, actor, plan, op):
    """New Orders use the Order agent's booking extraction, the same path as email intake."""
    from app.intake import booking, extract, geocode
    from app.intake.service import booking_context
    term = plan.target.strip()
    if not term: return reply('Which shipper is this order for?')
    shippers = records.find(db, actor.organization_id, 'SHIPPER', term)
    if not shippers: return reply(f'I couldn’t find a shipper matching “{term}”.')
    if len(shippers) > 1:
        return reply(f'More than one shipper matches “{term}”: {", ".join(records.label("SHIPPER", s) for s in shippers)}. Which one?')
    shipper = shippers[0]
    ctx = booking_context(db, actor.organization_id, shipper)
    hint = {'name': shipper.company_name or shipper.name, 'warehouse_city': (shipper.warehouse or {}).get('city')}
    # Like the manual New Order form, a dispatcher who names no service level gets the company default.
    default = next((s['name'] for s in ctx['services'] if s['id'] == ctx['default_service_id']), None)
    body = plan.request + (f'\nIf no service level is stated, use {default}.' if default else '')
    try: result = extract.extract({'subject': 'Dispatcher chat booking', 'body': body, 'received_at': now().isoformat()}, {**ctx, 'shipper': hint})
    except extract.Unavailable: return reply(UNAVAILABLE)
    if isinstance(result, extract.ExtractionBatch): return reply('That sounds like more than one order. Let’s create them one at a time.')
    if result.review_reasons: raise drafting.Incomplete(result.review_reasons)
    if not result.is_order_request: return reply('Tell me the pickup, drop-off, time and items for the new order.')
    draft, missing = booking.build(result, ctx, geocode.verify)
    if missing: raise drafting.Incomplete(missing)
    body = drafting.validate(op.body, draft)
    lines = drafting.lines(None, normalized(db, actor, op, body, company_zone(db, actor.organization_id)))
    lines.insert(0, price_line(db, actor, op, body))
    return proposal('ORDER.CREATE', op, f'a new order for {records.label("SHIPPER", shipper)}', body, lines, references=reference('SHIPPER', shipper))


def close(db, actor, entity, name, op, row):
    """Cancel, complete, archive or delete: the body is only the record version."""
    verb = name.split('.')[1]
    if entity == 'ORDER':
        refs = reference(entity, row)
        if verb == 'CANCEL' and row.status in {'CANCELLED', 'COMPLETED'}:
            return reply(f'Order {row.number} is already {STATUS[row.status].lower()}, so there is nothing to cancel.', refs)
        if verb == 'COMPLETE' and row.status not in {'ASSIGNED', 'IN_PROGRESS'}:
            return reply(f'Order {row.number} is {STATUS[row.status].lower()}. Only assigned or on-the-road orders can be completed.', refs)
        if verb == 'RESTORE':
            return proposal(name, op, f'order {row.number}', {'version': row.version},
                [{'field': 'Orders list', 'before': 'Archived', 'after': f'Shown ({STATUS[row.status]})'}], row.id, refs)
        if verb == 'ARCHIVE':
            if row.status in {'ASSIGNED', 'IN_PROGRESS'}:
                return reply(f'Order {row.number} is {STATUS[row.status].lower()}. Unassign or complete it first, then I can archive it.', refs)
            lines = [{'field': 'Status', 'before': STATUS[row.status], 'after': 'Cancelled'}] if row.status == 'NEW' else []
            lines.append({'field': 'Orders list', 'before': 'Shown', 'after': 'Archived (history kept)'})
            return proposal(name, op, f'order {row.number}', {'version': row.version}, lines, row.id, refs)
        after = ('Cancelled' if row.status == 'NEW' else 'Cancelled (removed from the driver’s route)') if verb == 'CANCEL' else 'Completed (remaining stops closed without proof of delivery)'
        return proposal(name, op, f'order {row.number}', {'version': row.version}, [{'field': 'Status', 'before': STATUS[row.status], 'after': after}],
            row.id, refs)
    subject = records.label(entity, row)
    return proposal(name, op, subject, {'version': row.version},
        [{'field': records.NOUNS[entity].capitalize(), 'before': 'Active', 'after': 'Deleted' if op.verb == 'Delete' else 'Archived'}],
        row.id, reference(entity, row))


def unassign_driver_row(db, actor, driver):
    """Unassign a driver's planned unlocked route (all assigned orders on it)."""
    name, op = records.operation('ORDER', 'UNASSIGN_ROUTE')
    refs = reference('DRIVER', driver)
    route = db.scalar(select(Route).where(Route.organization_id == actor.organization_id, Route.driver_id == driver.id,
        Route.status.in_(['PLANNED', 'IN_PROGRESS'])).order_by(Route.updated_at.desc()).limit(1))
    if route is None:
        return reply(f'{driver.name} has no assigned orders right now.', refs)
    if route.status != 'PLANNED' or route.locked:
        return reply(f'{driver.name}’s route is locked or already underway, so it can’t be unassigned now.', refs)
    assigned = db.scalars(select(Order).where(Order.organization_id == actor.organization_id, Order.route_id == route.id,
        Order.status == 'ASSIGNED', Order.archived_at.is_(None)).order_by(Order.number)).all()
    if not assigned:
        return reply(f'{driver.name} has no assigned orders right now.', refs)
    if len(assigned) == 1:
        order = assigned[0]
        lines = [{'field': f'Order {order.number}', 'before': driver.name, 'after': 'Unassigned'}]
        return proposal(name, op, f'order {order.number}', {'version': route.version, 'generation': route.generation},
            lines, route.id, reference('ORDER', order) + refs)
    lines = [{'field': f'Order {order.number}', 'before': driver.name, 'after': 'Unassigned'} for order in assigned[:10]]
    if len(assigned) > 10: lines.append({'field': 'More', 'after': f'{len(assigned) - 10} more orders'})
    order_refs = [ref for order in assigned[:5] for ref in reference('ORDER', order)]
    return proposal(name, op, f'{driver.name}’s {len(assigned)} assigned orders',
        {'version': route.version, 'generation': route.generation}, lines, route.id, order_refs + refs)


def unassign_request(db, actor, name, op, plan, context=None, history=None):
    """Unassign by order number OR by driver name (e.g. 'unassign order from Alex'), or from Monitor selection."""
    term = plan.target.strip() or plan.driver.strip()
    if UNASSIGN_EVERYTHING.match(term): return unassign_all(db, actor)
    if term.lower() in PLURAL_TARGETS:
        named = _history_orders(db, actor.organization_id, history)
        if named: return unassign_many(db, actor, named)
    if len(_split_targets(term)) > 1:
        # 'DTO-9095, DTO-8256 and DTO-7708': the planner names each order; every one must resolve to exactly one.
        named, refusal = _resolve_order_targets(db, actor.organization_id, term, 'UNASSIGN', context, history)
        return refusal or unassign_many(db, actor, named)
    if plan.entity == 'DRIVER' and term:
        drivers = records.find(db, actor.organization_id, 'DRIVER', term)
        if not drivers: return reply(f'I couldn’t find a driver matching “{term}”.')
        if len(drivers) > 1:
            names = ', '.join(records.label('DRIVER', row) for row in drivers)
            return reply(f'More than one driver matches “{term}”: {names}. Which one do you mean?',
                [ref for row in drivers for ref in reference('DRIVER', row)])
        return unassign_driver_row(db, actor, drivers[0])
    if term:
        found_orders = records.find(db, actor.organization_id, 'ORDER', term)
        if len(found_orders) == 1: return unassign(db, actor, name, op, found_orders[0])
        if len(found_orders) > 1:
            names = ', '.join(records.label('ORDER', row) for row in found_orders)
            return reply(f'More than one order matches “{term}”: {names}. Which one do you mean?',
                [ref for row in found_orders for ref in reference('ORDER', row)])
        found_drivers = records.find(db, actor.organization_id, 'DRIVER', term)
        if len(found_drivers) == 1: return unassign_driver_row(db, actor, found_drivers[0])
        if len(found_drivers) > 1:
            names = ', '.join(records.label('DRIVER', row) for row in found_drivers)
            return reply(f'More than one driver matches “{term}”: {names}. Which one do you mean?',
                [ref for row in found_drivers for ref in reference('DRIVER', row)])
        return reply(f'I couldn’t find an order or driver matching “{term}”.')
    selected_order = _selected_row(db, actor.organization_id, 'ORDER', context)
    if selected_order is not None: return unassign(db, actor, name, op, selected_order)
    selected_driver = _selected_row(db, actor.organization_id, 'DRIVER', context)
    if selected_driver is not None: return unassign_driver_row(db, actor, selected_driver)
    if db is not None:
        assigned = db.scalars(select(Order).where(Order.organization_id == actor.organization_id, Order.status == 'ASSIGNED',
            Order.archived_at.is_(None)).limit(2)).all()
        if len(assigned) == 1: return unassign(db, actor, name, op, assigned[0])
    return reply('Which order or driver should I unassign? Tell me the order number or driver’s name.')


def _picked_up(db, org, order_ids):
    """Orders with a completed visit: their cargo is with the driver, so they can't be unassigned (the dispatch command refuses too)."""
    if not order_ids: return set()
    return set(db.scalars(select(OrderStop.order_id).join(RouteStop, RouteStop.stop_id == OrderStop.id).where(
        RouteStop.organization_id == org, OrderStop.order_id.in_(order_ids), RouteStop.status == 'COMPLETED')).all())


def _unassign_items(db, actor, named, routes, whole_route_ok):
    """Batch items for `named` Orders grouped by Route, as the workspace Unassign allows:
    - unlocked planned Route: released whole when every assigned order on it is named, else one named order leaves it
      (two would race on the rebuilt Route, so those go one at a time);
    - Route underway: each named order none of whose stops is done leaves it on its own (other orders are untouched);
    - locked planned Route, or an order already picked up: kept."""
    org = actor.organization_id
    drivers = {row.id: row for row in db.scalars(select(Driver).where(Driver.organization_id == org,
        Driver.id.in_([route.driver_id for route in routes.values()]))).all()} if routes else {}
    underway = [order.id for order in named if (route := routes.get(order.route_id)) is not None and route.status == 'IN_PROGRESS']
    picked = _picked_up(db, org, underway)
    on_route = {}
    planned = [rid for rid, route in routes.items() if route.status == 'PLANNED' and not route.locked]
    if planned and not whole_route_ok:
        for order in db.scalars(select(Order).where(Order.organization_id == org, Order.route_id.in_(planned),
                Order.status == 'ASSIGNED', Order.archived_at.is_(None))).all():
            on_route.setdefault(order.route_id, set()).add(order.id)
    route_items, order_items, lines, refs, kept = [], [], [], [], []
    for route_id in dict.fromkeys(order.route_id for order in named):
        route, group = routes.get(route_id), [order for order in named if order.route_id == route_id]
        driver = drivers.get(route.driver_id) if route else None
        taken = []
        if route is None or (route.status == 'PLANNED' and route.locked):
            kept += [(order, 'its route is locked') for order in group]
        elif route.status == 'PLANNED':
            group = [order for order in group if order.status == 'ASSIGNED']
            if whole_route_ok or {order.id for order in group} >= on_route.get(route_id, set()):
                route_items.append({'id': str(route.id), 'version': route.version, 'generation': route.generation}); taken = group
            elif len(group) == 1:
                order_items.append({'id': str(group[0].id), 'version': group[0].version}); taken = group
            else:
                return None, reply(f'{", ".join(order.number for order in group)} share a route with other orders. Unassign them one at a time.',
                    [ref for order in group for ref in reference('ORDER', order)])
        elif route.status == 'IN_PROGRESS':
            for order in group:
                if order.id in picked: kept.append((order, 'the driver already picked it up'))
                else: order_items.append({'id': str(order.id), 'version': order.version}); taken.append(order)
        else:
            kept += [(order, 'its route is closed') for order in group]
        for order in taken:
            lines.append({'field': f'Order {order.number}', 'before': driver.name if driver else 'Assigned', 'after': 'Unassigned'})
            refs += reference('ORDER', order)
    return (route_items, order_items, lines, refs, kept), None


def _kept_text(kept):
    return '; '.join(f'{order.number}: {why}' for order, why in kept[:5]) + (f'; {len(kept) - 5} more' if len(kept) > 5 else '')


def unassign_all(db, actor):
    """Every order with a driver, as if the dispatcher pressed Unassign on each: planned routes are released whole, orders on routes
    underway leave them unless already picked up; locked routes are kept and named."""
    org = actor.organization_id
    routes = {row.id: row for row in db.scalars(select(Route).where(Route.organization_id == org, Route.status.in_(['PLANNED', 'IN_PROGRESS']))).all()}
    named = list(db.scalars(select(Order).where(Order.organization_id == org, Order.status.in_(['ASSIGNED', 'IN_PROGRESS']),
        Order.archived_at.is_(None), Order.route_id.in_(list(routes))).order_by(Order.number)).all()) if routes else []
    if not named: return reply('There are no assigned orders to unassign right now.')
    if len(named) > UNASSIGN_BATCH_LIMIT:
        return reply(f'I can unassign up to {UNASSIGN_BATCH_LIMIT} orders at a time. Name the drivers or orders to start with.')
    built, refusal = _unassign_items(db, actor, named, routes, whole_route_ok=True)
    if refusal: return refusal
    route_items, order_items, lines, refs, kept = built
    if not lines: return reply(f'None of the assigned orders can be unassigned now ({_kept_text(kept)}).')
    return _unassign_batch(route_items, order_items, lines, refs, kept)


def unassign_many(db, actor, orders_named):
    """Orders named in this message or earlier in the chat ('unassign them')."""
    org = actor.organization_id
    rows = [order for order in orders_named if order.status in {'ASSIGNED', 'IN_PROGRESS'} and order.route_id]
    if not rows: return reply('None of those orders has a driver, so there is nothing to unassign.')
    if len(rows) > UNASSIGN_BATCH_LIMIT:
        return reply(f'I can unassign up to {UNASSIGN_BATCH_LIMIT} orders at a time.')
    routes = {row.id: row for row in db.scalars(select(Route).where(Route.organization_id == org,
        Route.id.in_(list(dict.fromkeys(order.route_id for order in rows))))).all()}
    built, refusal = _unassign_items(db, actor, rows, routes, whole_route_ok=False)
    if refusal: return refusal
    route_items, order_items, lines, refs, kept = built
    if not lines: return reply(f'Those orders can’t be unassigned now ({_kept_text(kept)}).')
    return _unassign_batch(route_items, order_items, lines, refs, kept)


def _unassign_batch(route_items, order_items, lines, refs, kept):
    count = len(lines)
    if count > 10: lines = lines[:10] + [{'field': 'More', 'before': None, 'after': f'{count - 10} more orders'}]
    if kept: lines.append({'field': 'Kept', 'before': None, 'after': _kept_text(kept)})
    batch_name, batch_op = records.operation('ORDER', 'UNASSIGN_MANY')
    return proposal(batch_name, batch_op, f'{count} assigned order{"" if count == 1 else "s"}',
        {'routes': route_items, 'orders': order_items}, lines, references=refs[:8])


def run_order_batch_unassign(db, actor, body, key):
    count = len(body.orders)
    for item in body.routes:
        count += len(db.scalars(select(Order.id).where(Order.organization_id == actor.organization_id, Order.route_id == item.id)).all())
        dispatch.release(db, actor, item.id, RouteCommand(version=item.version, generation=item.generation), f'{key}:{item.id}')
    for item in body.orders: dispatch.unassign_order(db, actor, item.id, Version(version=item.version), f'{key}:{item.id}')
    return {'updated': count}


def unassign(db, actor, name, op, order):
    refs = reference('ORDER', order)
    if order.status not in {'ASSIGNED', 'IN_PROGRESS'} or not order.route_id:
        return reply(f'Order {order.number} is {STATUS[order.status].lower()}, so there is no driver to take it off.', refs)
    route = record(db, Route, actor, order.route_id)
    if route.status == 'IN_PROGRESS':
        if order.id in _picked_up(db, actor.organization_id, [order.id]):
            return reply(f'The driver already picked up order {order.number}, so it can’t be unassigned. Close it as not delivered, then duplicate it for another driver.', refs)
    elif route.status != 'PLANNED' or route.locked:
        return reply(f'Order {order.number}’s route is locked or already underway, so it can’t be unassigned now.', refs)
    driver = record(db, Driver, actor, route.driver_id)
    # Only this order leaves the route; the driver keeps any others on it.
    lines = [{'field': f'Order {order.number}', 'before': driver.name, 'after': 'Unassigned'}]
    return proposal(name, op, f'order {order.number}', {'version': order.version}, lines, order.id, refs)


def _one_order_for_action(db, actor, plan, context):
    term = plan.target.strip()
    found = records.find(db, actor.organization_id, 'ORDER', term) if term else (
        [selected] if (selected := _selected_row(db, actor.organization_id, 'ORDER', context)) else [])
    if len(found) != 1:
        return None, reply('Which order? Tell me its number.' if not found and not term else
            f'I couldn’t find an order matching “{term}”.' if not found else
            f'More than one order matches “{term}”. Which one?',
            [ref for row in found for ref in reference('ORDER', row)])
    return found[0], None


def report_issue(db, actor, name, op, plan, context=None):
    order, problem = _one_order_for_action(db, actor, plan, context)
    if problem: return problem
    if order.status in {'COMPLETED', 'CANCELLED'}:
        return reply(f'Order {order.number} is closed. New issues can only be reported on open orders.', reference('ORDER', order))
    description = plan.request.strip()
    if len(description) < 10: return reply('What happened on this order? Describe the problem before I prepare the report.', reference('ORDER', order))
    if len(description) > 2000: return reply('The issue details are too long. Please shorten them to 2,000 characters.', reference('ORDER', order))
    kinds = (('wrong address', 'WRONG_ADDRESS'), ('unsafe', 'UNSAFE'), ('failed pickup', 'FAILED_PICKUP'),
        ('failed delivery', 'FAILED_DELIVERY'), ('short load', 'SHORT_LOAD'), ('vehicle', 'VEHICLE'))
    kind = next((code for phrase, code in kinds if phrase in description.lower()), 'OTHER')
    body = op.body.model_validate({'kind': kind, 'description': description}).model_dump(mode='json')
    return proposal(name, op, f'order {order.number}', body,
        [{'field': 'Problem', 'after': kind.replace('_', ' ').title()}, {'field': 'Details', 'after': description}],
        order.id, reference('ORDER', order))


def acknowledge_incident(db, actor, name, op, plan, context=None):
    order, problem = _one_order_for_action(db, actor, plan, context)
    if problem: return problem
    rows = list(db.scalars(select(Incident).where(Incident.organization_id == actor.organization_id,
        Incident.order_id == order.id, Incident.status == 'OPEN').order_by(Incident.created_at.desc()).limit(20)))
    if not rows: return reply(f'Order {order.number} has no open operational issues to acknowledge.', reference('ORDER', order))
    if len(rows) > 1:
        named = [row for row in rows if row.title.lower() in plan.request.lower() or row.kind.replace('_', ' ').lower() in plan.request.lower()]
        if len(named) != 1:
            return reply('Which operational issue on this order? ' + ', '.join(row.title for row in rows[:5]), reference('ORDER', order))
        rows = named
    row = rows[0]
    body = {'version': row.version}
    return proposal(name, op, f'{row.title} on order {order.number}', body,
        [{'field': 'Operational issue', 'after': row.title}, {'field': 'Status', 'before': 'Open', 'after': 'Acknowledged'}],
        row.id, reference('ORDER', order))


def decide_extra_time(db, actor, name, op, plan, context=None):
    order, problem = _one_order_for_action(db, actor, plan, context)
    if problem: return problem
    stops = ((order.pricing or {}).get('extra_time') or {}).get('stops', [])
    if order.status != 'COMPLETED' or not stops:
        return reply(f'Order {order.number} has no completed extra time to review.', reference('ORDER', order))
    request = plan.request.lower()
    charge = False if re.search(r'\b(waive|forgive|remove|do not charge|don.t charge|dont charge|not charge|without charging)\b', request) else (
        True if re.search(r'\b(charge|bill)\b', request) else None)
    if charge is None: return reply('Should I charge or waive the extra time?', reference('ORDER', order))
    matches = [stop for stop in stops if str(stop.get('stop', '')).lower() in request] if len(stops) > 1 else stops
    if len(matches) != 1:
        return reply('Which stop’s extra time? ' + ', '.join(str(stop.get('stop', 'Stop')) for stop in stops),
            reference('ORDER', order))
    stop = matches[0]
    body = op.body.model_validate({'version': order.version, 'stop_id': stop['stop_id'], 'charge': charge}).model_dump(mode='json')
    after = 'Charged' if charge else 'Waived'
    return proposal(name, op, f'{stop["stop"]} on order {order.number}', body,
        [{'field': 'Extra time', 'before': str(stop['status']).title(), 'after': after},
            {'field': 'Minutes over', 'after': str(stop.get('minutes_over', 0))},
            {'field': 'Amount', 'after': str(stop.get('amount', 0))}], order.id, reference('ORDER', order))


def resolve_issue(db, actor, name, op, plan, context=None):
    term = plan.target.strip()
    if not term:
        selected = _selected_row(db, actor.organization_id, 'ORDER', context)
        if selected is None: return reply('Which order’s issue should I resolve? Tell me the order number.')
        found = [selected]
    else:
        found = records.find(db, actor.organization_id, 'ORDER', term)
    if len(found) != 1:
        return reply(f'I couldn’t find an order matching “{term}”.' if not found else f'More than one order matches “{term}”. Which one?',
            [ref for row in found for ref in reference('ORDER', row)])
    order = found[0]
    issues = records.open_issues(db, actor.organization_id, order)
    if not issues: return reply(f'Order {order.number} has no open issues.', reference('ORDER', order))
    wanted = [i for i in issues if i.kind.replace('_', ' ').lower() in plan.request.lower()] if len(issues) > 1 else issues
    if len(wanted) != 1:
        kinds = ', '.join(i.kind.replace('_', ' ').lower() for i in issues)
        return reply(f'Order {order.number} has {len(issues)} open issues ({kinds}). Which one should I resolve?', reference('ORDER', order))
    issue = wanted[0]
    note = plan.request.strip()
    if len(note) < 3: return reply('What was done to resolve it? I’ll save that as the resolution note.', reference('ORDER', order))
    body = drafting.validate(op.body, {'version': issue.version, 'resolution': note[:2000]})
    lines = [{'field': issue.kind.replace('_', ' ').capitalize(), 'before': 'Open', 'after': 'Resolved'}, {'field': 'Resolution', 'after': body['resolution']}]
    return proposal(name, op, f'the issue on order {order.number}', body, lines, issue.id, reference('ORDER', order))


def confirm(db, actor, data, key):
    """Run a confirmed change through its workspace command as the signed-in dispatcher; every rule is checked again."""
    entity, op = records.named(data.operation)
    if op is None: raise HTTPException(422, 'This change can’t be made from chat.')
    verb = data.operation.split('.')[1]
    targetless_create = verb == 'CREATE' and entity != 'ISSUE'
    if (data.target_id is None) != (targetless_create or op.whole): raise HTTPException(422, 'This change needs the record it applies to.')
    if any(data.body.get(secret) is not None for secret in workspace.SECRETS):
        raise HTTPException(422, 'Passwords, keys and secrets can’t be set from chat. Enter them in Integrations.')
    try: body = op.body.model_validate(data.body)
    except ValidationError as error: raise HTTPException(422, ' '.join(drafting.explain(error))) from None
    if verb == 'CREATE' and entity in records.CATALOG and body.kind != entity: raise HTTPException(422, 'This change can’t be made from chat.')
    password = None

    def run():
        nonlocal password
        result = op.run(db, actor, data.target_id, body, key)
        password = result.pop('initial_password', None) if isinstance(result, dict) else None
        identity = (result.get('id') or result.get('order_id')) if isinstance(result, dict) else None
        # Bulk changes have no single record; audit rows require one, so they name the confirming dispatcher.
        audit(db, actor, 'assistant.change_confirmed', identity or data.target_id or actor.id, actor.organization_id)
        label = (result.get('number') if entity == 'ORDER' else result.get('name') or (result.get('data') or {}).get('name')
            or result.get('number')) if isinstance(result, dict) else None
        message = done_many(entity, op, result['updated']) if isinstance(result, dict) and 'updated' in result else done(entity, verb, op, label)
        return {'message': message, 'id': str(identity) if identity else None,
            'version': result.get('version') if isinstance(result, dict) else None}
    # Only the public result is kept for retries; a new account's initial password is returned once and never stored.
    result = command(db, actor, key, 'assistant-change', data.model_dump(mode='json'), run)
    return {**result, 'initial_password': password}


def update_many(db, actor, op, plan, rows):
    """Draft one confirmed batch edit for multiple Orders (at most ORDER_BATCH_EDIT_LIMIT)."""
    if len(rows) > ORDER_BATCH_EDIT_LIMIT:
        return reply(f'I can edit up to {ORDER_BATCH_EDIT_LIMIT} orders at a time. Name the ones you want to change first.')
    zone, facts = context(db, actor)
    items, lines, refs = [], [], []
    for row in rows:
        if row.status in {'COMPLETED', 'CANCELLED'}:
            return reply(f'Order {row.number} is {STATUS[row.status].lower()}, so it can’t be edited.', reference('ORDER', row))
        if blocked := _edit_blocker(db, actor, row): return reply(blocked, reference('ORDER', row))
        before = records.editable(db, actor, 'ORDER', row)
        shown = drafting.local(drafting.humanize(db, actor.organization_id, before), zone)
        body = _resolve_and_validate(db, actor, 'ORDER', op, plan, shown, facts, zone, before=before, row=row)
        row_lines = drafting.lines(normalized(db, actor, op, {**before, 'version': row.version}, zone), normalized(db, actor, op, body, zone))
        if not row_lines: continue
        items.append({'id': str(row.id), 'body': body})
        refs += reference('ORDER', row)
        for line in row_lines[:4]:
            lines.append({'field': f'{row.number} {line["field"]}', 'before': line['before'], 'after': line['after']})
    if not items:
        return reply('Those orders already look like that. Nothing to change.', [ref for row in rows for ref in reference('ORDER', row)])
    if len(lines) > drafting.LINES:
        lines = lines[:drafting.LINES] + [{'field': 'More', 'before': None, 'after': f'{len(lines) - drafting.LINES} more changes'}]
    batch_name, batch_op = records.operation('ORDER', 'UPDATE_MANY')
    subject = f'{len(items)} order{"" if len(items) == 1 else "s"}'
    return proposal(batch_name, batch_op, subject, {'items': items}, lines, references=refs[:8])


def close_many(db, actor, verb, rows):
    """Cancel, archive, complete or restore multiple Orders in one confirmed batch."""
    if len(rows) > ORDER_BATCH_CLOSE_LIMIT:
        return reply(f'I can update up to {ORDER_BATCH_CLOSE_LIMIT} orders at a time. Narrow down which ones to include.')
    items, lines, refs = [], [], []
    for row in rows:
        check = close(db, actor, 'ORDER', f'ORDER.{verb}', records.OPERATIONS['ORDER'][verb], row)
        if not check['change']: return check
        items.append({'id': str(row.id), 'version': row.version})
        refs += reference('ORDER', row)
        summary = check['change'].lines[-1]
        lines.append({'field': f'Order {row.number}', 'before': summary.before, 'after': summary.after})
    if len(lines) > 10:
        lines = lines[:10] + [{'field': 'More', 'before': None, 'after': f'{len(lines) - 10} more orders'}]
    batch_name, batch_op = records.operation('ORDER', f'{verb}_MANY')
    return proposal(batch_name, batch_op, f'{len(items)} orders', {'items': items}, lines, references=refs[:8])


def run_order_batch_update(db, actor, body, key):
    for item in body.items: orders.update_order(db, actor, item.id, item.body, f'{key}:{item.id}')
    return {'updated': len(body.items)}


def _run_order_batch_close(db, actor, body, key, runner):
    for item in body.items: runner(db, actor, item.id, Version(version=item.version), f'{key}:{item.id}')
    return {'updated': len(body.items)}


def run_order_batch_cancel(db, actor, body, key): return _run_order_batch_close(db, actor, body, key, orders.cancel_order)
def run_order_batch_archive(db, actor, body, key): return _run_order_batch_close(db, actor, body, key, orders.archive_order)
def run_order_batch_complete(db, actor, body, key): return _run_order_batch_close(db, actor, body, key, orders.complete_order)
def run_order_batch_restore(db, actor, body, key): return _run_order_batch_close(db, actor, body, key, orders.restore_order)


def done(entity, verb, op, label):
    noun = records.NOUNS[entity]
    subject = f'{noun} {label}' if label else ('the company settings' if entity == 'SETTINGS' else f'the {noun}')
    return f'Done. {subject[:1].upper()}{subject[1:]} {"is" if entity != "SETTINGS" else "are"} {past(op)}.'


def past(op):
    return op.past or {'Create': 'created', 'Add': 'added', 'Edit': 'updated', 'Cancel': 'cancelled', 'Complete': 'completed',
        'Unassign': 'unassigned', 'Resolve': 'resolved', 'Archive': 'archived', 'Restore': 'restored', 'Delete': 'deleted', 'Mark read': 'marked read',
        'Discard': 'discarded', 'Send': 'sent', 'Sync': 'synced', 'Disconnect': 'disconnected', 'Clear': 'cleared'}[op.verb]


def done_many(entity, op, count):
    noun = records.NOUNS[entity] + ('' if count == 1 else 's')
    return f'Done. {count} {noun} {"is" if count == 1 else "are"} {past(op)}.'
