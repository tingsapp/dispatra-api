"""Order agent use cases. Network calls (IMAP, OpenAI, geocoding) run between short transactions, never inside one.

An Order is created only through `orders.create_order`, acting as the matched Shipper's own account with the
`AGENT` actor type, so Shipper permissions, pricing, idempotency, audit and events all apply unchanged.
"""
import json
import re
from types import SimpleNamespace
from uuid import UUID, uuid4
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from app.database import context, engine
from app.events import publish
from app.models import Organization, User, now
from app.operations import orders
from app.operations.common import settings
from app.operations.models import Catalog, EmailDelivery, Order, Shipper
from app.operations.schemas import Booking
from . import booking, extract, geocode, mailbox, oauth, vault, batch
from .models import EmailIntake, MailboxConnection
from app.agents.telemetry import step

MAX_ATTEMPTS = 3
SYSTEM = SimpleNamespace(id=None, role=None)


def reopen(row):
    """Shared retry transition used by dispatcher commands and approved technical repairs."""
    row.status, row.attempts, row.error_code = 'RECEIVED', 0, None
    row.completion_requested_at = row.completion_submitted_at = None


class AgentActor:
    """The Shipper's own account, acting through the Order agent: same permissions, audited as `AGENT`."""
    actor_type = 'AGENT'

    def __init__(self, user): self._user = user

    def __getattr__(self, name): return getattr(self._user, name)


def signal(db, action, intake):
    publish.record(db, SYSTEM, action, intake.id, intake.organization_id, 'AGENT')


def companies(model, *conditions):
    with Session(engine) as db, db.begin():
        context(db, platform=True)
        return db.scalars(select(model.organization_id).distinct().where(*conditions)).all()


def mailboxes(): return companies(MailboxConnection, MailboxConnection.enabled.is_(True))


def pending(): return companies(EmailIntake, EmailIntake.status == 'RECEIVED', EmailIntake.attempts < MAX_ATTEMPTS)


def _poll_target(db, organization_id):
    return db.scalar(select(MailboxConnection).join(Organization, Organization.id == MailboxConnection.organization_id)
        .where(MailboxConnection.organization_id == organization_id, MailboxConnection.enabled.is_(True),
            Organization.active.is_(True)).with_for_update(of=MailboxConnection))


def _mailbox_failure(db, row, code):
    first = row.last_error is None
    row.last_error, row.last_polled_at = code, now()
    if first:
        # Every failure episode, including unreadable credentials, needs a fresh report identity.
        row.version += 1
        publish.record(db, SYSTEM, 'mailbox.failed', row.id, row.organization_id, 'AGENT')


