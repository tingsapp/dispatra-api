"""Freight: a load is booked at the rate agreed with the broker, and its rate con, BOL and POD are marked as they arrive."""
from conftest import post
from test_manual_operations import setup, BASE, check, new_order

BROKER = {'name': 'Northline Logistics', 'contact': 'Dana', 'phone': '905-555-0142'}


def test_freight_load_is_priced_at_the_agreed_rate_and_keeps_its_papers_through_edits(setup):
    w = setup
    order = new_order(w, broker=BROKER, imported_total='1620', external_reference='NL-55821')
    assert order['pricing']['method'] == 'IMPORTED' and order['pricing']['total'] == '1620.00'
    assert order['facts']['broker']['name'] == 'Northline Logistics' and order['facts']['papers'] == {'rate_con': None, 'bol': None, 'pod': None}
    # A second load reuses the same agreed-rate card instead of making another.
    again = new_order(w, broker=BROKER, imported_total='900', external_reference='NL-55822')
    assert again['pricing']['rate_card_id'] == order['pricing']['rate_card_id']

    marked = check(post(w['client'], BASE + f'/orders/{order["id"]}/papers', {'version': order['version'], 'paper': 'rate_con', 'received': True}))
    assert marked['facts']['papers']['rate_con'] and marked['version'] == order['version'] + 1
    # An edit sends papers it read earlier; the papers on the load win.
    body = {**marked['facts'], 'imported_total': '1700', 'papers': {'rate_con': None, 'bol': None, 'pod': None}}
    edited = check(w['client'].put(BASE + f'/orders/{order["id"]}', json={'version': marked['version'], 'booking': body}, headers={'Idempotency-Key': 'edit-1'}))
    assert edited['facts']['papers']['rate_con'] == marked['facts']['papers']['rate_con'] and edited['pricing']['total'] == '1700.00'
    cleared = check(post(w['client'], BASE + f'/orders/{order["id"]}/papers', {'version': edited['version'], 'paper': 'rate_con', 'received': False}))
    assert cleared['facts']['papers']['rate_con'] is None
    assert post(w['client'], BASE + f'/orders/{order["id"]}/papers', {'version': cleared['version'], 'paper': 'invoice', 'received': True}).status_code == 422


def test_local_delivery_orders_are_unchanged(setup):
    order = new_order(setup)
    assert order['facts']['broker'] is None and order['pricing']['method'] != 'IMPORTED'
