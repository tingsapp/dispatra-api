"""A freight load's paper files: one rate con, BOL and POD each. Uploading marks the paper received and replaces an earlier
file of that kind; marking it not received removes the file. Uploading the POD may send the carrier invoice
(`carrier_invoices.maybe_auto_send`)."""
import base64
import hashlib
from fastapi import HTTPException
from sqlalchemy import select
from app.models import now
from app.services import audit
from .common import command, version, changed
from .models import LoadPaper
from .schemas import LoadPapers, LoadPaperView
from . import carrier_invoices


def list_papers(db, actor, identity):
    from .orders import visible_order
    order = visible_order(db, actor, identity)
    return [LoadPaperView.model_validate(row).model_dump(mode='json') for row in carrier_invoices.papers(db, order).values()]


def upload(db, actor, identity, data, key):
    from .orders import visible_order, order_view
    content = base64.b64decode(data.content_base64)
    digest = hashlib.sha256(content).hexdigest()
    def run():
        order = visible_order(db, actor, identity, True); version(order, data.version)
        if order.status == 'CANCELLED': raise HTTPException(409, 'Cancelled loads keep the papers they had.')
        if not order.facts.get('broker'): raise HTTPException(409, 'Only broker loads have papers.')
        old = carrier_invoices.papers(db, order).get(data.paper)
        if old is not None:
            audit(db, actor, 'load_paper.replaced', old.id, actor.organization_id)
            db.delete(old); db.flush()
        row = LoadPaper(organization_id=actor.organization_id, order_id=order.id, kind=data.paper, file_name=data.file_name.strip(),
            media_type=data.media_type, size=len(content), digest=digest, content=data.content_base64)
        db.add(row); db.flush()
        audit(db, actor, 'load_paper.uploaded', row.id, actor.organization_id)
        papers = {**(order.facts.get('papers') or {}), data.paper: now().isoformat()}
        order.facts = {**order.facts, 'papers': LoadPapers.model_validate(papers).model_dump(mode='json')}
        changed(db, actor, order, 'order.updated')
        if data.paper == 'pod': carrier_invoices.maybe_auto_send(db, actor, order)
        return order_view(order, actor)
    # The command record keeps a fingerprint of the file, never the file itself.
    payload = {**data.model_dump(mode='json', exclude={'content_base64'}), 'digest': digest}
    return command(db, actor, key, 'load-paper:' + str(identity), payload, run)


def paper_file(db, actor, identity, kind):
    from .orders import visible_order
    row = carrier_invoices.papers(db, visible_order(db, actor, identity)).get(kind)
    if row is None: raise HTTPException(404, 'No file was uploaded for this paper.')
    return row


def remove(db, order, kind, actor):
    row = db.scalar(select(LoadPaper).where(LoadPaper.organization_id == order.organization_id, LoadPaper.order_id == order.id, LoadPaper.kind == kind))
    if row is not None:
        audit(db, actor, 'load_paper.removed', row.id, actor.organization_id)
        db.delete(row); db.flush()
