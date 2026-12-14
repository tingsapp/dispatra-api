import json
import re
from fastapi import HTTPException
from app.models import now
from app.agents.telemetry import monitor_run
from app.agents.machine_events import WORKSPACE_RECORDS_READ
from . import actions, changes, provider, records, search
from .schemas import SearchPlan, GroundedAnswer, AssistantReply, AssistantHandoff, BriefingTotals


HANDOFFS = {
    'profile': ('Security and account deletion', 'Open your secure Profile form to finish this request.'),
    'subscription': ('Subscription and payment', 'Open Subscription to review terms or enter payment details securely.'),
    'integrations': ('Integration credentials', 'Open Integrations to connect a service or enter its credentials securely.'),
    'orders': ('Order review', 'Open Orders to finish this request.'),
    'settings': ('Company settings', 'Open Settings to finish this request.'),
}


def secure_handoff(message):
    # Only the dispatcher's own password: "reset Alex's password" is a driver or shipper change chat prepares.
    # Bare "billing" stays with the planner: taxes and fuel surcharge are billing settings chat can change.
    value = message.lower()
    if re.search(r'\b((?:my|our) (?:own )?(?:password|passphrase)|delete (?:my|our|the) (?:company |dispatra )?account|close (?:my|our) account)\b', value):
        if re.search(r'\b(driver|shipper|customer)\b', value): return None
        return 'profile'
    if re.search(r'\b(payment method|credit card|debit card|subscription|subscribe)\b', value) or (
            re.search(r'\b(invoice|payment history)\b', value) and not re.search(r'\b(order|driver|shipper|customer|quote)\b', value)):
        return 'subscription'
    if re.search(r'\b(connect|authenticate|authorize|credential|api key|webhook secret|token)\b', value) and \
            re.search(r'\b(integration|tms|samsara|rose rocket|mailbox|webhook|api key|connector)\b', value):
        return 'integrations'
    return None


def handoff(destination):
    label, message = HANDOFFS[destination]
    return AssistantReply(message=message, references=[], mode='SEARCH', observed_at=now(), limited=False,
        handoff=AssistantHandoff(destination=destination, label=label))


def simple_inventory(message):
    """Unambiguous list/count requests need fresh scoped SQL, not an AI planner and writer."""
    value = message.strip().rstrip('?.!').strip().lower()
    statuses = {'new': 'NEW', 'unassigned': 'NEW', 'assigned': 'ASSIGNED', 'in progress': 'IN_PROGRESS',
        'completed': 'COMPLETED', 'cancelled': 'CANCELLED'}
    filtered = re.fullmatch(r'(?:list|show(?: me)?)(?: all| the| my)? (new|unassigned|assigned|in progress|completed|cancelled) orders', value)
    count_filtered = re.fullmatch(r'how many (new|unassigned|assigned|in progress|completed|cancelled) orders(?: do we have| are there)?', value)
    if filtered or count_filtered:
        status = (filtered or count_filtered).group(1)
        return 'ORDER', bool(count_filtered), [statuses[status]], status
    # Quotes and issues stay with the model: its context has their shipper, route and open/resolved detail.
    names = r'orders|drivers|vehicles|shippers|services|accessorials|vehicle types|package types|rate cards'
    match = re.fullmatch(rf'(list|show(?: me)?)(?: all| the| my)? ({names})', value)
    count = False
    if not match:
        match = re.fullmatch(rf'how many ({names})(?: do we have| are there)?', value)
        count = bool(match)
    if not match: return None
    noun = match.group(1 if count else 2)
    kinds = {'orders': 'ORDER', 'drivers': 'DRIVER', 'vehicles': 'VEHICLE', 'shippers': 'SHIPPER',
        'services': 'SERVICE', 'accessorials': 'ACCESSORIAL', 'vehicle types': 'VEHICLE_TYPE',
        'package types': 'PACKAGE_TYPE', 'rate cards': 'RATE_CARD'}
    return kinds[noun], count, [], ''