def poll_mailbox(organization_id: UUID, *, expected_target: tuple[UUID, int] | None = None):
    """Fetch/store each message once. An approved retry may pin the mailbox identity/version."""
    with Session(engine) as db, db.begin():
        context(db, organization_id)
        row = _poll_target(db, organization_id)
        if row is None or (expected_target is not None and (row.id, row.version) != expected_target): return 0
        try: password = oauth.credential(row)
        except HTTPException:
            _mailbox_failure(db, row, 'PASSWORD_UNREADABLE')
            return 0
        except oauth.SignInFailed as error:
            # A revoked or expired Microsoft/Google sign-in needs the dispatcher to sign in again.
            _mailbox_failure(db, row, 'PASSWORD_UNREADABLE' if error.code == 'PASSWORD_UNREADABLE' else 'AUTHENTICATION_FAILED')
            return 0
        observed = (row.id, row.version, row.last_polled_at)
        settings_ = (row.host, row.port, row.username, password, row.folder, row.uid_validity, row.last_uid)
    try: validity, last_uid, fetched = mailbox.fetch_new(*settings_)
    except mailbox.MailboxError as error:
        with Session(engine) as db, db.begin():
            context(db, organization_id)
            row = _poll_target(db, organization_id)
            if row and (row.id, row.version, row.last_polled_at) == observed:
                _mailbox_failure(db, row, error.code)
        return 0
    stored = 0
    with Session(engine) as db, db.begin():
        context(db, organization_id)
        row = _poll_target(db, organization_id)
        if row is None or (row.id, row.version, row.last_polled_at) != observed: return 0
        senders = _shipper_addresses(db, organization_id)
        for message in fetched:
            parsed = mailbox.parse(message.raw)
            # Mail from anyone but a company Shipper is never stored or sent to the AI; it stays in the mailbox.
            if parsed.from_address not in senders: continue
            values = dict(organization_id=organization_id, message_id=parsed.message_id, mailbox_uid=message.uid,
                received_at=parsed.received_at, from_address=parsed.from_address, from_name=parsed.from_name, subject=parsed.subject,
                body='' if message.too_large else parsed.body, sender_verified=parsed.sender_verified,
                attachment_secret=vault.seal(json.dumps(parsed.attachments)) if parsed.attachments and not message.too_large else None,
                status='FAILED' if message.too_large else 'RECEIVED', missing=[], summary='',
                error_code='MESSAGE_TOO_LARGE' if message.too_large else None, attempts=0,
                reply_to_order_id=None if message.too_large else reply_order(db, organization_id, parsed))
            identity = db.scalar(insert(EmailIntake).values(id=uuid4(), version=1, created_at=now(), updated_at=now(), **values)
                .on_conflict_do_nothing(constraint='email_intakes_message').returning(EmailIntake.id))
            if identity:
                stored += 1
                if values['status'] == 'FAILED': signal(db, 'intake.failed', db.get(EmailIntake, identity))
                else: signal(db, 'intake.received', db.get(EmailIntake, identity))
        # Only the current snapshot may advance the cursor; messages also deduplicate by Message-ID.
        row.last_uid = max(row.last_uid, last_uid) if row.uid_validity == validity else last_uid
        row.uid_validity, row.last_polled_at, row.last_error = validity, now(), None
    return stored


UPLOAD_NOTE = ('The dispatcher uploaded the attached spreadsheet of orders for this Shipper. '
    'Book each row as its own order unless rows clearly belong to the same booking.')


def import_upload(db, actor, shipper, file):
    """A dispatcher-uploaded spreadsheet becomes an intake vouched for by the dispatcher on the Shipper's behalf.
    The worker then reads, splits and books it exactly like an emailed spreadsheet; no mailbox is involved."""
    row = EmailIntake(organization_id=actor.organization_id, message_id=f'<upload:{uuid4()}>', mailbox_uid=None, received_at=now(),
        from_address=(shipper.email or '').strip().lower()[:254], from_name=(shipper.company_name or shipper.name or '')[:160],
        subject=f'Imported file: {file["filename"]}'[:500], body=UPLOAD_NOTE, attachment_secret=vault.seal(json.dumps([file])),
        sender_verified=True, shipper_id=shipper.id, status='RECEIVED', missing=[], summary='', attempts=0)
    db.add(row)
    db.flush()
    signal(db, 'intake.received', row)
    return row


def _choices(db, organization_id, kind):
    rows = db.scalars(select(Catalog).where(Catalog.organization_id == organization_id, Catalog.kind == kind, Catalog.active.is_(True)).order_by(Catalog.code))
    return [{'id': str(row.id), 'code': row.code, 'name': row.data.get('name', row.code),
        'description': row.data.get('description', ''),
        **({field: row.data.get(field) for field in ('payload_kg', 'volume_m3', 'length_cm', 'width_cm', 'height_cm', 'pallet_capacity', 'equipment', 'load_sizes')} if kind == 'VEHICLE_TYPE' else {}),
        **({'window_hours': row.data.get('window_hours')} if kind == 'SERVICE' else {})} for row in rows]


ORDER_NUMBER = re.compile(r'\b[A-Z]{2,6}-\d{3,8}\b')


