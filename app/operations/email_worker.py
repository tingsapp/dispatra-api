"""Separate transactional-outbox worker for order-update emails; it also sends finished weeks' fee invoices for companies
that turned on automatic sending (`send_fee_invoices`, every 10 minutes).

Each company's mail goes out through its own connected mailbox (same account as the Order agent reads),
else through the platform `SMTP_*` account.

Run `python -m app.operations.email_worker` alongside the API. One claim is
committed before network I/O. A crash after entering SENDING becomes UNKNOWN
and requires a dispatcher decision, so an accepted email is not auto-sent twice.
"""
import argparse
import os
import time
from uuid import UUID
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from app.database import context, engine
from app.models import Organization, OutboxEvent, User, now
from app.services import audit
from . import outbox, smtp_transport
from .models import EmailDelivery

EVENT_TYPE = 'email.requested'


def pending_companies():
    with Session(engine) as db, db.begin():
        context(db, platform=True)
        observed_at = now()
        return db.scalars(select(OutboxEvent.organization_id).distinct().where(
            OutboxEvent.event_type == EVENT_TYPE,
            OutboxEvent.published_at.is_(None),
            OutboxEvent.available_at <= observed_at,
            or_(OutboxEvent.claimed_at.is_(None),
                OutboxEvent.claimed_at < observed_at - outbox.LEASE))).all()


def _transition(db, event, status, error_code=None):
    row = db.scalar(select(EmailDelivery).where(
        EmailDelivery.organization_id == event.organization_id,
        EmailDelivery.id == event.entity_id).with_for_update())
    if not row:
        outbox.acknowledge(db, event.organization_id, event.id, event.claimed_by)
        return None
    row.status = status
    row.error_code = error_code
    row.version += 1
    if status == 'SENT': row.sent_at = now()
    if status in {'SENT', 'FAILED', 'UNKNOWN'}:
        from app.dispatch.service import AgentDispatcher
        # Automatic sends (carrier invoices) have no requesting user.
        actor = db.get(User, row.requested_by) if row.requested_by else AgentDispatcher(row.organization_id)
        audit(db, actor, 'email.' + status.lower(), row.id, row.organization_id, 'SYSTEM')
    return row


def company_account(db, organization_id):
    """The company's mailbox as an SMTP account, or None for the platform account."""
    from app.intake.models import MailboxConnection
    row = db.scalar(select(MailboxConnection).where(MailboxConnection.organization_id == organization_id))
    if row is None: return None
    from app.intake import oauth
    try: password = oauth.credential(row)
    # A revoked Microsoft/Google sign-in fails the login, so the delivery is reported as an SMTP authentication failure.
    except oauth.SignInFailed: password = oauth.Bearer('')
    return smtp_transport.Account(row.smtp_host, row.smtp_port, row.username, password,
        db.get(Organization, organization_id).name, company=True)


def process_event(organization_id: UUID, event_id: UUID, worker_id: str):
    with Session(engine) as db, db.begin():
        context(db, organization_id)
        event = outbox._owned(db, organization_id, event_id, worker_id)
        row = db.scalar(select(EmailDelivery).where(
            EmailDelivery.organization_id == organization_id,
            EmailDelivery.id == event.entity_id).with_for_update())
        if row is None or row.status in {'SENT', 'FAILED', 'UNKNOWN'}:
            outbox.acknowledge(db, organization_id, event_id, worker_id)
            return
        if row.status == 'SENDING':
            _transition(db, event, 'UNKNOWN', 'WORKER_INTERRUPTED')
            outbox.acknowledge(db, organization_id, event_id, worker_id)
            return
        account = company_account(db, organization_id)
        if (row.order_id or row.fee_invoice_id) and account is None:
            # Carrier and fee invoices go out only from the company's own mailbox, never the platform address.
            _transition(db, event, 'FAILED', 'NO_COMPANY_MAILBOX')
            outbox.acknowledge(db, organization_id, event_id, worker_id)
            return
        _transition(db, event, 'SENDING')
        # Snapshot the exact message before releasing the transaction.
        message = row
        db.expunge(message)

    try:
        smtp_transport.send(message, account=account)
    except smtp_transport.TemporaryFailure as failure:
        with Session(engine) as db, db.begin():
            context(db, organization_id)
            event = outbox._owned(db, organization_id, event_id, worker_id)
            if event.attempts >= 5:
                _transition(db, event, 'FAILED', failure.code)
                outbox.acknowledge(db, organization_id, event_id, worker_id)
            else:
                _transition(db, event, 'PENDING', failure.code)
                outbox.retry(db, organization_id, event_id, worker_id, failure.code)
    except (smtp_transport.PermanentFailure, smtp_transport.UnknownAcceptance) as failure:
        with Session(engine) as db, db.begin():
            context(db, organization_id)
            event = outbox._owned(db, organization_id, event_id, worker_id)
            status = 'UNKNOWN' if isinstance(failure, smtp_transport.UnknownAcceptance) else 'FAILED'
            _transition(db, event, status, failure.code)
            outbox.acknowledge(db, organization_id, event_id, worker_id)
    else:
        with Session(engine) as db, db.begin():
            context(db, organization_id)
            event = outbox._owned(db, organization_id, event_id, worker_id)
            _transition(db, event, 'SENT')
            outbox.acknowledge(db, organization_id, event_id, worker_id)


FEE_INVOICE_INTERVAL = 600
_last_fee_invoices = 0.0


def send_fee_invoices() -> int:
    """Sends finished weeks for every active company with `fee_invoice_auto_send` on; one company's failure skips only it."""
    from app.dispatch.service import AgentDispatcher
    from . import fee_invoices
    from .models import Settings
    with Session(engine) as db, db.begin():
        context(db, platform=True)
        companies = db.scalars(select(Settings.organization_id).join(Organization, Organization.id == Settings.organization_id).where(
            Organization.active.is_(True), Settings.data['fee_invoice_auto_send'].astext == 'true')).all()
    sent = 0
    for organization_id in companies:
        try:
            with Session(engine) as db, db.begin():
                context(db, organization_id)
                sent += fee_invoices.auto_send(db, AgentDispatcher(organization_id))
        except Exception as exc:
            print(f'Fee invoice auto-send error: {type(exc).__name__}', flush=True)
    return sent


def poll_once(worker_id: str, limit: int = 25):
    global _last_fee_invoices
    if time.monotonic() - _last_fee_invoices >= FEE_INVOICE_INTERVAL:
        _last_fee_invoices = time.monotonic()
        send_fee_invoices()
    from app.support.worker import poll_once as support_mail
    processed = support_mail(limit)
    for organization_id in pending_companies():
        with Session(engine) as db, db.begin():
            context(db, organization_id)
            events = outbox.claim(db, organization_id, worker_id, limit,
                event_types=(EVENT_TYPE,))
            identifiers = [event.id for event in events]
        for event_id in identifiers:
            process_event(organization_id, event_id, worker_id)
            processed += 1
    return processed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--interval', type=float, default=5)
    args = parser.parse_args()
    worker_id = 'smtp-' + str(os.getpid())
    while True:
        try:
            count = poll_once(worker_id)
            if args.once:
                print(f'Processed {count} email request(s).')
                return
        except Exception as exc:
            # Never include SMTP responses, credentials or message content in logs.
            print(f'Email worker error: {type(exc).__name__}', flush=True)
            if args.once: raise
        time.sleep(max(1, args.interval))


if __name__ == '__main__': main()