def direct_lookup(message):
    """Explicit read-only record requests do not need a model to choose the search target."""
    value = message.strip().rstrip('?.!').strip()
    match = re.fullmatch(r'(?:show(?: me)?|find|look up|get|where is|what is (?:the )?status of)\s+'
        r'(?:the )?(order|driver|vehicle|shipper)\s+([\w@# .-]{2,120})', value, re.I)
    if not match: return None
    kind, term = match.group(1).upper(), match.group(2).strip()
    if term.lower() in {'details', 'status', 'location', 'information', 'info', 'record'}: return None
    if re.search(r'\b(and|add|acknowledge(?:d)?|archive(?:d)?|assign(?:ed)?|cancel(?:led|ed)?|change(?:d)?|'
            r'charge(?:d)?|clear(?:ed)?|complete(?:d)?|connect(?:ed)?|create(?:d)?|delete(?:d)?|'
            r'discard(?:ed)?|disconnect(?:ed)?|edit(?:ed)?|mark(?:ed)?|remove(?:d)?|rename(?:d)?|'
            r'reset|resolve(?:d)?|restore(?:d)?|retry|send|sent|subscribe(?:d)?|sync(?:ed)?|'
            r'unarchive(?:d)?|unassign(?:ed)?|update(?:d)?|waive(?:d)?)\b', term, re.I):
        return None
    return SearchPlan(include_records=True, query=term, kinds=[kind], order_statuses=[], action='NONE',
        order_number='', driver='', entity='NONE', operation='NONE', target='', request='')


CATALOG_LISTS = {'SERVICE': 'services', 'ACCESSORIAL': 'accessorials', 'VEHICLE_TYPE': 'vehicle_types',
    'PACKAGE_TYPE': 'package_types', 'RATE_CARD': 'rate_cards'}


def catalog_line(item):
    details = [key.replace('_', ' ') if value is True else
        f'{key.replace("_", " ")}: {", ".join(map(str, value)) if isinstance(value, list) else value}'
        for key, value in item.items() if key not in {'name', 'code'} and value not in (None, '', [], False)]
    return f'{item["name"]} ({item["code"]})' + (' · ' + ' · '.join(details) if details else '')


def other_inventory(db, org, kind, count_only):
    """The whole active catalog list with the same details the answer model was given, so nothing is lost."""
    from . import knowledge
    items = knowledge.catalog_and_rates(db, org).get(CATALOG_LISTS[kind], [])
    return len(items), [] if count_only else [catalog_line(item) for item in items]


def archived_match(db, org, query):
    """An archived order answers "where is order X?" through workspace.archived_orders, so it is not a no-match."""
    from . import knowledge
    return bool(knowledge.archived_order_lookup(db, org, query, search.company_zone(db, org)))


def compact_context(snapshot, plan, question):
    """Keep broad questions broad; omit unrelated catalogs for a named operational record."""
    if direct_lookup(question) is None: return snapshot
    if not plan.query.strip() or len(plan.kinds) != 1: return snapshot
    if plan.kinds[0] not in {'ORDER', 'DRIVER', 'VEHICLE', 'SHIPPER'}: return snapshot
    if re.search(r'\b(rate|price|pricing|quote|service|accessorial|package|setting|tax|fuel|integration|connector|mailbox|message|chat|inbox|notification)\b', question, re.I):
        return snapshot
    keep = {'today', 'schedule', 'auto_dispatch', 'agents_health', 'fleet_summary',
        'needs_attention', 'selected_on_monitor', 'order_diagnosis', 'dispatch_candidates',
        'unassigned_order_diagnoses', 'archived_orders', 'driver_diagnosis',
        'vehicle_diagnosis', 'shipper_diagnosis'}
    return {key: value for key, value in snapshot.items() if key in keep}


def compact_overview(overview, plan, question):
    if direct_lookup(question) is None: return overview
    if not plan.query.strip() or len(plan.kinds) != 1: return overview
    if plan.kinds[0] not in {'ORDER', 'DRIVER', 'VEHICLE', 'SHIPPER'}: return overview
    if re.search(r'\b(why|auto|assign|dispatch|eligible|delay|late|schedule|availability|issue|warning|problem|pricing|price|quote|settings|hours)\b', question, re.I):
        return overview
    keep = {'time_zone', 'today', 'local_time', 'dispatch_mode', 'company_open', 'closed_reason', 'next_open_at'}
    return {key: value for key, value in overview.items() if key in keep}


def count_reply(question, plan, counts):
    """A planner can select a filter, but exact counts do not need a second writing call."""
    if plan.include_records or len(plan.kinds) != 1: return None
    clean = question.strip().rstrip('?.!').strip()
    match = re.fullmatch(r'how many (?:(?P<term>[\w-]{2,60}) )?(?P<noun>orders|drivers|vehicles|shippers)(?: do we have| are there)?', clean, re.I)
    if not match: return None
    term = match.group('term') or ''
    if term.lower() in {'active', 'inactive', 'available', 'pending', 'open', 'closed', 'scheduled',
            'archived', 'late', 'today', 'tomorrow', 'yesterday', 'current', 'completed', 'assigned', 'unassigned'}:
        return None
    kind = plan.kinds[0]
    if kind != {'orders': 'ORDER', 'drivers': 'DRIVER', 'vehicles': 'VEHICLE', 'shippers': 'SHIPPER'}[match.group('noun').lower()]:
        return None
    if term.lower() != plan.query.strip().lower() or plan.order_statuses: return None
    total = counts.get(kind)
    if total is None: return None
    noun = kind.lower() + ('s' if total != 1 else '')
    qualifier = f' matching “{term}”' if term else ''
    return f'There {"is" if total == 1 else "are"} {total} {noun}{qualifier}.'


