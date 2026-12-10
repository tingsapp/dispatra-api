"""A service other than Same-Day and without a time window, so booked stop times stay deadlines (Same-Day times are only
suggestions); the shared `setup` fixture books Same-Day."""
from conftest import post
from test_manual_operations import BASE, check


def timed_service(w):
    rows = check(w['client'].get(BASE + '/catalog'))
    found = next((row['id'] for row in rows if row['kind'] == 'SERVICE' and row['code'] == 'SCHEDULED'), None)
    return found or check(post(w['client'], BASE + '/catalog', dict(kind='SERVICE', code='SCHEDULED', data=dict(name='Scheduled'))), 201)['id']
