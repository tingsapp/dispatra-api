"""Freight load booking rules: broker, agreed rate, broker load number and papers. Runs without a database."""
import unittest
from datetime import date
from decimal import Decimal
from uuid import uuid4

from pydantic import ValidationError

from app.operations.schemas import Booking, PaperUpdate


def raw(**extra):
    pickup, drop = str(uuid4()), str(uuid4())
    address = {'text': '100 Main St, Brampton', 'city': 'Brampton', 'province': 'ON', 'postal_code': 'L6T 1A1', 'latitude': 43.7, 'longitude': -79.7}
    return {'scheduled_at': '2026-12-31T15:00:00Z', 'load_size': 'FTL', 'vehicle_type_id': str(uuid4()),
        'stops': [{'id': pickup, 'kind': 'PICKUP', 'address': address}, {'id': drop, 'kind': 'DROPOFF', 'address': {**address, 'city': 'Montréal', 'province': 'QC', 'postal_code': 'H2X 1Y4'}}],
        'items': [{'id': str(uuid4()), 'pickup_id': pickup, 'delivery_id': drop, 'quantity': 1, 'weight_kg': '18000'}], **extra}


BROKER = {'name': 'Northline Logistics', 'contact': 'Dana', 'phone': '905-555-0142', 'email': 'loads@northline.example'}


class FreightBooking(unittest.TestCase):
    def test_a_booking_without_a_broker_has_no_freight_fields(self):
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
        self.assertEqual(booking.imported_total, Decimal('1620'))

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


class FeeInvoiceAutoSend(unittest.TestCase):
    """Settings switch: on sends each finished week by itself; off leaves drafts for the dispatcher (2026-12-31)."""
    def run_auto(self, on, groups, mailbox=True, email='ops@lakeshore.test'):
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.operations import fee_invoices
        from app.operations.schemas import SettingsData
        data = SettingsData(fee_invoice_auto_send=on)
        carrier = SimpleNamespace(id='c1', name='Lakeshore', email=email)
        class Rows(list):
            def all(self): return list(self)
        db = SimpleNamespace(scalars=lambda query: Rows([carrier]) if 'shippers' in str(query) else Rows())
        issued = []
        with patch('app.operations.carrier_invoices.has_mailbox', return_value=mailbox), \
             patch.object(fee_invoices, 'company_lock'), patch.object(fee_invoices, 'settings', return_value=(None, data)), \
             patch.object(fee_invoices, 'drafts', return_value=groups), \
             patch.object(fee_invoices, 'issue', side_effect=lambda *args: issued.append(args[-1])):
            return fee_invoices.auto_send(db, SimpleNamespace(organization_id='org')), issued

    def test_off_by_default_and_kept_when_a_client_omits_it(self):
        from app.operations.directory import PRESERVED_WHEN_OMITTED
        from app.operations.schemas import SettingsData
        self.assertFalse(SettingsData().fee_invoice_auto_send)
        self.assertIn('fee_invoice_auto_send', PRESERVED_WHEN_OMITTED)

    def test_only_finished_weeks_with_a_fee_send_and_only_when_on(self):
        week = lambda status, fee: {'status': status, 'fee_percent': fee, 'week_start': date(2026, 12, 21)}
        groups = {('c1', 1): week('DRAFT', Decimal('8')), ('c1', 2): week('OPEN', Decimal('8')), ('c1', 3): week('DRAFT', None)}
        self.assertEqual(self.run_auto(False, groups), (0, []))
        sent, issued = self.run_auto(True, groups)
        self.assertEqual(sent, 1)
        self.assertEqual(issued, [groups[('c1', 1)]])


    def test_nothing_is_stored_without_a_mailbox_and_carriers_without_email_wait(self):
        groups = {('c1', 1): {'status': 'DRAFT', 'fee_percent': Decimal('8'), 'week_start': date(2026, 12, 21)}}
        self.assertEqual(self.run_auto(True, groups, mailbox=False), (0, []))
        self.assertEqual(self.run_auto(True, groups, email=''), (0, []))


