"""Order agent: mailbox settings, email parsing, extraction mapping and Order creation on real PostgreSQL.

IMAP, OpenAI and geocoding are replaced by in-process fakes; no external calls are made.
"""
import os
from email.message import EmailMessage
from uuid import uuid4
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from conftest import login, company, post, owner_engine

os.environ['MAILBOX_ENCRYPTION_KEY'] = Fernet.generate_key().decode()
from app.intake import booking, extract, geocode, mailbox, service, worker  # noqa: E402

BASE = '/api/v1/companies/acme'
INTAKE = BASE + '/email-intake'
PASSWORD = 'mailbox-app-password'


def check(response, code=200):
    assert response.status_code == code, response.text
    return response.json()


def address(postal='V5Y 1V4', lat=49.26, lng=-123.11):
    return dict(text=f'123 Main Street, Vancouver, BC {postal}, Canada', city='Vancouver', province='BC', postal_code=postal, latitude=lat, longitude=lng)


def raw_email(sender='alice@example.com', verified=True, subject='Delivery tomorrow', body='Please pick up 2 boxes.', message_id=None):
    message = EmailMessage()
    if verified: message['Authentication-Results'] = f'mx.example.net; dkim=pass header.i=@{sender.split("@")[1]}; spf=pass; dmarc=pass header.from={sender.split("@")[1]}'
    message['From'] = f'Alice <{sender}>'
    message['To'] = 'orders@acme.test'
    message['Subject'] = subject
    message['Message-ID'] = message_id or f'<{uuid4()}@example.com>'
    message['Date'] = 'Mon, 05 Oct 2026 09:00:00 -0700'
    message.set_content(body)
    return message.as_bytes()


def facts(**changes):
    value = dict(is_order_request=True, summary='Two boxes from the warehouse to a customer.', service='SAME_DAY', vehicle_type=None,
        scheduled_at='2026-10-06T09:00:00-07:00', reference='PO-77',
        stops=[dict(kind='PICKUP', use_shipper_warehouse=True, address=None, contact_name=None, phone=None, instructions=None, window_start=None, window_end=None),
            dict(kind='DROPOFF', use_shipper_warehouse=False, address=dict(street='500 Granville Street', city='Vancouver', province='British Columbia', postal_code='v6c1w6'),
                contact_name='Bob', phone='6045550199', instructions='Front desk', window_start=None, window_end='2026-10-06T17:00:00-07:00')],
        items=[dict(pickup_index=0, delivery_index=1, quantity=2, weight_each=22, weight_unit='lb', length=12, width=10, height=8,
            dimension_unit='in', pallets_each=None, fragile=True, dangerous_goods=False, description='Boxes')])
    value.update(changes)
    return extract.Extraction.model_validate(value)


class Inbox:
    def __init__(self): self.messages, self.next_uid = [], 1

    def add(self, raw):
        self.messages.append(mailbox.Fetched(self.next_uid, raw))
        self.next_uid += 1

    def fetch(self, host, port, username, password, folder, uid_validity, last_uid, limit=25):
        assert password == PASSWORD
        if uid_validity != 7: return 7, self.next_uid - 1, []
        new = [m for m in self.messages if m.uid > last_uid][:limit]
        return 7, (new[-1].uid if new else last_uid), new


@pytest.fixture
def agent(client, monkeypatch):
    inbox, extracted = Inbox(), {'value': facts()}
    monkeypatch.setattr(mailbox, 'check', lambda *args: None)
    monkeypatch.setattr(mailbox, 'check_smtp', lambda *args: None)
    monkeypatch.setattr(mailbox, 'fetch_new', inbox.fetch)
    def fake_extract(email, context):
        value = extracted['value']
        if isinstance(value, Exception): raise value
        assert context['shipper'] is None or set(context['shipper']) == {'name', 'warehouse_city'}
        assert all('description' in entry for entry in context['services'])
        assert {entry['code'] for entry in context['package_types']} >= {'ENVELOPE', 'PARCEL', 'PALLET', 'OVERSIZED'}
        return value
    monkeypatch.setattr(extract, 'extract', fake_extract)
    monkeypatch.setattr(geocode, 'verify', lambda text_, postal: {'text': text_, 'latitude': 49.28, 'longitude': -123.12})
    login(client); company(client); login(client, 'dispatch', 'acme', 'dispatcher')
    catalog = check(client.get(BASE + '/catalog'))
    rates = check(client.get(BASE + '/rate-cards'))
    service_id = next(c['id'] for c in catalog if c['code'] == 'SAME_DAY')
    fixed = next(c['id'] for c in rates if c['data']['method'] == 'FIXED')
    shipper = check(post(client, BASE + '/shippers', dict(name='Alice Shipper', kind='BUSINESS', company_name='Fresh Test', email='alice@example.com',
        phone='6045550101', warehouse=address(), rate_card_id=fixed)), 201)
    settings = check(client.get(BASE + '/settings'))
    check(client.put(BASE + '/settings', json={'version': settings['version'], 'data': settings['data'] | {'default_service_id': service_id}}, headers={'Idempotency-Key': str(uuid4())}))
    mailbox_view = check(client.put(INTAKE + '/mailbox', json=dict(host='imap.example.com', username='orders@acme.test', password=PASSWORD),
        headers={'Idempotency-Key': str(uuid4())}))
    worker.cycle()
    return dict(client=client, inbox=inbox, extracted=extracted, shipper=shipper, service=service_id, mailbox=mailbox_view)


