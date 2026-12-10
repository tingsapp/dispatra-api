"""Dispatch agent: feasible candidates, rule fallback, AI ranking limits, approval, AUTO mode and isolation."""
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from app.main import app
from app.dispatch import rank, service, worker
from app.operations.schemas import RateData
from conftest import login, company, post, HEADERS, owner_engine
from test_manual_operations import BASE, check, address, booking, new_order, setup  # noqa: F401  (setup is a fixture)
from timed_service import timed_service


def mode(client, value):
    settings = check(client.get(BASE + '/settings'))
    return check(client.put(BASE + '/settings', json={'version': settings['version'], 'data': settings['data'] | {'dispatch_mode': value}},
        headers={'Idempotency-Key': str(uuid4())}))


def suggest(client, order, refresh=False):
    return client.post(BASE + f'/orders/{order["id"]}/dispatch-suggestions' + ('?refresh=true' if refresh else ''))


def titles(client): return [n['title'] for n in check(client.get(BASE + '/notifications'))]


def age(minutes=10):
    with owner_engine.begin() as c: c.execute(text('UPDATE dispatch_decisions SET created_at = created_at - make_interval(mins => :m)'), {'m': minutes})


@pytest.fixture
def fleet(setup, monkeypatch):
    """Dana (on duty, attached van) plus Omar (off duty) and Nia (no vehicle). AI is off unless a test enables it."""
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    client = setup['client']
    omar_van = check(post(client, BASE + '/vehicles', dict(name='Spare Van', parking_address=address(), type_id=setup['type_id'], plate='SPARE1', province='BC', payload_kg=1000,
        volume_m3=12, length_cm=300, width_cm=180, height_cm=180)), 201)
    omar = check(post(client, BASE + '/drivers', dict(name='Omar Offduty', email='omar@example.com', phone='6045550103', address=address(), vehicle_id=omar_van['id'])), 201)
    nia = check(post(client, BASE + '/drivers', dict(name='Nia Novan', email='nia@example.com', phone='6045550104', address=address())), 201)
    return setup | dict(omar=omar, nia=nia)


def test_suggestion_ranks_feasible_drivers_and_approval_assigns(fleet):
    w = fleet; client = w['client']; order = new_order(w)
    decision = check(suggest(client, order))
    assert decision['status'] == 'SUGGESTED' and decision['mode'] == 'MANUAL'
    assert decision['ranked_by'] == 'RULES' and decision['error_code'] == 'AI_NOT_CONFIGURED'
    assert [c['driver_id'] for c in decision['candidates']] == [w['driver']['id']]
    best = decision['candidates'][0]
    assert best['vehicle_id'] == w['vehicle']['id'] and best['route_id'] is None and best['reason']
    assert best['metrics']['position'] == 'PARKING' and best['metrics']['deadhead_km'] is not None
    reasons = {item['driver_id']: item['reason'] for item in decision['excluded']}
    assert 'On Duty' in reasons[w['omar']['id']] and 'No vehicle' in reasons[w['nia']['id']]
    # A recent suggestion for the same Order version is reused; refresh evaluates again.
    assert check(suggest(client, order))['id'] == decision['id']
    decision = check(suggest(client, order, refresh=True))
    assert check(client.get(BASE + f'/orders/{order["id"]}/dispatch-decisions'))[0]['id'] == decision['id']
    approval = dict(version=decision['version'], driver_id=w['omar']['id'])
    assert post(client, BASE + f'/dispatch-decisions/{decision["id"]}/approve', approval).status_code == 422
    key = str(uuid4()); approval['driver_id'] = w['driver']['id']
    assigned = check(post(client, BASE + f'/dispatch-decisions/{decision["id"]}/approve', approval, key))
    assert assigned['order_id'] == order['id'] and assigned['route']['driver_id'] == w['driver']['id']
    assert check(post(client, BASE + f'/dispatch-decisions/{decision["id"]}/approve', approval, key)) == assigned
    assert post(client, BASE + f'/dispatch-decisions/{decision["id"]}/approve', {**approval, 'version': 2}).status_code == 409
    stored = check(client.get(BASE + f'/orders/{order["id"]}/dispatch-decisions'))[0]
    assert stored['status'] == 'ASSIGNED' and stored['driver_id'] == w['driver']['id'] and stored['decided_by']
    assert check(client.get(BASE + f'/orders/{order["id"]}'))['status'] == 'ASSIGNED'
    assert suggest(client, order).status_code == 409