class FeeInvoiceEmail(unittest.TestCase):
    """Sending a fee invoice emails the carrier a PDF from the company mailbox (0090, `fee_invoice_id`)."""
    def invoice(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        return SimpleNamespace(id=uuid4(), organization_id=uuid4(), number='DDF-F1001', week_start=date(2026, 12, 21), week_end=date(2026, 12, 27),
            fee_percent=Decimal('8.50'), gross=Decimal('3320.00'), fee=Decimal('282.20'), tax=Decimal('14.11'), total=Decimal('296.31'),
            sent_at=datetime(2026, 12, 28, 18, tzinfo=timezone.utc), due_on=date(2027, 1, 4),
            loads=[{'id': str(uuid4()), 'number': 'L-1', 'delivered_at': '2026-12-22T10:00:00+00:00', 'lane': 'Calgary, AB → Vancouver, BC', 'broker': 'Northline', 'reference': 'NL-9', 'rate': '3320.00'}])

    def test_pdf_and_message_name_the_week_total_and_due_date(self):
        from types import SimpleNamespace
        from app.operations import fee_invoices
        from app.operations.schemas import SettingsData
        data = SettingsData(company_name='Acme Dispatch')
        carrier = SimpleNamespace(name='Lakeshore', email='ops@lakeshore.test', warehouse={'text': '1 Main St'})
        self.assertTrue(fee_invoices.pdf(self.invoice(), carrier, data).startswith(b'%PDF-'))
        subject, text, _ = fee_invoices.message(self.invoice(), carrier, data)
        self.assertIn('DDF-F1001', subject); self.assertIn('$296.31', text); self.assertIn('Jan 4, 2027', text)

    def test_queue_attaches_the_pdf_and_refuses_without_carrier_email_or_mailbox(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from fastapi import HTTPException
        from app.operations import fee_invoices
        from app.operations.schemas import SettingsData
        added = []
        db = SimpleNamespace(add=added.append, flush=lambda: None)
        actor = SimpleNamespace(id=uuid4(), organization_id=uuid4())
        carrier = SimpleNamespace(name='Lakeshore', email='Ops@Lakeshore.test', warehouse=None)
        with patch('app.operations.carrier_invoices.has_mailbox', return_value=True), patch.object(fee_invoices, 'audit'):
            row = fee_invoices.queue_email(db, actor, SettingsData(), self.invoice(), carrier)
            self.assertEqual(row.recipient, 'ops@lakeshore.test')
            self.assertIsNotNone(row.fee_invoice_id); self.assertIsNone(row.order_id)
            self.assertEqual(row.attachments[0]['media_type'], 'application/pdf')
            self.assertEqual(added[1].event_type, 'email.requested')
            with self.assertRaises(HTTPException): fee_invoices.queue_email(db, actor, SettingsData(), self.invoice(), SimpleNamespace(name='X', email=''))
        with patch('app.operations.carrier_invoices.has_mailbox', return_value=False), self.assertRaises(HTTPException) as caught:
            fee_invoices.queue_email(db, actor, SettingsData(), self.invoice(), carrier)
        self.assertIn('Mailbox', caught.exception.detail)


class PlatformEquipment(unittest.TestCase):
    """Equipment types are one platform list (2026-12-31); companies get catalogue copies by code and cannot edit them."""
    def test_sync_adds_missing_types_updates_changed_ones_and_keeps_other_company_rows(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.platform import equipment
        from app.operations.models import Catalog
        dry = SimpleNamespace(code='DRY_VAN_53FT', active=True, data={'name': 'Dry van'})
        reefer = SimpleNamespace(code='REEFER', active=False, data={'name': 'Reefer'})
        old_dry = Catalog(code='DRY_VAN_53FT', kind='VEHICLE_TYPE', active=True, data={'name': 'Dry Van Trailer'}, version=1)
        legacy = Catalog(code='veh_3_ton', kind='VEHICLE_TYPE', active=True, data={'name': 'Box Truck'}, version=1)
        added = []
        db = SimpleNamespace(scalars=lambda query: [old_dry, legacy], add=added.append, flush=lambda: None)
        with patch.object(equipment, 'platform_types', return_value=[dry, reefer]):
            codes = equipment.sync(db, uuid4())
        self.assertEqual(codes, {'DRY_VAN_53FT', 'REEFER'})
        self.assertEqual((old_dry.data['name'], old_dry.version), ('Dry van', 2))
        self.assertEqual([(row.code, row.active) for row in added], [('REEFER', False)])
        self.assertEqual((legacy.data['name'], legacy.active), ('Box Truck', True))

    def test_companies_cannot_add_or_delete_equipment_and_new_codes_are_unique(self):
        from fastapi import HTTPException
        from app.operations import directory
        from app.platform.equipment import code_for
        for call in (lambda: directory.save_catalog(None, None, None, None), lambda: directory.remove_catalog(None, None, None, None, None)):
            with self.assertRaises(HTTPException) as caught: call()
            self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(code_for('Step deck', {'STEP_DECK'}), 'STEP_DECK_2')


class CarrierDocumentRequestTest(unittest.TestCase):
    def test_power_of_attorney_is_a_kind_and_every_kind_has_a_name(self):
        from typing import get_args
        from app.operations.carrier_documents import NAMES
        from app.operations.schemas import CarrierDocumentKind, CarrierDocumentRequest
        self.assertIn('POWER_OF_ATTORNEY', get_args(CarrierDocumentKind))
        self.assertEqual(set(get_args(CarrierDocumentKind)), set(NAMES))
        with self.assertRaises(ValidationError): CarrierDocumentRequest(kinds=[])
        with self.assertRaises(ValidationError): CarrierDocumentRequest(kinds=['PASSPORT'])
