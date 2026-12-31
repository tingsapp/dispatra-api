"""Freight desk fee invoices: each carrier pays the dispatcher a % of the agreed rate of the loads delivered each week.

Drafts are worked out on read from delivered broker loads, so they always match the loads. Sending stores the invoice,
freezes its loads and amounts, and emails the carrier a PDF of it from the company mailbox (an `EmailDelivery` with
`fee_invoice_id`, sent by the email worker); cancelling a sent, unpaid invoice deletes it and its loads return to the
draft. With the company's `fee_invoice_auto_send` on, the email worker sends each finished week by itself (`auto_send`);
off, the dispatcher reviews the draft and sends it. A failed email can be sent again (`resend`).
"""
import base64
import html
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from uuid import uuid4
from sqlalchemy import select
from app.models import OutboxEvent, now
from app.services import audit
from .common import record, version, company_lock, command, settings
from .identifiers import issue_number
from .models import EmailDelivery, FeeInvoice, Order, Shipper
from .pdf import PdfDocument, PAGE_W, wrap
from .schemas import FeeInvoiceView

WEEKDAYS = ('MONDAY', 'TUESDAY', 'WEDNESDAY', 'THURSDAY', 'FRIDAY', 'SATURDAY', 'SUNDAY')
CENT = Decimal('0.01')


def week_of(day: date, week_ends: str) -> tuple[date, date]:
    """The invoice week holding `day`: seven days ending on the company's chosen weekday."""
    start = day - timedelta(days=(day.weekday() - WEEKDAYS.index(week_ends) - 1) % 7)
    return start, start + timedelta(days=6)


def fee_rate(data, carrier=None) -> Decimal | None:
    """The carrier's own fee when set, else the company's standard fee."""
    own = ((carrier.freight or {}).get('fee_percent') if carrier is not None else None)
    return Decimal(str(own)) if own not in (None, '') else data.dispatch_fee_percent


