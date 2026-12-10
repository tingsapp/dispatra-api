"""Dispatch geography is independent of commercial pricing zones."""
import math
from app.operations.calendar import day_bounds, opening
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


def zone_card(order):
    """The Order's frozen Zone Rate Card, whose zones also group stops for dispatch; None for other pricing methods."""
    snapshot = ((order.pricing or {}).get('context') or {}).get('card')
    return RateData.model_validate(snapshot) if snapshot and snapshot.get('method') == 'ZONE' else None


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


class HomeZone:
    """The Zone Rate Card zone of an Order's first pickup; vehicles whose parking address lies in it are home vehicles."""

    def __init__(self, card, zone_id):
        self.card, self.zone_id = card, zone_id
        self.name = next(z.name for z in card.zones if z.id == zone_id)

    def contains(self, address):
        return matching_zones(self.card, (address or {}).get('postal_code')) == {self.zone_id}


def morning_zone(order, config, at):
    """The HomeZone whose vehicles take this Order first, or None when the rule does not apply.

    The morning pass is today's pickups (or overdue ones) booked before today's opening time and priced with a
    Zone Rate Card; Orders booked after opening or priced by distance, fixed amount or hour are dispatched by
    location, capacity and workload alone. The Order's frozen pricing card and its first pickup decide the zone; a
    pickup outside every card zone has none.
    """
    if order.created_at >= opening(config, at) or order.scheduled_at >= day_bounds(config, at)[1]: return None
    snapshot = ((order.pricing or {}).get('context') or {}).get('card')
    if not snapshot or snapshot.get('method') != 'ZONE': return None
    card = RateData.model_validate(snapshot)
    pickup = next((s['address'] for s in order.facts['stops'] if s['kind'] == 'PICKUP'), {})
    ids = matching_zones(card, pickup.get('postal_code'))
    return HomeZone(card, ids.pop()) if len(ids) == 1 else None
