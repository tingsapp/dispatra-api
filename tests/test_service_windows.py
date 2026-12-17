"""Service time windows set delivery deadlines on every save; a Direct order shares its driver and truck."""
from datetime import datetime, timedelta, timezone
from test_manual_operations import setup, new_order, assign, booking, check, BASE
from test_order_lifecycle_guards import edit
from conftest import post


def service(w, code):
    return next(row for row in check(w['client'].get(BASE + '/catalog')) if row['kind'] == 'SERVICE' and row['code'] == code)


def deadline(order):
    return datetime.fromisoformat(next(s for s in order['facts']['stops'] if s['kind'] == 'DROPOFF')['window_end'])


def test_windowed_service_sets_the_delivery_deadline_from_the_pickup_on_create_and_edit(setup):
    w = setup
    priority = service(w, 'PRIORITY_2H')
    assert priority['data']['window_hours'] == 2 and service(w, 'SAME_DAY')['data']['window_hours'] is None
    ready = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(microsecond=0)
    body = booking(w['shipper']['id'], priority['id'], w['type_id'])
    body['stops'][0]['window_start'] = ready.isoformat()
    body['stops'][1]['window_end'] = (ready + timedelta(hours=9)).isoformat()
    order = check(post(w['client'], BASE + '/orders', body), 201)
    assert deadline(order) == ready + timedelta(hours=2)
    body['stops'][0]['window_start'] = (ready + timedelta(hours=1)).isoformat()
    order = check(edit(w, order, body))
    assert deadline(order) == ready + timedelta(hours=3)
    # Same-Day sets its suggested delivery to 17:00 on the pickup date (23:59 after a later pickup), whatever was sent.
    from zoneinfo import ZoneInfo
    zone = ZoneInfo('America/Vancouver')
    plain = new_order(w)
    suggested = deadline(plain).astimezone(zone)
    assert suggested.date() == datetime.fromisoformat(plain['scheduled_at']).astimezone(zone).date()
    assert (suggested.hour, suggested.minute) in ((17, 0), (23, 59))


def test_a_direct_order_shares_its_driver_and_truck(setup):
    w = setup
    direct = service(w, 'DIRECT')['id']
    held = new_order(w, service_id=direct)
    route = assign(w, held)
    other = new_order(w)
    route = assign(w, other, route)
    # Both Orders are on one Route and the Direct Order is on time.
    planned = {v['stop_id'] for v in route['plan']['stops']}
    assert {s['id'] for o in (held, other) for s in o['facts']['stops']} <= planned
    mine = {s['id'] for s in held['facts']['stops']}
    assert not any(v.get('late_minutes') for v in route['plan']['stops'] if v['stop_id'] in mine)