def amounts(gross: Decimal, data, percent: Decimal | None = None) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Fee, tax on the fee (company GST/HST and provincial rates) and total; all None while no fee is set."""
    percent = data.dispatch_fee_percent if percent is None else percent
    if percent is None: return None, None, None
    fee = (gross * percent / 100).quantize(CENT, ROUND_HALF_UP)
    rate = (data.gst_percent if data.gst_enabled else 0) + (data.provincial_percent if data.provincial_enabled else 0)
    tax = (fee * Decimal(rate) / 100).quantize(CENT, ROUND_HALF_UP)
    return fee, tax, fee + tax


def city(stop: dict) -> str:
    address = stop.get('address') or {}
    return ', '.join(part for part in (address.get('city'), address.get('province')) if part) or address.get('text', '')


def load_line(order: Order, zone: ZoneInfo) -> dict:
    stops = order.facts.get('stops') or []
    pickup = next((s for s in stops if s.get('kind') == 'PICKUP'), {})
    drop = next((s for s in reversed(stops) if s.get('kind') == 'DROPOFF'), {})
    return {'id': str(order.id), 'number': order.number, 'delivered_at': order.completed_at.isoformat(), 'lane': f'{city(pickup)} → {city(drop)}',
        'broker': (order.facts.get('broker') or {}).get('name', ''), 'reference': order.facts.get('external_reference') or '',
        'rate': str(Decimal(str((order.pricing or {}).get('total') or 0)).quantize(CENT))}


def delivered_loads(db, actor):
    """Delivered broker loads: completed, not marked Not delivered."""
    rows = db.scalars(select(Order).where(Order.organization_id == actor.organization_id, Order.status == 'COMPLETED', Order.completed_at.is_not(None))).all()
    return [row for row in rows if row.facts.get('broker') and (row.booking or {}).get('outcome') != 'NOT_DELIVERED']


def latest_email(db, invoice: FeeInvoice) -> EmailDelivery | None:
    return db.scalar(select(EmailDelivery).where(EmailDelivery.organization_id == invoice.organization_id, EmailDelivery.fee_invoice_id == invoice.id)
        .order_by(EmailDelivery.created_at.desc()).limit(1))


def email_state(db, invoice: FeeInvoice) -> dict:
    from .carrier_invoices import ERRORS
    row = latest_email(db, invoice)
    if row is None: return {'email_status': None, 'email_error': None}
    status = {'PENDING': 'QUEUED', 'SENDING': 'QUEUED', 'SENT': 'SENT'}.get(row.status, 'FAILED')
    return {'email_status': status, 'email_error': ERRORS.get(row.error_code or '', 'It could not be sent. Try again.') if status == 'FAILED' else None}


def view(invoice: FeeInvoice, carrier: Shipper, today: date, db=None) -> dict:
    return {**(email_state(db, invoice) if db is not None else {}), 'id': invoice.id, 'version': invoice.version, 'number': invoice.number, 'carrier_id': invoice.carrier_id, 'carrier_name': carrier.name,
        'carrier_email': carrier.email, 'week_start': invoice.week_start, 'week_end': invoice.week_end, 'status': invoice.status,
        'overdue': invoice.status == 'SENT' and invoice.due_on < today, 'fee_percent': invoice.fee_percent, 'gross': invoice.gross,
        'fee': invoice.fee, 'tax': invoice.tax, 'total': invoice.total, 'loads': invoice.loads, 'sent_at': invoice.sent_at,
        'due_on': invoice.due_on, 'paid_at': invoice.paid_at}


def drafts(db, actor, data, zone: ZoneInfo, stored: list[FeeInvoice], carriers: dict | None = None) -> dict[tuple, dict]:
    """Unsent loads grouped by carrier and invoice week, priced with the current fee."""
    invoiced = {load['id'] for row in stored for load in row.loads}
    today = now().astimezone(zone).date()
    groups: dict[tuple, dict] = {}
    for order in delivered_loads(db, actor):
        if str(order.id) in invoiced: continue
        start, end = week_of(order.completed_at.astimezone(zone).date(), data.invoice_week_ends)
        group = groups.setdefault((order.billing_shipper_id, start), {'week_start': start, 'week_end': end, 'status': 'OPEN' if end >= today else 'DRAFT', 'loads': []})
        group['loads'].append(load_line(order, zone))
    for (carrier_id, _), group in groups.items():
        group['loads'].sort(key=lambda load: load['delivered_at'])
        group['gross'] = sum((Decimal(load['rate']) for load in group['loads']), Decimal('0'))
        group['fee_percent'] = fee_rate(data, (carriers or {}).get(carrier_id))
        group['fee'], group['tax'], group['total'] = amounts(group['gross'], data, group['fee_percent'])
    return groups


def list_invoices(db, actor):
    _, data = settings(db, actor)
    zone = ZoneInfo(data.time_zone)
    today = now().astimezone(zone).date()
    stored = db.scalars(select(FeeInvoice).where(FeeInvoice.organization_id == actor.organization_id)).all()
    carriers = {row.id: row for row in db.scalars(select(Shipper).where(Shipper.organization_id == actor.organization_id))}
    rows = [view(row, carriers[row.carrier_id], today, db) for row in stored]
    for (carrier_id, _), group in drafts(db, actor, data, zone, stored, carriers).items():
        carrier = carriers.get(carrier_id)
        if carrier is None: continue
        rows.append({'carrier_id': carrier_id, 'carrier_name': carrier.name, 'carrier_email': carrier.email, **group})
    rows.sort(key=lambda row: (row['week_start'], row['carrier_name']), reverse=True)
    return [FeeInvoiceView.model_validate(row).model_dump(mode='json') for row in rows]


def own_invoices(db, actor):
    """The signed-in carrier's own weeks: invoices sent to it, plus the finished and current weeks not billed yet."""
    _, data = settings(db, actor)
    zone = ZoneInfo(data.time_zone)
    today = now().astimezone(zone).date()
    carrier = db.get(Shipper, actor.shipper_id)
    if carrier is None or carrier.organization_id != actor.organization_id: raise HTTPException(404, 'Record not found.')
    stored = db.scalars(select(FeeInvoice).where(FeeInvoice.organization_id == actor.organization_id, FeeInvoice.carrier_id == carrier.id)).all()
    rows = [view(row, carrier, today, db) for row in stored]
    for (carrier_id, _), group in drafts(db, actor, data, zone, stored, {carrier.id: carrier}).items():
        if carrier_id == carrier.id: rows.append({'carrier_id': carrier_id, 'carrier_name': carrier.name, 'carrier_email': carrier.email, **group})
    rows.sort(key=lambda row: row['week_start'], reverse=True)
    return [FeeInvoiceView.model_validate(row).model_dump(mode='json') for row in rows]


