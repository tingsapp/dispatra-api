import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from fastapi import HTTPException
from app.connectors import testboard
from app.integrations import client
from app.loadboard.scout import board_code, lane

CREDS = {'base_url': 'https://board.example.com/', 'api_key': 'tlb_key_0123456789abcdefghij'}
LISTING = {
    'id': 'TLB-1-01', 'test': True, 'posted_at': '2027-01-01T10:00:00.000Z', 'expires_at': '2027-01-01T16:00:00.000Z',
    'origin': {'city': 'Vancouver', 'state': 'BC', 'country': 'CA', 'lat': 49.28, 'lng': -123.12},
    'destination': {'city': 'Seattle', 'state': 'WA', 'country': 'US', 'lat': 47.6, 'lng': -122.33},
    'pickup': {'earliest': '2027-01-02T08:00:00.000Z', 'latest': '2027-01-02T12:00:00.000Z'},
    'delivery': {'earliest': '2027-01-02T16:00:00.000Z', 'latest': '2027-01-02T20:00:00.000Z'},
    'equipment': {'code': 'SB', 'name': 'Straight box truck'}, 'load_type': 'PARTIAL', 'length_ft': 26, 'weight_lbs': 6200,
    'commodity': 'Furniture', 'trip_miles': 141, 'rate': {'amount': 650, 'currency': 'USD', 'per_mile': 4.61},
    'broker': {'name': 'Bluewater Test Logistics', 'contact': 'Maria Lopez', 'phone': '(214) 555-0101', 'email': 'maria@bluewater.test', 'mc': '900101'},
    'comments': 'Liftgate required',
}


class BoardAddress(unittest.TestCase):
    def test_https_address_without_path_extras(self):
        self.assertEqual(testboard.base_url(' https://board.example.com/ '), 'https://board.example.com')
        for bad in ('http://board.example.com', 'board.example.com', 'https://u:p@board.example.com', 'https://board.example.com?x=1', ''):
            with self.assertRaises(HTTPException): testboard.base_url(bad)


class Identity(unittest.TestCase):
    def test_account_from_the_board(self):
        seen = []
        def fake(method, url, auth, body=None):
            seen.append((method, url, auth['Authorization'])); return {'data': {'id': 'acct_1', 'name': 'Test account'}}
        with patch.object(client, 'request', side_effect=fake):
            self.assertEqual(testboard.identity(CREDS), ('acct_1', 'Test account'))
        self.assertEqual(seen, [('GET', 'https://board.example.com/api/v1/account', 'Bearer ' + CREDS['api_key'])])

    def test_refusals_read_plainly(self):
        for code, words in (('UNAUTHORIZED', 'refused this API key'), ('NOT_FOUND', 'No load board API'), ('HOST_NOT_ALLOWED', 'public internet')):
            with patch.object(client, 'request', side_effect=client.TmsError(code)), self.assertRaises(HTTPException) as caught:
                testboard.identity(CREDS)
            self.assertIn(words, caught.exception.detail)

    def test_missing_fields_and_bad_answers(self):
        with self.assertRaises(HTTPException): testboard.identity({'api_key': 'x'})
        with self.assertRaises(HTTPException): testboard.identity({**CREDS, 'api_key': 'has space'})
        with patch.object(client, 'request', return_value={'data': {'id': '', 'name': 'x'}}), self.assertRaises(HTTPException):
            testboard.identity(CREDS)


class Search(unittest.TestCase):
    def test_query_and_normalized_rows(self):
        seen = []
        def fake(method, url, auth, body=None):
            seen.append(url); return {'data': [LISTING, {'id': 'broken'}, 'junk']}
        at = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        with patch.object(client, 'request', side_effect=fake):
            rows = testboard.search(CREDS, latitude=49.28, longitude=-123.12, radius_mi=250, equipment='SB', pickup_from=at, pickup_to=at)
        self.assertIn('/api/v1/loads?origin_lat=49.28000&origin_lng=-123.12000&origin_radius_mi=250&equipment=SB', seen[0])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['external_id'], row['rate']['amount'], row['rate']['per_mile'], row['broker']['mc']), ('TLB-1-01', 650, 4.61, '900101'))
        self.assertEqual(row['pickup']['earliest'], '2027-01-02T08:00:00+00:00')
        self.assertTrue(row['test'])
        self.assertEqual(lane(row), 'Vancouver, BC → Seattle, WA')

    def test_rows_missing_required_parts_are_skipped(self):
        for part in ('origin', 'pickup', 'rate', 'broker', 'id'):
            self.assertIsNone(testboard.normalize({**LISTING, part: None}))
        self.assertEqual(testboard.normalize({**LISTING, 'rate': {'amount': 900, 'currency': 'EUR'}})['rate']['currency'], 'USD')


class Equipment(unittest.TestCase):
    def test_platform_codes_and_older_names(self):
        self.assertEqual(board_code('DRY_VAN_53FT', 'Dry van'), 'V')
        self.assertEqual(board_code('STEP_DECK', ''), 'SD')
        self.assertEqual(board_code('veh_3_ton', 'Box Truck'), 'SB')
        self.assertEqual(board_code('x', 'Reefer trailer'), 'R')
        self.assertIsNone(board_code('REFRIGERATED_TRUCK', 'Reefer box truck'))
        self.assertIsNone(board_code('x', 'Cargo bike'))


if __name__ == '__main__':
    unittest.main()
