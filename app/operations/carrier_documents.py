"""A freight carrier's paperwork: one current file per kind (OTHER keeps several). Uploading a kind again replaces it."""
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