def money(value: Decimal) -> str:
    return f'${value:,.2f}'


def day(value: date) -> str:
    return value.strftime('%b %-d, %Y')


def pdf(invoice: FeeInvoice, carrier: Shipper, data) -> bytes:
    """A Letter page from the dispatcher to the carrier: the week's loads, the fee, tax and total due."""
    ink, muted = '0 0 0', '0.35 0.35 0.35'
    doc = PdfDocument()
    L, R = 40, PAGE_W - 40
    W = R - L
    address = data.address if isinstance(data.address, str) else (data.address.text if data.address else '')
    y = 56
    doc.text(L, y, data.company_name, 13, True, ink); doc.text_right(R, y, 'Dispatch fee invoice', 16, True, ink)
    left, right = y + 14, y + 16
    for line in (address, ' · '.join(v for v in (data.phone, data.email) if v)):
        if line: doc.text(L, left, line, 9, False, muted); left += 12
    for line in (f'Invoice {invoice.number}', f'Date {day(invoice.sent_at.astimezone(ZoneInfo(data.time_zone)).date())}', f'Due {day(invoice.due_on)}'):
        doc.text_right(R, right, line, 9, False, muted); right += 12
    y = max(left, right) + 10
    doc.rule(L, y, R, 0, 1); y += 18
    doc.text(L, y, 'BILL TO', 7.5, True, muted); y += 13
    for line in (carrier.name, (carrier.warehouse or {}).get('text', ''), carrier.email):
        if line: doc.text(L, y, line, 9.5, False, ink); y += 12
    y += 4
    doc.text(L, y, f'Week {day(invoice.week_start)} to {day(invoice.week_end)} · {invoice.fee_percent.normalize():f}% of each delivered load', 9.5, False, ink); y += 18
    doc.box(L, y, W, 18, 0.94); y += 12
    doc.text(L + 8, y, 'Load', 8, True, ink); doc.text(L + 90, y, 'Lane', 8, True, ink); doc.text(L + 330, y, 'Broker', 8, True, ink)
    doc.text_right(R - 8, y, 'Rate', 8, True, ink); y += 18
    for load in invoice.loads:
        if y > 700: doc.new_page(); y = 56
        lane = wrap(load['lane'], 230, 9)
        doc.text(L + 8, y, load['number'], 9, False, ink)
        for index, line in enumerate(lane): doc.text(L + 90, y + index * 11, line, 9, False, ink)
        doc.text(L + 330, y, (wrap(load['broker'] or '-', 120, 9) or ['-'])[0], 9, False, ink)
        doc.text_right(R - 8, y, money(Decimal(load['rate'])), 9, False, ink)
        y += max(1, len(lane)) * 11 + 6
    doc.rule(L, y, R, 0.88); y += 18
    for label, value, bold in (('Loads total', invoice.gross, False), (f'Dispatch fee {invoice.fee_percent.normalize():f}%', invoice.fee, False),
            ('Tax', invoice.tax, False), ('Total due', invoice.total, True)):
        doc.text(R - 220, y, label, 10 if bold else 9.5, bold, ink); doc.text_right(R - 8, y, money(value), 12 if bold else 9.5, bold, ink); y += 16 if not bold else 22
    doc.text(L, y, f'Please pay {data.company_name} by {day(invoice.due_on)}.', 8.5, False, muted)
    return doc.build()


def blocker(db, organization_id, carrier: Shipper) -> str | None:
    from .carrier_invoices import has_mailbox
    if not (carrier.email or '').strip(): return f'Add {carrier.name}’s email first: the invoice is emailed to the carrier.'
    if not has_mailbox(db, organization_id): return 'Connect your company mailbox in Settings → Mailbox to send invoices.'
    return None


