"""Microsoft/Google mailbox sign-in without a database: sealed state, PKCE, token refresh and XOAUTH2 strings."""
import base64
import hashlib
import json
import os
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from cryptography.fernet import Fernet
from fastapi import HTTPException

os.environ.setdefault('MAILBOX_ENCRYPTION_KEY', Fernet.generate_key().decode())
from app.intake import oauth, vault  # noqa: E402
from app.models import now  # noqa: E402

ENV = {'MICROSOFT_MAIL_CLIENT_ID': 'ms-app', 'MICROSOFT_MAIL_CLIENT_SECRET': 'ms-secret', 'GOOGLE_MAIL_CLIENT_ID': 'g-app', 'GOOGLE_MAIL_CLIENT_SECRET': 'g-secret'}


def id_token(**claims):
    return 'h.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=') + '.s'


class SignIn(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, ENV); patcher.start(); self.addCleanup(patcher.stop)
        self.user = SimpleNamespace(id=uuid4(), organization_id=uuid4())

    def test_sign_in_url_carries_pkce_and_a_sealed_state_for_this_dispatcher(self):
        url = oauth.begin(self.user, 'acme', 'microsoft', 'https://app.dispatra.test')
        query = {key: value[0] for key, value in parse_qs(urlsplit(url).query).items()}
        self.assertTrue(url.startswith('https://login.microsoftonline.com/common/oauth2/v2.0/authorize?'))
        self.assertEqual(query['redirect_uri'], 'https://app.dispatra.test/api/v1/mailbox-oauth/callback')
        self.assertIn('offline_access', query['scope']); self.assertIn('IMAP.AccessAsUser.All', query['scope'])
        state = oauth.read_state(query['state'])
        self.assertEqual((state['o'], state['u'], state['s'], state['p']), (str(self.user.organization_id), str(self.user.id), 'acme', 'microsoft'))
        proof = base64.urlsafe_b64encode(hashlib.sha256(state['v'].encode()).digest()).rstrip(b'=').decode()
        self.assertEqual(query['code_challenge'], proof)

    def test_google_asks_for_offline_access_and_the_full_mail_scope(self):
        query = parse_qs(urlsplit(oauth.begin(self.user, 'acme', 'google', 'https://app.dispatra.test')).query)
        self.assertEqual(query['access_type'], ['offline']); self.assertIn('https://mail.google.com/', query['scope'][0])

    def test_a_provider_without_server_keys_is_not_offered(self):
        with mock.patch.dict(os.environ, {'GOOGLE_MAIL_CLIENT_SECRET': ''}):
            with self.assertRaises(HTTPException) as raised: oauth.begin(self.user, 'acme', 'google', 'https://x.test')
        self.assertEqual(raised.exception.status_code, 503)

    def test_tampered_or_expired_state_is_refused(self):
        with self.assertRaises(HTTPException): oauth.read_state('not-a-sealed-state-value-at-all')
        expired = vault.seal(json.dumps({'o': 'x', 'u': 'y', 's': 'acme', 'p': 'google', 'v': 'v', 'e': (now() - timedelta(seconds=1)).isoformat()}))
        with self.assertRaises(HTTPException): oauth.read_state(expired)

    def test_exchange_reads_the_mailbox_address_and_needs_a_refresh_token(self):
        result = {'access_token': 'a1', 'refresh_token': 'r1', 'expires_in': 3600, 'id_token': id_token(email='Ops@Carrier.test', email_verified=True)}
        with mock.patch.object(oauth, '_token', return_value=result):
            address, tokens = oauth.exchange('google', 'code', 'verifier', 'https://x.test')
        self.assertEqual((address, tokens['access_token'], tokens['refresh_token']), ('ops@carrier.test', 'a1', 'r1'))
        with mock.patch.object(oauth, '_token', return_value={**result, 'refresh_token': None}):
            with self.assertRaises(oauth.SignInFailed) as raised: oauth.exchange('google', 'code', 'verifier', 'https://x.test')
        self.assertEqual(raised.exception.code, 'NO_OFFLINE_ACCESS')
        with mock.patch.object(oauth, '_token', return_value={**result, 'id_token': id_token(preferred_username='dispatch@carrier.test')}):
            self.assertEqual(oauth.exchange('microsoft', 'code', 'verifier', 'https://x.test')[0], 'dispatch@carrier.test')


class Credential(unittest.TestCase):
    def row(self, kind, **tokens):
        return SimpleNamespace(auth_kind=kind, secret=vault.seal(json.dumps(tokens)) if kind != 'PASSWORD' else vault.seal('app-pass'))

    def test_app_passwords_are_returned_as_before(self):
        self.assertEqual(oauth.credential(self.row('PASSWORD')), 'app-pass')

    def test_a_fresh_token_is_used_without_calling_the_provider(self):
        row = self.row('MICROSOFT', access_token='a1', refresh_token='r1', expires_at=(now() + timedelta(minutes=30)).isoformat())
        with mock.patch.object(oauth, '_token', side_effect=AssertionError('no refresh')):
            self.assertEqual(oauth.credential(row), oauth.Bearer('a1'))

    def test_an_expiring_token_is_refreshed_and_saved_keeping_the_refresh_token(self):
        row = self.row('GOOGLE', access_token='a1', refresh_token='r1', expires_at=(now() + timedelta(seconds=30)).isoformat())
        with mock.patch.object(oauth, '_token', return_value={'access_token': 'a2', 'expires_in': 3599}) as call:
            self.assertEqual(oauth.credential(row), oauth.Bearer('a2'))
        self.assertEqual(call.call_args.args, ('google', {'grant_type': 'refresh_token', 'refresh_token': 'r1'}))
        saved = json.loads(vault.unseal(row.secret))
        self.assertEqual((saved['access_token'], saved['refresh_token']), ('a2', 'r1'))

    def test_a_revoked_sign_in_fails_without_a_token(self):
        row = self.row('MICROSOFT', access_token='a1', refresh_token='r1', expires_at=(now() - timedelta(minutes=1)).isoformat())
        with mock.patch.object(oauth, '_token', side_effect=oauth.SignInFailed('AUTHENTICATION_FAILED')):
            with self.assertRaises(oauth.SignInFailed): oauth.credential(row)

    def test_xoauth2_string_and_the_token_never_shows_in_repr(self):
        self.assertEqual(oauth.xoauth2('ops@carrier.test', oauth.Bearer('t')), 'user=ops@carrier.test\x01auth=Bearer t\x01\x01')
        self.assertNotIn('secret-token', repr(oauth.Bearer('secret-token')))


class SmtpLogin(unittest.TestCase):
    def test_smtp_uses_xoauth2_for_a_bearer_and_reports_a_refusal_as_authentication(self):
        import smtplib
        from app.operations import smtp_transport
        smtp = mock.Mock(); smtp.docmd.return_value = (235, b'ok')
        smtp_transport._login(smtp, 'ops@carrier.test', oauth.Bearer('t'))
        sent = smtp.docmd.call_args.args[1]
        self.assertEqual(base64.b64decode(sent.split(' ')[1]).decode(), 'user=ops@carrier.test\x01auth=Bearer t\x01\x01')
        smtp.docmd.side_effect = [(334, b'eyJ9'), (535, b'no')]
        with self.assertRaises(smtplib.SMTPAuthenticationError): smtp_transport._login(smtp, 'ops@carrier.test', oauth.Bearer('t'))
        smtp = mock.Mock(); smtp_transport._login(smtp, 'u', 'pw'); smtp.login.assert_called_once_with('u', 'pw')
