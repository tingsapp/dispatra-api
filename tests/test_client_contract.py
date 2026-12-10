"""Contract checks for the unchanged dispatcher UI's reads and archive actions."""
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from fastapi.testclient import TestClient
from app.main import app
from conftest import HEADERS, login, post
from test_manual_operations import setup, booking, check, BASE, new_order
from timed_service import timed_service


def archive(client, resource, row, key=None):
    return post(client, BASE + f'/{resource}/{row["id"]}/archive',
                {'version': row['version']}, key=key)


def test_order_filters_are_tenant_scoped_and_search_is_literal(setup):
    w = setup
    first_body = booking(w['shipper']['id'], w['service'], w['type_id'])
    first_body['external_reference'] = 'PO-ALPHA'
    first = check(post(w['client'], BASE + '/orders', first_body), 201)
    second_body = booking(w['shipper']['id'], w['service'], w['type_id'])
    second_body['scheduled_at'] = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    second = check(post(w['client'], BASE + '/orders', second_body), 201)
    assert first['service_id'] == w['service']
    assert [r['id'] for r in check(w['client'].get(BASE + '/orders', params={'search': 'PO-ALPHA'}))] == [first['id']]
    assert [r['id'] for r in check(w['client'].get(BASE + '/orders', params={'search': first['number']}))] == [first['id']]
    assert len(check(w['client'].get(BASE + '/orders', params={'search': 'Alice Shipper'}))) == 2
    assert check(w['client'].get(BASE + '/orders', params={'search': '%'})) == []
    assert {r['id'] for r in check(w['client'].get(BASE + '/orders', params={'service_id': w['service']}))} == {first['id'], second['id']}
    assert check(w['client'].get(BASE + '/orders', params={'service_id': str(uuid4())})) == []
    assert len(check(w['client'].get(BASE + '/orders', params={'status': 'NEW', 'pricing_status': 'PRICED'}))) == 2
    assert w['client'].get(BASE + '/orders', params={'status': 'made-up'}).status_code == 422
    assert w['client'].get(BASE + '/orders', params={'date_from': second_body['scheduled_at'], 'date_to': first_body['scheduled_at']}).status_code == 422
    with TestClient(app, headers=HEADERS) as portal:
        login(portal, 'customer', 'acme', w['shipper']['email'], w['shipper']['initial_password'])
        assert len(check(portal.get(BASE + '/orders', params={'search': 'Alice'}))) == 2
        assert portal.get(BASE + '/drivers').status_code == 403


def test_archive_preserves_history_and_rejects_active_dependencies(setup):
    w = setup
    client = w['client']
    order = check(post(client, BASE + '/orders', booking(w['shipper']['id'], w['service'], w['type_id'])), 201)
    assert archive(client, 'shippers', w['shipper']).status_code == 409
    assert archive(client, 'vehicles', w['vehicle']).status_code == 409
    unbound = next(rate for rate in w['rates'] if not rate['is_default'] and rate['id'] != w['fixed'] and rate['active'])
    key = str(uuid4())
    archived = check(archive(client, 'rate-cards', unbound, key))
    assert archived == check(archive(client, 'rate-cards', unbound, key))
    assert archived['version'] == unbound['version'] + 1
    assert client.put(BASE + '/rate-cards/' + unbound['id'], json={
        'version': archived['version'], 'is_default': False, 'active': True,
        'data': unbound['data']}, headers={'Idempotency-Key': str(uuid4())}).status_code == 409
    assert check(client.get(BASE + '/rate-cards'))
    assert check(client.get(BASE + f'/orders/{order["id"]}'))['pricing'] == order['pricing']
    assert archive(client, 'rate-cards', next(rate for rate in w['rates'] if rate['is_default'])).status_code == 409
    driver = check(archive(client, 'drivers', w['driver']))
    assert driver['version'] == w['driver']['version'] + 1
    assert check(client.get(BASE + f'/drivers/{w["driver"]["id"]}'))['active'] is False
    assert all(row['id'] != w['driver']['id'] for row in check(client.get(BASE + '/drivers')))
    assert any(row['id'] == w['driver']['id'] for row in check(client.get(BASE + '/drivers', params={'include_archived': 'true'})))
    assert client.put(BASE + '/drivers/' + w['driver']['id'], json={'version': driver['version'], 'data': w['driver_body']}, headers={'Idempotency-Key': str(uuid4())}).status_code == 409
    vehicle = check(archive(client, 'vehicles', w['vehicle']))
    assert vehicle['version'] == w['vehicle']['version'] + 1
    assert check(client.get(BASE + f'/vehicles/{w["vehicle"]["id"]}'))['active'] is False
    assert all(row['id'] != w['vehicle']['id'] for row in check(client.get(BASE + '/vehicles')))
    # The active driver session was revoked, including its open duty session.
    assert w['mobile'].get(BASE + '/driver/profile').status_code == 401