def queue(client, *statuses):
    query = ''.join(f'&status={s}' for s in statuses)
    return check(client.get(INTAKE + '/messages?limit=50' + query))


def notifications(client): return check(client.get(BASE + '/notifications'))


def test_parse_html_body_and_sender_verification():
    html = EmailMessage()
    html['From'] = 'alice@example.com'
    html['Authentication-Results'] = 'mx.example.net; dkim=pass header.d=mail.attacker.test; dmarc=fail header.from=example.com'
    html['Subject'] = 'Order'
    html.set_content('<p>Pick up <b>3</b> pallets</p><script>ignored()</script>', subtype='html')
    parsed = mailbox.parse(html.as_bytes())
    assert 'Pick up 3 pallets' in parsed.body and 'ignored' not in parsed.body
    assert not parsed.sender_verified and parsed.message_id.startswith('<sha256:')
    assert mailbox.parse(raw_email()).sender_verified
    assert not mailbox.parse(raw_email(verified=False)).sender_verified
    # Only the receiving provider's topmost header counts; a sender-added lower header is ignored.
    forged = EmailMessage()
    forged['Authentication-Results'] = 'mx.example.net; spf=pass smtp.mailfrom=bulk.test; dkim=none'
    forged['Authentication-Results'] = 'fake; dmarc=pass header.from=example.com'
    forged['From'] = 'alice@example.com'
    forged.set_content('x')
    assert not mailbox.parse(forged.as_bytes()).sender_verified
    assert mailbox.authenticated('mx; dkim=pass header.i=@example.com', 'ops@mail.example.com')


def test_private_mailbox_hosts_are_refused(monkeypatch):
    monkeypatch.delenv('MAILBOX_ALLOW_PRIVATE_HOSTS', raising=False)
    for host in ['127.0.0.1', 'localhost', '10.0.0.5']:
        with pytest.raises(mailbox.MailboxError) as error: mailbox.connect(host, 993, 'user', 'secret')
        assert error.value.code == 'HOST_NOT_ALLOWED'


def test_booking_build_converts_units_and_lists_missing_facts():
    context = {'time_zone': 'America/Vancouver', 'services': [{'id': str(uuid4()), 'code': 'SAME_DAY', 'name': 'Same Day'}, {'id': str(uuid4()), 'code': 'STD', 'name': 'Standard'}],
        'vehicle_types': [], 'default_service_id': None, 'shipper': {'id': str(uuid4()), 'name': 'Fresh', 'warehouse': address()}}
    draft, missing = booking.build(facts(service='same day'), context, lambda t, p: {'text': t, 'latitude': 49.2, 'longitude': -123.1})
    assert missing == [] and draft['service_id'] == context['services'][0]['id']
    item = draft['items'][0]
    assert (item['weight_kg'], item['length_cm'], item['height_cm']) == ('9.98', '30.48', '20.32')
    assert draft['stops'][0]['address'] == address() and draft['stops'][1]['address']['province'] == 'BC'
    assert draft['stops'][1]['address']['postal_code'] == 'V6C 1W6'
    incomplete = facts(service=None, scheduled_at=None, items=[dict(facts().items[0].model_dump(), weight_each=None, length=None)])
    draft, missing = booking.build(incomplete, context, lambda t, p: None)
    assert missing == ['Service level', 'Pickup date and time',
        'Item 1: weight', 'Item 1: length, width and height']
    assert draft['items'][0]['weight_kg'] is None and draft['stops'][1]['address'].get('latitude') is None


def test_booking_accepts_a_complete_civic_address_when_map_lookup_is_unavailable():
    context = {'time_zone': 'America/Vancouver', 'services': [{'id': str(uuid4()), 'code': 'SAME_DAY', 'name': 'Same Day'}],
        'vehicle_types': [], 'default_service_id': None, 'shipper': {'id': str(uuid4()), 'name': 'Fresh', 'warehouse': address()}}
    value = facts()
    value.stops[1].address.street = '4567 Lougheed Highway'
    value.stops[1].address.city = 'Burnaby'
    value.stops[1].address.province = 'BC'
    value.stops[1].address.postal_code = 'V5C 3Z6'
    draft, missing = booking.build(value, context, lambda text, postal: None)
    delivery = draft['stops'][1]['address']
    assert missing == []
    assert delivery['text'] == '4567 Lougheed Highway, Burnaby, BC V5C 3Z6, Canada'
    assert delivery.get('latitude') is None and delivery.get('longitude') is None


def test_vehicle_selection_defaults_to_cargo_van_unless_email_explicitly_requests_a_type():
    cargo, cube, refrigerated = str(uuid4()), str(uuid4()), str(uuid4())
    vehicles = [
        {'id': cargo, 'code': 'veh_1_ton', 'name': 'Cargo Van', 'payload_kg': 800, 'volume_m3': 14,
         'length_cm': 400, 'width_cm': 180, 'height_cm': 180, 'pallet_capacity': 2},
        {'id': cube, 'code': 'veh_2_ton', 'name': 'Cube Van', 'payload_kg': 1600, 'volume_m3': 24,
         'length_cm': 500, 'width_cm': 210, 'height_cm': 210, 'pallet_capacity': 4},
        {'id': refrigerated, 'code': 'REFRIGERATED_VAN', 'name': 'Refrigerated Van', 'payload_kg': 900, 'volume_m3': 12,
         'length_cm': 350, 'width_cm': 170, 'height_cm': 170, 'pallet_capacity': 2},
    ]
    item = {'quantity': 3, 'weight_kg': '600', 'length_cm': '300', 'width_cm': '180', 'height_cm': '180', 'pallets': 3}
    assert booking.best_vehicle_type([item], vehicles) == cargo
    assert booking.best_vehicle_type([item], vehicles, 'Refrigerated Van') == refrigerated


