"""Service time windows set delivery deadlines on every save; a Direct order holds its driver until it is delivered."""
from datetime import datetime, timedelta, timezone
from test_manual_operations import setup, new_order, assign, booking, check, finish, BASE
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


def test_direct_order_holds_its_driver_until_it_is_delivered(setup):
    w = setup
    direct = service(w, 'DIRECT')['id']
    held = new_order(w, service_id=direct)
    route = assign(w, held)
    other = new_order(w)
    body = dict(version=other['version'], driver_id=w['driver']['id'], vehicle_id=w['vehicle']['id'], planned_at=datetime.now(timezone.utc).isoformat(),
        route_id=route['id'], route_version=route['version'])
    refused = post(w['client'], BASE + f'/orders/{other["id"]}/assign', body)
    assert refused.status_code == 409 and f'order {held["number"]} needs Dana Driver’s whole vehicle' in refused.json()['error']['message']
    assert finish(w, route)['status'] == 'COMPLETED'
    route = assign(w, other)
    assert route['status'] == 'PLANNED'
    # A driver with another active order cannot take a Direct order either.
    direct_two = new_order(w, service_id=direct)
    body = dict(version=direct_two['version'], driver_id=w['driver']['id'], vehicle_id=w['vehicle']['id'], planned_at=datetime.now(timezone.utc).isoformat(),
        route_id=route['id'], route_version=route['version'])
    refused = post(w['client'], BASE + f'/orders/{direct_two["id"]}/assign', body)
    assert refused.status_code == 409 and f'order {direct_two["number"]} needs Dana Driver’s whole vehicle' in refused.json()['error']['message']
