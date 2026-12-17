"""Email intake without a database: unit-first civic numbers, same-area postal codes and Same-Day and Direct pickups with no time."""
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4
from app.intake import booking, extract, geocode

SAME_DAY, RUSH = str(uuid4()), str(uuid4())
CONTEXT = {'time_zone': 'America/Vancouver', 'vehicle_types': [], 'default_service_id': None,
    'services': [{'id': SAME_DAY, 'code': 'SAME_DAY', 'name': 'Same-Day', 'window_hours': None},
        {'id': RUSH, 'code': 'RUSH_4H', 'name': 'Rush', 'window_hours': 4}],
    'shipper': {'id': str(uuid4()), 'name': 'Pacific Office Supply'}}
NOW = datetime(2026, 12, 14, 16, 47, 30, tzinfo=timezone.utc)
PLACED = datetime(2026, 12, 14, 16, 48, tzinfo=timezone.utc)  # the next whole minute


def instant(value):
    return datetime.fromisoformat(value)


def facts(**changes):
    """The 2026-12-14 printer email: a date, no time, and a unit-first delivery address."""
    value = dict(is_order_request=True, summary='Same-day printer delivery.', service='SAME_DAY', vehicle_type=None,
        scheduled_at=None, pickup_date='2026-12-14', reference=None,
        stops=[dict(kind='PICKUP', use_shipper_warehouse=False, address=dict(street='13450 104 Ave', city='Surrey', province='BC', postal_code='V3T 1V8'),
                contact_name=None, phone=None, instructions=None, window_start=None, window_end=None),
            dict(kind='DROPOFF', use_shipper_warehouse=False, address=dict(street='110-11388 No. 5 Rd', city='Richmond', province='BC', postal_code='V7A 4E7'),
                contact_name='Ali', phone=None, instructions=None, window_start=None, window_end=None)],
        items=[dict(pickup_index=0, delivery_index=1, quantity=1, weight_each=200, weight_unit='lb', length=20, width=20, height=10,
            dimension_unit='in', pallets_each=0, fragile=False, dangerous_goods=False, description='Small office printer')])
    value.update(changes)
    return extract.Extraction.model_validate(value)


def located(text, postal):
    return {'text': text, 'latitude': 49.13, 'longitude': -123.09, 'city': text.split(', ')[1], 'province': 'BC', 'postal_code': postal, 'country': 'CA'}


def candidate(text, postal_code, street_number, postal):
    return geocode._candidate(text=text, postal_code=postal_code, number=geocode.civic(text), formatted='11388 No 5 Rd #110, Richmond, BC ' + postal,
        city='Richmond', province='BC', postal=postal, street_number=street_number, country='CA', latitude=49.13, longitude=-123.09)


class CivicNumber(unittest.TestCase):
    def test_unit_first_addresses_compare_the_civic_number(self):
        for text in ('110-11388 No. 5 Rd', '#110 - 11388 No. 5 Rd', 'Unit 110, 11388 No. 5 Rd', 'Suite 110 11388 No. 5 Rd', '11388 No. 5 Rd #110'):
            self.assertIn('11388', geocode.civic(text), text)
        self.assertEqual(geocode.civic('13450 104 Ave'), {'13450'})
        self.assertIn('123-45', geocode.civic('123-45 Queens Blvd'))
        self.assertIsNone(geocode.civic('No. 5 Rd'))

    def test_map_match_for_a_unit_first_address_is_accepted(self):
        found = candidate('110-11388 No. 5 Rd, Richmond, BC V7A 4E7, Canada', 'V7A 4E7', '11388', 'V7A 4E7')
        self.assertEqual((found['postal_code'], found['latitude']), ('V7A 4E7', 49.13))
        self.assertIsNone(candidate('110-11388 No. 5 Rd, Richmond, BC V7A 4E7, Canada', 'V7A 4E7', '110', 'V7A 4E7'))

    def test_canadian_code_in_the_same_area_keeps_the_senders_code_and_text(self):
        text = '110-11388 No. 5 Rd, Richmond, BC V7A 4E7, Canada'
        found = candidate(text, 'V7A 4E7', '11388', 'V7A 4E8')
        self.assertEqual((found['postal_code'], found['text']), ('V7A 4E7', text))
        self.assertIsNone(candidate(text, 'V7A 4E7', '11388', 'V6X 1A1'))
        us = geocode._candidate(text='500 Main St, Seattle, WA 98104, USA', postal_code='98104', number={'500'}, formatted=None, city='Seattle',
            province='WA', postal='98105', street_number='500', country='US', latitude=47.6, longitude=-122.3)
        self.assertIsNone(us)

    def test_wrong_postal_code_on_an_exact_street_address_takes_the_maps_code(self):
        def robson(text, route, city='Vancouver', street_number='800'):
            return geocode._candidate(text=text, postal_code='V6Z 3B7', number=geocode.civic(text), formatted='800 Robson St, Vancouver, BC V6E 1A7',
                city=city, province='BC', postal='V6E 1A7', street_number=street_number, country='CA', latitude=49.28, longitude=-123.12, route=route)
        found = robson('800 Robson St, Vancouver, BC V6Z 3B7, Canada', 'Robson St')
        self.assertEqual((found['postal_code'], found['text'], found['latitude']), ('V6E 1A7', '800 Robson St, Vancouver, BC V6E 1A7', 49.28))
        self.assertIsNotNone(robson('Unit 4, 800 Robson Street, Vancouver, BC V6Z 3B7, Canada', 'Robson St'))
        self.assertIsNotNone(robson('800 W Robson St, Vancouver, BC V6Z 3B7, Canada', 'West Robson Street'))
        # Anything less than the same civic number, street and city stays unplaced for review.
        self.assertIsNone(robson('800 Robson St, Vancouver, BC V6Z 3B7, Canada', 'Robson St', street_number='801'))
        self.assertIsNone(robson('800 Robson St, Vancouver, BC V6Z 3B7, Canada', 'Robson Ave'))
        self.assertIsNone(robson('800 Robson St, Burnaby, BC V6Z 3B7, Canada', 'Robson St'))
        self.assertIsNone(robson('800 Robson St, Vancouver, BC V6Z 3B7, Canada', ''))


