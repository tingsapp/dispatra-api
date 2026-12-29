"""Freight desk fee invoices: each carrier pays the dispatcher a % of the agreed rate of the loads delivered each week.

Drafts are worked out on read from delivered broker loads, so they always match the loads. Sending stores the invoice and
freezes its loads and amounts; cancelling a sent, unpaid invoice deletes it and its loads return to the draft.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from sqlalchemy import select
from app.models import now
from app.services import audit
from .common import record, version, company_lock, command, settings
from .identifiers import issue_number
from .models import FeeInvoice, Order, Shipper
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


def view(invoice: FeeInvoice, carrier: Shipper, today: date) -> dict:
    return {'id': invoice.id, 'version': invoice.version, 'number': invoice.number, 'carrier_id': invoice.carrier_id, 'carrier_name': carrier.name,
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
    rows = [view(row, carriers[row.carrier_id], today) for row in stored]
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
    rows = [view(row, carrier, today) for row in stored]
    for (carrier_id, _), group in drafts(db, actor, data, zone, stored, {carrier.id: carrier}).items():
        if carrier_id == carrier.id: rows.append({'carrier_id': carrier_id, 'carrier_name': carrier.name, 'carrier_email': carrier.email, **group})
    rows.sort(key=lambda row: row['week_start'], reverse=True)
    return [FeeInvoiceView.model_validate(row).model_dump(mode='json') for row in rows]


def send_invoice(db, actor, data_in, key):
    def run():
        company_lock(db, actor)
        _, data = settings(db, actor)
        zone = ZoneInfo(data.time_zone)
        carrier = record(db, Shipper, actor, data_in.carrier_id)
        if fee_rate(data, carrier) is None: raise HTTPException(422, 'Set your dispatch fee in Settings before sending invoices.')
        stored = db.scalars(select(FeeInvoice).where(FeeInvoice.organization_id == actor.organization_id)).all()
        if any(row.carrier_id == carrier.id and row.week_start == data_in.week_start for row in stored):
            raise HTTPException(409, 'This week is already invoiced for this carrier.')
        group = drafts(db, actor, data, zone, stored, {carrier.id: carrier}).get((carrier.id, data_in.week_start))
        if group is None: raise HTTPException(422, 'No delivered loads to invoice for this carrier and week.')
        if group['status'] == 'OPEN': raise HTTPException(422, 'This week is not over yet. Send the invoice once it ends.')
        sent = now()
        invoice = FeeInvoice(organization_id=actor.organization_id, number=issue_number(db, actor, FeeInvoice, 'F'), carrier_id=carrier.id,
            week_start=group['week_start'], week_end=group['week_end'], status='SENT', fee_percent=group['fee_percent'], gross=group['gross'],
            fee=group['fee'], tax=group['tax'], total=group['total'], loads=group['loads'], sent_at=sent,
            due_on=sent.astimezone(zone).date() + timedelta(days=data.invoice_due_days))
        db.add(invoice)
        db.flush()
        audit(db, actor, 'fee_invoice.sent', invoice.id, actor.organization_id)
        return FeeInvoiceView.model_validate(view(invoice, carrier, sent.astimezone(zone).date())).model_dump(mode='json')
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
        return FeeInvoiceView.model_validate(view(invoice, db.get(Shipper, invoice.carrier_id), now().astimezone(ZoneInfo(data.time_zone)).date())).model_dump(mode='json')
    return command(db, actor, key, 'fee-invoice-paid:' + str(identity), data_in.model_dump(mode='json'), run)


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
