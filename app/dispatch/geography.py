"""Dispatch geography: distances, directions and dispatch zones. Zones come from Zone Rate Cards whatever the Order's
pricing method, so distance, fixed and hourly Orders are dispatched by zone too."""
import math
from sqlalchemy import select
from app.operations.models import RateCard
from app.operations.pricing import matching_zones
from app.operations.schemas import RateData


def km(a, b):
    lat1, lat2 = math.radians(a['latitude']), math.radians(b['latitude'])
    h = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(math.radians(b['longitude']-a['longitude'])/2)**2
    return 6371 * 2 * math.asin(min(1, math.sqrt(h)))


def heading(a, b):
    lat1, lat2 = math.radians(a['latitude']), math.radians(b['latitude'])
    delta = math.radians(b['longitude']-a['longitude'])
    return round(math.degrees(math.atan2(math.sin(delta)*math.cos(lat2),
        math.cos(lat1)*math.sin(lat2)-math.sin(lat1)*math.cos(lat2)*math.cos(delta)))) % 360


def movement(points, target):
    if len(points) < 2: return 'UNKNOWN', None
    current = points[0]
    previous = next((p for p in points[1:] if (current.captured_at-p.captured_at).total_seconds() >= 15), None)
    if previous is None: return 'UNKNOWN', None
    moved = km(previous.data, current.data)*1000
    uncertainty = max(float(previous.data['accuracy_m']), float(current.data['accuracy_m']))
    if moved <= max(25, uncertainty): return 'STATIONARY', None
    bearing = heading(previous.data, current.data)
    towards = heading(current.data, target)
    angle = abs((bearing-towards+180) % 360-180)
    return ('APPROACHING' if angle < 60 else 'MOVING_AWAY' if angle > 120 else 'CROSSING'), bearing


def turn(a, b):
    """The smaller angle between two compass bearings, 0–180."""
    return abs((a-b+180) % 360-180)


# A trip shorter than MIN_TRIP_KM has no meaningful direction; NEAR_KM is "near the driver's path"; a pickup further than
# BEHIND_KM back the way the driver came means turning around.
MIN_TRIP_KM, NEAR_KM, BEHIND_KM = 2, 5, 3


def first_pickup(order):
    return next(s['address'] for s in order.facts['stops'] if s['kind'] == 'PICKUP')


def trip_bearing(order):
    """The Order's direction: its first pickup toward its farthest drop-off; None for a short trip."""
    start = first_pickup(order)
    end = max((s['address'] for s in order.facts['stops'] if s['kind'] == 'DROPOFF'), key=lambda a: km(start, a))
    return heading(start, end) if km(start, end) >= MIN_TRIP_KM else None


def corridor(orders):
    """A Route's direction: (bearing, first pickup) of its first Order that is not a short trip, so it stays fixed as later
    Orders join instead of swinging toward whichever stop is last; None for a Route of short trips."""
    first = next((o for o in orders if trip_bearing(o) is not None), None)
    return (trip_bearing(first), first_pickup(first)) if first else None


def alignment(driver_bearing, order, here):
    """SAME, SIDEWAYS or OPPOSITE: the driver's travel against the Order's trip; None when either has no direction.
    Going the same way still counts as sideways when the pickup lies well behind `here` (the driver, or a planned
    Route's start)."""
    trip = trip_bearing(order)
    if driver_bearing is None or trip is None: return None
    angle = turn(driver_bearing, trip)
    if angle >= 135: return 'OPPOSITE'
    pickup = first_pickup(order)
    behind = km(here, pickup) > BEHIND_KM and turn(driver_bearing, heading(here, pickup)) > 110
    return 'SAME' if angle <= 45 and not behind else 'SIDEWAYS'


def zone_card(order, company=None):
    """The zones an Order is dispatched by: the company's current dispatch zones (`company`), so postal codes added to a
    zone count for Orders priced before; without them, the Order's frozen Zone Rate Card."""
    if company is not None: return company
    snapshot = ((order.pricing or {}).get('context') or {}).get('card')
    return RateData.model_validate(snapshot) if snapshot and snapshot.get('method') == 'ZONE' else None