def test_second_order_joins_the_planned_route(fleet):
    w = fleet; client = w['client']
    first = new_order(w)
    decision = check(suggest(client, first))
    check(post(client, BASE + f'/dispatch-decisions/{decision["id"]}/approve', dict(version=1, driver_id=w['driver']['id'])))
    second = new_order(w)
    decision = check(suggest(client, second))
    best = decision['candidates'][0]
    assert best['route_id'] and best['metrics']['route_orders'] == 1 and 'Joins the planned route' in best['facts'][0]
    route = check(post(client, BASE + f'/dispatch-decisions/{decision["id"]}/approve', dict(version=1, driver_id=w['driver']['id'])))['route']
    assert route['id'] == best['route_id'] and len(route['stops']) == 4


def test_ai_orders_only_the_given_candidates(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'test')
    answer = rank.Ranking(ranking=[rank.Ranked(key='c9', reason='invented'), rank.Ranked(key='c2', reason='Closest to pickup'),
        rank.Ranked(key='c2', reason='duplicate')], summary='Second driver is closest.')
    fake = SimpleNamespace(responses=SimpleNamespace(parse=lambda **kwargs: SimpleNamespace(output_parsed=answer)))
    monkeypatch.setattr(rank.openai, 'OpenAI', lambda **kwargs: fake)
    candidates = [{'driver_id': f'd{n}', 'score': n, 'metrics': {}, 'first_arrival': '', 'vehicle_name': 'Van', 'facts': ['x'], 'reason': ''} for n in (1, 2, 3)]
    ordered, summary = rank.rank({}, candidates)
    assert [c['driver_id'] for c in ordered] == ['d2', 'd1', 'd3'] and ordered[0]['reason'] == 'Closest to pickup'
    assert summary == 'Second driver is closest.'
    fake.responses.parse = lambda **kwargs: SimpleNamespace(output_parsed=rank.Ranking(ranking=[rank.Ranked(key='c7', reason='x')], summary=''))
    with pytest.raises(rank.Unavailable): rank.rank({}, candidates)


def test_ai_ranking_is_recorded(fleet, monkeypatch):
    w = fleet; order = new_order(w)
    monkeypatch.setattr(rank, 'rank', lambda brief, candidates: ([{**candidates[0], 'reason': 'Only driver on duty'}], 'Dana is the only option.'))
    decision = check(suggest(w['client'], order))
    assert decision['ranked_by'] == 'AI' and decision['error_code'] is None and decision['summary'] == 'Dana is the only option.'
    assert decision['candidates'][0]['reason'] == 'Only driver on duty'


def test_manual_mode_worker_never_assigns(fleet):
    w = fleet; order = new_order(w)
    assert worker.cycle() == {}
    assert check(w['client'].get(BASE + f'/orders/{order["id"]}'))['status'] == 'NEW'


def test_switching_to_manual_during_ranking_prevents_assignment(fleet, monkeypatch):
    w = fleet; client = w['client']
    mode(client, 'AUTO')
    order = new_order(w)

    def changed_mode(brief, candidates):
        mode(client, 'MANUAL')
        return candidates, 'Ready before the dispatcher changed mode.'

    monkeypatch.setattr(rank, 'rank', changed_mode)
    [organization_id] = service.auto_companies()
    assert service.dispatch_order(organization_id, order['id']) is None
    assert check(client.get(BASE + f'/orders/{order["id"]}'))['status'] == 'NEW'
    assert check(client.get(BASE + f'/orders/{order["id"]}/dispatch-decisions')) == []