def test_booking_keeps_requested_accessorials_and_handling_flags():
    service, liftgate = str(uuid4()), str(uuid4())
    context = {'time_zone': 'America/Vancouver', 'services': [{'id': service, 'code': 'SAME_DAY', 'name': 'Same-Day'}],
        'accessorials': [{'id': liftgate, 'code': 'LIFTGATE', 'name': 'Liftgate'}], 'vehicle_types': [],
        'shipper': {'id': str(uuid4()), 'name': 'Fresh', 'warehouse': address()}}
    value = facts(accessorials=['LIFTGATE'])
    value.items[0].fragile = True
    value.items[0].dangerous_goods = True
    draft, missing = booking.build(value, context, lambda text, postal: {'text': text, 'latitude': 49.2, 'longitude': -123.1})
    assert not missing
    assert draft['accessorials'] == [{'id': liftgate, 'quantity': '1'}]
    assert draft['items'][0]['fragile'] and draft['items'][0]['dangerous_goods']


def test_mailbox_settings_are_dispatcher_only_and_password_is_encrypted(agent):
    client, view = agent['client'], agent['mailbox']
    assert 'password' not in view and 'secret' not in view and view['enabled'] and view['version'] == 1
    with owner_engine.connect() as db:
        secret, cursor = db.execute(text('SELECT secret, uid_validity FROM mailbox_connections')).one()
    assert PASSWORD not in secret and cursor == 7
    stale = client.put(INTAKE + '/mailbox', json=dict(host='imap.example.com', username='orders@acme.test', version=99), headers={'Idempotency-Key': str(uuid4())})
    assert stale.status_code == 409
    kept = check(client.put(INTAKE + '/mailbox', json=dict(host='imap.example.com', username='orders@acme.test', enabled=False, version=1), headers={'Idempotency-Key': str(uuid4())}))
    assert kept['version'] == 2 and not kept['enabled']
    assert check(post(client, INTAKE + '/mailbox/test', dict(host='imap.example.com', username='orders@acme.test')))['ok']
    login(client, 'customer', 'acme', 'alice@example.com', agent['shipper']['initial_password'])
    assert client.get(INTAKE + '/mailbox').status_code == 403
    assert client.get(INTAKE + '/messages').status_code == 403


def test_default_service_is_a_validated_company_setting(agent):
    client, service = agent['client'], agent['service']
    assert 'default_service_id' not in agent['mailbox']
    settings = check(client.get(BASE + '/settings'))
    assert settings['data']['default_service_id'] == service
    catalog = check(client.get(BASE + '/catalog'))
    accessorial = next(c for c in catalog if c['kind'] == 'ACCESSORIAL')
    refused = client.put(BASE + '/settings', json={'version': settings['version'], 'data': settings['data'] | {'default_service_id': accessorial['id']}}, headers={'Idempotency-Key': str(uuid4())})
    assert refused.status_code == 422
    entry = next(c for c in catalog if c['id'] == service)
    deleting = client.request('DELETE', BASE + f'/catalog/{service}', json={'version': entry['version']}, headers={'Idempotency-Key': str(uuid4())})
    assert deleting.status_code == 409
    login(client, 'customer', 'acme', 'alice@example.com', agent['shipper']['initial_password'])
    assert check(client.get(BASE + '/booking-preferences'))['default_service_id'] == service


def test_complete_verified_email_becomes_an_order_once(agent):
    client, inbox = agent['client'], agent['inbox']
    raw = raw_email(message_id='<order-1@example.com>')
    inbox.add(raw); inbox.add(raw)
    assert worker.cycle() == (1, 1)
    [item] = queue(client)
    assert item['status'] == 'ORDER_CREATED' and item['shipper_name'] == 'Fresh Test' and item['missing'] == []
    order = check(client.get(BASE + f'/orders/{item["order_id"]}'))
    assert order['source'] == 'EMAIL' and order['number'] == item['order_number'] and order['shipper_id'] == agent['shipper']['id']
    source = check(client.get(INTAKE + f'/orders/{item["order_id"]}'))
    assert source['id'] == item['id'] and 'Please pick up' in source['body']
    assert client.get(INTAKE + f'/orders/{uuid4()}').status_code == 404
    assert order['service_id'] == agent['service'] and order['pricing']['status'] == 'PRICED'
    assert order['facts']['external_reference'] == 'PO-77' and order['facts']['internal_notes'] == ''
    assert order['facts']['stops'][0]['contact_name'] == 'Alice Shipper'
    assert order['facts']['stops'][0]['phone'] == '6045550101'
    assert order['facts']['stops'][1]['contact_name'] == 'Bob'
    assert order['facts']['stops'][1]['phone'] == '6045550199'
    # The extraction named no package type and the boxes are not palletized: the company Default (Parcel) applies.
    parcel = next(c['id'] for c in check(client.get(BASE + '/catalog')) if c['kind'] == 'PACKAGE_TYPE' and c['code'] == 'PARCEL')
    assert order['facts']['items'][0]['package_type_id'] == parcel
    assert worker.cycle() == (0, 0)
    with owner_engine.connect() as db:
        assert db.execute(text("SELECT count(*) FROM orders")).scalar() == 1
        assert db.execute(text("SELECT actor_type FROM events WHERE type='order.created'")).scalar() == 'AGENT'
    titles = {n['title'] for n in notifications(client)}
    assert 'New order from email' in titles
    login(client, 'customer', 'acme', 'alice@example.com', agent['shipper']['initial_password'])
    assert 'Order received' in {n['title'] for n in notifications(client)}


