"""Resolve an emailed Canada/US street/city with one precise Google match. Supplied postal codes
must agree (a Canadian code within the same forward sortation area keeps the sender's code); missing
province/postal code comes from the map, never a guess."""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from app import regions

PRECISE = {'ROOFTOP', 'RANGE_INTERPOLATED'}
COUNTRIES = {'CA', 'US'}


def same_city(supplied, resolved):
    """Allow one spelling edit only after a unique precise map match (Bunaby -> Burnaby)."""
    left, right = supplied.strip().casefold(), resolved.strip().casefold()
    if left == right: return True
    if min(len(left), len(right)) < 5 or abs(len(left) - len(right)) > 1: return False
    if len(left) == len(right):
        differences = [i for i, (a, b) in enumerate(zip(left, right)) if a != b]
        return len(differences) == 1 or (len(differences) == 2 and differences[1] == differences[0] + 1
            and left[differences[0]] == right[differences[1]] and left[differences[1]] == right[differences[0]])
    shorter, longer = sorted((left, right), key=len)
    return any(longer[:i] + longer[i + 1:] == shorter for i in range(len(longer)))


def _postal(value):
    return ''.join(value.split()).upper()


def _same_postal(resolved, supplied):
    """Equal codes; a US ZIP+4 agrees with its five-digit ZIP."""
    left, right = _postal(resolved).replace('-', ''), _postal(supplied).replace('-', '')
    return left == right or (left[:5].isdigit() and left[:5] == right[:5])


def _same_area(resolved, supplied):
    """Two Canadian codes in one forward sortation area (V7A 4E7 / V7A 4E8): the map's last three characters
    are often off for a unit or a new building, while the civic number and city still fix the place."""
    left, right = regions.postal(resolved, 'CA'), regions.postal(supplied, 'CA')
    return bool(left and right and left[:3] == right[:3])


def civic(text):
    """Street numbers the map may report for an address: "110-11388 No. 5 Rd", "#110 - 11388 ..." and "Unit 110, 11388 ..."
    put the unit first, so the civic number is 11388 (or the whole hyphenated number, as in Queens, NY)."""
    if match := re.match(r'\s*(?:(?:unit|suite|ste|apt|apartment|#)\.?\s*)?([0-9]+[A-Za-z]?)\s*-\s*(\d+)\b', text, re.I):
        return {match[2], f'{match[1]}-{match[2]}'}
    if match := re.match(r'\s*(?:unit|suite|ste|apt|apartment|#)\.?\s*[0-9A-Za-z]+\s*,?\s+(\d+)\b', text, re.I): return {match[1]}
    if match := re.match(r'\s*(\d+)\b', text): return {match[1]}
    return None


STREET_WORDS = {'st': 'street', 'ave': 'avenue', 'av': 'avenue', 'rd': 'road', 'dr': 'drive', 'blvd': 'boulevard', 'pl': 'place',
    'cres': 'crescent', 'cr': 'crescent', 'ct': 'court', 'hwy': 'highway', 'pkwy': 'parkway', 'ln': 'lane', 'sq': 'square', 'terr': 'terrace',
    'w': 'west', 'e': 'east', 'n': 'north', 's': 'south', 'nw': 'northwest', 'ne': 'northeast', 'sw': 'southwest', 'se': 'southeast'}
UNIT_AND_NUMBER = re.compile(r'^\s*(?:(?:unit|suite|ste|apt|apartment|#)\.?\s*[0-9A-Za-z]+\s*,?\s+)?#?[0-9]+[A-Za-z]?(?:\s*-\s*\d+)?\s+', re.I)


def _street_words(value):
    return [STREET_WORDS.get(word, word) for word in re.findall(r'[a-z0-9]+', value.casefold())]


def _same_street(text, route, city):
    """The map's street and city are the ones the sender wrote ("800 Robson St, Vancouver"; W Mall = West Mall)."""
    parts = [part.strip() for part in UNIT_AND_NUMBER.sub('', text, count=1).split(',')]
    street = parts[0]
    return bool(route and street and _street_words(street) == _street_words(route)
        and any(part.casefold() == city.strip().casefold() for part in parts[1:]))


def _country(postal_code):
    return regions.country(postal_code=postal_code)


def _components(postal_code):
    """A supplied postal/ZIP code fixes the country. Google ANDs component filters, so without one the
    candidate check alone keeps matches in Canada or the US."""
    country = _country(postal_code)
    return {'components': f'country:{country}'} if country else {}


