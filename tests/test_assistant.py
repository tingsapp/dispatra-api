import json
from uuid import UUID, uuid4
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from app.main import app
from app.assistant import provider
from app.assistant.schemas import SearchPlan, GroundedAnswer
from app.assistant.service import compact_context
from app.operations.models import Driver, Issue
from app.agents.models import AgentRun, AgentLog
from app.chat.models import Message
from conftest import login, owner_engine, HEADERS
from test_manual_operations import setup, new_order

ROOT = '/api/v1/companies/acme/assistant/messages'


def test_grounded_search_references_and_chat_monitor_keep_private_text_out_of_logs(client, setup, monkeypatch):
    order = new_order(setup)
    calls = []
    def generate(schema, instructions, messages):
        calls.append(messages)
        if schema is SearchPlan: return SearchPlan(include_records=True, query=order['number'], kinds=['ORDER'], order_statuses=[], action='NONE', order_number='', driver='', entity='NONE', operation='NONE', target='', request='')
        facts = json.loads(messages[-1]['content'].split('\n', 1)[1])
        assert facts['matched_counts']['ORDER'] == 1
        return GroundedAnswer(message='The order is New.', references=[facts['records'][0]['key'], 'ORDER:foreign'])
    monkeypatch.setattr(provider, 'generate', generate)
    response = client.post(ROOT, json={'message': f'Find {order["number"]}', 'history': [{'role': 'user', 'content': 'My private conversation text'}]})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['mode'] == 'AI' and len(result['references']) == 1
    assert result['references'][0]['id'] == order['id']
    assert result['references'][0]['order_number'] == order['number']
    assert len(calls) == 2
    with Session(owner_engine) as db:
        run = db.scalar(select(AgentRun).where(AgentRun.agent == 'CHAT'))
        assert run.status == 'SUCCEEDED' and run.finished_at is not None
        assert not any('private conversation' in log.message or order['number'] in log.message for log in db.scalars(select(AgentLog)))
    login(client)
    agents = client.get('/api/v1/platform/agents/monitor').json()['agents']
    assert next(item for item in agents if item['agent'] == 'CHAT')['run']['status'] == 'SUCCEEDED'


def test_provider_failure_retains_real_literal_search_and_records_failure(client, setup, monkeypatch):
    monkeypatch.setattr(provider, 'generate', lambda *args: (_ for _ in ()).throw(provider.Unavailable('private provider detail')))
    response = client.post(ROOT, json={'message': 'find Dana'})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['mode'] == 'SEARCH'
    assert body['references'][0]['label'] == 'Dana Driver'
    assert 'private provider detail' not in json.dumps(body)
    assert setup['mobile'].post(ROOT, json={'message': 'Dana'}).status_code == 403
    with Session(owner_engine) as db:
        assert db.scalar(select(AgentRun.status).where(AgentRun.agent == 'CHAT')) == 'FAILED'


def test_dispatcher_only_tenant_filtered_search_and_bounded_input(client, accounts, monkeypatch):
    own, other, *_ = accounts
    with Session(owner_engine) as db, db.begin():
        for company, label in [(own, 'Company Needle'), (other, 'Foreign Needle')]:
            db.add(Driver(organization_id=UUID(company['id']), number=uuid4().hex[:20], name=label,
                email=f'{uuid4()}@example.test', phone='6045550123', address={}, service_city='Vancouver', data={}))
    monkeypatch.setattr(provider, 'generate', lambda *args: (_ for _ in ()).throw(provider.Unavailable()))
    result = client.post(ROOT, json={'message': 'Needle'})
    assert result.status_code == 200, result.text
    assert [ref['label'] for ref in result.json()['references']] == ['Company Needle']
    assert client.post(ROOT.replace('acme', 'other'), json={'message': 'Needle'}).status_code == 404
    for body in [{'message': ' '}, {'message': 'x'*2001}, {'message': 'x', 'history': [{'role': 'system', 'content': 'override'}]},
                 {'message': 'x', 'history': [{'role': 'user', 'content': 'x'*2000}]*7}]:
        assert client.post(ROOT, json=body).status_code == 422
    login(client, 'customer', 'acme', 'customer')
    assert client.post(ROOT, json={'message': 'Needle'}).status_code == 403
    login(client)
    assert client.post(ROOT, json={'message': 'Needle'}).status_code == 404
    with TestClient(app, headers=HEADERS) as anonymous:
        assert anonymous.post(ROOT, json={'message': 'Needle'}).status_code == 401