def test_archive_shipper_revokes_login_and_keeps_profile(setup):
    w = setup
    result = check(archive(w['client'], 'shippers', w['shipper']))
    assert result['version'] == w['shipper']['version'] + 1
    saved = check(w['client'].get(BASE + f'/shippers/{w["shipper"]["id"]}'))
    assert saved['status'] == 'INACTIVE' and saved['archived_at']
    assert all(row['id'] != w['shipper']['id'] for row in check(w['client'].get(BASE + '/shippers')))
    assert any(row['id'] == w['shipper']['id'] for row in check(w['client'].get(BASE + '/shippers', params={'include_archived': 'true'})))
    with TestClient(app, headers=HEADERS) as portal:
        response = portal.post('/api/v1/auth/login', json={
            'portal': 'customer', 'organization': 'acme',
            'login_id': w['shipper']['email'], 'password': w['shipper']['initial_password']})
        assert response.status_code == 401


def test_shippers_have_no_payment_terms(setup):
    w = setup
    assert 'terms' not in w['shipper']
    assert 'terms' not in check(w['client'].get(BASE + f'/shippers/{w["shipper"]["id"]}'))
    body = {**w['shipper_body'], 'phone':'6045550198', 'email': 'terms@example.com', 'terms': 'NET30'}
    assert post(w['client'], BASE + '/shippers', body).status_code == 422
    body.pop('terms')
    saved = check(post(w['client'], BASE + '/shippers', body), 201)
    assert 'terms' not in saved


