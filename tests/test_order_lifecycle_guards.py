"""Database regressions for closed-order mutations and partial route completion."""
from test_manual_operations import setup, new_order, assign, booking, check, BASE
from conftest import post
from uuid import uuid4


def test_partial_route_completion_cannot_be_released_or_reassigned(setup):
    w = setup
    one, two = new_order(w), new_order(w)
    route = assign(w, one)
    route = assign(w, two, route)
    current = check(w['client'].get(BASE + f'/orders/{one["id"]}'))
    completed = check(post(w['client'], BASE + f'/orders/{one["id"]}/complete', {'version': current['version']}))
    assert completed['status'] == 'COMPLETED'
    # Compare persisted snapshots; a write response and a database read may use different UTC offsets.
    completed = check(w['client'].get(BASE + f'/orders/{one["id"]}'))
    before_route = next(row for row in check(w['client'].get(BASE + '/routes')) if row['id'] == route['id'])
    before_other = check(w['client'].get(BASE + f'/orders/{two["id"]}'))
    assert before_route['status'] == 'PLANNED'
    assert any(stop['status'] == 'COMPLETED' for stop in before_route['stops'])
    released = post(w['client'], BASE + f'/routes/{route["id"]}/release', {
        'version': before_route['version'], 'generation': before_route['generation']})
    assert released.status_code == 409, released.text
    assert check(w['client'].get(BASE + f'/orders/{one["id"]}')) == completed
    assert check(w['client'].get(BASE + f'/orders/{two["id"]}')) == before_other
    assert next(row for row in check(w['client'].get(BASE + '/routes')) if row['id'] == route['id']) == before_route
    assigned = post(w['client'], BASE + f'/orders/{one["id"]}/assign', {
        'version': completed['version'], 'driver_id': w['driver']['id'], 'vehicle_id': w['vehicle']['id'],
        'planned_at': completed['scheduled_at']})
    assert assigned.status_code == 409, assigned.text
    # Replacing the visited stops would orphan the Route visit; revising them in place keeps it.
    replaced = edit(w, completed, booking(w['shipper']['id'], w['service'], w['type_id']))
    assert replaced.status_code == 409, replaced.text
    facts = completed['facts']
    facts['stops'][0]['instructions'] = 'Use the loading dock'
    revised = check(edit(w, completed, facts))
    assert revised['status'] == 'COMPLETED'
    assert [stop['id'] for stop in revised['facts']['stops']] == [stop['id'] for stop in completed['facts']['stops']]
    after_route = next(row for row in check(w['client'].get(BASE + '/routes')) if row['id'] == route['id'])
    assert [stop['status'] for stop in after_route['stops']] == [stop['status'] for stop in before_route['stops']]


def edit(w, order, facts):
    return w['client'].put(BASE + f'/orders/{order["id"]}', headers={'Idempotency-Key': str(uuid4())}, json={
        'version': order['version'], 'booking': facts})


def test_assigned_order_edit_keeps_stop_identities_and_planned_route(setup):
    w = setup
    order = new_order(w)
    route = assign(w, order)
    current = check(w['client'].get(BASE + f'/orders/{order["id"]}'))
    facts = current['facts']
    facts['stops'][1]['instructions'] = 'Call on arrival'
    revised = check(edit(w, current, facts))
    assert revised['status'] == 'ASSIGNED'
    assert revised['facts']['stops'][1]['instructions'] == 'Call on arrival'
    planned = next(row for row in check(w['client'].get(BASE + '/routes')) if row['id'] == route['id'])
    assert sorted(stop['stop_id'] for stop in planned['stops']) == sorted(stop['id'] for stop in facts['stops'])
    # The rebuilt visits are a new Route version, so drivers and dispatch reload its stops and road line.
    assert planned['version'] == route['version'] + 1
    stale = post(w['client'], BASE + f'/routes/{route["id"]}/release', {
        'version': route['version'], 'generation': route['generation']})
    assert stale.status_code == 409, stale.text


def test_cancelled_order_cannot_be_assigned_or_completed(setup):
    w = setup
    order = new_order(w)
    cancelled = check(post(w['client'], BASE + f'/orders/{order["id"]}/cancel', {'version': order['version']}))
    assert cancelled['status'] == 'CANCELLED'
    assigned = post(w['client'], BASE + f'/orders/{order["id"]}/assign', {
        'version': cancelled['version'], 'driver_id': w['driver']['id'], 'vehicle_id': w['vehicle']['id'],
        'planned_at': cancelled['scheduled_at']})
    assert assigned.status_code == 409, assigned.text
    completed = post(w['client'], BASE + f'/orders/{order["id"]}/complete', {'version': cancelled['version']})
    assert completed.status_code == 409, completed.text
    assert check(w['client'].get(BASE + f'/orders/{order["id"]}')) == cancelled