def reply_order(db, organization_id, parsed):
    """The sender's open Order this email is about: the Order behind a company email it replies to, else one its subject or body names."""
    shipper = db.scalar(select(Shipper.id).where(Shipper.organization_id == organization_id, Shipper.archived_at.is_(None),
        func.lower(func.trim(Shipper.email)) == parsed.from_address).order_by(Shipper.created_at).limit(1))
    if shipper is None: return None
    candidates = []
    if parsed.thread:
        from app.events.models import Notification
        for delivery in db.scalars(select(EmailDelivery).where(EmailDelivery.organization_id == organization_id, EmailDelivery.message_id.in_(parsed.thread))):
            if delivery.notification_id: candidates.append(db.scalar(select(Notification.order_id).where(Notification.id == delivery.notification_id)))
            elif delivery.intake_id: candidates.append(db.scalar(select(EmailIntake.order_id).where(EmailIntake.id == delivery.intake_id)))
        # The Shipper's own booking email, answered in the same thread.
        candidates += db.scalars(select(EmailIntake.order_id).where(EmailIntake.organization_id == organization_id,
            EmailIntake.message_id.in_(parsed.thread), EmailIntake.order_id.is_not(None))).all()
    open_orders = select(Order.id).where(Order.organization_id == organization_id, Order.shipper_id == shipper,
        Order.status.in_(['NEW', 'ASSIGNED', 'IN_PROGRESS']))
    known = [identity for identity in candidates if identity]
    if known and (found := db.scalar(open_orders.where(Order.id.in_(known)).limit(1))): return found
    numbers = list(dict.fromkeys(ORDER_NUMBER.findall(parsed.subject + '\n' + parsed.body[:5000])))[:10]
    return db.scalar(open_orders.where(Order.number.in_(numbers)).limit(1)) if numbers else None


def _shipper_addresses(db, organization_id):
    emails = db.scalars(select(Shipper.email).where(Shipper.organization_id == organization_id, Shipper.archived_at.is_(None)))
    return {email.strip().lower() for email in emails if email and email.strip()}


def _match(db, intake):
    if intake.shipper_id: return db.get(Shipper, intake.shipper_id)
    return db.scalar(select(Shipper).where(Shipper.organization_id == intake.organization_id, Shipper.archived_at.is_(None),
        func.lower(func.trim(Shipper.email)) == intake.from_address.strip().lower()).order_by(Shipper.created_at).limit(1))


def _claim(organization_id, intake_id):
    with Session(engine) as db, db.begin():
        context(db, organization_id)
        intake = db.scalar(select(EmailIntake).where(EmailIntake.organization_id == organization_id, EmailIntake.id == intake_id,
            EmailIntake.status == 'RECEIVED').with_for_update(skip_locked=True))
        if intake is None or intake.attempts >= MAX_ATTEMPTS: return None
        intake.attempts += 1
        shipper = _match(db, intake)
        if shipper and not intake.shipper_id: intake.shipper_id = shipper.id
        try: files=json.loads(vault.unseal(intake.attachment_secret,'email attachments')) if intake.attachment_secret else []
        except (HTTPException, ValueError): files=[{'error':'Saved email attachments could not be read and require review.'}]
        reply = db.get(Order, intake.reply_to_order_id) if intake.reply_to_order_id else None
        return {'email': {'subject': intake.subject, 'body': intake.body, 'received_at': intake.received_at.isoformat(), 'attachments': files},
            'reply': {'number': reply.number, 'status': reply.status, 'scheduled_at': reply.scheduled_at.isoformat(),
                'stops': [{'kind': stop['kind'], 'address': (stop.get('address') or {}).get('text')} for stop in reply.facts['stops']]}
                if reply and reply.status in {'NEW', 'ASSIGNED', 'IN_PROGRESS'} else None,
            'saved_booking': intake.extraction if intake.extraction and intake.extraction.get('_email_batch') else None,
            'verified': intake.sender_verified, 'context': booking_context(db, organization_id, shipper)}