def test_auto_mode_assigns_as_agent_and_notifies(fleet):
    w = fleet; client = w['client']
    assert mode(client, 'AUTO')['data']['dispatch_mode'] == 'AUTO'
    order = new_order(w)
    assert worker.cycle()['ASSIGNED'] == 1
    assert check(client.get(BASE + f'/orders/{order["id"]}'))['status'] == 'ASSIGNED'
    decision = check(client.get(BASE + f'/orders/{order["id"]}/dispatch-decisions'))[0]
    assert decision['mode'] == 'AUTO' and decision['status'] == 'ASSIGNED' and decision['decided_by'] is None
    assert decision['driver_id'] == w['driver']['id']
    assert 'Order auto-assigned' in titles(client)
    assert 'Order assigned' in [n['title'] for n in check(w['mobile'].get(BASE + '/driver/notifications'))]
    with owner_engine.begin() as c:
        assert c.execute(text("SELECT count(*) FROM audit_events WHERE action = 'order.assigned' AND actor_id IS NULL")).scalar() == 1
        assert c.execute(text("SELECT actor_type FROM events WHERE type = 'order.assigned'")).scalar() == 'AGENT'
    assert worker.cycle() == {}


def test_auto_mode_waits_for_dg_qualified_driver(fleet):
    w = fleet; client = w['client']
    mode(client, 'AUTO')
    payload = booking(w['shipper']['id'], w['service'], w['type_id'])
    payload['items'][0]['dangerous_goods'] = True
    order = check(post(client, BASE + '/orders', payload), 201)
    assert worker.cycle()['NO_CANDIDATE'] == 1
    assert check(client.get(BASE + f'/orders/{order["id"]}'))['status'] == 'NEW'
    decision = check(client.get(BASE + f'/orders/{order["id"]}/dispatch-decisions'))[0]
    reasons = {item['driver_id']: item['reason'] for item in decision['excluded']}
    assert 'verified DG qualification' in reasons[w['driver']['id']]

    current = check(client.get(BASE + f'/drivers/{w["driver"]["id"]}'))
    qualified = check(client.put(BASE + f'/drivers/{w["driver"]["id"]}', json={
        'version': current['version'], 'data': w['driver_body'] | {'qualifications': ['DG']},
    }, headers={'Idempotency-Key': str(uuid4())}))
    assert qualified['data']['qualifications'] == ['DG']
    age()
    assert worker.cycle()['ASSIGNED'] == 1
    assert check(client.get(BASE + f'/orders/{order["id"]}'))['status'] == 'ASSIGNED'


def test_auto_mode_without_a_driver_flags_once_then_assigns(fleet):
    w = fleet; client = w['client']; mobile = w['mobile']
    duty = w['duty']
    check(post(mobile, BASE + '/driver/duty/' + duty['id'] + '/end', dict(version=duty['version'], ended_at=service.now().isoformat())))
    mode(client, 'AUTO'); order = new_order(w)
    assert worker.cycle()['NO_CANDIDATE'] == 1
    attention = [item for item in check(client.get(BASE + '/monitor'))['needs_attention'] if item['kind'] == 'NO_DRIVER']
    assert attention and attention[0]['order_id'] == order['id'] and 'On Duty' in attention[0]['description']
    assert titles(client).count('No driver available') == 1
    assert worker.cycle() == {}  # evaluated recently
    age(); assert worker.cycle()['NO_CANDIDATE'] == 1
    assert titles(client).count('No driver available') == 1
    check(post(mobile, BASE + '/driver/duty', {}), 201)
    age(); assert worker.cycle()['ASSIGNED'] == 1
    assert not [item for item in check(client.get(BASE + '/monitor'))['needs_attention'] if item['kind'] == 'NO_DRIVER']


def test_auto_mode_waits_for_the_scheduled_pickup_day(fleet):
    w = fleet; mode(w['client'], 'AUTO')
    later = new_order(w, scheduled_at=(service.now() + timedelta(days=2)).isoformat())
    assert worker.cycle() == {}
    with owner_engine.begin() as db:
        assert db.scalar(text('SELECT count(*) FROM dispatch_decisions WHERE order_id=:id'), {'id':later['id']}) == 0
        # Its pickup day arrives; how long ago it was booked does not matter.
        db.execute(text('UPDATE orders SET scheduled_at=now(), created_at=created_at-interval \'3 days\' WHERE id=:id'), {'id':later['id']})
    assert worker.cycle()['ASSIGNED'] == 1


