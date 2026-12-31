"""Dispatch geography: distances, directions and soft area cells. Pricing zones were retired with local-delivery
rate cards (2026-12-31)."""
import math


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


def near(address, points):
    """Within NEAR_KM of any point; None when there is nothing to compare with."""
    if not points: return None
    return any(km(address, p) <= NEAR_KM for p in points)


def zone(address):
    if address.get('latitude') is None or address.get('longitude') is None: return None
    # Stable five-kilometre cells are soft grouping hints; route costs resolve border cases.
    lat, lon = address['latitude'], address['longitude']
    return f'Area {math.floor(lat*111/5)}:{math.floor(lon*111*math.cos(math.radians(lat))/5)}'


def zones(order):
    return {value for stop in order.facts['stops'] if (value := zone(stop['address'])) is not None}


def delivery_zone(order):
    return next((zone(s['address']) for s in order.facts['stops'] if s['kind']=='DROPOFF'), None)
