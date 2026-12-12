"""The Monitor's route line: one road path from the truck through every remaining visit in planned order."""
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from fastapi import HTTPException
from app.operations import driver_route_path

ROUTE = SimpleNamespace(id='r1', driver_id='d1', vehicle_id='v1', status='PLANNED')
STOPS = {'s1': {'latitude': 49.18, 'longitude': -123.13}, 's2': {'latitude': 49.23, 'longitude': -123.05}, 's3': {'latitude': 49.19, 'longitude': -122.80}}
VISITS = [SimpleNamespace(stop_id=key, status='PENDING') for key in ('s1', 's2', 's3')]


def records(_db, model, _actor, identity):
    if model is driver_route_path.Route: return ROUTE
    if model is driver_route_path.OrderStop: return SimpleNamespace(data={'address': STOPS[identity]})
    return SimpleNamespace(id=identity, data={})


def run(actor):
    calls = iter([VISITS, []])
    db = SimpleNamespace(scalars=lambda _: SimpleNamespace(all=lambda: next(calls)))
    captured = {}
    def road(addresses, _vehicle, **options):
        captured['addresses'] = addresses
        return {'points': [[a['latitude'], a['longitude']] for a in addresses]}
    with patch.object(driver_route_path, 'record', records), patch.object(driver_route_path.travel, 'dispatch_provider', lambda: 'openrouteservice'), \
         patch.object(driver_route_path.dispatch, 'route_map_origin', lambda *_: ({'latitude': 49.18, 'longitude': -123.14}, 'PARKING')), \
         patch.object(driver_route_path, 'vehicle_data', lambda *_: {}), patch.object(driver_route_path.openrouteservice, 'route', road):
        return driver_route_path.path(db, actor, 'r1'), captured


def test_dispatcher_gets_one_line_through_every_visit_in_order():
    result, captured = run(SimpleNamespace(role='DISPATCHER', driver_id=None, organization_id='org'))
    assert [(a['latitude'], a['longitude']) for a in captured['addresses']] == [(49.18, -123.14), (49.18, -123.13), (49.23, -123.05), (49.19, -122.80)]
    assert result['provider'] == 'OPENROUTESERVICE' and len(result['points']) == 4


def test_a_driver_still_sees_only_their_own_route():
    assert run(SimpleNamespace(role='DRIVER', driver_id='d1', organization_id='org'))[0]['points']
    with pytest.raises(HTTPException) as refused:
        run(SimpleNamespace(role='DRIVER', driver_id='d2', organization_id='org'))
    assert refused.value.status_code == 404
