"""A freight carrier's paperwork: one current file per kind (OTHER keeps several). Uploading a kind again replaces it.

The dispatcher uploads files, or asks the carrier for the ones still missing (`request_documents`): the carrier gets a
portal notification, emailed too when it keeps email updates on, and uploads them in its own portal."""
import base64
import hashlib
from fastapi import HTTPException
from sqlalchemy import select
from app.services import audit
from .common import record, version, command, operational_shipper
from .models import CarrierDocument
from .schemas import CarrierDocumentView


def list_documents(db, actor, carrier_id):
    operational_shipper(db, actor, carrier_id)
    rows = db.scalars(select(CarrierDocument).where(CarrierDocument.organization_id == actor.organization_id, CarrierDocument.carrier_id == carrier_id)
        .order_by(CarrierDocument.created_at.desc())).all()
    return [CarrierDocumentView.model_validate(row).model_dump(mode='json') for row in rows]


def upload_document(db, actor, carrier_id, data, key):
    content = base64.b64decode(data.content_base64)
    digest = hashlib.sha256(content).hexdigest()
    def run():
        carrier = operational_shipper(db, actor, carrier_id, True)
        if carrier.archived_at: raise HTTPException(409, 'Archived carriers cannot take new documents.')
        if data.kind != 'OTHER':
            for old in db.scalars(select(CarrierDocument).where(CarrierDocument.organization_id == actor.organization_id,
                    CarrierDocument.carrier_id == carrier.id, CarrierDocument.kind == data.kind)):
                audit(db, actor, 'carrier_document.replaced', old.id, actor.organization_id)
                db.delete(old)
        row = CarrierDocument(organization_id=actor.organization_id, carrier_id=carrier.id, kind=data.kind, file_name=data.file_name.strip(),
            media_type=data.media_type, size=len(content), digest=digest, content=data.content_base64, expires_on=data.expires_on)
        db.add(row); db.flush()
        audit(db, actor, 'carrier_document.uploaded', row.id, actor.organization_id)
        return CarrierDocumentView.model_validate(row).model_dump(mode='json')
    # The command record keeps a fingerprint of the file, never the file itself.
    payload = {**data.model_dump(mode='json', exclude={'content_base64'}), 'digest': digest}
    return command(db, actor, key, 'carrier-document:' + str(carrier_id), payload, run)


NAMES = {'DISPATCH_AGREEMENT': 'Dispatch agreement', 'OPERATING_AUTHORITY': 'Operating authority', 'INSURANCE': 'Certificate of insurance',
    'TAX_FORM': 'W-9 or business number', 'FACTORING_NOA': 'Factoring notice (NOA)', 'VOID_CHEQUE': 'Void cheque',
    'POWER_OF_ATTORNEY': 'Limited power of attorney', 'OTHER': 'Other document'}


def request_documents(db, actor, carrier_id, data, key):
    """Tells the carrier which papers to upload: one portal notification (and email) per request."""
    from uuid import uuid4
    from app.models import User
    from app.events.models import Event, Notification
    from app.events.email import Sender
    from app.push import service as push
    def run():
        carrier = operational_shipper(db, actor, carrier_id)
        if carrier.archived_at: raise HTTPException(409, 'Archived carriers cannot be asked for documents.')
        user = db.scalar(select(User).where(User.organization_id == actor.organization_id, User.shipper_id == carrier.id, User.active.is_(True)))
        if user is None: raise HTTPException(422, f'{carrier.name} has no active portal login, so it cannot upload documents. Upload them yourself.')
        names = [NAMES[kind] for kind in dict.fromkeys(data.kinds)]
        body = f'Please upload: {", ".join(names)}. Open Documents in your portal.'[:500]
        correlation, event_id, identity = uuid4(), uuid4(), uuid4()
        db.add(Event(id=event_id, organization_id=actor.organization_id, type='carrier_document.requested', actor_type='USER', actor_id=actor.id,
            entity='shipper', entity_id=carrier.id, entity_version=carrier.version, dispatchers=True, shipper_id=carrier.id, correlation_id=correlation))
        row = Notification(id=identity, organization_id=actor.organization_id, recipient_user_id=user.id, shipper_id=carrier.id, event_id=event_id,
            kind='carrier_document.requested', severity='WARNING', title='Documents requested', body=body, dedupe_key=f'carrier_document.requested:{identity}')
        db.add(row)
        db.add(Event(id=uuid4(), organization_id=actor.organization_id, type='notification.created', actor_type='USER', actor_id=actor.id,
            entity='notification', entity_id=identity, entity_version=1, dispatchers=False, shipper_id=carrier.id, user_id=user.id,
            correlation_id=correlation, causation_id=event_id))
        db.flush()
        mail = Sender(db, actor.organization_id)
        mail.queue(row, user)  # only with a company mailbox and the carrier's email updates on
        push.for_notification(db, row, user)
        return {'requested': names, 'emailed': mail.enabled and carrier.email_updates and bool(carrier.email)}
    return command(db, actor, key, 'carrier-document-request:' + str(carrier_id), data.model_dump(mode='json'), run)


def document_file(db, actor, identity):
    return record(db, CarrierDocument, actor, identity)


def delete_document(db, actor, identity, data, key):
    def run():
        row = record(db, CarrierDocument, actor, identity, lock=True)
        version(row, data.version)
        audit(db, actor, 'carrier_document.deleted', row.id, actor.organization_id)
        db.delete(row); db.flush()
        return {'id': str(identity)}
    return command(db, actor, key, 'carrier-document-delete:' + str(identity), data.model_dump(mode='json'), run)
