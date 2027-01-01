import json
import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from cryptography.fernet import Fernet
from fastapi import HTTPException
from app.connectors import service, testboard
from app.connectors.schemas import SignInFinish
from app.integrations import client

USER = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
ENV = {'MAILBOX_ENCRYPTION_KEY': Fernet.generate_key().decode(), 'CONNECTOR_PUBLIC_ORIGIN': 'https://dispatra.com', 'TESTBOARD_URL': 'https://board.example.com'}


def started(slug='acme', version=None):
    row = SimpleNamespace(version=version, lease=None, paused=False) if version else None
    with patch.object(service.availability, 'enabled', return_value=True), patch.object(service, 'get', return_value=row):
        url = service.sign_in(None, USER, slug, 'testboard', version)['authorization_url']
    return url, parse_qs(urlsplit(url).query)


@patch.dict(os.environ, ENV)
class SignIn(unittest.TestCase):
    def test_link_points_at_the_board_with_pkce_and_returns_to_integrations(self):
        url, query = started()
        self.assertTrue(url.startswith('https://board.example.com/api/oauth/authorize?'))
        self.assertEqual(query['client_id'], ['dispatra']); self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(query['redirect_uri'], ['https://dispatra.com/acme/integrations'])
        self.assertNotIn('"k"', url)  # the verifier is sealed, not readable in the link

    def test_sign_in_needs_a_board_with_sign_in(self):
        with self.assertRaises(HTTPException) as caught: service.sign_in(None, USER, 'acme', 'samsara', None)
        self.assertEqual(caught.exception.status_code, 404)

    def test_finish_trades_the_code_and_saves_the_token_as_the_key(self):
        _, query = started(version=3)
        seen = {}
        def fake_request(method, url, auth, body=None):
            seen['call'] = (method, url, body); return {'access_token': 'tlb_at.abc.def', 'token_type': 'Bearer'}
        def fake_save(db, user, provider, credentials, version):
            seen['saved'] = (provider, credentials, version); return {'ok': True}
        data = SignInFinish(code='tlb_code.x.y', state=query['state'][0])
        with patch.object(service.availability, 'enabled', return_value=True), patch.object(client, 'request', side_effect=fake_request), \
                patch.object(service, '_save', side_effect=fake_save), patch.object(service, 'command', side_effect=lambda db, u, k, n, p, run: run()):
            self.assertEqual(service.finish_sign_in(None, USER, 'acme', 'testboard', data, 'key'), {'ok': True})
        method, url, body = seen['call']
        self.assertEqual((method, url), ('POST', 'https://board.example.com/api/oauth/token'))
        self.assertEqual(body['redirect_uri'], 'https://dispatra.com/acme/integrations'); self.assertGreaterEqual(len(body['code_verifier']), 43)
        self.assertEqual(seen['saved'], ('testboard', {'base_url': 'https://board.example.com', 'api_key': 'tlb_at.abc.def'}, 3))

    def test_finish_refuses_state_from_someone_else_another_company_late_or_forged(self):
        _, query = started()
        state = query['state'][0]
        other = SimpleNamespace(id=uuid.uuid4(), organization_id=USER.organization_id)
        cases = [(other, 'acme', state, 'someone else'), (USER, 'other-co', state, 'someone else'), (USER, 'acme', 'bogus', 'not valid')]
        with patch.object(service.availability, 'enabled', return_value=True):
            for user, slug, value, words in cases:
                with self.assertRaises(HTTPException) as caught: service.finish_sign_in(None, user, slug, 'testboard', SignInFinish(code='c', state=value), 'k')
                self.assertIn(words, caught.exception.detail)
            with patch.object(service.time, 'time', return_value=10**11):
                with self.assertRaises(HTTPException) as caught: service.finish_sign_in(None, USER, 'acme', 'testboard', SignInFinish(code='c', state=state), 'k')
                self.assertIn('too long', caught.exception.detail)

    def test_a_refused_code_reads_plainly(self):
        with patch.object(client, 'request', side_effect=client.TmsError('REQUEST_REJECTED', 400)):
            with self.assertRaises(HTTPException) as caught: testboard.exchange('https://board.example.com', 'c', 'https://dispatra.com/a/integrations', 'v' * 50)
        self.assertIn('did not accept this sign-in', caught.exception.detail)


if __name__ == '__main__': unittest.main()
