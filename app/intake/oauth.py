"""Microsoft 365 and Google mailbox sign-in. The company mailbox then reads (IMAP) and sends (SMTP) with XOAUTH2.

`MailboxConnection.secret` holds the sealed token set for these mailboxes instead of an app password. The sign-in `state`
is itself a sealed, short-lived token, so no challenge table is needed; the provider code is single-use."""
import base64
import hashlib
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from fastapi import HTTPException
from app.models import now
from . import vault

PROVIDERS = {
    'microsoft': dict(kind='MICROSOFT', label='Microsoft', client_id='MICROSOFT_MAIL_CLIENT_ID', client_secret='MICROSOFT_MAIL_CLIENT_SECRET',
        authorize='https://login.microsoftonline.com/common/oauth2/v2.0/authorize', token='https://login.microsoftonline.com/common/oauth2/v2.0/token',
        scope='openid email offline_access https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send',
        extra={'prompt': 'select_account'}, imap=('outlook.office365.com', 993), smtp=('smtp.office365.com', 587)),
    'google': dict(kind='GOOGLE', label='Google', client_id='GOOGLE_MAIL_CLIENT_ID', client_secret='GOOGLE_MAIL_CLIENT_SECRET',
        authorize='https://accounts.google.com/o/oauth2/v2/auth', token='https://oauth2.googleapis.com/token',
        scope='openid email https://mail.google.com/', extra={'access_type': 'offline', 'prompt': 'consent select_account'},
        imap=('imap.gmail.com', 993), smtp=('smtp.gmail.com', 465)),
}
BY_KIND = {value['kind']: key for key, value in PROVIDERS.items()}
STATE_MINUTES = 10


@dataclass(frozen=True)
class Bearer:
    """An OAuth access token used in place of a password; never logged or returned."""
    token: str

    def __repr__(self): return 'Bearer(***)'


def xoauth2(username, bearer):
    return f'user={username}\x01auth=Bearer {bearer.token}\x01\x01'


class SignInFailed(Exception):
    def __init__(self, code): super().__init__(code); self.code = code


def configured(provider):
    spec = PROVIDERS[provider]
    return bool(os.environ.get(spec['client_id']) and os.environ.get(spec['client_secret']))


def callback_url(origin):
    return f'{origin}/api/v1/mailbox-oauth/callback'


def begin(user, slug, provider, origin):
    """The provider's sign-in URL for this dispatcher. PKCE verifier and identity ride in the sealed state."""
    if provider not in PROVIDERS: raise HTTPException(404, 'Unknown mailbox provider.')
    if not configured(provider): raise HTTPException(503, f"{PROVIDERS[provider]['label']} sign-in is not activated on this server yet.")
    spec, verifier = PROVIDERS[provider], secrets.token_urlsafe(48)
    state = vault.seal(json.dumps({'o': str(user.organization_id), 'u': str(user.id), 's': slug, 'p': provider, 'v': verifier,
        'e': (now() + timedelta(minutes=STATE_MINUTES)).isoformat(), 'n': secrets.token_urlsafe(8)}))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    params = {'client_id': os.environ[spec['client_id']], 'response_type': 'code', 'redirect_uri': callback_url(origin), 'scope': spec['scope'],
        'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256', **spec['extra']}
    return spec['authorize'] + '?' + urllib.parse.urlencode(params)


def read_state(state):
    """The sealed sign-in state, or 400 when it was tampered with or expired."""
    try:
        value = json.loads(vault.unseal(state, 'sign-in request'))
        if datetime.fromisoformat(value['e']) <= now(): raise ValueError
        return value
    except (HTTPException, ValueError, KeyError, TypeError): raise HTTPException(400, 'This sign-in request expired. Start again.') from None


def _token(provider, values):
    spec = PROVIDERS[provider]
    body = urllib.parse.urlencode({**values, 'client_id': os.environ.get(spec['client_id'], ''), 'client_secret': os.environ.get(spec['client_secret'], '')}).encode()
    request = urllib.request.Request(spec['token'], data=body, method='POST', headers={'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with urllib.request.urlopen(request, timeout=20) as response: result = json.loads(response.read(1_000_000))
    except urllib.error.HTTPError as error: raise SignInFailed('AUTHENTICATION_FAILED' if error.code in (400, 401, 403) else 'CONNECTION_FAILED') from None
    except (OSError, ValueError): raise SignInFailed('CONNECTION_FAILED') from None
    if not isinstance(result, dict) or not result.get('access_token'): raise SignInFailed('AUTHENTICATION_FAILED')
    return result


def _claims(id_token):
    # Received directly from the provider's token endpoint over TLS, so its signature need not be re-checked (OIDC Core 3.1.3.7).
    try: return json.loads(base64.urlsafe_b64decode(id_token.split('.')[1] + '=' * (-len(id_token.split('.')[1]) % 4)))
    except (IndexError, ValueError, AttributeError): return {}


def _tokens(result, previous=None):
    return {'access_token': result['access_token'], 'refresh_token': result.get('refresh_token') or (previous or {}).get('refresh_token'),
        'expires_at': (now() + timedelta(seconds=int(result.get('expires_in', 3600)))).isoformat()}


def exchange(provider, code, verifier, origin):
    """(mailbox address, token set) for a returned authorization code."""
    result = _token(provider, {'grant_type': 'authorization_code', 'code': code, 'code_verifier': verifier, 'redirect_uri': callback_url(origin)})
    claims = _claims(result.get('id_token', ''))
    address = str(claims.get('email') or claims.get('preferred_username') or '').strip().lower()
    if '@' not in address or (provider == 'google' and claims.get('email_verified') is False): raise SignInFailed('NO_MAILBOX_ADDRESS')
    if not result.get('refresh_token'): raise SignInFailed('NO_OFFLINE_ACCESS')
    return address[:254], _tokens(result)


def credential(row):
    """The secret to sign in with: the app password, or a fresh Bearer for a Microsoft/Google mailbox.
    A refreshed token set is written back to `row.secret` (without a version change). Raises SignInFailed."""
    if row.auth_kind == 'PASSWORD': return vault.unseal(row.secret)
    try: tokens = json.loads(vault.unseal(row.secret))
    except (HTTPException, ValueError): raise SignInFailed('PASSWORD_UNREADABLE') from None
    try: fresh = datetime.fromisoformat(tokens['expires_at']) > now() + timedelta(seconds=90)
    except (KeyError, ValueError, TypeError): fresh = False
    if not fresh:
        if not tokens.get('refresh_token'): raise SignInFailed('AUTHENTICATION_FAILED')
        tokens = _tokens(_token(BY_KIND[row.auth_kind], {'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token']}), tokens)
        row.secret = vault.seal(json.dumps(tokens))
    return Bearer(tokens['access_token'])
