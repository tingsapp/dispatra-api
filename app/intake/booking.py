"""Deterministic step after extraction: map facts onto the shared `Booking` contract and list what is missing.

Nothing here guesses. Units are converted exactly. A map lookup enriches a complete Canada/US address with
coordinates when it is available, but a temporary lookup failure must not make an otherwise complete address
unprocessable. The result is validated by the same `Booking` schema the portals use.
"""
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4
from zoneinfo import ZoneInfo
from pydantic import ValidationError
from app import regions
from app.operations.pricing import PARCEL_PIECE_KG, PARCEL_TOTAL_KG
from app.operations.schemas import Booking
from .geocode import same_city

KG_PER_LB, CM_PER_IN = Decimal('0.45359237'), Decimal('2.54')
COUNTRY_NAMES = {'CA': 'Canada', 'US': 'USA'}


def province(value):
    return regions.province(value)


def postal(value):
    return regions.postal(value)


DAY = re.compile(r'\s*\d{4}-\d{2}-\d{2}\s*')


def moment(value, zone):
    """A date and time; a bare date is no time (never midnight)."""
    if not value or DAY.fullmatch(value): return None
    try: parsed = datetime.fromisoformat(value)
    except ValueError: return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)).isoformat()


def measure(value, factor=Decimal('1')):
    if value is None or value <= 0: return None
    return str((Decimal(str(value)) * factor).quantize(Decimal('0.01'), ROUND_HALF_UP))


def pick(value, options):
    """Exact code or name match among active catalogue entries; never a fuzzy guess."""
    text = (value or '').strip().lower()
    return next((o['id'] for o in options if text and text in {o['code'].lower(), o['name'].lower()}), None)


def best_vehicle_type(items, options, requested=None):
    """Use an explicit catalogue match; otherwise Cargo Van is the deliberate default.

    Cargo capacity does not grant permission to infer a different type. Refrigerated,
    flatbed and trailer equipment are operational requirements, not size upgrades.
    """
    selected = pick(requested, options)
    if selected: return selected
    # An unspecified shipment starts with the company's standard Cargo Van. A
    # dispatcher may choose another type later, or the extractor may pass through
    # a vehicle type specifically stated in the email.
    general = [item for item in options if item['code'].startswith('veh_')]
    cargo_van = next((item for item in general if item['code'] == 'veh_1_ton'), None)
    return cargo_van['id'] if cargo_van else (general[0]['id'] if general else (options[0]['id'] if options else None))


def load_size(extraction, items):
    """FTL only when the email asks for a whole or exclusive vehicle. Otherwise Small parcel when every piece has a stated
    weight, no pallet and the parcel limits of `pricing.suggested_load_size`, and no vehicle type is requested (Small parcel
    books none); else LTL."""
    if extraction.full_truckload: return 'FTL'
    if extraction.vehicle_type or not items: return 'LTL'
    if any(i['weight_kg'] is None or not i['quantity'] or i['pallets'] for i in items): return 'LTL'
    weights = [(Decimal(i['weight_kg']), i['quantity']) for i in items]
    parcel = all(weight <= PARCEL_PIECE_KG for weight, _ in weights) and sum(w * q for w, q in weights) <= PARCEL_TOTAL_KG
    return 'SMALL_PARCEL' if parcel else 'LTL'


def offered(options, size):
    """Vehicle types offered for a load size (Settings → Vehicle Types); records without the field offer both."""
    return [o for o in options if size in (o.get('load_sizes') or ['FTL', 'LTL'])]


def package_type(item, options, default=None):
    """The extracted catalogue match; otherwise a palletized item is the Pallet type, then the company Default.

    The type only describes the item: the email's quantity, weight, size and pallet count stay authoritative."""
    selected = pick(item.package_type, options)
    if selected: return selected
    pallet = next((o['id'] for o in options if o['code'].upper() == 'PALLET'), None) if (item.pallets_each or 0) > 0 else None
    return pallet or (default if any(o['id'] == default for o in options) else None)