def message(invoice: FeeInvoice, carrier: Shipper, data) -> tuple[str, str, str]:
    subject = f'Dispatch fee invoice {invoice.number} · week of {day(invoice.week_start)} · {data.company_name}'
    lines = [f'Hello {carrier.name},', '', f'Please find attached the dispatch fee invoice for the week of {day(invoice.week_start)} to {day(invoice.week_end)}: '
        f'{len(invoice.loads)} delivered load{"" if len(invoice.loads) == 1 else "s"}, {invoice.fee_percent.normalize():f}% fee.',
        f'Total due: {money(invoice.total)} by {day(invoice.due_on)}.', '', 'Thank you,', data.company_name]
    text = '\n'.join(lines)
    body = ''.join(f'<p>{html.escape(line)}</p>' if line else '' for line in lines)
    return subject, text, f'<!doctype html><html><body style="font-family:Arial,sans-serif;font-size:14px;color:#0f172a">{body}</body></html>'


def queue_email(db, actor, data, invoice: FeeInvoice, carrier: Shipper) -> EmailDelivery:
    """Hands the invoice PDF to the email worker, from the company mailbox to the carrier."""
    reason = blocker(db, invoice.organization_id, carrier)
    if reason: raise HTTPException(422, reason)
    subject, text, body_html = message(invoice, carrier, data)
    identity = uuid4()
    row = EmailDelivery(id=identity, organization_id=invoice.organization_id, fee_invoice_id=invoice.id, requested_by=actor.id,
        recipient=carrier.email.strip().lower(), subject=subject[:300], body_text=text, body_html=body_html,
        attachments=[{'file_name': f'Fee-invoice-{invoice.number}.pdf', 'media_type': 'application/pdf', 'content': base64.b64encode(pdf(invoice, carrier, data)).decode()}],
        message_id=f'<dispatra-{identity.hex}@dispatra.com>')
    db.add(row)
    db.add(OutboxEvent(organization_id=invoice.organization_id, event_type='email.requested', entity_id=identity))
    db.flush()
    audit(db, actor, 'fee_invoice.emailed', invoice.id, invoice.organization_id)
    return row


def issue(db, actor, data, zone: ZoneInfo, carrier: Shipper, group: dict) -> FeeInvoice:
    """Stores a finished week as a sent invoice, freezing its loads and amounts, and emails it to the carrier."""
    sent = now()
    invoice = FeeInvoice(organization_id=actor.organization_id, number=issue_number(db, actor, FeeInvoice, 'F'), carrier_id=carrier.id,
        week_start=group['week_start'], week_end=group['week_end'], status='SENT', fee_percent=group['fee_percent'], gross=group['gross'],
        fee=group['fee'], tax=group['tax'], total=group['total'], loads=group['loads'], sent_at=sent,
        due_on=sent.astimezone(zone).date() + timedelta(days=data.invoice_due_days))
    db.add(invoice)
    db.flush()
    audit(db, actor, 'fee_invoice.sent', invoice.id, actor.organization_id)
    queue_email(db, actor, data, invoice, carrier)
    return invoice


def auto_send(db, actor) -> int:
    """Sends every finished week that has a fee, when the company has automatic sending on. Returns how many were sent."""
    company_lock(db, actor)
    _, data = settings(db, actor)
    if not data.fee_invoice_auto_send: return 0
    from .carrier_invoices import has_mailbox
    if not has_mailbox(db, actor.organization_id): return 0  # nothing is stored unless it can really be emailed
    zone = ZoneInfo(data.time_zone)
    stored = db.scalars(select(FeeInvoice).where(FeeInvoice.organization_id == actor.organization_id)).all()
    carriers = {row.id: row for row in db.scalars(select(Shipper).where(Shipper.organization_id == actor.organization_id))}
    sent = 0
    for (carrier_id, _), group in drafts(db, actor, data, zone, stored, carriers).items():
        carrier = carriers.get(carrier_id)
        # A carrier without an email stays a draft for the dispatcher to review.
        if carrier is None or group['status'] != 'DRAFT' or group['fee_percent'] is None or blocker(db, actor.organization_id, carrier): continue
        issue(db, actor, data, zone, carrier, group)
        sent += 1
    return sent


