"""On-the-way dispatch: the driver's travel direction against the Order's trip, pickup and drop-off near the driver's path, and
the direction tier that ranks on-the-way drivers first and opposite-way drivers last without refusing anyone."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from app.dispatch import geography
from app.dispatch.candidates import way_fact
from app.dispatch.geography import alignment, near, travel_bearing, trip_bearing, turn
from app.dispatch.policy import direction_tier, ordered

# About 11 km apart along a north-south line in Vancouver.
SOUTH, NORTH = {'latitude': 49.20, 'longitude': -123.10}, {'latitude': 49.30, 'longitude': -123.10}
MIDDLE = {'latitude': 49.25, 'longitude': -123.10}


def order(pickup, *drops):
    return SimpleNamespace(pricing={}, facts={'stops': [{'id': 'p', 'kind': 'PICKUP', 'address': pickup}] + [
        {'id': f'd{i}', 'kind': 'DROPOFF', 'address': d} for i, d in enumerate(drops)]})


def stop(address, kind='DROPOFF'):
    return {'kind': kind, 'address': address}


def candidate(name, extra, score=10, **metrics):
    return dict(driver_id=name, driver_number=name, score=score, facts=['feasible'], metrics=dict(extra_minutes=extra, route_orders=0, **metrics))


class DirectionTests(unittest.TestCase):
    def test_bearings(self):
        self.assertEqual(turn(350, 10), 20)
        self.assertEqual(turn(0, 180), 180)
        self.assertEqual(trip_bearing(order(SOUTH, NORTH)), 0)
        self.assertIsNone(trip_bearing(order(SOUTH, {'latitude': 49.205, 'longitude': -123.10})))  # under 2 km

    def test_driver_heads_for_the_end_of_their_route_else_their_gps_heading(self):
        self.assertEqual(travel_bearing(SOUTH, [stop(MIDDLE, 'PICKUP'), stop(NORTH)], gps_bearing=90), 0)
        self.assertEqual(travel_bearing(SOUTH, [], gps_bearing=90), 90)
        self.assertIsNone(travel_bearing(SOUTH, [], gps_bearing=None))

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
    def test_on_the_way_driver_ranks_first_within_fifteen_minutes(self):
        way = candidate('way', 20, heading_match='SAME', on_the_way=True)
        quick = candidate('quick', 8)
        self.assertEqual([c['driver_id'] for c in ordered([quick, way])], ['way', 'quick'])
        slow = candidate('slow', 24, heading_match='SAME', on_the_way=True)
        self.assertEqual(direction_tier(slow, [quick, slow]), 1)
        self.assertEqual(ordered([slow, quick])[0]['driver_id'], 'quick')

    def test_opposite_way_driver_ranks_last_but_still_takes_the_order_alone(self):
        back = candidate('back', 2, heading_match='OPPOSITE')
        idle = candidate('idle', 25)
        self.assertEqual([c['driver_id'] for c in ordered([back, idle])], ['idle', 'back'])
        self.assertEqual(ordered([back])[0]['driver_id'], 'back')

    def test_morning_home_zone_still_comes_first(self):
        away = candidate('away', 5, heading_match='SAME', on_the_way=True, home_zone_match=False)
        home = candidate('home', 30, heading_match='OPPOSITE', home_zone_match=True)
        self.assertEqual(ordered([away, home])[0]['driver_id'], 'home')

    def test_reason_lines(self):
        trip = order(SOUTH, NORTH)
        self.assertEqual(way_fact(trip, 'SAME', True, True, True), 'On the way: same direction, pickup and drop-off near the route')
        self.assertEqual(way_fact(trip, 'SAME', True, True, None), 'On the way: same direction, pickup nearby')
        self.assertEqual(way_fact(trip, 'SAME', False, True, False), 'Same direction, but the drop-off is off the route')
        self.assertEqual(way_fact(trip, 'OPPOSITE', False, True, None), 'Heading the opposite way; ranked after drivers going this way')
        self.assertEqual(way_fact(trip, None, False, True, None), 'No travel direction yet (parked, no route)')
        self.assertEqual(way_fact(order(SOUTH, {'latitude': 49.205, 'longitude': -123.10}), None, False, True, None), 'Short trip; direction not counted')


if __name__ == '__main__': unittest.main()
