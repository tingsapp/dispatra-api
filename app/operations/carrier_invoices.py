"""A carrier's invoice to the broker for one delivered freight load (decided 2026-12-31, client/DESIGN.md "Invoices and ELD").

The invoice is in the carrier's name for the agreed rate: the broker owes the carrier, and Dispatra is never a party to the
load. A carrier whose profile names a factoring company has it sent to the factor, which bills the broker. It goes out
from the company's connected mailbox, copying the carrier, with the load's rate con, BOL and POD files attached. It is
ready once the POD file is uploaded. With `carrier_invoice_auto_send` on, uploading the POD queues it at once; otherwise
the dispatcher reviews and sends it. The email is an `EmailDelivery` with `order_id`, sent by the email worker.
"""
import base64
import html
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from sqlalchemy import select
from app.models import OutboxEvent, now
from app.services import audit
from .common import command, settings
from .models import EmailDelivery, LoadPaper, Order, Shipper
from .pdf import PdfDocument, PAGE_W, wrap
from .schemas import CarrierInvoiceView

PAPERS = (('rate_con', 'Rate con'), ('bol', 'BOL'), ('pod', 'POD'))
INK, MUTED = '0 0 0', '0.35 0.35 0.35'
ERRORS = {'SMTP_AUTHENTICATION': 'Your mailbox refused the sign-in. Reconnect it in Settings → Mailbox, then send again.',
    'SMTP_RECIPIENT_REJECTED': 'The mail server refused the recipient’s address. Check the email, then send again.',
    'WORKER_INTERRUPTED': 'Sending was interrupted and it may have gone out. Check your Sent folder before sending again.',
    'SMTP_ACCEPTANCE_UNKNOWN': 'It may have gone out. Check your Sent folder before sending again.',
    'NO_COMPANY_MAILBOX': 'Your company mailbox was disconnected. Connect it in Settings → Mailbox, then send again.'}


def money(value: Decimal) -> str:
    return f'${value:,.2f}'


def has_mailbox(db, organization_id) -> bool:
    from app.intake.models import MailboxConnection
    return db.scalar(select(MailboxConnection.id).where(MailboxConnection.organization_id == organization_id)) is not None


def papers(db, order) -> dict[str, LoadPaper]:
    rows = db.scalars(select(LoadPaper).where(LoadPaper.organization_id == order.organization_id, LoadPaper.order_id == order.id)).all()
    return {row.kind: row for row in rows}


def facts(db, order) -> dict | None:
    """What the invoice says, or None for a load that is not a priced broker load."""
    broker, agreed = order.facts.get('broker'), order.facts.get('imported_total')
    carrier = db.get(Shipper, order.billing_shipper_id)
    if not broker or agreed is None or carrier is None: return None
    freight = carrier.freight or {}
    factor = (freight.get('factoring_company') or '').strip()
    stops = order.facts.get('stops') or []
    place = lambda kind, last=False: next((s['address'].get('text', '') for s in (reversed(stops) if last else stops) if s.get('kind') == kind), '')
    authority = ' · '.join(f'{label} {freight[key]}' for key, label in (('mc_number', 'MC'), ('dot_number', 'USDOT'), ('nsc_number', 'NSC')) if freight.get(key))
    return {'number': order.number, 'amount': Decimal(str(agreed)), 'broker_load': order.facts.get('external_reference') or '',
        'broker': broker, 'carrier': carrier, 'authority': authority, 'factoring_company': factor or None,
        'send_to': (freight.get('factoring_email') or '') if factor else (broker.get('email') or ''),
        'cc': carrier.email or '', 'from': place('PICKUP'), 'to': place('DROPOFF', True)}


def blocker(db, order, invoice, files) -> str | None:
    if order.status == 'CANCELLED': return 'Cancelled loads are not invoiced.'
    if 'pod' not in files: return 'Upload the signed POD first: the broker pays on it.'
    if not invoice['send_to']:
        return f"Add {invoice['factoring_company']}’s email to the carrier first." if invoice['factoring_company'] else 'Add the broker’s email to the load first.'
    if not has_mailbox(db, order.organization_id): return 'Connect your company mailbox in Settings → Mailbox to send invoices.'
    return None


