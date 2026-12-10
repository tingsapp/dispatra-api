"""Direction dispatch: a Route's fixed corridor against the Order's trip, pickup and drop-off near the driver's path, and the
direction tier that ranks same-direction Routes first, free drivers next, and sideways then opposite Routes last without
refusing anyone."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from app.dispatch import geography
from app.dispatch.candidates import way_fact
from app.dispatch.geography import alignment, corridor, near, trip_bearing, turn
from app.dispatch.policy import direction_tier, ordered

# About 11 km apart along a north-south line in Vancouver.
SOUTH, NORTH = {'latitude': 49.20, 'longitude': -123.10}, {'latitude': 49.30, 'longitude': -123.10}
MIDDLE = {'latitude': 49.25, 'longitude': -123.10}
# About 11 km east and south-east of SOUTH.
EAST, SOUTHEAST = {'latitude': 49.20, 'longitude': -122.95}, {'latitude': 49.13, 'longitude': -122.98}


def order(pickup, *drops):
    return SimpleNamespace(pricing={}, facts={'stops': [{'id': 'p', 'kind': 'PICKUP', 'address': pickup}] + [
        {'id': f'd{i}', 'kind': 'DROPOFF', 'address': d} for i, d in enumerate(drops)]})


def stop(address, kind='DROPOFF'):
    return {'kind': kind, 'address': address}


def candidate(name, extra, score=10, **metrics):
    return dict(driver_id=name, driver_number=name, score=score, facts=['feasible'], metrics=dict({'extra_minutes': extra, 'route_orders': 0, **metrics}))


class DirectionTests(unittest.TestCase):
    def test_bearings(self):
        self.assertEqual(turn(350, 10), 20)
        self.assertEqual(turn(0, 180), 180)
        self.assertEqual(trip_bearing(order(SOUTH, NORTH)), 0)
        self.assertIsNone(trip_bearing(order(SOUTH, {'latitude': 49.205, 'longitude': -123.10})))  # under 2 km

    def test_route_corridor_is_its_first_long_order_and_stays_fixed(self):
        short = order(SOUTH, {'latitude': 49.205, 'longitude': -123.10})
        self.assertEqual(corridor([short, order(SOUTH, NORTH), order(SOUTH, EAST)]), (0, SOUTH))
        self.assertEqual(corridor([order(SOUTH, EAST), order(SOUTH, NORTH)])[0], 90)
        self.assertIsNone(corridor([short]))
        self.assertIsNone(corridor([]))

    def test_alignment(self):
        self.assertEqual(alignment(0, order(SOUTH, NORTH), SOUTH), 'SAME')
        self.assertEqual(alignment(180, order(SOUTH, NORTH), SOUTH), 'OPPOSITE')
        self.assertEqual(alignment(90, order(SOUTH, NORTH), SOUTH), 'SIDEWAYS')
        # Same way, but the pickup is 5 km back the way the driver came: they would have to turn around.
        self.assertEqual(alignment(0, order(SOUTH, NORTH), MIDDLE), 'SIDEWAYS')
        self.assertIsNone(alignment(None, order(SOUTH, NORTH), SOUTH))

    def test_near_by_distance_or_zone(self):
        self.assertTrue(near(SOUTH, [MIDDLE, {'latitude': 49.21, 'longitude': -123.10}]))
        self.assertFalse(near(SOUTH, [NORTH]))
        self.assertIsNone(near(SOUTH, []))
        with patch.object(geography, 'matching_zones', side_effect=lambda card, postal: {'Z1'} if postal in ('A', 'B') else set()):
            self.assertTrue(near({**SOUTH, 'postal_code': 'A'}, [{**NORTH, 'postal_code': 'B'}], card=object()))
            self.assertFalse(near({**SOUTH, 'postal_code': 'A'}, [{**NORTH, 'postal_code': 'C'}], card=object()))


class DirectionTierTests(unittest.TestCase):
    def test_same_direction_route_ranks_first_within_fifteen_minutes(self):
        way = candidate('way', 20, heading_match='SAME', on_the_way=True, route_orders=1)
        quick = candidate('quick', 8)
        self.assertEqual([c['driver_id'] for c in ordered([quick, way])], ['way', 'quick'])
        slow = candidate('slow', 24, heading_match='SAME', on_the_way=True, route_orders=1)
        self.assertEqual(direction_tier(slow, [quick, slow]), 1)
        self.assertEqual(ordered([slow, quick])[0]['driver_id'], 'quick')
        # A cheap sideways insertion does not set the bar that a same-direction Route is measured against.
        across = candidate('across', 1, heading_match='SIDEWAYS', route_orders=2)
        self.assertEqual(direction_tier(way, [way, quick, across]), 0)

    def test_sideways_route_goes_to_a_free_driver_even_when_joining_is_cheaper(self):
        # Route of one long Order heading east; the new Order heads north from the same pickup.
        lane = corridor([order(SOUTH, EAST)])
        self.assertEqual(alignment(lane[0], order(SOUTH, NORTH), lane[1]), 'SIDEWAYS')
        self.assertEqual(alignment(lane[0], order(SOUTH, SOUTHEAST), lane[1]), 'SAME')
        across = candidate('across', 3, score=5, heading_match='SIDEWAYS', route_orders=1)
        free = candidate('free', 30, score=40)
        self.assertEqual([c['driver_id'] for c in ordered([across, free])], ['free', 'across'])
        self.assertEqual(ordered([across])[0]['driver_id'], 'across')

    def test_opposite_route_ranks_after_sideways_and_free_drivers(self):
        back = candidate('back', 2, heading_match='OPPOSITE', route_orders=1)
        across = candidate('across', 4, heading_match='SIDEWAYS', route_orders=1)
        idle = candidate('idle', 25)
        self.assertEqual([c['driver_id'] for c in ordered([back, across, idle])], ['idle', 'across', 'back'])
        self.assertEqual(ordered([back])[0]['driver_id'], 'back')

    def test_planned_route_measures_behind_from_its_start_not_the_parked_vehicle(self):
        # Parked 11 km north of the Route's pickup: the trip north is not "behind" a Route that starts at that pickup.
        lane = corridor([order(SOUTH, NORTH)])
        self.assertEqual(alignment(lane[0], order(SOUTH, MIDDLE), lane[1]), 'SAME')
        self.assertEqual(alignment(lane[0], order(SOUTH, MIDDLE), NORTH), 'SIDEWAYS')

    def test_morning_home_zone_still_comes_first(self):
        away = candidate('away', 5, heading_match='SAME', on_the_way=True, home_zone_match=False, route_orders=1)
        home = candidate('home', 30, heading_match='OPPOSITE', home_zone_match=True, route_orders=1)
        self.assertEqual(ordered([away, home])[0]['driver_id'], 'home')

    def test_reason_lines(self):
        trip = order(SOUTH, NORTH)
        self.assertEqual(way_fact(trip, 'SAME', True, True, True), 'On the way: same direction, pickup and drop-off near the route')
        self.assertEqual(way_fact(trip, 'SAME', True, True, None), 'On the way: same direction, pickup nearby')
        self.assertEqual(way_fact(trip, 'SAME', False, True, False), 'Same direction, but the drop-off is off the route')
        self.assertEqual(way_fact(trip, 'SIDEWAYS', False, True, None), 'Route heads across the order’s direction; ranked after drivers with no route')
        self.assertEqual(way_fact(trip, 'OPPOSITE', False, True, None), 'Route heads the opposite way; ranked last')
        self.assertEqual(way_fact(trip, None, False, True, None), 'No route yet; any direction fits')
        self.assertEqual(way_fact(trip, None, False, True, None, routed=True), 'Route of short trips; no direction yet')
        self.assertEqual(way_fact(order(SOUTH, {'latitude': 49.205, 'longitude': -123.10}), None, False, True, None), 'Short trip; direction not counted')


if __name__ == '__main__': unittest.main()
