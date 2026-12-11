"""Fleet plan order: Orders leaving a zone where a candidate truck parks are planned before return loads."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from app.dispatch import fleet
from app.operations.schemas import RateData

ZONES = RateData(name='Zones', method='ZONE', zones=[{'id': 'r', 'name': 'Richmond', 'postal_codes': ['V6X']},
    {'id': 'v', 'name': 'Vancouver', 'postal_codes': ['V6A']}], weight_bands=[{'from_kg': 0, 'to_kg': 99, 'prices': {'r': 20, 'v': 20}}])
AT = datetime(2030, 1, 2, 16, tzinfo=timezone.utc)


def order(number, pickup, dropoff):
    place = lambda postal: {'postal_code': postal, 'latitude': 49.2, 'longitude': -123.1}
    return SimpleNamespace(id=number, number=number, scheduled_at=AT, pricing={'context': {'card': None}},
        facts={'stops': [{'kind': 'PICKUP', 'address': place(pickup)}, {'kind': 'DROPOFF', 'address': place(dropoff)}]})


def test_outbound_orders_are_planned_before_return_loads():
    # The return load (Vancouver → Richmond) is listed first and would sort first by its delivery area.
    back, out1, out2 = order('back', 'V6A 1E9', 'V6X 4J7'), order('out1', 'V6X 4J7', 'V6A 1E9'), order('out2', 'V6X 4J7', 'V6A 2B2')
    trucks = [SimpleNamespace(id='t1', data={'parking_address': {'postal_code': 'V6X 4J7'}})]
    db = SimpleNamespace(scalars=lambda _: trucks)
    planned = []
    def evaluate(_db, _actor, row, allocations=None, **_):
        if allocations is not None: planned.append(row.number)
        return [{'driver_id': 'd1', 'vehicle_id': 't1'}], []
    with patch.object(fleet, 'evaluate', evaluate), patch.object(fleet, 'blocker', lambda _: None), \
         patch.object(fleet, 'company_zones', lambda *_: ZONES), patch.object(fleet, 'delivery_zone', lambda row: {'back': 'A', 'out1': 'B', 'out2': 'C'}[row.number]):
        fleet.plan(db, SimpleNamespace(organization_id='org'), [back, out1, out2])
    assert planned == ['out1', 'out2', 'back']


def test_without_zones_the_previous_order_stands():
    first, second = order('first', 'V6A 1E9', 'V6X 4J7'), order('second', 'V6X 4J7', 'V6A 1E9')
    db = SimpleNamespace(scalars=lambda _: [SimpleNamespace(id='t1', data={'parking_address': {'postal_code': 'V6X 4J7'}})])
    planned = []
    def evaluate(_db, _actor, row, allocations=None, **_):
        if allocations is not None: planned.append(row.number)
        return [{'driver_id': 'd1', 'vehicle_id': 't1'}], []
    with patch.object(fleet, 'evaluate', evaluate), patch.object(fleet, 'blocker', lambda _: None), \
         patch.object(fleet, 'company_zones', lambda *_: None), patch.object(fleet, 'delivery_zone', lambda row: {'first': 'A', 'second': 'B'}[row.number]):
        fleet.plan(db, SimpleNamespace(organization_id='org'), [first, second])
    assert planned == ['first', 'second']