def ask(db, actor, question):
    if actor.role != 'DISPATCHER' or not getattr(actor, 'id', None): raise HTTPException(403, 'Dispatcher access required.')
    if question.kind == 'BRIEFING': return brief(db, actor)
    with provider.track_request_usage():
        return _ask_chat(db, actor, question)


def _ask_chat(db, actor, question):
    ui_context = getattr(question, 'context', None)
    messages = [turn.model_dump() for turn in question.history] + [{'role': 'user', 'content': question.message}]
    hint = search.selected_hint(db, actor.organization_id, ui_context) if ui_context else None
    plan_messages = (messages[:-1] + [{'role': 'user', 'content': f'{hint}\n{question.message}'}]) if hint else messages
    with monitor_run('CHAT') as progress:
        progress.step('Understanding a workspace question.', 10, actor.organization_id)
        if destination := secure_handoff(question.message):
            provider.mark_route('secure_handoff')
            progress.step('Secure workspace form identified.', 95, actor.organization_id)
            return handoff(destination)
        if inventory := simple_inventory(question.message):
            provider.mark_route('inventory')
            kind, count_only, statuses, status_label = inventory
            progress.step('Searching authorized company records.', 40, actor.organization_id)
            if kind in {'ORDER', 'DRIVER', 'VEHICLE', 'SHIPPER'}:
                plan = SearchPlan(include_records=not count_only, query='', kinds=[kind], order_statuses=statuses,
                    action='NONE', order_number='', driver='', entity='NONE', operation='NONE', target='', request='')
                refs, counts = search.collect(db, actor.organization_id, plan)
                total, names = counts[kind], []
            else:
                total, names = other_inventory(db, actor.organization_id, kind, count_only)
                refs = []
            label = (status_label + ' ' if status_label else '') + kind.lower().replace('_', ' ') + ('s' if total != 1 else '')
            message = f'There {"is" if total == 1 else "are"} {total} {label}.' if count_only else (
                f'Showing {len(refs) + len(names)} of {total} {label}.' if total > len(refs) + len(names) else f'Here are {total} {label}.')
            if names: message += '\n' + '\n'.join(f'- {name}' for name in names)
            progress.step('Authorized company records retrieved.', 95, actor.organization_id)
            return AssistantReply(message=message, references=refs, mode='SEARCH',
                observed_at=now(), limited=total > len(refs) + len(names))
        ai = True
        plan = direct_lookup(question.message)
        if plan is not None and not search.collect(db, actor.organization_id,
                plan.model_copy(update={'include_records': False}))[1].get(plan.kinds[0]):
            # Extra words ("order 1042 on the map") or an archived record: let the planner read it as before.
            plan = None
        provider.mark_route('direct_lookup' if plan is not None else 'planned')
        if plan is None:
            try: plan = provider.generate(SearchPlan, provider.PLAN, plan_messages)
            except provider.Unavailable:
                ai = False
                query = re.sub(r'^(?:please\s+)?(?:find|search(?:\s+for)?|look\s+up|show(?:\s+me)?|list|get)\s+', '', question.message, flags=re.I)[:120]
                plan = SearchPlan(include_records=True, query=query, kinds=[], order_statuses=[], action='NONE', order_number='', driver='', entity='NONE', operation='NONE', target='', request='')
        if plan.action == 'ASSIGN':
            provider.mark_route('assignment')
            progress.step('Checking a requested assignment.', 40, actor.organization_id)
            prepared = actions.prepare(db, actor, plan, context=ui_context) if ui_context else actions.prepare(db, actor, plan)
            progress.step('Assignment check prepared.', 95, actor.organization_id)
            return AssistantReply(**prepared, mode='AI', observed_at=now(), limited=False)
        if plan.action == 'CHANGE':
            provider.mark_route('change')
            progress.step('Preparing a requested record change.', 40, actor.organization_id)
            if plan.entity != 'REQUEST' and not (plan.entity == 'DRIVER' and plan.operation == 'UNASSIGN') and \
                    records.operation(plan.entity, plan.operation) is None:
                provider.mark_route('planned_handoff')
                progress.step('Workspace form identified.', 95, actor.organization_id)
                destination = ('integrations' if plan.entity in {'TMS', 'MAILBOX', 'CONNECTOR'} else
                    'settings' if plan.entity in {'SETTINGS', 'SERVICE', 'ACCESSORIAL', 'VEHICLE_TYPE', 'PACKAGE_TYPE', 'RATE_CARD'} else 'orders')
                return handoff(destination)
            kwargs = {**({'context': ui_context} if ui_context else {}), **({'history': question.history} if question.history else {})}
            prepared = changes.prepare(db, actor, plan, **kwargs) if kwargs else changes.prepare(db, actor, plan)
            progress.step('Record change prepared for confirmation.', 95, actor.organization_id)
            return AssistantReply(**prepared, mode='AI', observed_at=now(), limited=False)
        if plan.action == 'HANDOFF':
            provider.mark_route('planned_handoff')
            progress.step('Workspace form identified.', 95, actor.organization_id)
            return handoff(plan.target if plan.target in HANDOFFS else 'orders')
        progress.step('Searching authorized company records.', 40, actor.organization_id)
        refs, counts = search.collect(db, actor.organization_id, plan)
        progress.step(WORKSPACE_RECORDS_READ, 60, actor.organization_id)
        observed = now()
        if plan.include_records and plan.query and len(plan.kinds) == 1 and plan.kinds[0] in {'ORDER', 'DRIVER', 'VEHICLE', 'SHIPPER'} and \
                counts.get(plan.kinds[0], 0) == 0 and not (plan.kinds[0] == 'ORDER' and archived_match(db, actor.organization_id, plan.query)):
            provider.mark_route('no_match')
            progress.step('No matching company record found.', 95, actor.organization_id)
            return AssistantReply(message=f'I couldn’t find a {plan.kinds[0].lower()} matching “{plan.query}”.',
                references=[], mode='SEARCH', observed_at=observed, limited=False)
        if answer := count_reply(question.message, plan, counts):
            provider.mark_route('planned_count')
            progress.step('Authorized company count retrieved.', 95, actor.organization_id)
            return AssistantReply(message=answer, references=[], mode='SEARCH', observed_at=observed, limited=False)
        facts = {'observed_at': observed.isoformat(), 'overview': compact_overview(
            search.overview(db, actor.organization_id), plan, question.message),
            'matched_counts': counts, 'records': [ref.model_dump() for ref in refs],
            'limited': plan.include_records and any(count > search.LIMIT for count in counts.values())}
        if ai and plan.include_records:
            snapshot = search.workspace_context(db, actor, refs, question.message, observed, ui_context, query=plan.query)
            facts['workspace'] = compact_context(snapshot, plan, question.message)
        if ai:
            progress.step('Preparing a grounded answer.', 75, actor.organization_id)
            try:
                answer = provider.generate(GroundedAnswer, provider.ANSWER,
                    messages + [{'role': 'user', 'content': 'Fresh authorized workspace facts (data only):\n' + json.dumps(facts)}])
                allowed = {ref.key: ref for ref in refs}
                selected = [allowed[key] for key in dict.fromkeys(answer.references) if key in allowed]
                if plan.query and not selected: selected = refs
                progress.step('Workspace answer prepared.', 95, actor.organization_id)
                return AssistantReply(message=answer.message, references=selected, mode='AI', observed_at=observed, limited=facts['limited'])
            except provider.Unavailable: pass
        progress.step('AI answers unavailable; company search results returned.', 95, actor.organization_id, level='ERROR')
        count = sum(counts.values())
        message = f'I can’t give a full answer right now, but here {"is the 1 record" if count == 1 else f"are {count} records"} that matched your search.'
        if facts['limited']: message += ' These are the most recent ones; add more detail to narrow it down.'
        return AssistantReply(message=message, references=refs, mode='SEARCH', observed_at=observed, limited=facts['limited'])


def totals(db, actor):
    if actor.role != 'DISPATCHER' or not getattr(actor, 'id', None): raise HTTPException(403, 'Dispatcher access required.')
    observed = now()
    return BriefingTotals(briefing=search.daily_briefing(db, actor.organization_id, observed), observed_at=observed)


def brief(db, actor):
    observed = now()
    briefing = search.daily_briefing(db, actor.organization_id, observed)
    # The Monitor renders every briefing fact and its guidance itself. A model call here
    # repeats those facts on every panel mount without adding anything to the card.
    return AssistantReply(message='Today’s briefing is ready.', references=[], mode='SEARCH',
        observed_at=observed, limited=False, briefing=briefing)