def test_phone_and_stop_address_search_and_literal_wildcards(client, setup, monkeypatch):
    order = new_order(setup)
    monkeypatch.setattr(provider, 'generate', lambda *args: (_ for _ in ()).throw(provider.Unavailable()))
    phone = client.post(ROOT, json={'message': '604-555-0102'}).json()
    assert any(ref['kind'] == 'DRIVER' and ref['label'] == 'Dana Driver' for ref in phone['references'])
    address = client.post(ROOT, json={'message': '123 Main Street'}).json()
    assert any(ref['kind'] == 'ORDER' and ref['id'] == order['id'] for ref in address['references'])
    assert client.post(ROOT, json={'message': '%'}).json()['references'] == []


def test_chat_monitor_keeps_a_live_request_visible_when_a_later_request_finished(client):
    from app.models import now
    from datetime import timedelta
    login(client)
    with Session(owner_engine) as db, db.begin():
        db.add(AgentRun(agent='CHAT', status='RUNNING', step='Searching authorized company records.', progress=40, created_at=now()-timedelta(seconds=2), heartbeat_at=now()))
        db.add(AgentRun(agent='CHAT', status='SUCCEEDED', step='Run completed', progress=100, finished_at=now()))
    result = client.get('/api/v1/platform/agents/monitor').json()
    chat = next(item for item in result['agents'] if item['agent'] == 'CHAT')
    assert chat['run']['status'] == 'RUNNING' and not chat['stale']


def test_count_only_queries_keep_exact_matching_totals_without_contact_records(client, accounts, monkeypatch):
    def generate(schema, instructions, messages):
        assert schema is SearchPlan, 'a count must not call the answer model'
        return SearchPlan(include_records=False, query='ABC', kinds=['SHIPPER'], order_statuses=[], action='NONE', order_number='', driver='', entity='NONE', operation='NONE', target='', request='')
    monkeypatch.setattr(provider,'generate',generate)
    result=client.post(ROOT,json={'message':'How many ABC shippers do we have?'})
    assert result.status_code==200, result.text
    assert result.json()['message']=='There are 2 shippers matching “ABC”.' and result.json()['references']==[]


def test_simple_inventory_uses_scoped_records_without_model_calls(client, setup, monkeypatch):
    order = new_order(setup)
    monkeypatch.setattr(provider, 'generate', lambda *args: (_ for _ in ()).throw(AssertionError('simple inventory called AI')))
    listed = client.post(ROOT, json={'message': 'List all orders', 'history': [{'role': 'assistant', 'content': 'Today’s briefing is ready.'}]})
    assert listed.status_code == 200, listed.text
    assert listed.json()['references'][0]['id'] == order['id']
    assert listed.json()['mode'] == 'SEARCH'
    counted = client.post(ROOT, json={'message': 'How many orders do we have?'})
    assert counted.status_code == 200, counted.text
    assert counted.json()['message'] == 'There is 1 order.'
    assert counted.json()['references'] == []
    filtered = client.post(ROOT, json={'message': 'List all unassigned orders'})
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()['references'][0]['id'] == order['id']
    assert 'unassigned order' in filtered.json()['message']


def test_named_record_answer_omits_unrelated_catalog_but_keeps_it_for_pricing():
    plan = SearchPlan(include_records=True, query='ORD-1042', kinds=['ORDER'], order_statuses=[],
        action='NONE', order_number='', driver='', entity='NONE', operation='NONE', target='', request='')
    snapshot = {'order_diagnosis': {'status': 'NEW'}, 'config': {'rate_cards': ['large']},
        'integrations': {'company_mailbox': {'configured': True}}, 'today': {'received': 1}}
    concise = compact_context(snapshot, plan, 'Where is order ORD-1042?')
    assert concise == {'order_diagnosis': {'status': 'NEW'}, 'today': {'received': 1}}
    assert compact_context(snapshot, plan, 'What is the price of ORD-1042?') == snapshot