def test_incomplete_email_becomes_a_draft_the_dispatcher_completes(agent):
    client, inbox = agent['client'], agent['inbox']
    agent['extracted']['value'] = facts(items=[dict(facts().items[0].model_dump(), weight_each=None)])
    inbox.add(raw_email())
    worker.cycle()
    [item] = queue(client, 'NEEDS_REVIEW')
    assert item['missing'] == ['Item 1: weight'] and item['order_id'] is None
    assert 'Email order needs review' in {n['title'] for n in notifications(client)}
    detail = check(client.get(INTAKE + f'/messages/{item["id"]}'))
    assert 'Please pick up' in detail['body'] and detail['extraction']['reference'] == 'PO-77'
    draft = detail['draft']
    draft['items'][0]['weight_kg'] = '12'
    # Blockers clear only once the correction is saved to the draft.
    saved = check(client.put(INTAKE + f'/messages/{item["id"]}/draft', json=dict(version=detail['version'], draft=draft), headers={'Idempotency-Key': str(uuid4())}))
    assert saved['missing'] == []
    order = check(post(client, INTAKE + f'/messages/{item["id"]}/order', dict(version=saved['version'], booking=saved['draft'])), 201)
    assert order['source'] == 'EMAIL'
    [done] = queue(client)
    assert done['status'] == 'ORDER_CREATED' and done['order_id'] == order['id']
    again = post(client, INTAKE + f'/messages/{item["id"]}/order', dict(version=done['version'], booking=draft))
    assert again.status_code == 409


