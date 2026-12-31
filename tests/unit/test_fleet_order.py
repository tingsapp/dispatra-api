"""Fleet plan order: loads keep their deadline order; pricing zones no longer reorder them (retired 2026-12-31)."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from app.dispatch import fleet
AT = datetime(2030, 1, 2, 16, tzinfo=timezone.utc)


def order(number, pickup, dropoff):
    place = lambda postal: {'postal_code': postal, 'latitude': 49.2, 'longitude': -123.1}
    return SimpleNamespace(id=number, number=number, scheduled_at=AT, pricing={'context': {'card': None}},
        facts={'stops': [{'kind': 'PICKUP', 'address': place(pickup)}, {'kind': 'DROPOFF', 'address': place(dropoff)}]})


def test_loads_keep_their_order():
    first, second = order('first', 'V6A 1E9', 'V6X 4J7'), order('second', 'V6X 4J7', 'V6A 1E9')
    db = SimpleNamespace(scalars=lambda _: [SimpleNamespace(id='t1', data={'parking_address': {'postal_code': 'V6X 4J7'}})])
    planned = []
    def evaluate(_db, _actor, row, allocations=None, **_):
        if allocations is not None: planned.append(row.number)
        return [{'driver_id': 'd1', 'vehicle_id': 't1'}], []
    with patch.object(fleet, 'evaluate', evaluate), patch.object(fleet, 'blocker', lambda _: None), \
         patch.object(fleet, 'delivery_zone', lambda row: {'first': 'A', 'second': 'B'}[row.number]):
        fleet.plan(db, SimpleNamespace(organization_id='org'), [first, second])
    assert planned == ['first', 'second']