def _one(candidates):
    unique = {(row['latitude'], row['longitude'], row['postal_code']): row for row in candidates}
    return next(iter(unique.values())) if len(unique) == 1 else None


def _candidate(*, text, postal_code, number, formatted, city, province, postal, street_number, country, latitude, longitude, route=''):
    if country not in COUNTRIES or not postal or not city or not province or not street_number: return None
    if postal_code and not _same_postal(postal, postal_code):
        if _same_area(postal, postal_code): formatted, postal = text, regions.postal(postal_code, 'CA')
        # A mistyped postal code on an exact civic number, street and city: the street address is the authority,
        # and the map's code replaces the wrong one. Any other mismatch stays unplaced for review.
        elif not (number and _same_street(text, route, city)): return None
    if number and street_number not in number: return None
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)): return None
    return {'text': (formatted or text)[:500], 'latitude': latitude, 'longitude': longitude,
        'city': city, 'province': province, 'postal_code': postal, 'country': country}


def _geocoding(text, postal_code, key):
    query = urllib.parse.urlencode({'address': text, **_components(postal_code), 'key': key})
    try:
        with urllib.request.urlopen('https://maps.googleapis.com/maps/api/geocode/json?' + query, timeout=15) as response:
            result = json.loads(response.read(1_000_000))
    except (OSError, ValueError): return None
    candidates = []
    number = civic(text)
    for match in result.get('results', []) if result.get('status') == 'OK' else []:
        geometry = match.get('geometry', {})
        parts = match.get('address_components', [])
        def part(kind, short=False):
            return next((component.get('short_name' if short else 'long_name', '') for component in parts if kind in component.get('types', [])), '')
        postal = part('postal_code')
        city = part('locality') or part('postal_town')
        province = part('administrative_area_level_1', True)
        if match.get('partial_match') or geometry.get('location_type') not in PRECISE or part('country', True) not in COUNTRIES: continue
        location = geometry.get('location', {})
        candidate = _candidate(text=text, postal_code=postal_code, number=number, formatted=match.get('formatted_address'),
            city=city, province=province, postal=postal, street_number=part('street_number'), country=part('country', True),
            latitude=location.get('lat'), longitude=location.get('lng'), route=part('route', True))
        if candidate: candidates.append(candidate)
    return _one(candidates)


def _places(text, postal_code, key):
    """Resolve one Canada/US street address through Places Text Search (New).

    Routes keys frequently enable this endpoint while not being authorized for
    the legacy Geocoding API. It provides the same exact fields we need without
    exposing the server key to the browser.
    """
    request = urllib.request.Request('https://places.googleapis.com/v1/places:searchText',
        data=json.dumps({'textQuery': text, **({'regionCode': _country(postal_code)} if _country(postal_code) else {})}).encode(),
        headers={'Content-Type': 'application/json', 'X-Goog-Api-Key': key,
            'X-Goog-FieldMask': 'places.formattedAddress,places.location,places.addressComponents'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read(1_000_000))
    except (OSError, ValueError): return None
    number = civic(text)
    candidates = []
    for match in result.get('places', []):
        parts = match.get('addressComponents', [])
        def part(kind, short=False):
            return next((component.get('shortText' if short else 'longText', '') for component in parts if kind in component.get('types', [])), '')
        location = match.get('location', {})
        candidate = _candidate(text=text, postal_code=postal_code, number=number, formatted=match.get('formattedAddress'),
            city=part('locality') or part('postal_town'), province=part('administrative_area_level_1', True), postal=part('postal_code'),
            street_number=part('street_number'), country=part('country', True), latitude=location.get('latitude'), longitude=location.get('longitude'),
            route=part('route', True))
        if candidate: candidates.append(candidate)
    return _one(candidates)


def verify(text, postal_code):
    """Return one precise Canada/US Google address match, or None."""
    geocoding_key = os.environ.get('GOOGLE_GEOCODING_API_KEY')
    routes_key = os.environ.get('GOOGLE_ROUTES_API_KEY')
    if geocoding_key:
        resolved = _geocoding(text, postal_code, geocoding_key)
        if resolved: return resolved
    # Use a server-side Places fallback for the existing Routes credential. The
    # fallback is deliberately not attempted with a browser-only Maps key.
    return _places(text, postal_code, routes_key) if routes_key else None