def booking_context(db, organization_id, shipper):
    """Catalogue, units and Shipper facts for `booking.build`; shared by email intake and dispatcher chat."""
    _, config = settings(db, SimpleNamespace(organization_id=organization_id))
    services = _choices(db, organization_id, 'SERVICE')
    default = str(config.default_service_id) if config.default_service_id else None
    package_types = _choices(db, organization_id, 'PACKAGE_TYPE')
    package = str(config.default_package_type_id) if config.default_package_type_id else None
    return {'time_zone': config.time_zone, 'services': services, 'vehicle_types': _choices(db, organization_id, 'VEHICLE_TYPE'),
        'accessorials': _choices(db, organization_id, 'ACCESSORIAL'), 'package_types': package_types,
        'dimension_unit': config.dimension_unit, 'weight_unit': config.weight_unit,
        'default_service_id': default if any(s['id'] == default for s in services) else None,
        'default_package_type_id': package if any(p['id'] == package for p in package_types) else None,
        'shipper': {'id': str(shipper.id), 'name': shipper.name, 'company_name': shipper.company_name,
            'contact_name': shipper.contact_name, 'phone': shipper.phone,
            'warehouse': shipper.warehouse, 'status': shipper.status} if shipper else None}


def _finish(organization_id, intake_id, apply):
    with Session(engine) as db, db.begin():
        context(db, organization_id)
        intake = db.scalar(select(EmailIntake).where(EmailIntake.organization_id == organization_id, EmailIntake.id == intake_id).with_for_update())
        if intake is None or intake.status != 'RECEIVED': return
        apply(db, intake)
        intake.version += 1


def _review(db, intake, draft, missing, action='intake.needs_review'):
    intake.status, intake.draft, intake.missing, intake.error_code = 'NEEDS_REVIEW', draft, missing, None
    signal(db, action, intake)


def _create(db, intake, draft):
    user = db.scalar(select(User).where(User.organization_id == intake.organization_id, User.shipper_id == intake.shipper_id,
        User.role == 'SHIPPER', User.active.is_(True)))
    if user is None: return _review(db, intake, draft, ['Shipper portal account is inactive'])
    context(db, intake.organization_id, False, intake.shipper_id)
    try:
        with db.begin_nested():
            order = orders.create_order(db, AgentActor(user), Booking.model_validate(draft), f'email-intake-{intake.id}', source='EMAIL')
    except HTTPException as error:
        context(db, intake.organization_id)
        return _review(db, intake, draft, [f'Order could not be created: {error.detail}'])
    context(db, intake.organization_id)
    intake.status, intake.draft, intake.missing, intake.order_id, intake.error_code = 'ORDER_CREATED', draft, [], UUID(str(order['id'])), None
    signal(db, 'intake.order_created', intake)


