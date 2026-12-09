"""Dispatcher deletion of the company account: open work blocks it; afterwards access and billing end."""
from sqlalchemy import text
from fastapi.testclient import TestClient
from app.main import app
from conftest import post, login, owner_engine, HEADERS, PASSWORD
from test_manual_operations import setup, new_order, assign, check, BASE
from test_company_payments import stripe

DELETION = BASE + '/account/deletion'


def delete(client, password=PASSWORD, **body):
    return post(client, DELETION, {'reason': 'TOO_EXPENSIVE', 'password': password, **body})


def test_open_work_blocks_deletion_until_closed(setup):
    w = setup
    client = w['client']
    assert check(client.get(DELETION)) == dict(open_orders=0, open_routes=0, unresolved_issues=0, email_orders_to_review=0, can_delete=True)
    order = new_order(w)
    assign(w, order)
    pending = check(client.get(DELETION))
    assert (pending['open_orders'], pending['open_routes'], pending['can_delete']) == (1, 1, False)
    refused = delete(client)
    assert refused.status_code == 409, refused.text
    current = check(client.get(BASE + f'/orders/{order["id"]}'))
    check(post(client, BASE + f'/orders/{order["id"]}/cancel', {'version': current['version']}))
    assert check(client.get(DELETION))['can_delete'] is True, client.get(DELETION).text


def test_deletion_needs_password_and_a_reason(setup):
    client = setup['client']
    assert delete(client, password='wrong-password').status_code == 400
    assert delete(client, reason='OTHER').status_code == 422
    assert check(client.get('/api/v1/auth/me'))['organization']['active'] is True


def test_deletion_closes_the_workspace_and_releases_the_dispatcher_login(setup):
    w = setup
    client = w['client']
    result = check(delete(client, reason='OTHER', details='Moving to paper dispatch'))
    assert result['deleted_at']
    assert client.get('/api/v1/auth/me').status_code == 401
    assert w['mobile'].get('/api/v1/auth/me').status_code == 401
    with TestClient(app, headers=HEADERS) as again:
        refused = again.post('/api/v1/auth/login', json=dict(portal='dispatch', organization='acme', login_id='dispatcher', password=PASSWORD))
        assert refused.status_code == 401
    with owner_engine.connect() as db:
        org = db.execute(text("SELECT active, deleted_at IS NOT NULL, deletion_reason, deletion_note FROM organizations WHERE slug='acme'")).one()
        assert tuple(org) == (False, True, 'OTHER', 'Moving to paper dispatch')
        assert db.scalar(text("SELECT count(*) FROM users WHERE organization_id=(SELECT id FROM organizations WHERE slug='acme') AND active")) == 0
        assert db.scalar(text("SELECT count(*) FROM users WHERE role='DISPATCHER' AND login_id='dispatcher'")) == 0
        assert db.scalar(text("SELECT count(*) FROM login_sessions")) == 0
        assert db.scalar(text("SELECT count(*) FROM duty_sessions WHERE ended_at IS NULL")) == 0
        assert db.scalar(text("SELECT count(*) FROM audit_events WHERE action='organization.deleted'")) == 1
    login(client)
    companies = check(client.get('/api/v1/platform/organizations'))
    acme = next(row for row in companies if row['slug'] == 'acme')
    assert (acme['active'], acme['deletion_reason'], acme['deletion_note']) == (False, 'OTHER', 'Moving to paper dispatch')
    reactivated = post(client, f'/api/v1/platform/organizations/{acme["id"]}/activate', {'version': acme['version']})
    assert reactivated.status_code == 409, reactivated.text


def test_expired_trial_dispatcher_can_delete(setup):
    client = setup['client']
    with owner_engine.begin() as db:
        db.execute(text("UPDATE organizations SET trial_started_at=now()-interval '40 days', trial_ends_at=now()-interval '10 days' WHERE slug='acme'"))
    assert check(client.get('/api/v1/auth/me'))['organization']['payment_required'] is True
    assert client.get(BASE + '/orders').status_code == 403
    assert check(client.get(DELETION))['can_delete'] is True
    check(delete(client))


def test_deletion_cancels_the_company_subscription(client, stripe):
    from uuid import UUID
    from sqlalchemy.orm import Session
    from app.models import CompanySubscription
    from app.company_billing import recurring
    from test_company_recurring import enroll
    org = enroll(client, stripe)
    recurring.synchronize(org['id'])
    assert stripe['subscriptions']['sub_1']['status'] == 'active'
    check(delete(client))
    recurring.synchronize(org['id'])
    assert stripe['subscriptions']['sub_1']['status'] == 'canceled'
    with Session(owner_engine) as db:
        assert db.get(CompanySubscription, UUID(org['id'])).status == 'CANCELLED'


def test_platform_owner_recovers_a_deleted_account(setup):
    client = setup['client']
    active = "SELECT count(*) FROM users WHERE organization_id=(SELECT id FROM organizations WHERE slug='acme') AND active"
    with owner_engine.connect() as db: before = db.scalar(text(active))
    check(delete(client))
    login(client)
    acme = next(row for row in check(client.get('/api/v1/platform/organizations')) if row['slug'] == 'acme')
    assert acme['deleted_login_id'] == 'dispatcher'
    edit = client.patch(f'/api/v1/platform/organizations/{acme["id"]}', json={'version': acme['version'], 'name': 'Renamed'}, headers={'Idempotency-Key': 'rename-deleted-company'})
    assert edit.status_code == 409, edit.text
    # The released login was registered again, so recovery needs another one.
    check(post(client, '/api/v1/platform/organizations', dict(name='Northwind', slug='northwind', admin_login='dispatcher', password=PASSWORD)), 201)
    recover = f'/api/v1/platform/organizations/{acme["id"]}/recover'
    taken = post(client, recover, {'version': acme['version']})
    assert taken.status_code == 409, taken.text
    recovered = check(post(client, recover, {'version': acme['version'], 'login_id': 'acme-dispatch'}))
    assert (recovered['active'], recovered['deleted_at'], recovered['deletion_reason'], recovered['deleted_login_id']) == (True, None, None, None)
    with TestClient(app, headers=HEADERS) as again:
        check(again.post('/api/v1/auth/login', json=dict(portal='dispatch', organization='acme', login_id='acme-dispatch', password=PASSWORD)))
    with owner_engine.connect() as db:
        assert db.scalar(text(active)) == before
        assert db.scalar(text("SELECT deletion_restore FROM organizations WHERE slug='acme'")) is None
        assert db.scalar(text("SELECT count(*) FROM audit_events WHERE action='organization.recovered'")) == 1
