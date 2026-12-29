"""Freight load booking rules: broker, agreed rate, broker load number and papers. Runs without a database."""
import unittest
from decimal import Decimal
from uuid import uuid4

from pydantic import ValidationError

from app.operations.pricing import calculate
from app.operations.schemas import Booking, PaperUpdate


def raw(**extra):
    pickup, drop = str(uuid4()), str(uuid4())
    address = {'text': '100 Main St, Brampton', 'city': 'Brampton', 'province': 'ON', 'postal_code': 'L6T 1A1', 'latitude': 43.7, 'longitude': -79.7}
    return {'scheduled_at': '2026-12-31T15:00:00Z', 'load_size': 'FTL', 'vehicle_type_id': str(uuid4()),
        'stops': [{'id': pickup, 'kind': 'PICKUP', 'address': address}, {'id': drop, 'kind': 'DROPOFF', 'address': {**address, 'city': 'Montréal', 'province': 'QC', 'postal_code': 'H2X 1Y4'}}],
        'items': [{'id': str(uuid4()), 'pickup_id': pickup, 'delivery_id': drop, 'quantity': 1, 'weight_kg': '18000'}], **extra}


BROKER = {'name': 'Northline Logistics', 'contact': 'Dana', 'phone': '905-555-0142', 'email': 'loads@northline.example'}


class FreightBooking(unittest.TestCase):
    def test_local_delivery_booking_is_unchanged(self):
        booking = Booking.model_validate(raw())
        self.assertIsNone(booking.broker)
        self.assertIsNone(booking.imported_tax)
        self.assertEqual(booking.papers.model_dump(), {'rate_con': None, 'bol': None, 'pod': None})

    def test_freight_load_needs_the_agreed_rate_and_the_broker_load_number(self):
        with self.assertRaisesRegex(ValidationError, 'rate agreed with the broker'):
            Booking.model_validate(raw(broker=BROKER, external_reference='NL-55821'))
        with self.assertRaisesRegex(ValidationError, "broker's load number"):
            Booking.model_validate(raw(broker=BROKER, imported_total='1620'))

    def test_freight_load_tax_defaults_to_zero_and_prices_at_the_agreed_rate(self):
        booking = Booking.model_validate(raw(broker=BROKER, imported_total='1620', external_reference='NL-55821'))
        self.assertEqual(booking.imported_tax, Decimal('0'))
        card = {'name': 'Agreed broker rate', 'method': 'IMPORTED', 'minimum_subtotal': 0, 'apply_fuel': False, 'apply_service': False, 'apply_vehicle': False, 'apply_accessorials': False}
        self.assertEqual(calculate(booking, {'card': card, 'settings': {}, 'card_id': None, 'card_version': 1})['total'], '1620.00')

    def test_broker_needs_a_name_and_a_real_email(self):
        with self.assertRaises(ValidationError): Booking.model_validate(raw(broker={**BROKER, 'name': ' '}, imported_total='1', external_reference='x'))
        with self.assertRaises(ValidationError): Booking.model_validate(raw(broker={**BROKER, 'email': 'not-an-email'}, imported_total='1', external_reference='x'))

    def test_paper_update_names_one_of_the_three_papers(self):
        self.assertEqual(PaperUpdate.model_validate({'version': 3, 'paper': 'pod', 'received': True}).paper, 'pod')
        with self.assertRaises(ValidationError): PaperUpdate.model_validate({'version': 3, 'paper': 'invoice', 'received': True})


if __name__ == '__main__':
    unittest.main()


class DispatchFeeSettingsTest(unittest.TestCase):
    def test_fee_is_unset_until_chosen_and_bounded(self):
        from app.operations.schemas import SettingsData
        data = SettingsData()
        self.assertIsNone(data.dispatch_fee_percent)
        self.assertEqual((data.invoice_week_ends, data.invoice_due_days), ('SUNDAY', 7))
        self.assertEqual(SettingsData(dispatch_fee_percent='8.5').dispatch_fee_percent, Decimal('8.5'))
        for bad in ('0', '50.01', '8.555', '-1'):
            with self.assertRaises(ValidationError, msg=bad): SettingsData(dispatch_fee_percent=bad)
        with self.assertRaises(ValidationError): SettingsData(invoice_due_days=61)
        with self.assertRaises(ValidationError): SettingsData(invoice_week_ends='FUNDAY')

    def test_older_clients_keep_the_saved_fee(self):
        from app.operations.directory import PRESERVED_WHEN_OMITTED
        self.assertTrue({'dispatch_fee_percent', 'invoice_week_ends', 'invoice_due_days'} <= set(PRESERVED_WHEN_OMITTED))


