"""Read-only Samsara access: account verification and hours-of-service clocks. The token is sent only to the fixed
official host. HOS clocks need the token's Read ELD Hours of Service (US) scope."""
from fastapi import HTTPException
from app.integrations import client

REVISION = 'samsara-account-v1'


def identity(credentials):
    if set(credentials) != {'api_key'}:
        raise HTTPException(422, 'Enter your Samsara API token.')
    token = credentials['api_key']
    if not token or len(token) > 2048 or token != token.strip() or any(c.isspace() for c in token):
        raise HTTPException(422, 'Enter a valid Samsara API token without spaces.')
    try:
        result = client.request('GET', 'https://api.samsara.com/me', client.headers('bearer', token))
    except client.TmsError as failure:
        message = {
            'UNAUTHORIZED': 'Samsara rejected this token. Check that it is valid and has not been revoked.',
            'FORBIDDEN': 'Enable Read Org Information under Setup & Administration for this Samsara token.',
            'RATE_LIMITED': 'Samsara is limiting requests. Wait a moment and test again.',
        }.get(failure.code, 'Could not verify the Samsara account. Please try again.')
        raise HTTPException(400, message) from None
    data = result.get('data') if isinstance(result, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get('id'), str) or not data['id'].strip() or len(data['id']) > 200:
        raise HTTPException(400, 'Samsara returned an unexpected account response. The connection was not saved.')
    name = data.get('name')
    if not isinstance(name, str) or not name.strip() or len(name) > 160:
        raise HTTPException(400, 'Samsara returned an unexpected account response. The connection was not saved.')
    return data['id'], name


HOS_PAGES = 10
MS_PER_MINUTE = 60_000


def hos_clocks(credentials) -> list[dict]:
    """Every driver's current clocks: [{'driver_name', 'duty_status', 'drive_minutes', 'shift_minutes', 'cycle_minutes'}].
    Raises client.TmsError when Samsara is unreachable or refuses; malformed rows are skipped."""
    auth, rows, after = client.headers('bearer', credentials['api_key']), [], None
    for _ in range(HOS_PAGES):
        payload = client.request('GET', client.url('https://api.samsara.com', '/fleet/hos/clocks', {'after': after} if after else None), auth)
        for item in (payload or {}).get('data') or []:
            row = clock_row(item)
            if row: rows.append(row)
        page = (payload or {}).get('pagination') or {}
        after = page.get('endCursor') if page.get('hasNextPage') else None
        if not after: break
    return rows


def clock_row(item) -> dict | None:
    if not isinstance(item, dict): return None
    driver, clocks = item.get('driver') or {}, item.get('clocks') or {}
    name = driver.get('name') if isinstance(driver, dict) else None
    if not isinstance(name, str) or not name.strip() or not isinstance(clocks, dict): return None
    def minutes(group, field):
        value = (clocks.get(group) or {}).get(field) if isinstance(clocks.get(group), dict) else None
        return max(0, int(value) // MS_PER_MINUTE) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    status = (item.get('currentDutyStatus') or {}).get('hosStatusType') if isinstance(item.get('currentDutyStatus'), dict) else None
    return {'driver_name': name.strip()[:160], 'duty_status': status if isinstance(status, str) else None,
        'drive_minutes': minutes('drive', 'driveRemainingDurationMs'), 'shift_minutes': minutes('shift', 'shiftRemainingDurationMs'),
        'cycle_minutes': minutes('cycle', 'cycleRemainingDurationMs')}