def latest(db, order) -> EmailDelivery | None:
    return db.scalar(select(EmailDelivery).where(EmailDelivery.organization_id == order.organization_id, EmailDelivery.order_id == order.id)
        .order_by(EmailDelivery.created_at.desc()).limit(1))


def view(db, actor, order) -> dict:
    invoice = facts(db, order)
    if invoice is None: raise HTTPException(404, 'This load has no carrier invoice: it needs a broker and an agreed rate.')
    _, config = settings(db, actor)
    files = papers(db, order)
    reason, sent = blocker(db, order, invoice, files), latest(db, order)
    status = 'NOT_READY' if reason else 'READY'
    if sent is not None:
        status = {'PENDING': 'QUEUED', 'SENDING': 'QUEUED', 'SENT': 'SENT'}.get(sent.status, 'FAILED')
    return CarrierInvoiceView(number=invoice['number'], amount=invoice['amount'], broker_load=invoice['broker_load'], bill_to=invoice['broker']['name'],
        factoring_company=invoice['factoring_company'], send_to=invoice['send_to'], cc=invoice['cc'],
        attached=[kind for kind, _ in PAPERS if kind in files], blocker=reason, status=status,
        sent_at=sent.sent_at if sent else None, error=(ERRORS.get(sent.error_code or '', 'It could not be sent. Try again.') if status == 'FAILED' else None),
        automatic=config.carrier_invoice_auto_send).model_dump(mode='json')


def pdf(invoice, issued_on: str) -> bytes:
    """A Letter page in the carrier's name; the same layout as the client's bill of lading."""
    doc = PdfDocument()
    L, R = 40, PAGE_W - 40
    W = R - L; col = (W - 20) / 2
    carrier, broker = invoice['carrier'], invoice['broker']
    address = (carrier.warehouse or {}).get('text', '')
    y = 56
    doc.text(L, y, carrier.name, 13, True, INK); doc.text_right(R, y, 'Invoice', 18, True, INK)
    left, right = y + 14, y + 16
    for line in [address, invoice['authority'], ' · '.join(v for v in (carrier.phone, carrier.email) if v)]:
        if line: doc.text(L, left, line, 9, False, MUTED); left += 12
    for line in (f"Invoice {invoice['number']}", f'Date {issued_on}', f"Broker load {invoice['broker_load']}"):
        doc.text_right(R, right, line, 9, False, MUTED); right += 12
    y = max(left, right) + 10
    doc.rule(L, y, R, 0, 1); y += 18

    def block(title, lines, x):
        at = y; doc.text(x, at, title, 7.5, True, MUTED); at += 13
        for line in [part for text in lines if text for part in wrap(text, col, 9.5)]:
            doc.text(x, at, line, 9.5, False, INK); at += 12
        return at
    factor = invoice['factoring_company']
    remit = [factor, invoice['send_to'], f'Assigned by {carrier.name}'] if factor else [carrier.name, address]
    y = max(block('BILL TO', [broker['name'], broker.get('contact', ''), broker.get('email', '')], L), block('REMIT TO', remit, L + col + 20)) + 16

    doc.box(L, y, W, 18, 0.94); y += 12
    doc.text(L + 8, y, 'Description', 8, True, INK); doc.text_right(R - 8, y, 'Amount', 8, True, INK); y += 20
    lines = wrap(f"Freight charges, broker load {invoice['broker_load']}: {invoice['from']} to {invoice['to']}", W - 120, 9.5)
    for index, line in enumerate(lines): doc.text(L + 8, y + index * 12, line, 9.5, False, INK)
    doc.text_right(R - 8, y, money(invoice['amount']), 9.5, False, INK)
    y += len(lines) * 12 + 4; doc.rule(L, y, R, 0.88); y += 18
    doc.text(R - 190, y, 'Total due', 10, True, INK); doc.text_right(R - 8, y, money(invoice['amount']), 12, True, INK); y += 30
    doc.text(L, y, 'Amount as agreed on the rate confirmation. Rate con, BOL and POD attached.', 8.5, False, MUTED); y += 12
    if factor: doc.text(L, y, f'This invoice is assigned to {factor}. Pay only the remit-to party above.', 8.5, True, INK)
    return doc.build()


