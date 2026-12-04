"""On-the-way dispatch through HTTP: a driver whose planned route heads the Order's way is suggested first; one heading the
opposite way is suggested after an idle driver, and stays available."""
from uuid import uuid4
from test_manual_operations import BASE, check, address, booking, assign, setup
from test_dispatch_agent import fleet, suggest
from conftest import post


def order(w, pickup_lat, drop_lat):
    body = booking(w['shipper']['id'], w['service'], w['type_id'])
    body['stops'][0]['address'], body['stops'][1]['address'] = address(lat=pickup_lat), address(lat=drop_lat)
    return check(post(w['client'], BASE + '/orders', body), 201)


def on_duty(w, driver):
    body = {k: driver[k] for k in ('name', 'email', 'phone', 'address', 'vehicle_id')}
    check(w['client'].put(BASE + f'/drivers/{driver["id"]}', json={'version': driver['version'], 'data': body, 'duty_status': 'ON_DUTY',
        'expected_on_duty': False}, headers={'Idempotency-Key': str(uuid4())}))


def test_route_heading_the_orders_way_is_suggested_first_and_the_opposite_way_last(fleet):
    w = fleet
    on_duty(w, w['omar'])
    # Dana's planned route runs north from the depot (49.26) to 49.38; Omar is parked at the depot with no route.
    assign(w, order(w, 49.26, 49.38))
    north = check(suggest(w['client'], order(w, 49.27, 49.37)))
    dana = next(c for c in north['candidates'] if c['driver_id'] == w['driver']['id'])
    assert north['candidates'][0]['driver_id'] == w['driver']['id']
    assert dana['metrics']['heading_match'] == 'SAME' and dana['metrics']['on_the_way'] and dana['metrics']['dropoff_near']
    assert 'On the way: same direction, pickup and drop-off near the route' in dana['facts']
    omar = next(c for c in north['candidates'] if c['driver_id'] == w['omar']['id'])
    assert omar['metrics']['heading_match'] is None and 'No travel direction yet (parked, no route)' in omar['facts']

    south = check(suggest(w['client'], order(w, 49.26, 49.14)))
    assert [c['driver_id'] for c in south['candidates']] == [w['omar']['id'], w['driver']['id']]
    dana = south['candidates'][1]
    assert dana['metrics']['heading_match'] == 'OPPOSITE' and not dana['metrics']['on_the_way']
    assert 'Heading the opposite way; ranked after drivers going this way' in dana['facts']