def test_locked_planned_route_release_preserves_order_and_stops(setup):
    from conftest import owner_engine
    from sqlalchemy import text
    w = setup
    order = new_order(w)
    route = assign(w, order)
    with owner_engine.begin() as db:
        db.execute(text('UPDATE routes SET locked=true WHERE id=:id'), {'id': route['id']})
    before = check(w['client'].get(BASE + f'/orders/{order["id"]}'))
    before_route = next(row for row in check(w['client'].get(BASE + '/routes')) if row['id'] == route['id'])
    response = post(w['client'], BASE + f'/routes/{route["id"]}/release', {
        'version': route['version'], 'generation': route['generation']})
    assert response.status_code == 409, response.text
    assert check(w['client'].get(BASE + f'/orders/{order["id"]}')) == before
    assert next(row for row in check(w['client'].get(BASE + '/routes')) if row['id'] == route['id']) == before_route


def test_unlocked_planned_route_release_still_unassigns_order(setup):
    w = setup
    order = new_order(w)
    route = assign(w, order)
    released = check(post(w['client'], BASE + f'/routes/{route["id"]}/release', {
        'version': route['version'], 'generation': route['generation']}))
    assert released['status'] == 'CANCELLED'
    current = check(w['client'].get(BASE + f'/orders/{order["id"]}'))
    assert current['status'] == 'NEW' and current['route_id'] is None


def test_archived_order_leaves_the_list_and_keeps_its_history(setup):
    w = setup
    cancelled, unassigned, assigned = new_order(w), new_order(w), new_order(w)
    cancelled = check(post(w['client'], BASE + f'/orders/{cancelled["id"]}/cancel', {'version': cancelled['version']}))
    archived = check(post(w['client'], BASE + f'/orders/{cancelled["id"]}/archive', {'version': cancelled['version']}))
    assert archived['status'] == 'CANCELLED' and archived['archived_at']
    # An unassigned order is cancelled and archived in one step.
    removed = check(post(w['client'], BASE + f'/orders/{unassigned["id"]}/archive', {'version': unassigned['version']}))
    assert removed['status'] == 'CANCELLED' and removed['archived_at']
    assign(w, assigned)
    current = check(w['client'].get(BASE + f'/orders/{assigned["id"]}'))
    refused = post(w['client'], BASE + f'/orders/{assigned["id"]}/archive', {'version': current['version']})
    assert refused.status_code == 409, refused.text
    again = post(w['client'], BASE + f'/orders/{cancelled["id"]}/archive', {'version': archived['version']})
    assert again.status_code == 409, again.text
    listed = {row['id'] for row in check(w['client'].get(BASE + '/orders'))}
    assert listed == {assigned['id']}
    assert check(w['client'].get(BASE + f'/orders/{cancelled["id"]}'))['archived_at']


def test_archived_order_can_be_listed_and_restored(setup):
    w = setup
    order = new_order(w)
    archived = check(post(w['client'], BASE + f'/orders/{order["id"]}/archive', {'version': order['version']}))
    assert [row['id'] for row in check(w['client'].get(BASE + '/orders?archived=true'))] == [order['id']]
    restored = check(post(w['client'], BASE + f'/orders/{order["id"]}/restore', {'version': archived['version']}))
    assert restored['status'] == 'CANCELLED' and restored['archived_at'] is None
    assert [row['id'] for row in check(w['client'].get(BASE + '/orders'))] == [order['id']]
    assert check(w['client'].get(BASE + '/orders?archived=true')) == []
    again = post(w['client'], BASE + f'/orders/{order["id"]}/restore', {'version': restored['version']})
    assert again.status_code == 409, again.text


def route_of(w, route):
    return next(row for row in check(w['client'].get(BASE + '/routes')) if row['id'] == route['id'])


def test_dispatcher_cancels_assigned_order_and_its_planned_route_closes(setup):
    w = setup
    order = new_order(w)
    route = assign(w, order)
    current = check(w['client'].get(BASE + f'/orders/{order["id"]}'))
    cancelled = check(post(w['client'], BASE + f'/orders/{order["id"]}/cancel', {'version': current['version']}))
    assert cancelled['status'] == 'CANCELLED' and cancelled['route_id'] is None
    closed = route_of(w, route)
    assert closed['status'] == 'CANCELLED' and closed['stops'] == [] and closed['generation'] == route['generation'] + 1
    again = post(w['client'], BASE + f'/orders/{order["id"]}/cancel', {'version': cancelled['version']})
    assert again.status_code == 409, again.text


