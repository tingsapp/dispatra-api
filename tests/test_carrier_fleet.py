"""Freight: a carrier (Shipper account) owns its drivers and trucks; other carriers and the desk-only rows stay apart."""
from uuid import uuid4
from fastapi.testclient import TestClient
from app.main import app
from conftest import HEADERS, login, post
from test_manual_operations import setup, BASE, check, address


def test_carrier_adds_and_lists_only_its_own_drivers_and_trucks(setup):
    w = setup
    other = check(post(w['client'], BASE + '/shippers', {**w['shipper_body'], 'name': 'Other Carrier', 'email': 'other-carrier@example.com'}), 201)
    with TestClient(app, headers=HEADERS) as carrier:
        login(carrier, 'customer', 'acme', w['shipper']['email'], w['shipper']['initial_password'])
        assert check(carrier.get(BASE + '/shipper/drivers')) == []  # the desk's own driver is not this carrier's
        truck = check(post(carrier, BASE + '/shipper/vehicles', dict(name='C1', unit_number='C1', parking_address=address(), type_id=w['type_id'],
            plate='CARR01', province='BC', payload_kg=900, length_cm=300, width_cm=180, height_cm=180)), 201)
        assert truck['carrier_id'] == w['shipper']['id']
        # A carrier cannot hand its driver to another carrier or bind the desk's truck.
        driver = dict(name='Carrier Driver', email=f'carrier-{uuid4().hex[:6]}@example.com', phone='6045550123', address=address(), carrier_id=other['id'])
        assert post(carrier, BASE + '/shipper/drivers', {**driver, 'vehicle_id': w['vehicle']['id']}).status_code == 422
        created = check(post(carrier, BASE + '/shipper/drivers', {**driver, 'vehicle_id': truck['id']}), 201)
        assert created['carrier_id'] == w['shipper']['id'] and created['initial_password']
        assert [row['id'] for row in check(carrier.get(BASE + '/shipper/drivers'))] == [created['id']]
        assert [row['id'] for row in check(carrier.get(BASE + '/shipper/vehicles'))] == [truck['id']]
        # The desk's driver cannot be edited through the carrier route.
        desk = w['driver']
        assert carrier.put(BASE + f'/shipper/drivers/{desk["id"]}', json={'version': desk['version'], 'data': {**driver, 'carrier_id': None}},
            headers={'Idempotency-Key': str(uuid4())}).status_code == 404
    # The desk sees the owner on every row.
    owners = {row['id']: row['carrier_id'] for row in check(w['client'].get(BASE + '/drivers'))}
    assert owners[created['id']] == w['shipper']['id'] and owners[w['driver']['id']] is None