def process(organization_id: UUID, intake_id: UUID):
    step('Claiming the next queued email.', organization_id)
    claimed = _claim(organization_id, intake_id)
    if claimed is None: return
    ctx = claimed['context']
    if ctx['shipper'] is None:
        # Queued before its Shipper was archived or its address changed: ignore it without calling the AI.
        step('Email is not from a company Shipper; ignored.', organization_id)
        def ignore(db, intake):
            intake.status, intake.draft, intake.missing = 'DISCARDED', None, []
            intake.summary, intake.error_code = 'Ignored: the sender is not a company Shipper.', None
        return _finish(organization_id, intake_id, ignore)
    issues=[file['error'] for file in claimed['email'].get('attachments',[]) if file.get('error')]
    if issues: return _finish(organization_id, intake_id, lambda db,intake: _review(db,intake,None,list(dict.fromkeys(issues))))
    if claimed.get('reply') and not claimed.get('saved_booking'):
        step('Checking whether the email changes or cancels an existing order.', organization_id)
        try: intent = extract.classify_reply(claimed['email'], claimed['reply'])
        except extract.Unavailable: intent = None  # The booking read below still runs and applies its own retry policy.
        if intent and intent.intent != 'OTHER':
            verb = 'cancel' if intent.intent == 'CANCEL' else 'change'
            def requested(db, intake):
                # Never applied automatically: dispatch cancels or edits the Order from the review.
                intake.extraction = {'reply': intent.model_dump(mode='json')}
                intake.summary = f"Asks to {verb} {claimed['reply']['number']}: {intent.request}"[:500]
                _review(db, intake, None, [f"The Shipper asks to {verb} order {claimed['reply']['number']}. Review the request and update the order."])
            return _finish(organization_id, intake_id, requested)
    prompt_shipper = {'name': ctx['shipper'].get('company_name') or ctx['shipper']['name'], 'warehouse_city': (ctx['shipper']['warehouse'] or {}).get('city')}
    step('Extracting booking facts with the Order agent.', organization_id)
    try: result = extract.Extraction.model_validate(claimed['saved_booking']) if claimed.get('saved_booking') else extract.extract(claimed['email'], {**ctx, 'shipper': prompt_shipper})
    except extract.Unavailable as error:
        step('Order agent extraction unavailable; retry policy applied.', organization_id, 'WARNING')
        def failed(db, intake):
            if error.code == 'ATTACHMENT_UNREADABLE':
                return _review(db,intake,None,['The attachments could not be read reliably. Review the email or request a clearer file.'])
            intake.error_code = error.code
            if not error.retry or intake.attempts >= MAX_ATTEMPTS:
                intake.status = 'FAILED'
                signal(db, 'intake.failed', intake)
        return _finish(organization_id, intake_id, failed)
    step('Validating booking facts and addresses.',organization_id)
    if isinstance(result,extract.ExtractionBatch):
        if result.review_reasons:
            def unclear(db,row):
                row.extraction=result.model_dump(mode='json');row.summary=result.summary[:500]
                _review(db,row,None,result.review_reasons)
            return _finish(organization_id,intake_id,unclear)
        prepared=[_prepare(booking_result,ctx) for booking_result in result.orders]
        def split(db,parent):
            batch.save(db,parent,prepared,lambda db,row,item,draft,missing:_settle(db,row,item,draft,missing,ctx,claimed['verified']))
        _finish(organization_id,intake_id,split)
    else:
        item,draft,missing=_prepare(result,ctx)
        _finish(organization_id,intake_id,lambda db,row:_settle(db,row,item,draft,missing,ctx,claimed['verified']))
    step('Booking validation finished; result saved.',organization_id)


def _prepare(result,ctx):
    if not result.is_order_request: return result,None,[]
    draft,missing=booking.build(result,ctx,geocode.verify)
    return result,draft,missing


def _settle(db,intake,result,draft,missing,ctx,verified):
    metadata=(intake.extraction or {}).get('_email_batch')
    intake.extraction=result.model_dump(mode='json')
    if metadata: intake.extraction['_email_batch']=metadata
    intake.summary=result.summary[:500];intake.error_code=None
    if metadata: intake.summary=f"Order {metadata['index']} of {metadata['total']}: {intake.summary}"[:500]
    # Not an order wins over review reasons: a Shipper's non-booking email never becomes a draft.
    if not result.is_order_request:
        intake.status,intake.draft,intake.missing='NOT_AN_ORDER',None,[];return
    if result.review_reasons: return _review(db,intake,draft,result.review_reasons)
    if ctx['shipper'].get('status', 'ACTIVE') != 'ACTIVE':
        missing=[f"Shipper account is {ctx['shipper']['status'].lower().replace('_', ' ')}",*missing]
    # A known company Shipper is authoritative for email intake. Mail authentication is
    # retained as diagnostic metadata, but does not block its matched booking.
    if missing: _review(db,intake,draft,missing)
    else: _create(db,intake,draft)


def process_pending(organization_id: UUID, limit=25):
    with Session(engine) as db, db.begin():
        context(db, organization_id)
        identities = db.scalars(select(EmailIntake.id).where(EmailIntake.organization_id == organization_id, EmailIntake.status == 'RECEIVED',
            EmailIntake.attempts < MAX_ATTEMPTS).order_by(EmailIntake.received_at).limit(limit)).all()
    for identity in identities: process(organization_id, identity)
    return len(identities)