def send_invoice(db, actor, data_in, key):
    def run():
        company_lock(db, actor)
        _, data = settings(db, actor)
        zone = ZoneInfo(data.time_zone)
        carrier = record(db, Shipper, actor, data_in.carrier_id)
        if fee_rate(data, carrier) is None: raise HTTPException(422, 'Set this carrier’s dispatch fee before sending invoices.')
        reason = blocker(db, actor.organization_id, carrier)
        if reason: raise HTTPException(422, reason)
        stored = db.scalars(select(FeeInvoice).where(FeeInvoice.organization_id == actor.organization_id)).all()
        if any(row.carrier_id == carrier.id and row.week_start == data_in.week_start for row in stored):
            raise HTTPException(409, 'This week is already invoiced for this carrier.')
        group = drafts(db, actor, data, zone, stored, {carrier.id: carrier}).get((carrier.id, data_in.week_start))
        if group is None: raise HTTPException(422, 'No delivered loads to invoice for this carrier and week.')
        if group['status'] == 'OPEN': raise HTTPException(422, 'This week is not over yet. Send the invoice once it ends.')
        invoice = issue(db, actor, data, zone, carrier, group)
        return FeeInvoiceView.model_validate(view(invoice, carrier, invoice.sent_at.astimezone(zone).date(), db)).model_dump(mode='json')
    return command(db, actor, key, 'fee-invoice-send', data_in.model_dump(mode='json'), run)


def mark_paid(db, actor, identity, data_in, key):
    def run():
        invoice = record(db, FeeInvoice, actor, identity, lock=True)
        version(invoice, data_in.version)
        invoice.status, invoice.paid_at = ('PAID', now()) if data_in.paid else ('SENT', None)
        invoice.version += 1
        audit(db, actor, 'fee_invoice.paid' if data_in.paid else 'fee_invoice.unpaid', invoice.id, actor.organization_id)
        db.flush()
        _, data = settings(db, actor)
        return FeeInvoiceView.model_validate(view(invoice, db.get(Shipper, invoice.carrier_id), now().astimezone(ZoneInfo(data.time_zone)).date(), db)).model_dump(mode='json')
    return command(db, actor, key, 'fee-invoice-paid:' + str(identity), data_in.model_dump(mode='json'), run)


def resend(db, actor, identity, data_in, key):
    """Emails a stored invoice again, after its email failed. One on its way is not sent twice."""
    def run():
        invoice = record(db, FeeInvoice, actor, identity, lock=True)
        version(invoice, data_in.version)
        last = latest_email(db, invoice)
        if last is not None and last.status in {'PENDING', 'SENDING'}: raise HTTPException(409, 'This invoice is already on its way.')
        if last is not None and last.status == 'SENT': raise HTTPException(409, 'This invoice was already emailed.')
        _, data = settings(db, actor)
        carrier = db.get(Shipper, invoice.carrier_id)
        queue_email(db, actor, data, invoice, carrier)
        return FeeInvoiceView.model_validate(view(invoice, carrier, now().astimezone(ZoneInfo(data.time_zone)).date(), db)).model_dump(mode='json')
    return command(db, actor, key, 'fee-invoice-email:' + str(identity), data_in.model_dump(mode='json'), run)


def invoice_pdf(db, actor, identity) -> tuple[FeeInvoice, bytes]:
    invoice = record(db, FeeInvoice, actor, identity)
    _, data = settings(db, actor)
    return invoice, pdf(invoice, db.get(Shipper, invoice.carrier_id), data)


def cancel_invoice(db, actor, identity, data_in, key):
    def run():
        invoice = record(db, FeeInvoice, actor, identity, lock=True)
        version(invoice, data_in.version)
        if invoice.status == 'PAID': raise HTTPException(409, 'A paid invoice cannot be cancelled. Mark it unpaid first.')
        audit(db, actor, 'fee_invoice.cancelled', invoice.id, actor.organization_id)
        db.delete(invoice)
        db.flush()
        return {'id': str(identity)}
    return command(db, actor, key, 'fee-invoice-cancel:' + str(identity), data_in.model_dump(mode='json'), run)