class PickupTime(unittest.TestCase):
    def test_same_day_email_with_todays_date_and_no_time_is_ready_when_placed(self):
        draft, missing = booking.build(facts(), CONTEXT, located, now=NOW)
        self.assertEqual(missing, [])
        self.assertEqual(instant(draft['scheduled_at']), PLACED)
        self.assertEqual(draft['stops'][1]['address']['latitude'], 49.13)

    def test_no_date_at_all_is_also_ready_when_placed(self):
        draft, missing = booking.build(facts(pickup_date=None), CONTEXT, located, now=NOW)
        self.assertEqual((missing, instant(draft['scheduled_at'])), ([], PLACED))

    def test_a_bare_date_is_never_midnight(self):
        draft, missing = booking.build(facts(scheduled_at='2026-12-14', pickup_date=None), CONTEXT, located, now=NOW)
        self.assertEqual((missing, instant(draft['scheduled_at'])), ([], PLACED))

    def test_a_future_date_alone_is_seven_in_the_morning_like_the_order_form(self):
        draft, missing = booking.build(facts(pickup_date='2026-12-16'), CONTEXT, located, now=NOW)
        self.assertEqual(missing, [])
        self.assertEqual(draft['scheduled_at'], booking.moment('2026-12-16T07:00:00', ZoneInfo('America/Vancouver')))

    def test_today_before_seven_waits_for_seven(self):
        early = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)  # 04:00 or 05:00 in Vancouver
        draft, _ = booking.build(facts(), CONTEXT, located, now=early)
        self.assertEqual(draft['scheduled_at'], booking.moment('2026-12-14T07:00:00', ZoneInfo('America/Vancouver')))

    def test_a_past_date_or_a_service_window_still_needs_a_pickup_time(self):
        _, missing = booking.build(facts(pickup_date='2026-12-12'), CONTEXT, located, now=NOW)
        self.assertEqual(missing, ['Pickup date and time'])
        _, missing = booking.build(facts(service='RUSH_4H'), CONTEXT, located, now=NOW)
        self.assertEqual(missing, ['Pickup date and time'])

    def test_a_stated_time_wins(self):
        draft, _ = booking.build(facts(scheduled_at='2026-12-14T14:00:00'), CONTEXT, located, now=NOW)
        self.assertEqual(draft['scheduled_at'], booking.moment('2026-12-14T14:00:00', ZoneInfo('America/Vancouver')))
        self.assertEqual(instant(draft['scheduled_at']).hour, 14)


class Prompt(unittest.TestCase):
    def test_missing_times_are_not_review_reasons(self):
        self.assertIn('never a review reason', extract.INSTRUCTIONS)
        self.assertIn('pickup_date', extract.Extraction.model_fields)


if __name__ == '__main__':
    unittest.main()


class Replies(unittest.TestCase):
    def test_a_reply_keeps_the_ids_it_answers_newest_first(self):
        from app.intake import mailbox
        raw = (b'From: Ops <ops@shipper.test>\r\nTo: dispatch@carrier.test\r\nSubject: Re: DDO-2032 on the way\r\nMessage-ID: <reply@shipper.test>\r\n'
            b'In-Reply-To: <note-2@dispatra.com>\r\nReferences: <booking@shipper.test> <note-2@dispatra.com>\r\n\r\nPlease cancel it.\r\n')
        self.assertEqual(mailbox.parse(raw).thread, ['<note-2@dispatra.com>', '<booking@shipper.test>'])

    def test_an_email_that_replies_to_nothing_has_no_thread(self):
        from app.intake import mailbox
        self.assertEqual(mailbox.parse(b'From: a@b.test\r\nSubject: New pickup\r\n\r\nPlease pick up.\r\n').thread, [])

    def test_order_numbers_are_found_in_subject_and_body(self):
        from app.intake.service import ORDER_NUMBER
        self.assertEqual(ORDER_NUMBER.findall('Re: DDO-2032 please move to 3pm (PO 4471, ref ab-123)'), ['DDO-2032'])
