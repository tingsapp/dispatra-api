"""ELD hours of service in driver matching (2026-12-31): Samsara clocks parsing and the matching rule."""
import unittest
from unittest.mock import patch
from app.connectors import hos, samsara


class SamsaraClocks(unittest.TestCase):
    def test_reads_every_page_and_skips_malformed_rows(self):
        pages = [{'data': [{'driver': {'id': '1', 'name': ' Dana  Lee '}, 'currentDutyStatus': {'hosStatusType': 'driving'},
                    'clocks': {'drive': {'driveRemainingDurationMs': 39_600_000}, 'shift': {'shiftRemainingDurationMs': 50_400_000},
                        'cycle': {'cycleRemainingDurationMs': 252_000_000}}}, {'driver': {}}, 'bad'],
                  'pagination': {'endCursor': 'c2', 'hasNextPage': True}},
                 {'data': [{'driver': {'name': 'Sam'}, 'clocks': {'drive': {'driveRemainingDurationMs': 'x'}}}], 'pagination': {'hasNextPage': False}}]
        seen = []
        def fake(method, target, auth): seen.append(target); return pages[len(seen) - 1]
        with patch.object(samsara.client, 'request', side_effect=fake):
            rows = samsara.hos_clocks({'api_key': 'token'})
        self.assertEqual(seen, ['https://api.samsara.com/fleet/hos/clocks', 'https://api.samsara.com/fleet/hos/clocks?after=c2'])
        self.assertEqual(rows[0], {'driver_name': 'Dana  Lee', 'duty_status': 'driving', 'drive_minutes': 660, 'shift_minutes': 840, 'cycle_minutes': 4200})
        self.assertEqual(rows[1]['drive_minutes'], None)
        self.assertEqual(len(rows), 2)


class MatchingRule(unittest.TestCase):
    def test_names_match_ignoring_case_and_spaces(self):
        self.assertEqual(hos.key(' Dana  LEE'), hos.key('dana lee'))

    def test_tightest_clock_decides(self):
        clock = hos.Clock(drive_minutes=300, shift_minutes=120, cycle_minutes=None)
        self.assertEqual(clock.driving_left(), 120)
        # 175 km to the pickup is about 150 min of driving: more than the 120 left.
        unable, fact, penalty = hos.assess(clock, 175, 600)
        self.assertIn('Not enough driving hours', unable)
        self.assertEqual((fact, penalty), (None, 0))

    def test_enough_to_reach_pickup_but_not_deliver_ranks_lower(self):
        unable, fact, penalty = hos.assess(hos.Clock(400, 600, 3000), 70, 900)
        self.assertIsNone(unable)
        self.assertEqual(fact, 'ELD: 6 h 40 min driving left; needs a rest break before delivery')
        self.assertEqual(penalty, 10)
        self.assertEqual(hos.assess(hos.Clock(660, 840, 4200), 10, 200), (None, 'ELD: 11 h 00 min driving left', 0))

    def test_no_clock_changes_nothing(self):
        self.assertEqual(hos.assess(None, 50, 100), (None, None, 0))
        self.assertEqual(hos.assess(hos.Clock(None, None, None), 50, 100), (None, None, 0))

    def test_unreadable_eld_gives_no_hours(self):
        class Rows(list):
            def all(self): return list(self)
        row = type('Row', (), {'provider': 'samsara', 'paused': False, 'credentials': 'sealed'})()
        db = type('Db', (), {'scalars': lambda self, query: Rows([row])})()
        hos._cache.clear()
        with patch.object(hos.availability, 'enabled', return_value=True), patch.object(hos.vault, 'unseal', return_value='{"api_key":"t"}'), \
             patch.dict(hos.READERS, {'samsara': lambda credentials: (_ for _ in ()).throw(samsara.client.TmsError('CONNECTION_FAILED'))}):
            self.assertEqual(hos.clocks(db, 'org-1'), {})
        hos._cache.clear()