ZONE_CARD = RateData(name='Zones', method='ZONE', zones=[{'id': 'c', 'name': 'Central', 'postal_codes': ['V5Y']},
    {'id': 'n', 'name': 'North', 'postal_codes': ['V7L']}], weight_bands=[{'from_kg': 0, 'to_kg': 99, 'prices': {'c': 20, 'n': 30}}]).model_dump(mode='json')


def booked_yesterday(order, card=None):
    """Move the booking before today's opening; `card` replaces the frozen pricing card (a Zone Rate Card)."""
    with owner_engine.begin() as db:
        db.execute(text("UPDATE orders SET created_at=created_at-interval '1 day' WHERE id=:id"), {'id': order['id']})
        if card: db.execute(text("UPDATE orders SET pricing=jsonb_set(pricing, '{context,card}', CAST(:card AS jsonb)) WHERE id=:id"),
            {'id': order['id'], 'card': json.dumps(card)})


def test_morning_zone_priced_orders_prefer_vehicles_parked_in_the_pickup_zone(fleet):
    w = fleet; client = w['client']
    central = new_order(w); booked_yesterday(central, ZONE_CARD)
    payload = booking(w['shipper']['id'], w['service'], w['type_id'])
    payload['stops'][0]['address'] = address(city='North Vancouver', postal='V7L 1A1', lat=49.32, lng=-123.07)
    north = check(post(client, BASE + '/orders', payload), 201); booked_yesterday(north, ZONE_CARD)
    # Dana's van parks in V5Y: home zone for the Central pickup, fallback only for the North pickup even though it delivers to Central.
    first = check(suggest(client, central))['candidates'][0]
    assert first['metrics']['home_zone_match'] is True and 'Vehicle parks in the pickup zone Central' in first['facts'][0]
    fallback = check(suggest(client, north))['candidates'][0]
    assert fallback['driver_id'] == w['driver']['id'] and fallback['metrics']['home_zone_match'] is False
    fixed = new_order(w); booked_yesterday(fixed)  # Fixed-price card: distance rules only
    assert check(suggest(client, fixed))['candidates'][0]['metrics']['home_zone_match'] is None
    later = new_order(w)  # booked after opening: distance rules only
    assert check(suggest(client, later))['candidates'][0]['metrics']['home_zone_match'] is None


def test_dispatch_mode_values_and_access(fleet):
    w = fleet; client = w['client']
    settings = check(client.get(BASE + '/settings'))
    bad = client.put(BASE + '/settings', json={'version': settings['version'], 'data': settings['data'] | {'dispatch_mode': 'SMART'}}, headers={'Idempotency-Key': str(uuid4())})
    assert bad.status_code == 422
    order = new_order(w)
    decision = check(suggest(client, order))
    with TestClient(app, headers=HEADERS) as shipper_client:
        login(shipper_client, 'customer', 'acme', w['shipper']['email'], w['shipper']['initial_password'])
        assert suggest(shipper_client, order).status_code == 403
    with TestClient(app, headers=HEADERS) as other:
        login(other); company(other, 'other'); login(other, 'dispatch', 'other', 'dispatcher')
        assert other.post(f'/api/v1/companies/other/orders/{order["id"]}/dispatch-suggestions').status_code == 404
        assert post(other, f'/api/v1/companies/other/dispatch-decisions/{decision["id"]}/approve', dict(version=1, driver_id=w['driver']['id'])).status_code == 404


def test_no_candidate_alert_is_one_line_without_duplicate_operational_risk(fleet):
    from sqlalchemy.orm import Session
    from app.database import engine, context
    from app.order_watch import scan, commands
    from app.order_watch.models import Incident
    from sqlalchemy import select
    w = fleet; client = w['client']; duty = w['duty']
    check(post(w['mobile'], BASE + '/driver/duty/' + duty['id'] + '/end',
        dict(version=duty['version'], ended_at=service.now().isoformat())))
    mode(client, 'AUTO'); order = new_order(w)
    assert worker.cycle()['NO_CANDIDATE'] == 1
    decision = check(client.get(BASE + f'/orders/{order["id"]}/dispatch-decisions'))[0]
    excluded = decision['excluded']
    assert len(excluded) == 3
    org = service.auto_companies()[0]
    with Session(engine) as db, db.begin():
        context(db, org)
        scan.scan_company(db, commands.system(org))
        # The NO_DRIVER alert already covers the failed check; the scan adds no incident.
        assert db.scalar(select(Incident).where(Incident.order_id == order['id'])) is None
    attention = [item for item in check(client.get(BASE + '/monitor'))['needs_attention']
        if item['order_id'] == order['id']]
    assert [item['kind'] for item in attention] == ['NO_DRIVER']
    # The list stays one line; each driver's reason remains on the dispatch decision.
    assert attention[0]['description'] == f'No eligible driver ({len(excluded)} checked).'


