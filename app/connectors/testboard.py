"""Test Load Board access: account check and load search. The board's address is entered by the dispatcher; requests go
only over HTTPS to a public host (`app.integrations.client`). Loads come back normalized for `app.loadboard`."""
import base64
import hashlib
import os
import secrets
from datetime import datetime
from urllib.parse import urlencode, urlsplit
from fastapi import HTTPException
from app.integrations import client

REVISION = 'testboard-v1'
EQUIPMENT = {'V', 'R', 'F', 'SD', 'SB'}


def base_url(value):
    text = (value or '').strip().rstrip('/')
    parts = urlsplit(text)
    if parts.scheme != 'https' or not parts.hostname or parts.query or parts.fragment or parts.username or parts.password or len(text) > 200:
        raise HTTPException(422, 'Enter the board address as https://… without a path ending, for example https://test-loadboard.vercel.app.')
    return text


# Sign-in (OAuth 2.0 code flow with PKCE): the board's own page asks the person to allow Dispatra, then returns a code
# that the API trades for an access token. The token is then used exactly like an API key.
CLIENT_ID = 'dispatra'


def default_url():
    return base_url(os.environ.get('TESTBOARD_URL', 'https://test-loadboard-pied.vercel.app'))


def pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()


def authorization_url(root, redirect_uri, state, challenge):
    return f"{root}/api/oauth/authorize?" + urlencode({'response_type': 'code', 'client_id': CLIENT_ID, 'redirect_uri': redirect_uri,
        'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256'})


def exchange(root, code, redirect_uri, verifier):
    """The access token for a sign-in code, or HTTPException with a plain message."""
    try:
        result = client.request('POST', client.url(root, '/api/oauth/token'), {}, {'grant_type': 'authorization_code', 'code': code,
            'redirect_uri': redirect_uri, 'client_id': CLIENT_ID, 'code_verifier': verifier})
    except client.TmsError as failure:
        raise HTTPException(400, 'The board did not accept this sign-in. Try connecting again.' if failure.code in ('REQUEST_REJECTED', 'UNAUTHORIZED', 'FORBIDDEN')
            else MESSAGES.get(failure.code, 'Could not reach the board. Please try again.')) from None
    token = result.get('access_token') if isinstance(result, dict) else None
    if not isinstance(token, str) or not token or len(token) > 512 or any(c.isspace() for c in token):
        raise HTTPException(400, 'The board returned an unexpected sign-in response. The connection was not saved.')
    return token


def _key(credentials):
    if set(credentials) != {'base_url', 'api_key'}: raise HTTPException(422, 'Enter the board address and API key.')
    key = credentials['api_key']
    if not key or len(key) > 512 or any(c.isspace() for c in key): raise HTTPException(422, 'Enter the API key without spaces.')
    return base_url(credentials['base_url']), client.headers('bearer', key)


MESSAGES = {
    'UNAUTHORIZED': 'The board refused this API key. Check the key and try again.',
    'FORBIDDEN': 'The board refused this API key. Check the key and try again.',
    'NOT_FOUND': 'No load board API at this address. Check the board address.',
    'HOST_NOT_FOUND': 'This board address could not be found. Check it for typos.',
    'HOST_NOT_ALLOWED': 'This board address is not on the public internet.',
    'RATE_LIMITED': 'The board is limiting requests. Wait a moment and test again.',
}


def identity(credentials):
    root, auth = _key(credentials)
    try:
        result = client.request('GET', client.url(root, '/api/v1/account'), auth)
    except client.TmsError as failure:
        raise HTTPException(400, MESSAGES.get(failure.code, 'Could not reach the board. Please try again.')) from None
    data = result.get('data') if isinstance(result, dict) else None
    account, name = (data.get('id'), data.get('name')) if isinstance(data, dict) else (None, None)
    if not all(isinstance(v, str) and v.strip() and len(v) <= 160 for v in (account, name)):
        raise HTTPException(400, 'The board returned an unexpected account response. The connection was not saved.')
    return account.strip(), name.strip()


def search(credentials, *, latitude, longitude, radius_mi, equipment, pickup_from, pickup_to, limit=50):
    """Loads near a point as normalized dicts (see `normalize`). Raises client.TmsError when the board fails."""
    root, auth = _key(credentials)
    params = {'origin_lat': f'{latitude:.5f}', 'origin_lng': f'{longitude:.5f}', 'origin_radius_mi': str(radius_mi),
        'equipment': equipment, 'pickup_from': pickup_from.isoformat(), 'pickup_to': pickup_to.isoformat(), 'limit': str(limit)}
    payload = client.request('GET', client.url(root, '/api/v1/loads', params), auth)
    rows = payload.get('data') if isinstance(payload, dict) else None
    return [load for load in map(normalize, rows if isinstance(rows, list) else []) if load]


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ''


def _number(value, low, high):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high else None


def _time(value):
    try: parsed = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else None
    except ValueError: return None
    return parsed.isoformat() if parsed and parsed.tzinfo else None


def _place(value):
    if not isinstance(value, dict): return None
    place = {'city': _text(value.get('city'), 80), 'state': _text(value.get('state'), 40), 'country': _text(value.get('country'), 2),
        'lat': _number(value.get('lat'), -90, 90), 'lng': _number(value.get('lng'), -180, 180)}
    return place if place['city'] and place['lat'] is not None and place['lng'] is not None else None


def _window(value):
    if not isinstance(value, dict): return None
    window = {'earliest': _time(value.get('earliest')), 'latest': _time(value.get('latest'))}
    return window if window['earliest'] else None


def normalize(item):
    """One board load in Dispatra's shape, or None when a required part is missing or malformed."""
    if not isinstance(item, dict): return None
    external_id = _text(item.get('id'), 120)
    origin, destination = _place(item.get('origin')), _place(item.get('destination'))
    pickup, delivery = _window(item.get('pickup')), _window(item.get('delivery'))
    equipment = item.get('equipment') if isinstance(item.get('equipment'), dict) else {}
    rate = item.get('rate') if isinstance(item.get('rate'), dict) else {}
    broker = item.get('broker') if isinstance(item.get('broker'), dict) else {}
    amount = _number(rate.get('amount'), 1, 1_000_000)
    if not external_id or not origin or not destination or not pickup or amount is None or not _text(broker.get('name'), 120): return None
    miles = _number(item.get('trip_miles'), 1, 10_000)
    return {
        'external_id': external_id,
        'posted_at': _time(item.get('posted_at')), 'expires_at': _time(item.get('expires_at')),
        'origin': origin, 'destination': destination, 'pickup': pickup, 'delivery': delivery,
        'equipment': {'code': _text(equipment.get('code'), 10), 'name': _text(equipment.get('name'), 60)},
        'load_type': 'PARTIAL' if item.get('load_type') == 'PARTIAL' else 'FULL',
        'length_ft': _number(item.get('length_ft'), 1, 100), 'weight_lbs': _number(item.get('weight_lbs'), 0, 200_000),
        'commodity': _text(item.get('commodity'), 120), 'trip_miles': miles,
        'rate': {'amount': amount, 'currency': 'CAD' if rate.get('currency') == 'CAD' else 'USD',
            'per_mile': round(amount / miles, 2) if miles else None},
        'broker': {'name': _text(broker.get('name'), 120), 'contact': _text(broker.get('contact'), 120), 'phone': _text(broker.get('phone'), 40),
            'email': _text(broker.get('email'), 254), 'mc': _text(broker.get('mc'), 20)},
        'comments': _text(item.get('comments'), 300),
        'test': item.get('test') is True,
    }