def test_cancelling_one_order_keeps_the_rest_of_its_route_in_sequence(setup):
    w = setup
    one, two = new_order(w), new_order(w)
    route = assign(w, one)
    route = assign(w, two, route)
    two_stops = {stop['id'] for stop in two['facts']['stops']}
    kept = [visit['id'] for visit in route_of(w, route)['stops'] if visit['stop_id'] not in two_stops]
    current = check(w['client'].get(BASE + f'/orders/{two["id"]}'))
    check(post(w['client'], BASE + f'/orders/{two["id"]}/cancel', {'version': current['version']}))
    after = route_of(w, route)
    assert after['status'] == 'PLANNED'
    assert [visit['id'] for visit in after['stops']] == kept
    assert [visit['position'] for visit in after['stops']] == list(range(len(kept)))
    assert check(w['client'].get(BASE + f'/orders/{one["id"]}'))['status'] == 'ASSIGNED'


def test_dispatcher_cancels_in_progress_order_and_driver_reviews_the_route(setup):
    from datetime import datetime, timezone
    w, mobile = setup, setup['mobile']
    one, two = new_order(w), new_order(w)
    route = assign(w, one)
    route = assign(w, two, route)
    route = check(post(mobile, BASE + f'/driver/routes/{route["id"]}/start', {
        'version': route['version'], 'generation': route['generation'], 'supports_live_updates': True}))
    visit = route['stops'][0]
    now = lambda: datetime.now(timezone.utc).isoformat()
    route = check(post(mobile, BASE + f'/driver/routes/{route["id"]}/stops/{visit["id"]}/arrive', {
        'version': route['version'], 'generation': route['generation'], 'captured_at': now()}))
    route = check(post(mobile, BASE + f'/driver/routes/{route["id"]}/stops/{visit["id"]}/complete', {
        'version': route['version'], 'generation': route['generation'], 'captured_at': now(),
        'quantities': {item['id']: item['quantity'] for item in route['items'] if item['pickup_id'] == visit['stop_id']}}))
    # Cancel the Order the driver has already picked up; its visits leave the live Route.
    picked = next(o for o in (one, two) if visit['stop_id'] in {stop['id'] for stop in o['facts']['stops']})
    other = two if picked is one else one
    current = check(w['client'].get(BASE + f'/orders/{picked["id"]}'))
    assert current['status'] == 'IN_PROGRESS'
    cancelled = check(post(w['client'], BASE + f'/orders/{picked["id"]}/cancel', {'version': current['version']}))
    assert cancelled['status'] == 'CANCELLED' and cancelled['route_id'] is None
    stale = post(mobile, BASE + f'/driver/routes/{route["id"]}/acknowledge', {'version': route['version'], 'generation': route['generation']})
    assert stale.status_code == 409, stale.text
    live = route_of(w, route)
    other_stops = {stop['id'] for stop in other['facts']['stops']}
    assert live['status'] == 'IN_PROGRESS' and {v['stop_id'] for v in live['stops']} == other_stops
    blocked = post(mobile, BASE + f'/driver/routes/{route["id"]}/stops/{live["stops"][0]["id"]}/arrive', {
        'version': live['version'], 'generation': live['generation'], 'captured_at': now()})
    assert blocked.status_code == 409 and 'Review' in blocked.text
    check(post(mobile, BASE + f'/driver/routes/{route["id"]}/acknowledge', {'version': live['version'], 'generation': live['generation']}))
    notes = check(mobile.get(BASE + '/driver/notifications'))
    assert any(note['title'] == 'Order cancelled' for note in (notes['items'] if isinstance(notes, dict) else notes))
    # Cancelling the last open Order closes the Route.
    current = check(w['client'].get(BASE + f'/orders/{other["id"]}'))
    check(post(w['client'], BASE + f'/orders/{other["id"]}/cancel', {'version': current['version']}))
    assert route_of(w, route)['status'] == 'CANCELLED'


def test_shipper_cannot_cancel_an_assigned_order(setup):
    from fastapi.testclient import TestClient
    from app.main import app
    from conftest import HEADERS, login
    w = setup
    order = new_order(w)
    assign(w, order)
    current = check(w['client'].get(BASE + f'/orders/{order["id"]}'))
    with TestClient(app, headers=HEADERS) as portal:
        login(portal, 'customer', 'acme', w['shipper']['email'], w['shipper']['initial_password'])
        refused = post(portal, BASE + f'/orders/{order["id"]}/cancel', {'version': current['version']})
    assert refused.status_code == 409, refused.text
    assert check(w['client'].get(BASE + f'/orders/{order["id"]}'))['status'] == 'ASSIGNED'


def test_cancelled_order_cannot_be_edited(setup):
    w = setup
    order = new_order(w)
    cancelled = check(post(w['client'], BASE + f'/orders/{order["id"]}/cancel', {'version': order['version']}))
    refused = w['client'].put(BASE + f'/orders/{order["id"]}', json={'version': cancelled['version'], 'booking': cancelled['facts']}, headers={'Idempotency-Key': str(uuid4())})
    assert refused.status_code == 409 and 'Rebook it as a new order' in refused.text, refused.text
    assert check(w['client'].get(BASE + f'/orders/{order["id"]}'))['version'] == cancelled['version']