def test_recorded_gps_and_shipper_restriction_reasons_are_not_replaced_by_capacity_guesses():
    from app.dispatch.explanations import exclusion_lines, no_candidate_summary
    from app.order_watch.detector import evaluate
    current = service.now()
    excluded = [
        dict(driver_id='alex', driver_name='Alex', driver_number='DZD-2009', reason='Live assignment requires accurate driver GPS captured within two minutes.'),
        dict(driver_id='jordan', driver_name='Jordan', driver_number='DZD-9480', reason='This Order requires the shipper’s assigned driver: Alex.'),
    ]
    text = '\n'.join(exclusion_lines(excluded))
    assert 'Alex (DZD-2009): Live assignment' in text
    assert 'Jordan (DZD-9480): This Order requires' in text
    assert 'capacity' not in text
    order = SimpleNamespace(id='order', route_id=None, status='NEW', version=1, scheduled_at=current+timedelta(hours=1))
    decision = SimpleNamespace(excluded=excluded*30, created_at=current)
    # A fresh failed dispatch check is fully represented by NO_DRIVER; it must
    # not also manufacture an operational-risk incident for the same order.
    assert evaluate(order, None, [], {}, None, current, decision) == []
    [alert] = evaluate(order, None, [], {
        'pickup': SimpleNamespace(order_id='order', data={'window_end': (current-timedelta(minutes=1)).isoformat()}),
    }, None, current, decision)
    assert alert['description'] == 'Deadline passed with no driver. No eligible driver (60 checked).'
    assert len([item for item in alert['evidence'] if item['label']=='Driver eligibility check']) == 60
    assert no_candidate_summary([]) == 'No active drivers.'


def test_passed_drop_off_deadline_is_one_clear_order_reason(fleet):
    w = fleet; client = w['client']; mode(client, 'AUTO')
    late = new_order(w, service_id=timed_service(w))
    same_day = new_order(w)
    with owner_engine.begin() as db:
        # Picked up this morning, due an hour ago: no driver can make it any more.
        db.execute(text("""UPDATE orders SET scheduled_at=now()-interval '5 hours', facts=jsonb_set(jsonb_set(facts, '{stops,0,window_start}',
            to_jsonb(to_char((now()-interval '5 hours') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))), '{stops,1,window_end}',
            to_jsonb(to_char((now()-interval '1 hour') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))) WHERE id IN (:id, :same_day)"""),
            {'id': late['id'], 'same_day': same_day['id']})
    refused = suggest(client, late)
    assert refused.status_code == 409 and 'Drop-off deadline' in refused.json()['error']['message']
    assert 'has already passed' in refused.json()['error']['message'] and 'Change the drop-off time' in refused.json()['error']['message']
    current = check(client.get(BASE + f'/orders/{late["id"]}'))
    manual = post(client, BASE + f'/orders/{late["id"]}/assign', dict(version=current['version'], driver_id=w['driver']['id'],
        vehicle_id=w['vehicle']['id'], planned_at=service.now().isoformat()))
    assert manual.status_code == 409 and 'Drop-off deadline' in manual.json()['error']['message']
    [organization_id] = service.auto_companies()
    assert late['id'] not in {str(identity) for identity in service.due(organization_id)}
    # The same passed times on Same-Day are only suggestions: the Order is still dispatched.
    assert same_day['id'] in {str(identity) for identity in service.due(organization_id)}
    assert 'deadline' not in suggest(client, same_day).text.lower()