def address(stop, number, context, verify, missing):
    label = 'Pickup address' if stop.kind == 'PICKUP' else 'Delivery address'
    if stop.use_shipper_warehouse and stop.kind == 'PICKUP':
        if context['shipper'] and context['shipper'].get('warehouse'): return dict(context['shipper']['warehouse'])
        missing.append(f"{label}: the Shipper's warehouse address")
        return None
    found = stop.address
    street, city = (found.street or '').strip() if found else '', (found.city or '').strip() if found else ''
    code, zip_code = province(found.province if found else None), postal(found.postal_code if found else None)
    country = regions.country(code, zip_code)
    if code and zip_code and not country: code = zip_code = None  # A province/state and postal code from different countries.
    if street and city:
        text = ', '.join(value for value in [street, city, ' '.join(value for value in [code, zip_code] if value), COUNTRY_NAMES.get(country)] if value)
        verified = verify(text, zip_code or '')
        if verified:
            resolved_city = verified.get('city') or city
            resolved_province = verified.get('province') or code
            resolved_postal = verified.get('postal_code') or zip_code
            resolved_country = verified.get('country') or regions.country(resolved_province, resolved_postal)
            if same_city(city, resolved_city) and (not code or code == resolved_province) and (not country or country == resolved_country) and resolved_province and resolved_postal:
                return {'text': verified['text'], 'city': resolved_city, 'province': resolved_province, 'postal_code': resolved_postal, 'country': resolved_country,
                    'latitude': verified['latitude'], 'longitude': verified['longitude']}
    if not (street and city and code and zip_code):
        missing.append(f'{label} is incomplete. Add street, city, province or state, and postal or ZIP code.')
        text = ', '.join(value for value in [street, city, ' '.join(value for value in [code or (found.province if found else ''), zip_code or (found.postal_code if found else '')] if value)] if value)
        return {'text': text, 'city': city, 'province': code or (found.province or '' if found else ''),
            'postal_code': zip_code or (found.postal_code or '' if found else ''), 'country': country or 'CA'} if text else None
    text = f'{street}, {city}, {code} {zip_code}, {COUNTRY_NAMES[country]}'
    # The external map service is an enrichment, not the authority for a stated
    # Canada/US street address.  Do not leave a shipment in review forever when
    # that service is unavailable but the sender gave a deliverable address.
    # Requiring a civic number avoids treating a road or neighbourhood alone as
    # a complete street address.
    if re.match(r'^\s*\d+[A-Za-z0-9 -]*\s+\S', street):
        return {'text': text, 'city': city, 'province': code, 'postal_code': zip_code, 'country': country}
    missing.append(f'{label} could not be verified on the map. Choose a complete suggested address or add its postal or ZIP code.')
    return {'text': text, 'city': city, 'province': code, 'postal_code': zip_code, 'country': country}


SAME_DAY_PICKUP = time(7)  # The order form's default pickup time for a date picked without one (client SAME_DAY_PICKUP).


def untimed_pickup(extraction, service, context, zone, now):
    """Like the order form, a service without a time window (Same-Day, Direct) needs no pickup time: with no date the order is
    ready when it is placed (the next minute); a date alone means 07:00 that day, or the next minute once 07:00 has passed.
    A past date stays missing."""
    offered = next((s for s in context['services'] if s['id'] == service), None)
    if not offered or offered.get('window_hours'): return None
    ready = (now or datetime.now(timezone.utc)).astimezone(zone).replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = next((value.strip() for value in (extraction.scheduled_at, extraction.pickup_date) if value and DAY.fullmatch(value)), None)
    if day is None: return ready.isoformat()
    try: requested = datetime.combine(date.fromisoformat(day), SAME_DAY_PICKUP, zone)
    except ValueError: return None
    if requested.date() < ready.date(): return None
    return max(requested, ready).isoformat()