class FeeInvoiceMathTest(unittest.TestCase):
    def test_week_ends_on_the_chosen_day(self):
        from datetime import date
        from app.operations.fee_invoices import week_of
        # 2027-01-06 is a Wednesday.
        self.assertEqual(week_of(date(2027, 1, 6), 'SUNDAY'), (date(2027, 1, 4), date(2027, 1, 10)))
        self.assertEqual(week_of(date(2027, 1, 10), 'SUNDAY'), (date(2027, 1, 4), date(2027, 1, 10)))
        self.assertEqual(week_of(date(2027, 1, 11), 'SUNDAY'), (date(2027, 1, 11), date(2027, 1, 17)))
        self.assertEqual(week_of(date(2027, 1, 6), 'FRIDAY'), (date(2027, 1, 2), date(2027, 1, 8)))
        self.assertEqual(week_of(date(2027, 1, 8), 'FRIDAY'), (date(2027, 1, 2), date(2027, 1, 8)))

    def test_fee_and_tax_round_to_cents_and_wait_for_a_fee(self):
        from app.operations.fee_invoices import amounts
        from app.operations.schemas import SettingsData
        self.assertEqual(amounts(Decimal('1620'), SettingsData()), (None, None, None))
        data = SettingsData(dispatch_fee_percent='8.5', gst_enabled=True, gst_percent='5', provincial_enabled=True, provincial_percent='8')
        self.assertEqual(amounts(Decimal('3320.00'), data), (Decimal('282.20'), Decimal('36.69'), Decimal('318.89')))
        self.assertEqual(amounts(Decimal('1000'), SettingsData(dispatch_fee_percent='10', gst_enabled=False)), (Decimal('100.00'), Decimal('0.00'), Decimal('100.00')))


class CarrierFileTest(unittest.TestCase):
    def test_documents_accept_only_real_pdf_jpg_png_up_to_5_mb(self):
        import base64
        from app.operations.schemas import CarrierDocumentInput
        pdf = base64.b64encode(b'%PDF-1.7 test').decode()
        self.assertEqual(CarrierDocumentInput(kind='INSURANCE', file_name='coi.pdf', media_type='application/pdf', content_base64=pdf).kind, 'INSURANCE')
        with self.assertRaises(ValidationError): CarrierDocumentInput(kind='INSURANCE', file_name='x.pdf', media_type='application/pdf', content_base64=base64.b64encode(b'<html>').decode())
        with self.assertRaises(ValidationError): CarrierDocumentInput(kind='PASSPORT', file_name='x.pdf', media_type='application/pdf', content_base64=pdf)
        big = base64.b64encode(b'%PDF-' + b'0' * 5_000_000).decode()
        with self.assertRaises(ValidationError): CarrierDocumentInput(kind='OTHER', file_name='big.pdf', media_type='application/pdf', content_base64=big)

    def test_carrier_fee_overrides_the_company_fee(self):
        from types import SimpleNamespace
        from app.operations.fee_invoices import fee_rate, amounts
        from app.operations.schemas import SettingsData, CarrierProfile
        data = SettingsData(dispatch_fee_percent='8', gst_enabled=False)
        self.assertEqual(fee_rate(data, SimpleNamespace(freight={})), Decimal('8'))
        self.assertEqual(fee_rate(data, SimpleNamespace(freight={'fee_percent': '6.5'})), Decimal('6.5'))
        self.assertEqual(amounts(Decimal('2000'), data, Decimal('6.5'))[0], Decimal('130.00'))
        with self.assertRaises(ValidationError): CarrierProfile(fee_percent='0')
        with self.assertRaises(ValidationError): CarrierProfile(lanes=[{'origin': '', 'destination': 'Montréal'}])
