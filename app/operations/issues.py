from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from app.models import now
from app.services import audit
from .models import Evidence, Issue, Order, OrderStop, Route, RouteStop
from . import stop_reasons
from .common import record, version, changed, command, dump
from .schemas import IssueResolve
from .pricing import apply_extra_time


def report(db, actor, identity, data, key, *, monitor_incident_id=None):
    def run():
        order = record(db, Order, actor, identity, True)
        if actor.role == 'DRIVER':
            route = record(db, Route, actor, order.route_id) if order.route_id else None
            if not route or route.driver_id != actor.driver_id: raise HTTPException(404, 'Order not found.')
        elif actor.role == 'SHIPPER' and order.shipper_id != actor.shipper_id: raise HTTPException(404, 'Order not found.')
        if order.status in {'COMPLETED','CANCELLED'}: raise HTTPException(409, 'Order is closed.')
        stop = None
        if data.stop_id:
            stop = record(db, OrderStop, actor, data.stop_id)
            if stop.order_id != identity: raise HTTPException(404, 'Stop not found.')
        for photo in data.photo_ids:
            evidence = db.get(Evidence, photo)
            if (not evidence or evidence.organization_id != actor.organization_id or evidence.kind != 'ISSUE_PHOTO' or evidence.stop_id != data.stop_id
                    or actor.role == 'DRIVER' and evidence.driver_id != actor.driver_id):
                raise HTTPException(422, 'Report photos must be taken at this stop.')
        fields = data.model_dump(exclude={'reasons', 'photo_ids'})
        policy = stop_reasons.company_policy(db, actor)
        if data.reasons:
            if problem := policy.check(data.reasons, data.description, data.photo_ids): raise HTTPException(422, problem)
            fields.update(kind=policy.issue_kind(data.reasons, stop and stop.kind), description=policy.describe(data.reasons, data.description))
        row = Issue(organization_id=actor.organization_id, order_id=identity, **fields, reasons=list(data.reasons),
            photo_ids=[str(p) for p in data.photo_ids], holds_completion=not data.reasons or policy.serious(data.reasons))
        db.add(row); db.flush(); audit(db, actor, 'issue.reported', row.id, actor.organization_id)
        from app.order_watch.commands import reported
        reported(db, actor, row, monitor_incident_id)
        return jsonable_encoder(dump(row))
    # Empty new fields stay out of the request fingerprint, so older reports replay unchanged.
    payload = {k: v for k, v in data.model_dump(mode='json').items() if k not in ('reasons', 'photo_ids') or v}
    return command(db, actor, key, 'issue:' + str(identity), payload, run)


def resolve(db, actor, identity, data, key):
    def run():
        row = record(db, Issue, actor, identity, True); version(row, data.version)
        row.resolved, row.resolution = True, data.resolution
        changed(db, actor, row, 'issue.resolved')
        order = record(db, Order, actor, row.order_id, True)
        pending = db.scalar(select(RouteStop.id).join(OrderStop, OrderStop.id == RouteStop.stop_id).where(
            OrderStop.order_id == order.id, RouteStop.organization_id == actor.organization_id, RouteStop.status != 'COMPLETED'))
        # An Order held by issues before completion stopped waiting for them (2026-12-09) completes now.
        if order.status == 'IN_PROGRESS' and order.route_id and not pending: complete(db, actor, order, now())
        return jsonable_encoder(dump(row))
    return command(db, actor, key, 'issue-resolve:' + str(identity), data.model_dump(), run)


def complete(db, actor, order, at):
    """Complete an Order: price its Extra time and resolve every report still open on it. Reports never hold completion;
    whoever completes is asked first to make sure they are handled."""
    apply_extra_time(db, actor, order)
    order.status, order.completed_at = 'COMPLETED', at
    changed(db, actor, order, 'order.completed')
    # A failed delivery's reports stay open: dispatch still has to arrange the cargo's re-delivery or return.
    if (order.booking or {}).get('outcome') == 'NOT_DELIVERED': return
    from .orders import company_scope
    # The driver who completes the Order may not see reports filed by dispatch.
    with company_scope(db, actor):
        for issue in db.scalars(select(Issue).where(Issue.organization_id == actor.organization_id, Issue.order_id == order.id, Issue.resolved.is_(False)).with_for_update()).all():
            issue.resolved, issue.resolution = True, RESOLVED_ON_COMPLETION
            changed(db, actor, issue, 'issue.resolved')


RESOLVED_ON_COMPLETION = 'Resolved automatically when the order was completed.'


def resolve_many(db, actor, data, key):
    """Resolve each listed issue through `resolve`, so every one keeps its version check, events and Order completion."""
    for item in data.issues: resolve(db, actor, item.id, IssueResolve(version=item.version, resolution=data.resolution), key)
    return {'updated': len(data.issues)}