def test_monitor_derives_attention_without_changing_order_status(setup):
    w = setup
    body = booking(w['shipper']['id'], timed_service(w), w['type_id'])
    body['scheduled_at'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    body['stops'][0]['window_end'] = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
    body['stops'][1]['window_end'] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    order = check(post(w['client'], BASE + '/orders', body), 201)
    monitor = check(w['client'].get(BASE + '/monitor'))
    projected = next(item for item in monitor['orders'] if item['id'] == order['id'])
    assert projected['status'] == 'NEW'
    # A sent pickup end is ignored: a pickup has a ready time only, so there is no LATE_START.
    assert 'AT_RISK' in projected['attention_flags'] and 'LATE_START' not in projected['attention_flags']
    assert order['facts']['stops'][0]['window_end'] is None
    assert 'AT_RISK' in {item['kind'] for item in monitor['needs_attention'] if item['order_id'] == order['id']}
    assert check(w['client'].get(BASE + f'/orders/{order["id"]}'))['status'] == 'NEW'


def test_order_attention_lists_past_orders_with_their_reasons_and_matches_the_badge(setup):
    w = setup
    past = datetime.now(timezone.utc) - timedelta(days=3)
    body = booking(w['shipper']['id'], timed_service(w), w['type_id'])
    body['scheduled_at'] = past.isoformat()
    body['stops'][0]['window_end'] = (past + timedelta(hours=1)).isoformat()
    body['stops'][1]['window_end'] = (past + timedelta(hours=4)).isoformat()
    late = check(post(w['client'], BASE + '/orders', body), 201)
    later = booking(w['shipper']['id'], timed_service(w), w['type_id'])
    later['scheduled_at'] = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    upcoming = check(post(w['client'], BASE + '/orders', later), 201)
    # A past day is outside the Monitor, but the Orders list still has to say why the Order needs dispatch.
    assert late['id'] not in {item['id'] for item in check(w['client'].get(BASE + '/monitor'))['orders']}
    rows = check(w['client'].get(BASE + '/order-attention'))
    reasons = {row['order_id']: {reason['kind'] for reason in row['reasons']} for row in rows}
    assert {'AT_RISK', 'DUE'} <= reasons[late['id']] and 'LATE_START' not in reasons[late['id']]
    missed = {reason['kind']: reason for row in rows if row['order_id'] == late['id'] for reason in row['reasons']}
    assert datetime.fromisoformat(missed['AT_RISK']['deadline']) == past + timedelta(hours=4)
    assert missed['AT_RISK']['description'].endswith(' passed; not delivered.') and missed['DUE']['deadline'] is None
    assert upcoming['id'] not in reasons or not reasons[upcoming['id']] & {'LATE_START', 'AT_RISK', 'DUE'}
    assert check(w['client'].get(BASE + '/order-attention-count'))['count'] == len(rows)


def test_same_day_times_raise_no_attention_or_pickup_due(setup):
    w = setup
    past = datetime.now(timezone.utc) - timedelta(hours=3)
    body = booking(w['shipper']['id'], w['service'], w['type_id'])
    body['scheduled_at'] = past.isoformat()
    body['stops'][0]['window_end'] = (past + timedelta(minutes=30)).isoformat()
    body['stops'][1]['window_end'] = (past + timedelta(hours=1)).isoformat()
    order = check(post(w['client'], BASE + '/orders', body), 201)
    monitor = check(w['client'].get(BASE + '/monitor'))
    assert next(item for item in monitor['orders'] if item['id'] == order['id'])['attention_flags'] == []
    assert not {item['kind'] for item in monitor['needs_attention'] if item['order_id'] == order['id']} & {'LATE_START', 'AT_RISK', 'DUE'}
    reasons = {reason['kind'] for row in check(w['client'].get(BASE + '/order-attention')) if row['order_id'] == order['id'] for reason in row['reasons']}
    assert not reasons & {'LATE_START', 'AT_RISK', 'DUE'}


def test_public_entity_numbers_are_company_scoped_and_server_owned(setup, monkeypatch):
    w = setup
    assert re.fullmatch(r'DAD-[1-9][0-9]{3}', w['driver']['number'])
    assert re.fullmatch(r'DAS-[1-9][0-9]{3}', w['shipper']['number'])
    assert w['vehicle']['number'] == 'DAV-TEST VAN'
    order = new_order(w)
    assert re.fullmatch(r'DAO-[1-9][0-9]{3}', order['number'])
    data = {**w['driver_body'], 'phone':'6045550199', 'name': 'Second Driver', 'email': 'second-driver@example.com', 'vehicle_id': None}
    second = check(post(w['client'], BASE + '/drivers', data), 201)
    assert re.fullmatch(r'DAD-[1-9][0-9]{3}', second['number'])
    assert second['number'] != w['driver']['number']
    assert check(w['client'].get(BASE + f'/drivers/{second["id"]}'))['number'] == second['number']
    from app.operations.identifiers import unused_number
    monkeypatch.setattr('app.operations.identifiers.secrets.randbelow', lambda count: 0)
    assert unused_number('DAD-', {'DAD-1000'}) != 'DAD-1000'
    assert unused_number('DAD-', {f'DAD-{n}' for n in range(1000, 10000)}) == 'DAD-10000'