def test_books_email_draft_resolves_address_defaults_contacts_and_keeps_local_deadline(agent, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    original = facts()
    pickup, dropoff = [stop.model_dump() for stop in original.stops]
    pickup['window_start'] = '2026-11-10T14:00:00'
    dropoff.update(address={'street': '456 lougheed highway', 'city': 'Bunaby', 'province': None, 'postal_code': None},
        contact_name=None, phone=None, window_end='2026-11-10T17:00:00', instructions='Location closes at 5pm')
    agent['extracted']['value'] = facts(scheduled_at='2026-11-10T14:00:00', stops=[pickup, dropoff],
        items=[{**original.items[0].model_dump(), 'quantity': 1, 'weight_each': None, 'length': 48, 'width': 48,
            'height': 48, 'dimension_unit': None, 'pallets_each': 1, 'description': 'Books'}])
    resolved = {'text': '456 Lougheed Highway, Burnaby, BC V5C 3Y5, Canada', 'city': 'Burnaby', 'province': 'BC',
        'postal_code': 'V5C 3Y5', 'latitude': 49.26, 'longitude': -122.9}
    monkeypatch.setattr(geocode, 'verify', lambda *_: resolved)
    agent['inbox'].add(raw_email(subject='New order', body='Hi, I have a pickup for tomorrow from our warehouse to 456 lougheed highway Bunaby at 2pm it is just one pallet of books dimension is 48x48x48 please make sure it is delivered before 5 pm as the location will close at 5.'))
    worker.cycle()
    [item] = queue(agent['client'], 'NEEDS_REVIEW')
    detail = check(agent['client'].get(INTAKE + f'/messages/{item["id"]}'))
    draft = detail['draft']
    assert detail['missing'] == ['Item 1: weight']
    assert draft['service_id'] == agent['service']
    assert draft['stops'][0]['address'] == agent['shipper']['warehouse']
    assert draft['stops'][1]['address'] == {**resolved, 'country': 'CA'}
    assert [(s['contact_name'], s['phone']) for s in draft['stops']] == [('Alice Shipper', '6045550101')] * 2
    zone = ZoneInfo('America/Vancouver')
    for value, clock in [(draft['scheduled_at'], '14:00'), (draft['stops'][0]['window_start'], '14:00'), (draft['stops'][1]['window_end'], '17:00')]:
        assert datetime.fromisoformat(value).astimezone(zone).strftime('%Y-%m-%d %H:%M') == '2026-11-10 ' + clock
    assert [draft['items'][0][key] for key in ('length_cm', 'width_cm', 'height_cm')] == ['121.92'] * 3
    assert draft['items'][0]['pallets'] == 1 and draft['items'][0]['weight_kg'] is None
    pallet = next(c['id'] for c in check(agent['client'].get(BASE + '/catalog')) if c['kind'] == 'PACKAGE_TYPE' and c['code'] == 'PALLET')
    assert draft['items'][0]['package_type_id'] == pallet


def test_contact_defaults_are_per_field_and_do_not_cross_unknown_shipper_boundary():
    ctx = {'time_zone': 'UTC', 'services': [], 'vehicle_types': [],
        'shipper': {'id': str(uuid4()), 'name': 'Shipper Name', 'contact_name': 'Booking Contact', 'phone': '6045550101', 'warehouse': address()}}
    value = facts()
    value.stops[0].contact_name = 'Pickup Person'
    value.stops[1].contact_name = None
    draft, _ = booking.build(value, ctx, lambda *_: None)
    assert [(s['contact_name'], s['phone']) for s in draft['stops']] == [('Pickup Person', '6045550101'), ('Booking Contact', '6045550199')]
    draft, _ = booking.build(value, {**ctx, 'shipper': None}, lambda *_: None)
    assert [(s['contact_name'], s['phone']) for s in draft['stops']] == [('Pickup Person', ''), ('', '6045550199')]
    assert draft['stops'][0]['address'] is None


def test_unverified_matched_shipper_can_create_an_order(agent):
    agent['inbox'].add(raw_email(verified=False))
    worker.cycle()
    [item] = queue(agent['client'])
    assert item['status'] == 'ORDER_CREATED' and item['missing'] == [] and not item['sender_verified']


def counted_extract(agent, monkeypatch):
    calls, original = [], extract.extract
    def counting(email, context):
        calls.append(email)
        return original(email, context)
    monkeypatch.setattr(extract, 'extract', counting)
    return calls


def test_emails_from_non_shippers_are_never_stored_or_read(agent, monkeypatch):
    calls = counted_extract(agent, monkeypatch)
    agent['inbox'].add(raw_email(sender='team@bark.com', subject='Leila urgently needs a Man and Van Service'))
    agent['inbox'].add(raw_email(sender='no-sender', verified=False))
    agent['inbox'].add(raw_email(sender='ALICE@Example.com'))
    assert worker.cycle() == (1, 1)
    [item] = queue(agent['client'])
    assert item['status'] == 'ORDER_CREATED' and item['from_address'] == 'alice@example.com' and len(calls) == 1
    with owner_engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM email_intakes')) == 1
    assert not any('unknown' in n['title'].lower() for n in notifications(agent['client']))
    # The mailbox cursor moved past ignored mail: it is not fetched again.
    assert worker.cycle() == (0, 0) and len(calls) == 1


def test_queued_email_whose_shipper_was_archived_is_ignored_without_ai(agent, monkeypatch):
    calls = counted_extract(agent, monkeypatch)
    with owner_engine.connect() as db:
        organization = db.scalar(text('SELECT organization_id FROM shippers WHERE id = :id'), {'id': agent['shipper']['id']})
    agent['inbox'].add(raw_email())
    assert service.poll_mailbox(organization) == 1
    with owner_engine.begin() as db:
        db.execute(text('UPDATE shippers SET archived_at = now() WHERE id = :id'), {'id': agent['shipper']['id']})
    service.process_pending(organization)
    [item] = queue(agent['client'])
    assert item['status'] == 'DISCARDED' and item['draft'] is None and item['missing'] == [] and not calls


def test_existing_unknown_sender_draft_can_still_be_linked_to_a_shipper(agent):
    client = agent['client']
    with owner_engine.connect() as db:
        organization = db.scalar(text('SELECT organization_id FROM shippers WHERE id = :id'), {'id': agent['shipper']['id']})
    agent['inbox'].add(raw_email())
    assert service.poll_mailbox(organization) == 1
    # A draft saved before non-Shipper mail was ignored.
    with owner_engine.begin() as db:
        db.execute(text("UPDATE email_intakes SET status = 'UNKNOWN_SENDER', from_address = 'new.customer@elsewhere.test'"))
    [item] = queue(client)
    linked = check(post(client, INTAKE + f'/messages/{item["id"]}/shipper', dict(version=item['version'], shipper_id=agent['shipper']['id'])), 202)
    assert linked['status'] == 'RECEIVED' and linked['sender_verified']
    worker.cycle()
    [item] = queue(client)
    assert item['status'] == 'ORDER_CREATED'


def test_shipper_non_order_email_never_becomes_a_draft_even_with_review_reasons(agent):
    client = agent['client']
    agent['extracted']['value'] = facts(is_order_request=False, stops=[], items=[], service=None,
        review_reasons=['Service is unclear: subject says urgently but gives no timing.'])
    agent['inbox'].add(raw_email(subject='Our holiday hours'))
    worker.cycle()
    [item] = queue(client)
    assert item['status'] == 'NOT_AN_ORDER' and item['draft'] is None and item['missing'] == []
    assert not any('Email' in n['title'] for n in notifications(client))


class FakeResponses:
    def __init__(self, parsed): self.parsed = parsed

    def parse(self, **_): return type('Response', (), {'output_parsed': self.parsed})()


def test_extraction_with_no_bookings_is_not_an_order_unless_a_booking_is_unreadable(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key')
    email = {'subject': 'Hello', 'body': 'Thanks', 'received_at': '2026-10-05T16:00:00+00:00'}
    context = {'time_zone': 'America/Vancouver', 'shipper': None, 'services': [], 'vehicle_types': []}
    def returning(parsed):
        monkeypatch.setattr(extract.openai, 'OpenAI', lambda **_: type('Client', (), {'responses': FakeResponses(parsed)})())
        return extract.extract(email, context)
    quiet = returning(extract.ExtractionBatch(summary='A thank-you note', orders=[]))
    assert isinstance(quiet, extract.Extraction) and not quiet.is_order_request and quiet.review_reasons == []
    unclear = returning(extract.ExtractionBatch(summary='Scanned booking', orders=[], review_reasons=['The attached booking is unreadable.']))
    assert isinstance(unclear, extract.ExtractionBatch) and unclear.review_reasons == ['The attached booking is unreadable.']


def test_not_an_order_and_discard(agent):
    client = agent['client']
    agent['extracted']['value'] = facts(is_order_request=False, stops=[], items=[])
    agent['inbox'].add(raw_email(subject='Thanks!'))
    worker.cycle()
    [item] = queue(client)
    assert item['status'] == 'NOT_AN_ORDER' and item['draft'] is None and item['missing'] == []
    assert not any('Email' in n['title'] for n in notifications(client))
    discarded = check(post(client, INTAKE + f'/messages/{item["id"]}/discard', dict(version=item['version'])))
    assert discarded['status'] == 'DISCARDED'
    assert post(client, INTAKE + f'/messages/{item["id"]}/discard', dict(version=discarded['version'])).status_code == 409


def test_ai_failures_retry_then_fail_and_can_be_retried(agent):
    client = agent['client']
    agent['extracted']['value'] = extract.Unavailable('AI_UNAVAILABLE')
    agent['inbox'].add(raw_email())
    for attempt in range(1, service.MAX_ATTEMPTS + 1):
        worker.cycle()
        [item] = queue(client)
        assert item['error_code'] == 'AI_UNAVAILABLE'
        assert item['status'] == ('FAILED' if attempt == service.MAX_ATTEMPTS else 'RECEIVED')
    assert 'Order email not processed' in {n['title'] for n in notifications(client)}
    agent['extracted']['value'] = facts()
    check(post(client, INTAKE + f'/messages/{item["id"]}/retry', dict(version=item['version'])), 202)
    worker.cycle()
    assert queue(client)[0]['status'] == 'ORDER_CREATED'
    agent['extracted']['value'] = extract.Unavailable('AI_NOT_CONFIGURED', retry=False)
    agent['inbox'].add(raw_email())
    worker.cycle()
    assert queue(client, 'FAILED')[0]['error_code'] == 'AI_NOT_CONFIGURED'


def test_intakes_are_isolated_between_companies(agent):
    client = agent['client']
    agent['inbox'].add(raw_email())
    worker.cycle()
    [item] = queue(client)
    login(client); company(client, 'other'); login(client, 'dispatch', 'other', 'dispatcher')
    other = '/api/v1/companies/other/email-intake'
    assert check(client.get(other + '/messages')) == []
    assert client.get(other + f'/messages/{item["id"]}').status_code == 404
    assert client.get(other + f'/orders/{item["order_id"]}').status_code == 404
    assert client.get(INTAKE + f'/messages/{item["id"]}').status_code == 404


def test_attachment_orders_use_encrypted_storage_shared_booking_and_review(agent,monkeypatch):
    import email
    import email.policy
    import io
    import zipfile
    from app.intake import attachments
    captured=[]
    def attached_facts(email,context):
        files=email.get('attachments',[]);assert files
        captured.append(files)
        if files[0]['filename']=='conflict.txt':return facts(review_reasons=['Email and attachment specify different destinations.'])
        return facts(reference=files[0]['filename'])
    monkeypatch.setattr(extract,'extract',attached_facts)
    formats=[('order.pdf','application/pdf',b'%PDF-1.7\nbooking'),('photo.png','image/png',b'\x89PNG\r\n\x1a\nbooking'),('order.csv','text/csv',b'quantity,weight\n2,22'),('conflict.txt','text/plain',b'different address'),('unsupported.zip','application/zip',b'archive')]
    for suffix,path in [('.docx','word/document.xml'),('.xlsx','xl/workbook.xml')]:
        output=io.BytesIO()
        with zipfile.ZipFile(output,'w') as archive:
            archive.writestr('[Content_Types].xml','<Types/>');archive.writestr(path,'<document>Booking facts</document>')
        formats.append(('order'+suffix,attachments.TYPES[suffix],output.getvalue()))
    for filename,mime,data in formats:
        message=email.message_from_bytes(raw_email(body='Please book the attached delivery.'),policy=email.policy.default)
        major,minor=mime.split('/');message.add_attachment(data,maintype=major,subtype=minor,filename=filename)
        agent['inbox'].add(message.as_bytes())
    worker.cycle()
    items=queue(agent['client'])
    assert sum(item['status']=='ORDER_CREATED' for item in items)==5
    assert sum(item['status']=='NEEDS_REVIEW' for item in items)==2
    assert len(captured)==6  # Unsupported files do not reach AI.
    with owner_engine.connect() as db:
        saved=db.execute(text('SELECT attachment_secret FROM email_intakes')).scalars().all()
        assert len(saved)==7 and all(value and 'Booking facts' not in value and 'application/pdf' not in value for value in saved)
        assert db.scalar(text('SELECT count(*) FROM orders'))==5
    # Polling or processing again cannot duplicate the imported messages or Orders.
    worker.cycle()
    with owner_engine.connect() as db:assert db.scalar(text('SELECT count(*) FROM orders'))==5
    detail=check(agent['client'].get(INTAKE+f'/messages/{items[0]["id"]}'))
    assert 'attachment_secret' not in detail


def test_multiple_orders_split_independently_and_retry_never_duplicates_siblings(agent,monkeypatch):
    calls=[]
    results=[facts(reference='BATCH-A',items=[dict(facts().items[0].model_dump(),weight_each=None)]),facts(reference='BATCH-B'),facts(reference='BATCH-C')]
    def batch_extract(email,context):
        calls.append(email)
        return extract.ExtractionBatch(summary='Three delivery requests',orders=results)
    monkeypatch.setattr(extract,'extract',batch_extract)
    import email
    import email.policy
    message=email.message_from_bytes(raw_email(body='Please book each delivery in the attached file.'),policy=email.policy.default)
    message.add_attachment(b'Three separate bookings A, B and C',maintype='text',subtype='plain',filename='orders.txt')
    agent['inbox'].add(message.as_bytes());worker.cycle()
    rows=queue(agent['client']);assert len(rows)==3
    assert sum(row['status']=='ORDER_CREATED' for row in rows)==2
    [review]=[row for row in rows if row['status']=='NEEDS_REVIEW']
    assert review['missing']==['Item 1: weight']
    with owner_engine.connect() as db:
        references=set(db.scalars(text("SELECT facts->>'external_reference' FROM orders")))
        assert references=={'BATCH-B','BATCH-C'}
        assert db.scalar(text('SELECT count(*) FROM email_intakes WHERE attachment_secret IS NOT NULL'))==1
    response=post(agent['client'],INTAKE+f'/messages/{review["id"]}/retry',{'version':review['version']})
    assert response.status_code==202,response.text
    worker.cycle();assert len(calls)==1
    with owner_engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM orders'))==2
        assert db.scalar(text('SELECT count(*) FROM email_intakes'))==3
    # Dispatcher can complete just the incomplete booking through the existing shared form.
    [review]=queue(agent['client'],'NEEDS_REVIEW')
    detail=check(agent['client'].get(INTAKE+f'/messages/{review["id"]}'));draft=detail['draft'];draft['items'][0]['weight_kg']='10'
    saved=check(agent['client'].put(INTAKE+f'/messages/{review["id"]}/draft',json={'version':detail['version'],'draft':draft},headers={'Idempotency-Key':str(uuid4())}))
    assert post(agent['client'],INTAKE+f'/messages/{review["id"]}/order',{'version':saved['version'],'booking':saved['draft']}).status_code==201
    worker.cycle()
    with owner_engine.connect() as db:assert db.scalar(text('SELECT count(*) FROM orders'))==3


def test_uploaded_spreadsheet_is_split_into_orders_and_drafts_without_a_mailbox(agent,monkeypatch):
    import base64
    client=agent['client'];captured=[]
    def sheet_extract(email,context):
        captured.append(email)
        return extract.ExtractionBatch(summary='Two rows',orders=[facts(reference='ROW-1'),facts(reference='ROW-2',items=[dict(facts().items[0].model_dump(),weight_each=None)])])
    monkeypatch.setattr(extract,'extract',sheet_extract)
    # Processing and booking never need the connected mailbox.
    with owner_engine.begin() as db:db.execute(text('DELETE FROM mailbox_connections'))
    csv=b'reference,quantity,weight_lb\nROW-1,2,22\nROW-2,2,\n'
    body={'shipper_id':agent['shipper']['id'],'filename':'orders.csv','content_base64':base64.b64encode(csv).decode()}
    key={'Idempotency-Key':str(uuid4())}
    queued=check(client.post(INTAKE+'/import',json=body,headers=key),202)
    assert queued['status']=='RECEIVED' and queued['subject']=='Imported file: orders.csv' and queued['shipper_name']=='Fresh Test'
    assert check(client.post(INTAKE+'/import',json=body,headers=key),202)['id']==queued['id']
    worker.cycle()
    [email]=captured
    assert email['attachments'][0]['filename']=='orders.csv' and base64.b64decode(email['attachments'][0]['data'])==csv
    rows=queue(client);assert len(rows)==2
    created=next(row for row in rows if row['status']=='ORDER_CREATED')
    [review]=[row for row in rows if row['status']=='NEEDS_REVIEW'];assert review['missing']==['Item 1: weight']
    order=check(client.get(BASE+f'/orders/{created["order_id"]}'))
    assert order['source']=='EMAIL' and order['shipper_id']==agent['shipper']['id'] and order['facts']['external_reference']=='ROW-1'
    with owner_engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM email_intakes WHERE message_id LIKE '<upload:%'"))==1
        assert db.scalar(text('SELECT count(*) FROM orders'))==1
        assert 'ROW-1' not in db.scalar(text('SELECT attachment_secret FROM email_intakes WHERE attachment_secret IS NOT NULL'))
    # Only csv/xlsx within the email caps, only an active company Shipper, only the dispatcher.
    assert post(client,INTAKE+'/import',body|{'filename':'orders.pdf'}).status_code==422
    assert post(client,INTAKE+'/import',body|{'content_base64':'not base64!'}).status_code==422
    assert post(client,INTAKE+'/import',body|{'shipper_id':str(uuid4())}).status_code==404
    login(client,'customer','acme','alice@example.com',agent['shipper']['initial_password'])
    assert post(client,INTAKE+'/import',body).status_code==403


def test_matched_shipper_without_warehouse_reports_missing_pickup():
    context = {'time_zone': 'America/Vancouver', 'services': [{'id': str(uuid4()), 'code': 'same', 'name': 'Same Day'}],
        'vehicle_types': [], 'default_service_id': None,
        'shipper': {'id': str(uuid4()), 'name': 'Fresh', 'warehouse': None}}
    draft, missing = booking.build(facts(service='Same Day'), context, lambda t, p: {'text': t, 'latitude': 49.2, 'longitude': -123.1})
    assert draft['shipper_id'] == context['shipper']['id']
    assert missing == ["Pickup address: the Shipper's warehouse address"]


def test_reply_asking_to_cancel_an_order_becomes_a_review_linked_to_it(agent, monkeypatch):
    client, inbox = agent['client'], agent['inbox']
    inbox.add(raw_email(message_id='<booking-9@example.com>'))
    worker.cycle()
    [booked] = queue(client)
    calls = []
    def classify(email, order):
        calls.append(order['number'])
        return extract.ReplyIntent(intent='CANCEL', request='Cancel the delivery; the customer closed today.')
    monkeypatch.setattr(extract, 'classify_reply', classify)
    reply = EmailMessage()
    reply['From'] = 'Alice <alice@example.com>'; reply['To'] = 'orders@acme.test'; reply['Subject'] = 'Re: Delivery tomorrow'
    reply['Message-ID'] = '<reply-9@example.com>'; reply['In-Reply-To'] = '<booking-9@example.com>'; reply['References'] = '<booking-9@example.com>'
    reply['Date'] = 'Mon, 05 Oct 2026 10:00:00 -0700'; reply.set_content('Please cancel this one.')
    inbox.add(reply.as_bytes())
    worker.cycle()
    item = next(row for row in queue(client, 'NEEDS_REVIEW') if row['subject'] == 'Re: Delivery tomorrow')
    assert calls == [booked['order_number']]
    assert item['reply_to_order_id'] == booked['order_id'] and item['reply_order_number'] == booked['order_number']
    assert item['reply_intent'] == 'CANCEL' and item['draft'] is None and item['order_id'] is None
    assert item['summary'].startswith(f"Asks to cancel {booked['order_number']}")
    # Nothing is applied automatically: the Order is still open.
    assert check(client.get(BASE + f"/orders/{booked['order_id']}"))['status'] == 'NEW'
    with owner_engine.connect() as db:
        assert db.execute(text("SELECT count(*) FROM orders")).scalar() == 1


def test_reply_naming_an_order_number_that_is_not_a_change_is_read_as_usual(agent, monkeypatch):
    client, inbox = agent['client'], agent['inbox']
    inbox.add(raw_email(message_id='<booking-10@example.com>'))
    worker.cycle()
    [booked] = queue(client)
    monkeypatch.setattr(extract, 'classify_reply', lambda email, order: extract.ReplyIntent(intent='OTHER', request='Thanks.'))
    agent['extracted']['value'] = facts(is_order_request=False, summary='A thank-you note.')
    inbox.add(raw_email(subject=f"Thanks for {booked['order_number']}", body='Thank you!'))
    worker.cycle()
    item = next(row for row in queue(client, 'NOT_AN_ORDER'))
    assert item['reply_order_number'] == booked['order_number'] and item['reply_intent'] is None


def test_microsoft_sign_in_saves_the_mailbox_with_tokens_and_returns_to_settings(agent, monkeypatch):
    import html, re
    from urllib.parse import parse_qs, urlsplit
    from app.intake import oauth
    client = agent['client']
    monkeypatch.setenv('CONNECTOR_PUBLIC_ORIGIN', 'https://app.dispatra.test')
    monkeypatch.setenv('MICROSOFT_MAIL_CLIENT_ID', 'ms-app'); monkeypatch.setenv('MICROSOFT_MAIL_CLIENT_SECRET', 'ms-secret')
    logins = []
    monkeypatch.setattr(oauth, 'exchange', lambda provider, code, verifier, origin: ('dispatch@carrier.test', {'access_token': 'a1', 'refresh_token': 'r1', 'expires_at': '2999-01-01T00:00:00+00:00'}))
    monkeypatch.setattr(mailbox, 'check', lambda host, port, username, password, folder: logins.append(('imap', host, username, password)))
    monkeypatch.setattr(mailbox, 'check_smtp', lambda host, port, username, password: logins.append(('smtp', host, username, password)))
    url = check(client.post(INTAKE + '/mailbox/sign-in/microsoft'))['authorization_url']
    state = parse_qs(urlsplit(url).query)['state'][0]
    forward = client.get(f'/api/v1/mailbox-oauth/callback?state={state}&code=abc', follow_redirects=False)
    target = html.unescape(re.search(r'url=([^"]+)"', forward.text)[1])
    assert forward.status_code == 200 and target.startswith('https://app.dispatra.test/api/v1/companies/acme/email-intake/mailbox/sign-in/finish?')
    done = client.get(INTAKE + '/mailbox/sign-in/finish?' + urlsplit(target).query, follow_redirects=False)
    assert done.status_code == 303 and done.headers['location'] == 'https://app.dispatra.test/acme/settings?tab=mailbox&mailbox=CONNECTED'
    assert logins == [('imap', 'outlook.office365.com', 'dispatch@carrier.test', oauth.Bearer('a1')), ('smtp', 'smtp.office365.com', 'dispatch@carrier.test', oauth.Bearer('a1'))]
    saved = check(client.get(INTAKE + '/mailbox'))
    assert (saved['auth_kind'], saved['username'], saved['host'], saved['smtp_port']) == ('MICROSOFT', 'dispatch@carrier.test', 'outlook.office365.com', 587)
    # Turning reading off keeps the sign-in; switching to another address needs a new sign-in or an app password.
    body = {k: saved[k] for k in ('host', 'port', 'username', 'folder', 'smtp_host', 'smtp_port')} | {'enabled': False, 'version': saved['version']}
    kept = check(client.put(INTAKE + '/mailbox', json=body, headers={'Idempotency-Key': str(uuid4())}))
    assert kept['auth_kind'] == 'MICROSOFT' and kept['enabled'] is False
    moved = client.put(INTAKE + '/mailbox', json=body | {'username': 'other@carrier.test', 'version': kept['version']}, headers={'Idempotency-Key': str(uuid4())})
    assert moved.status_code == 422
    # A replayed or foreign state is refused.
    login(client, 'dispatch', 'acme', 'dispatcher')
    assert client.get(INTAKE + '/mailbox/sign-in/finish?state=' + 'x' * 40 + '&code=abc', follow_redirects=False).status_code == 400