def issued_on(db, actor) -> str:
    _, config = settings(db, actor)
    return now().astimezone(ZoneInfo(config.time_zone)).strftime('%B %-d, %Y')


def invoice_pdf(db, actor, order) -> bytes:
    invoice = facts(db, order)
    if invoice is None: raise HTTPException(404, 'This load has no carrier invoice: it needs a broker and an agreed rate.')
    return pdf(invoice, issued_on(db, actor))


def message(invoice, attached: list[str]) -> tuple[str, str, str]:
    carrier = invoice['carrier'].name
    subject = f"Invoice {invoice['number']} · Load {invoice['broker_load']} · {carrier}"
    pay = f"Payment is assigned to {invoice['factoring_company']}." if invoice['factoring_company'] else f'Please pay {carrier}.'
    lines = ['Hello,', '', f"Please find attached the invoice for load {invoice['broker_load']} ({invoice['from']} to {invoice['to']}), hauled by {carrier}.",
        f"Amount due: {money(invoice['amount'])}, as agreed on the rate confirmation.", '', f"Attached: {', '.join(['Invoice', *attached])}.", pay, '', 'Thank you,']
    text = '\n'.join(lines)
    body = ''.join(f'<p>{html.escape(line)}</p>' if line else '' for line in lines)
    return subject, text, f'<!doctype html><html><body style="font-family:Arial,sans-serif;font-size:14px;color:#0f172a">{body}</body></html>'


def queue(db, actor, order) -> EmailDelivery:
    """Freezes the invoice and its papers into an email and hands it to the email worker. The caller holds the order lock."""
    invoice, files = facts(db, order), papers(db, order)
    if invoice is None: raise HTTPException(404, 'This load has no carrier invoice: it needs a broker and an agreed rate.')
    reason = blocker(db, order, invoice, files)
    if reason: raise HTTPException(422, reason)
    pending = latest(db, order)
    if pending is not None and pending.status in {'PENDING', 'SENDING'}: raise HTTPException(409, 'This invoice is already on its way.')
    names = dict(PAPERS)
    attachments = [{'file_name': f"Invoice-{invoice['number']}.pdf", 'media_type': 'application/pdf', 'content': base64.b64encode(pdf(invoice, issued_on(db, actor))).decode()}]
    attachments += [{'file_name': files[kind].file_name, 'media_type': files[kind].media_type, 'content': files[kind].content} for kind, _ in PAPERS if kind in files]
    subject, text, body_html = message(invoice, [names[kind] for kind, _ in PAPERS if kind in files])
    identity = uuid4()
    row = EmailDelivery(id=identity, organization_id=order.organization_id, order_id=order.id, requested_by=actor.id, recipient=invoice['send_to'].lower(),
        cc=invoice['cc'].lower() if invoice['cc'].lower() != invoice['send_to'].lower() else '', subject=subject[:300], body_text=text, body_html=body_html,
        attachments=attachments, message_id=f'<dispatra-{identity.hex}@dispatra.com>')
    db.add(row)
    db.add(OutboxEvent(organization_id=order.organization_id, event_type='email.requested', entity_id=identity))
    db.flush()
    audit(db, actor, 'carrier_invoice.queued', order.id, order.organization_id)
    return row


def send(db, actor, identity, key):
    from .orders import visible_order
    def run():
        order = visible_order(db, actor, identity, True)
        queue(db, actor, order)
        return view(db, actor, order)
    return command(db, actor, key, 'carrier-invoice-send:' + str(identity), {'order_id': str(identity)}, run)


def maybe_auto_send(db, actor, order) -> bool:
    """After a POD upload: queue the invoice when the company sends automatically, it is ready and was never sent."""
    _, config = settings(db, actor)
    if not config.carrier_invoice_auto_send or latest(db, order) is not None: return False
    invoice = facts(db, order)
    if invoice is None or blocker(db, order, invoice, papers(db, order)): return False
    queue(db, actor, order)
    return True