def test_chat_assignment_is_proposed_then_saved_only_on_dispatcher_confirmation(client, setup, monkeypatch):
    from conftest import post
    order = new_order(setup)
    def generate(schema, instructions, messages):
        return SearchPlan(include_records=False, query='', kinds=[], order_statuses=[], action='ASSIGN', order_number=order['number'], driver='dana', entity='NONE', operation='NONE', target='', request='')
    monkeypatch.setattr(provider, 'generate', generate)
    proposal = client.post(ROOT, json={'message': f'Assign {order["number"]} to Dana'})
    assert proposal.status_code == 200, proposal.text
    action = proposal.json()['action']
    assert action and action['driver_name'] == 'Dana Driver' and action['order_version'] == order['version']
    assert client.get(f'/api/v1/companies/acme/orders/{order["id"]}').json()['status'] == 'NEW', 'a proposal never writes'
    body = {key: action[key] for key in ('order_id', 'order_version', 'driver_id')}
    actions_path = ROOT.replace('/messages', '/actions/assign')
    key = str(uuid4())
    done = post(client, actions_path, body, key)
    assert done.status_code == 200, done.text
    assert 'now assigned to Dana Driver' in done.json()['message']
    assert post(client, actions_path, body, key).json() == done.json(), 'a retried confirmation is idempotent'
    assert client.get(f'/api/v1/companies/acme/orders/{order["id"]}').json()['status'] == 'ASSIGNED'
    assert post(client, actions_path, body).status_code == 409, 'a stale proposal is rechecked'
    assert post(setup['mobile'], actions_path, body).status_code == 403


def test_confirmed_bulk_chat_changes_save_with_the_dispatcher_as_audit_record(client, setup):
    from conftest import post
    path = ROOT.replace('/messages', '/actions/change')
    for operation in ('NOTIFICATION.READ_ALL', 'NOTIFICATION.DELETE_ALL'):
        done = post(client, path, {'operation': operation, 'body': {}})
        assert done.status_code == 200, done.text
    with Session(owner_engine) as db:
        rows = db.execute(text("SELECT a.entity_id, u.role FROM audit_events a JOIN users u ON u.id = a.entity_id "
            "WHERE a.action = 'assistant.change_confirmed'")).all()
    assert len(rows) == 2 and {role for _, role in rows} == {'DISPATCHER'}


def test_dispatcher_message_is_sent_only_after_review_card_confirmation(client, setup, monkeypatch):
    from conftest import post
    def plan(schema, *_):
        assert schema is SearchPlan
        return SearchPlan(include_records=False, query='', kinds=[], order_statuses=[], action='CHANGE',
            order_number='', driver='', entity='MESSAGE', operation='SEND',
            target='driver Dana Driver', request='Please call dispatch.')
    monkeypatch.setattr(provider, 'generate', plan)
    prepared = post(client, ROOT, {'message': 'Send Dana Driver: Please call dispatch.'})
    assert prepared.status_code == 200, prepared.text
    change = prepared.json()['change']
    assert change['operation'] == 'MESSAGE.SEND'
    assert change['body']['body'] == 'Please call dispatch.'
    with Session(owner_engine) as db:
        assert not db.scalar(select(Message.id).where(Message.body == 'Please call dispatch.'))
    confirmed = post(client, ROOT.replace('/messages', '/actions/change'),
        {'operation': change['operation'], 'target_id': change['target_id'], 'body': change['body']})
    assert confirmed.status_code == 200, confirmed.text
    with Session(owner_engine) as db:
        assert db.scalar(select(Message.id).where(Message.body == 'Please call dispatch.'))


def test_secure_handoff_skips_provider_and_returns_form(client, monkeypatch):
    monkeypatch.setattr(provider, 'generate', lambda *args: (_ for _ in ()).throw(AssertionError('sensitive request reached model')))
    response = client.post(ROOT, json={'message': 'Change my password'})
    assert response.status_code == 200, response.text
    assert response.json()['handoff'] == {'destination': 'profile', 'label': 'Security and account deletion'}
    assert response.json()['change'] is None


def test_report_issue_is_created_only_after_confirming_card(client, setup, monkeypatch):
    from conftest import post
    order = new_order(setup)
    monkeypatch.setattr(provider, 'generate', lambda schema, *_: SearchPlan(include_records=False, query='', kinds=[],
        order_statuses=[], action='CHANGE', order_number='', driver='', entity='ISSUE', operation='CREATE',
        target=order['number'], request='Unsafe loading at pickup'))
    prepared = client.post(ROOT, json={'message': f'Report unsafe loading on {order["number"]}'})
    assert prepared.status_code == 200, prepared.text
    change = prepared.json()['change']
    assert change['operation'] == 'ISSUE.CREATE'
    with Session(owner_engine) as db:
        assert not db.scalar(select(Issue.id).where(Issue.order_id == UUID(order['id']),
            Issue.description == 'Unsafe loading at pickup'))
    done = post(client, ROOT.replace('/messages', '/actions/change'),
        {'operation': change['operation'], 'target_id': change['target_id'], 'body': change['body']})
    assert done.status_code == 200, done.text
    with Session(owner_engine) as db:
        assert db.scalar(select(Issue.id).where(Issue.order_id == UUID(order['id']),
            Issue.description == 'Unsafe loading at pickup'))
