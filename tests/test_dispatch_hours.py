"""Fixed 06:00–19:00 pickup and AUTO dispatch hours, every day: company work hours, weekends and holidays never refuse a booking
or pause dispatch (weekend and holiday work is charged instead); dispatchers may book outside the hours."""
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo
from fastapi.testclient import TestClient
from app.main import app
from app.dispatch import service
from conftest import HEADERS, login, post
from test_manual_operations import BASE, check, booking, setup
from test_dispatch_agent import mode
from timed_service import timed_service

ZONE = ZoneInfo('America/Vancouver')
HOURS = [{'day': d, 'open': d not in {'SAT', 'SUN'}, 'start': '08:00', 'end': '17:00'} for d in ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')]


def next_monday(hour):
    today = datetime.now(ZONE).date()
    day = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
    return datetime(day.year, day.month, day.day, hour, tzinfo=ZONE)


def calendar(client, holidays=()):
    saved = check(client.get(BASE + '/settings'))
    return check(client.put(BASE + '/settings', json={'version': saved['version'], 'data': saved['data'] | {'work_hours': HOURS, 'holidays': list(holidays)}},
        headers={'Idempotency-Key': str(uuid4())}))


def test_shippers_book_any_day_from_six_to_seven_and_dispatchers_may_override(setup):
    w = setup; timed = timed_service(w)
    holiday = next_monday(10) + timedelta(days=1)
    calendar(w['client'], [{'date': holiday.date().isoformat(), 'name': 'Company Day'}])
    with TestClient(app, headers=HEADERS) as portal:
        login(portal, 'customer', 'acme', w['shipper']['email'], w['shipper']['initial_password'])
        body = booking(w['shipper']['id'], timed, w['type_id'])
        # Company work hours (08:00–17:00 weekdays) no longer apply: 06:00–19:00 does, every day.
        assert check(post(portal, BASE + '/orders', body | {'scheduled_at': next_monday(6).isoformat()}), 201)['status'] == 'NEW'
        early = post(portal, BASE + '/orders', body | {'scheduled_at': next_monday(5).isoformat()})
        assert early.status_code == 422 and '6:00 AM–7:00 PM' in early.text
        # Holidays and weekends are bookable; the Holiday / Weekend Accessorial bills them.
        assert check(post(portal, BASE + '/orders', body | {'scheduled_at': holiday.isoformat()}), 201)['status'] == 'NEW'
        assert check(post(portal, BASE + '/orders', body | {'scheduled_at': (next_monday(10) - timedelta(days=1)).isoformat()}), 201)['status'] == 'NEW'
        order = check(post(portal, BASE + '/orders', body | {'scheduled_at': next_monday(9).isoformat()}), 201)
        moved = portal.put(BASE + f'/orders/{order["id"]}', json={'version': order['version'], 'booking': body | {'scheduled_at': next_monday(19).isoformat()}},
            headers={'Idempotency-Key': str(uuid4())})
        assert moved.status_code == 422
        # A Same-Day pickup time is a suggestion: any time fits.
        flexible = booking(w['shipper']['id'], w['service'], w['type_id'])
        assert check(post(portal, BASE + '/orders', flexible | {'scheduled_at': next_monday(5).isoformat()}), 201)['status'] == 'NEW'
    after_hours = booking(w['shipper']['id'], w['service'], w['type_id']) | {'scheduled_at': next_monday(19).isoformat()}
    assert check(post(w['client'], BASE + '/orders', after_hours), 201)['status'] == 'NEW'


def test_auto_dispatch_waits_for_six_then_assigns_every_order(setup, monkeypatch):
    w = setup
    calendar(w['client'], [{'date': next_monday(9).date().isoformat(), 'name': 'Company Day'}])
    mode(w['client'], 'AUTO')
    held = check(post(w['client'], BASE + '/orders', booking(w['shipper']['id'], w['service'], w['type_id']) | {'scheduled_at': next_monday(20).isoformat()}), 201)
    open_order = check(post(w['client'], BASE + '/orders', booking(w['shipper']['id'], w['service'], w['type_id']) | {'scheduled_at': next_monday(9).isoformat()}), 201)
    organization_id = service.auto_companies()[0]
    # Before 06:00 AUTO assigns nothing and the waiting Orders raise no Needs Attention row.
    monkeypatch.setattr(service, 'now', lambda: next_monday(5))
    assert service.due(organization_id) == []
    assert not any(item['order_id'] == held['id'] for item in check(w['client'].get(BASE + '/monitor'))['needs_attention'])
    # From 06:00 every waiting Order is assigned, on a company holiday and before the company's own 08:00 opening.
    monkeypatch.setattr(service, 'now', lambda: next_monday(6))
    assert {held['id'], open_order['id']} <= {str(i) for i in service.due(organization_id)}
    monkeypatch.setattr(service, 'now', lambda: next_monday(19))
    assert service.due(organization_id) == []
