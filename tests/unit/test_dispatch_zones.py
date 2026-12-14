"""Dispatch zones, all day and for every pricing method: a return load home, then both the pickup and drop-off zones, then
one, then neither; drivers who arrive on time always come before late ones."""
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
from app.dispatch import service
from app.dispatch.geography import zone_card, zone_fit, zone_id
from app.dispatch.policy import ordered, prefer_proposal
from app.operations.calendar import day_bounds, dispatch_window, next_dispatch_start, outside_dispatch_hours
from app.operations.schemas import RateData, SettingsData

VANCOUVER = ZoneInfo('America/Vancouver')
CONFIG = SettingsData()
NOW = datetime(2030, 1, 2, 10, tzinfo=VANCOUVER)
ZONES = RateData(name='Zones', method='ZONE', zones=[{'id': 'n', 'name': 'North', 'postal_codes': ['V7L']},
    {'id': 's', 'name': 'South', 'postal_codes': ['V5X']}, {'id': 'sea', 'name': 'Seattle', 'postal_codes': ['981']}, {'id': 'dt', 'name': 'Downtown Seattle', 'postal_codes': ['98101']}],
    weight_bands=[{'from_kg': 0, 'to_kg': 99, 'prices': {'n': 20, 's': 20, 'sea': 25, 'dt': 30}}])
FIXED = RateData(name='Flat', method='FIXED').model_dump(mode='json')
RICHMOND = RateData(name='Metro', method='ZONE', zones=[{'id': 'r', 'name': 'Richmond', 'postal_codes': ['V6X']},
    {'id': 'v', 'name': 'Vancouver', 'postal_codes': ['V6A']}, {'id': 'su', 'name': 'Surrey', 'postal_codes': ['V3R']}],
    weight_bands=[{'from_kg': 0, 'to_kg': 99, 'prices': {'r': 20, 'v': 20, 'su': 20}}])


def local(day, hour, minute=0):
    return datetime(2030, 1, day, hour, minute, tzinfo=VANCOUVER)


def place(postal): return {'postal_code': postal, 'latitude': 49.3, 'longitude': -123.1}


def order(pickup='V7L 1A1', dropoff='V5X 2B2', card=ZONES.model_dump(mode='json')):
    return SimpleNamespace(pricing={'context': {'card': card}},
        facts={'stops': [{'kind': 'PICKUP', 'address': place(pickup)}, {'kind': 'DROPOFF', 'address': place(dropoff)}]})


def drop(postal): return {'kind': 'DROPOFF', 'address': place(postal)}


def candidate(identity, extra, score, orders=0, fit=None, late=0):
    return dict(driver_id=identity, driver_number=identity, score=score, facts=['feasible'],
                metrics=dict(extra_minutes=extra, route_orders=orders, zone_fit=fit, late_minutes=late))