def build(extraction, context, verify, now=None):
    """Return (draft, missing). `draft` is a JSON Booking body; it is complete only when `missing` is empty.
    Without a matched Shipper (`context['shipper']` is None) the draft has no Shipper and no warehouse pickup address."""
    zone, missing = ZoneInfo(context['time_zone']), []
    # A full truckload has no service level and no package weights or sizes: the vehicle type's payload and space apply.
    full = extraction.full_truckload
    service = None if full else pick(extraction.service, context['services'])
    if service is None and not full: missing.append('Service level')
    shipper = context['shipper'] or {}
    contact = shipper.get('contact_name') or shipper.get('name') or shipper.get('company_name') or ''
    stops = []
    for number, stop in enumerate(extraction.stops, 1):
        place = address(stop, number, context, verify, missing)
        stops.append({'id': str(uuid4()), 'kind': stop.kind, 'address': place,
            'contact_name': (stop.contact_name or contact)[:160], 'phone': (stop.phone or shipper.get('phone') or '')[:50], 'instructions': (stop.instructions or '')[:2000],
            'window_start': moment(stop.window_start, zone), 'window_end': moment(stop.window_end, zone)})
    pickups = [s for s in stops if s['kind'] == 'PICKUP']
    dropoffs = [s for s in stops if s['kind'] == 'DROPOFF']
    if not pickups: missing.append('Pickup address')
    if not dropoffs: missing.append('Delivery address')
    scheduled = (moment(extraction.scheduled_at, zone) or next((s['window_start'] for s in pickups if s['window_start']), None)
        or untimed_pickup(extraction, service, context, zone, now))
    if scheduled is None: missing.append('Pickup date and time')
    items = []
    for number, item in enumerate(extraction.items, 1):
        label = f'Item {number}'
        def stop_id(index, kind, fallback):
            if 0 <= index < len(stops) and stops[index]['kind'] == kind: return stops[index]['id']
            return fallback[0]['id'] if len(fallback) == 1 else None
        pickup_id, delivery_id = stop_id(item.pickup_index, 'PICKUP', pickups), stop_id(item.delivery_index, 'DROPOFF', dropoffs)
        if (pickups and dropoffs) and not (pickup_id and delivery_id): missing.append(f'{label}: which pickup and delivery it belongs to')
        weight_unit = item.weight_unit or context.get('weight_unit')
        dimension_unit = item.dimension_unit or context.get('dimension_unit')
        weight = measure(item.weight_each, KG_PER_LB if weight_unit == 'lb' else Decimal('1')) if weight_unit else None
        factor = CM_PER_IN if dimension_unit == 'in' else Decimal('1')
        sizes = [measure(v, factor) if dimension_unit else None for v in (item.length, item.width, item.height)]
        if not item.quantity or item.quantity < 1: missing.append(f'{label}: quantity')
        if weight is None and not full: missing.append(f'{label}: weight')
        if None in sizes and not full: missing.append(f'{label}: length, width and height')
        type_id = package_type(item, context.get('package_types', []), context.get('default_package_type_id'))
        pallet_type = any(o['id'] == type_id and o['code'].upper() == 'PALLET' for o in context.get('package_types', []))
        items.append({'id': str(uuid4()), 'pickup_id': pickup_id, 'delivery_id': delivery_id, 'quantity': item.quantity,
            'weight_kg': weight, 'length_cm': sizes[0], 'width_cm': sizes[1], 'height_cm': sizes[2],
            # Qty is the pallet count (2026-12-10): a palletized piece is one pallet, as the order form books it.
            'pallets': 1 if pallet_type or (item.pallets_each or 0) > 0 else 0, 'package_type_id': type_id, 'fragile': item.fragile, 'dangerous_goods': item.dangerous_goods,
            'description': (item.description or '')[:2000]})
    if not items: missing.append('Items: quantity, weight and dimensions')
    linked = {i['pickup_id'] for i in items} | {i['delivery_id'] for i in items}
    for stop in stops:
        if stop['id'] not in linked and items:
            label = 'Pickup address' if stop['kind'] == 'PICKUP' else 'Delivery address'
            missing.append(f'{label}: no item is picked up or delivered there')
    accessorials = []
    for requested in extraction.accessorials:
        identity = pick(requested, context.get('accessorials', []))
        if identity and not any(item['id'] == identity for item in accessorials): accessorials.append({'id': identity, 'quantity': '1'})
        elif not identity: missing.append(f'Requested additional service: {requested}')
    size = load_size(extraction, items)
    vehicle = None if size == 'SMALL_PARCEL' else best_vehicle_type(items, offered(context['vehicle_types'], size), extraction.vehicle_type)
    draft = {'shipper_id': context['shipper']['id'] if context['shipper'] else None, 'load_size': size, 'service_id': service,
        'vehicle_type_id': vehicle, 'scheduled_at': scheduled,
        'stops': stops, 'items': items, 'accessorials': accessorials, 'external_reference': (extraction.reference or '')[:160]}
    if not missing:
        try: Booking.model_validate(draft)
        except ValidationError as error:
            missing += sorted({'Booking: ' + str(e.get('msg', 'invalid value')).removeprefix('Value error, ') for e in error.errors()})
    return draft, list(dict.fromkeys(missing))