def company_zones(db, organization_id):
    """The company's dispatch zones: its default active Zone Rate Card, else the first active one by code; None without one."""
    row = db.scalar(select(RateCard).where(RateCard.organization_id == organization_id, RateCard.active.is_(True),
        RateCard.data['method'].astext == 'ZONE').order_by(RateCard.is_default.desc(), RateCard.code).limit(1))
    return RateData.model_validate(row.data) if row else None


def near(address, points, card=None):
    """Within NEAR_KM of any point, or in the same pricing zone as one; None when there is nothing to compare with."""
    if not points: return None
    ids = (lambda a: matching_zones(card, (a or {}).get('postal_code'))) if card else None
    here = ids(address) if ids else set()
    return any(km(address, p) <= NEAR_KM or (len(here) == 1 and ids(p) == here) for p in points)


def zone(address):
    if address.get('latitude') is None or address.get('longitude') is None: return None
    # Stable five-kilometre cells are soft grouping hints; route costs resolve border cases.
    lat, lon = address['latitude'], address['longitude']
    return f'Area {math.floor(lat*111/5)}:{math.floor(lon*111*math.cos(math.radians(lat))/5)}'


def zones(order):
    return {value for stop in order.facts['stops'] if (value := zone(stop['address'])) is not None}


def delivery_zone(order):
    return next((zone(s['address']) for s in order.facts['stops'] if s['kind']=='DROPOFF'), None)


def zone_id(card, address):
    """The one card zone holding `address` by postal code, or None (no card, no match, or an ambiguous one)."""
    ids = matching_zones(card, (address or {}).get('postal_code')) if card else set()
    return next(iter(ids)) if len(ids) == 1 else None


# Zone fit of a driver for an Order, best first. A RETURN_LOAD driver delivers in the Order's pickup zone and the Order
# drops off in the zone the vehicle parks in, so the driver does not come back empty.
ZONE_FITS = ('RETURN_LOAD', 'BOTH', 'ONE', 'NONE')


def zone_fit(card, order, parking, position, route_stops):
    """(fit, pickup zone name, drop-off zone names) of one driver; the Order's zones are its first pickup and every
    drop-off, and the fit is None when the Order has no zone.

    A driver with a Route keeps it to the zones it already delivers in: RETURN_LOAD as above; BOTH when the Route
    delivers in every drop-off zone and the pickup is in one of the driver's zones (where the vehicle parks, where the
    driver is, the Route's remaining stops); ONE when only the drop-off zones match; NONE when the Route delivers
    elsewhere, so a free driver comes first and one Route never collects every zone. A free driver's zones are where the
    vehicle parks and where the driver is: BOTH, ONE (the pickup or a drop-off) or NONE."""
    names = {z.id: z.name for z in card.zones} if card else {}
    pickup = zone_id(card, first_pickup(order))
    drops = {z for s in order.facts['stops'] if s['kind'] == 'DROPOFF' and (z := zone_id(card, s['address']))}
    if pickup is None and not drops: return None, None, []
    home = zone_id(card, parking)
    mine = ({home, zone_id(card, position)} | {zone_id(card, s['address']) for s in route_stops}) - {None}
    delivering = {zone_id(card, s['address']) for s in route_stops if s['kind'] == 'DROPOFF'} - {None}
    if route_stops:
        if pickup in delivering and home and drops == {home}: fit = 'RETURN_LOAD'
        elif drops and drops <= delivering: fit = 'BOTH' if pickup in mine else 'ONE'
        else: fit = 'NONE'
    elif pickup in mine and drops and drops <= mine: fit = 'BOTH'
    elif pickup in mine or drops & mine: fit = 'ONE'
    else: fit = 'NONE'
    return fit, names.get(pickup), sorted(names[z] for z in drops)