def test_auto_dispatch_runs_six_to_seven_every_day_in_company_time():
    assert dispatch_window(CONFIG, NOW) == (local(2, 6), local(2, 19))
    assert day_bounds(CONFIG, NOW) == (local(2, 0), local(3, 0))
    assert outside_dispatch_hours(CONFIG, local(2, 6)) is None and outside_dispatch_hours(CONFIG, local(2, 18, 59)) is None
    assert outside_dispatch_hours(CONFIG, local(2, 5, 59)) and outside_dispatch_hours(CONFIG, local(2, 19))
    # Company work hours, weekends and holidays never pause it: 2030-01-05 is a Saturday, 2030-01-01 a holiday here.
    closed = SettingsData(work_hours=[{'day': d, 'open': False, 'start': '08:00', 'end': '17:00'} for d in ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')],
        holidays=[{'date': '2030-01-01', 'name': 'New Year'}])
    assert outside_dispatch_hours(closed, local(5, 10)) is None and outside_dispatch_hours(closed, local(1, 10)) is None
    assert next_dispatch_start(CONFIG, local(2, 5)) == local(2, 6) and next_dispatch_start(CONFIG, local(2, 20)) == local(3, 6)


def test_every_pricing_method_is_dispatched_by_the_company_zones():
    assert zone_card(order(card=FIXED), ZONES) is ZONES
    assert zone_card(order(card=None), ZONES) is ZONES
    assert zone_card(order(), None).name == 'Zones'
    # Postal codes added to the company's zones count for an Order priced before (DTO-4232: V3T added to Surrey).
    assert zone_card(order(), RICHMOND) is RICHMOND
    assert zone_card(order(card=FIXED), None) is None


def test_zone_lookup_uses_the_most_specific_prefix():
    assert zone_id(ZONES, {'postal_code': '98101-1234'}) == 'dt' and zone_id(ZONES, {'postal_code': '98109'}) == 'sea'
    assert zone_id(ZONES, {'postal_code': 'v7l 3b3'}) == 'n'
    assert zone_id(ZONES, None) is None and zone_id(ZONES, {}) is None and zone_id(None, place('V7L 1A1')) is None


@pytest.mark.parametrize('parking,position,route,expected', [
    ('V5X 1A1', None, [drop('V7L 2B2')], 'RETURN_LOAD'),     # delivers in the pickup zone, the order goes home
    ('V7L 1A1', None, [drop('V5X 9Z9')], 'BOTH'),            # parks in the pickup zone, its Route delivers in the drop-off zone
    ('V6A 1E9', 'V7L 3C3', [drop('V5X 1B1')], 'BOTH'),       # driver stands in the pickup zone, Route reaches the drop-off zone
    ('V6A 1E9', None, [drop('V5X 1B1')], 'ONE'),             # same drop-off zone, pickup elsewhere
    ('V7L 1A1', None, [], 'ONE'),                            # free, parks in the pickup zone only
    ('V5X 1A1', None, [], 'ONE'),                            # free, only the drop-off zone: parking alone is not a return load
    ('V7L 1A1', None, [drop('98101')], 'NONE'),              # its Route delivers elsewhere: a free driver comes first
    ('V6A 1E9', None, [drop('98101')], 'NONE'),
])
def test_driver_zones_count_pickup_and_drop_off(parking, position, route, expected):
    fit, pickup, drops = zone_fit(ZONES, order(), place(parking), place(position) if position else None, route)
    assert (fit, pickup, drops) == (expected, 'North', ['South'])


def test_a_route_never_collects_every_zone():
    # The picture: both trucks park in Richmond. A Route already going to Surrey must not take a Vancouver order from a free driver.
    richmond_to_vancouver = order('V6X 4J7', 'V6A 1E9', RICHMOND.model_dump(mode='json'))
    surrey_route = [{'kind': 'PICKUP', 'address': place('V6X 4J7')}, drop('V3R 5X9')]
    assert zone_fit(RICHMOND, richmond_to_vancouver, place('V6X 1A1'), None, surrey_route)[0] == 'NONE'
    assert zone_fit(RICHMOND, richmond_to_vancouver, place('V6X 1A1'), None, [])[0] == 'ONE'
    vancouver_route = [{'kind': 'PICKUP', 'address': place('V6X 4J7')}, drop('V6A 2B2')]
    assert zone_fit(RICHMOND, richmond_to_vancouver, place('V6X 1A1'), None, vancouver_route)[0] == 'BOTH'
    assert zone_fit(RICHMOND, order('V6A 3C3', 'V6X 2B2', RICHMOND.model_dump(mode='json')), place('V6X 1A1'), None, vancouver_route)[0] == 'RETURN_LOAD'


def test_an_order_without_a_zone_has_no_fit():
    assert zone_fit(ZONES, order('V6A 1E9', 'V6B 1A1'), place('V7L 1A1'), None, []) == (None, None, [])
    assert zone_fit(None, order(), place('V7L 1A1'), None, []) == (None, None, [])


def test_zone_fit_ranks_return_load_then_both_then_one_then_none_however_far():
    home, both, one, other = (candidate('home', 50, 60, fit='RETURN_LOAD'), candidate('both', 30, 40, fit='BOTH'),
        candidate('one', 10, 15, fit='ONE'), candidate('other', 2, 4, fit='NONE'))
    assert [c['driver_id'] for c in ordered([other, one, both, home])] == ['home', 'both', 'one', 'other']


def test_on_time_beats_any_zone_and_late_drivers_go_least_late_first():
    late_home = candidate('late_home', 5, 5, fit='RETURN_LOAD', late=20)
    later = candidate('later', 1, 1, fit='BOTH', late=45)
    on_time = candidate('on_time', 60, 80, fit='NONE')
    assert [c['driver_id'] for c in ordered([later, late_home, on_time])] == ['on_time', 'late_home', 'later']
    # With nobody on time the order still goes to a driver.
    assert ordered([later, late_home])[0] is late_home


def test_consolidation_and_score_order_drivers_inside_one_zone_tier():
    idle = candidate('idle', 9, 10, fit='BOTH')
    merge = candidate('merge', 2, 25, orders=1, fit='BOTH')
    assert ordered([idle, merge])[0] is merge
    near, far = candidate('near', 3, 5, fit='ONE'), candidate('far', 30, 35, fit='ONE')
    assert [c['driver_id'] for c in ordered([far, near])] == ['near', 'far']


def test_no_zone_keeps_location_ranking():
    far, near = candidate('far', 55, 70), candidate('near', 3, 5)
    assert ordered([far, near])[0] is near


def test_fleet_proposal_and_ai_cannot_move_order_out_of_a_better_zone_tier(monkeypatch):
    inside, outside = candidate('inside', 40, 50, fit='BOTH'), candidate('outside', 2, 4, fit='NONE')
    assert prefer_proposal([inside, outside], 'outside')[0] is inside
    monkeypatch.setattr(service.rank, 'rank', lambda *args: ([outside, inside], 'outside first'))
    assert service.ranked({}, [inside, outside])[0][0] is inside
