"""Carrier invoice to the broker or factor (2026-12-31): who receives it, when it is ready, the PDF, the email and auto-send."""
import base64
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from app.operations import carrier_invoices as ci
from app.operations.schemas import LoadPaperInput, SettingsData

BROKER = {'name': 'Northline Logistics', 'contact': 'Jordan Price', 'phone': '', 'email': 'AP@northline.example'}


def carrier(**freight):
    return SimpleNamespace(name='Ridge Haul Ltd.', email='office@ridgehaul.example', phone='(403) 555-0199', warehouse={'text': '12 Yard Rd SE, Calgary, AB'},
        freight={'mc_number': '123456', 'dot_number': '3345678', **freight})


def order(status='COMPLETED', broker=BROKER):
    return SimpleNamespace(id='o1', organization_id='org', number='DDO-1615', status=status, billing_shipper_id='c1',
        facts={'broker': broker, 'imported_total': '2850.00', 'external_reference': 'NL-48213',
            'stops': [{'kind': 'PICKUP', 'address': {'text': 'Delta, BC'}}, {'kind': 'DROPOFF', 'address': {'text': 'Kelowna, BC'}}]})


def db_with(carrier_row):
    return SimpleNamespace(get=lambda model, identity: carrier_row)


class Facts(unittest.TestCase):
    def test_broker_receives_it_unless_the_carrier_is_factored(self):
        invoice = ci.facts(db_with(carrier()), order())
        self.assertEqual((invoice['amount'], invoice['broker_load'], invoice['send_to'], invoice['authority']),
            (Decimal('2850.00'), 'NL-48213', 'AP@northline.example', 'MC 123456 · USDOT 3345678'))
        factored = ci.facts(db_with(carrier(factoring_company='Prairie Capital', factoring_email='loads@prairie.example')), order())
        self.assertEqual((factored['send_to'], factored['factoring_company']), ('loads@prairie.example', 'Prairie Capital'))

    def test_not_a_broker_load(self):
        self.assertIsNone(ci.facts(db_with(carrier()), order(broker=None)))
        self.assertIsNone(ci.facts(db_with(None), order()))

    def test_ready_needs_the_pod_file_a_recipient_and_the_company_mailbox(self):
        db = db_with(carrier())
        invoice = ci.facts(db, order())
        with patch.object(ci, 'has_mailbox', return_value=True):
            self.assertIn('POD', ci.blocker(db, order(), invoice, {}))
            self.assertIsNone(ci.blocker(db, order(), invoice, {'pod': object()}))
            self.assertIn('Cancelled', ci.blocker(db, order('CANCELLED'), invoice, {'pod': object()}))
            no_email = ci.facts(db_with(carrier(factoring_company='Prairie Capital')), order())
            self.assertIn('Prairie Capital’s email', ci.blocker(db, order(), no_email, {'pod': object()}))
        with patch.object(ci, 'has_mailbox', return_value=False):
            self.assertIn('Settings → Mailbox', ci.blocker(db, order(), invoice, {'pod': object()}))


class Documents(unittest.TestCase):
    def test_pdf_is_in_the_carriers_name(self):
        invoice = ci.facts(db_with(carrier(factoring_company='Prairie Capital', factoring_email='loads@prairie.example')), order())
        data = ci.pdf(invoice, 'December 31, 2026')
        self.assertTrue(data.startswith(b'%PDF-1.4'))
        for text in (b'Ridge Haul Ltd.', b'Invoice DDO-1615', b'Broker load NL-48213', b'$2,850.00', b'assigned to Prairie Capital'):
            self.assertIn(text, data)

    def test_email_names_the_load_and_the_papers(self):
        invoice = ci.facts(db_with(carrier()), order())
        subject, text, body = ci.message(invoice, ['Rate con', 'POD'])
        self.assertEqual(subject, 'Invoice DDO-1615 · Load NL-48213 · Ridge Haul Ltd.')
        self.assertIn('Attached: Invoice, Rate con, POD.', text)
        self.assertIn('Please pay Ridge Haul Ltd.', text)
        self.assertIn('<p>Amount due: $2,850.00', body)


class Sending(unittest.TestCase):
    def test_queue_freezes_the_papers_copies_the_carrier_and_refuses_twice(self):
        added = []
        db = SimpleNamespace(get=lambda model, identity: carrier(), add=added.append, flush=lambda: None)
        pod = SimpleNamespace(file_name='pod.pdf', media_type='application/pdf', content='JVBERi0=')
        with patch.object(ci, 'papers', return_value={'pod': pod}), patch.object(ci, 'has_mailbox', return_value=True), \
             patch.object(ci, 'latest', return_value=None), patch.object(ci, 'issued_on', return_value='December 31, 2026'), patch.object(ci, 'audit'):
            row = ci.queue(db, SimpleNamespace(id=None, organization_id='org'), order())
        self.assertEqual((row.recipient, row.cc, row.requested_by), ('ap@northline.example', 'office@ridgehaul.example', None))
        self.assertEqual([a['file_name'] for a in row.attachments], ['Invoice-DDO-1615.pdf', 'pod.pdf'])
        self.assertTrue(base64.b64decode(row.attachments[0]['content']).startswith(b'%PDF'))
        self.assertEqual(added[1].event_type, 'email.requested')
        with patch.object(ci, 'papers', return_value={'pod': pod}), patch.object(ci, 'has_mailbox', return_value=True), \
             patch.object(ci, 'latest', return_value=SimpleNamespace(status='PENDING')):
            with self.assertRaises(ci.HTTPException) as refused: ci.queue(db, SimpleNamespace(id=None), order())
        self.assertEqual(refused.exception.status_code, 409)

    def test_auto_send_only_when_switched_on_and_never_sent(self):
        db = db_with(carrier())
        for on, previous, expected in ((False, None, False), (True, object(), False), (True, None, True)):
            with patch.object(ci, 'settings', return_value=(None, SettingsData(carrier_invoice_auto_send=on))), patch.object(ci, 'latest', return_value=previous), \
                 patch.object(ci, 'papers', return_value={'pod': object()}), patch.object(ci, 'has_mailbox', return_value=True), patch.object(ci, 'queue') as queued:
                self.assertEqual(ci.maybe_auto_send(db, SimpleNamespace(), order()), expected)
                self.assertEqual(queued.called, expected)


class Upload(unittest.TestCase):
    def test_paper_files_are_checked(self):
        pdf = base64.b64encode(b'%PDF-1.4 signed pod').decode()
        self.assertEqual(LoadPaperInput(version=1, paper='pod', file_name='pod.pdf', media_type='application/pdf', content_base64=pdf).paper, 'pod')
        with self.assertRaises(ValueError):
            LoadPaperInput(version=1, paper='pod', file_name='pod.pdf', media_type='application/pdf', content_base64=base64.b64encode(b'not a pdf').decode())
