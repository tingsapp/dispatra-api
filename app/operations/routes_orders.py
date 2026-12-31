from uuid import UUID
from datetime import datetime
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select
from app import auth
from app.models import User
from app.routes import DB, OperationKey
from . import orders, dispatch, issues, queries, fee_invoices
from .common import record, settings
from .models import Order, Route, Issue, Shipper, Catalog, EmailDelivery
from .schemas import (OrderCompletion, ProgressUpdateView, Booking, OrderUpdate, OrderView, Assignment,
    AssignmentView, RouteView, RouteCommand, Version, IssueInput, IssueView, IssueResolve, CatalogView, DeliveryProofView, BookingPreferences, BookingDriverView, RoadPathView, EmailDeliveryView, TrackingView, PaperUpdate,
    FeeInvoiceView, FeeInvoiceCreate, FeeInvoicePaid, LoadPaperInput, LoadPaperView, CarrierInvoiceView, PaperKind)

router = APIRouter(prefix='/api/v1/companies/{slug}', tags=['Orders and delivery'])


def booking_actor(user: User = Depends(auth.company_user)):
    if user.role not in {'DISPATCHER','SHIPPER'}: raise HTTPException(403, 'Order booking access required.')
    return user


@router.get('/booking-drivers', response_model=list[BookingDriverView])
def booking_drivers(slug: str, db: DB, user: User = Depends(booking_actor)):
    """Drivers a booking may request. Names only: no contact, location, duty or payout details."""
    return orders.bookable_drivers(db, user)


@router.post('/orders', response_model=OrderView, status_code=201)
def create(slug: str, data: Booking, db: DB, idempotency_key: OperationKey, user: User = Depends(booking_actor)):
    return orders.create_order(db,user,data,idempotency_key)


@router.get('/orders', response_model=list[OrderView])
def list_orders(slug: str, db: DB, after: UUID | None = None, limit: int = Query(50,ge=1,le=200),
    date_from: datetime | None = None, date_to: datetime | None = None,
    status: Literal['NEW','ASSIGNED','IN_PROGRESS','COMPLETED','CANCELLED'] | None = None,
    service_id: UUID | None = None,
    pricing_status: Literal['PRICED','NEEDS_ATTENTION'] | None = None,
    search: str | None = Query(default=None, max_length=120),
    archived: bool = False,
    user: User = Depends(booking_actor)):
    if archived and user.role != 'DISPATCHER': raise HTTPException(403, 'Dispatcher access required.')
    rows = queries.order_page(db, user, after=after, limit=limit, date_from=date_from,
        date_to=date_to, status=status, service_id=service_id,
        pricing_status=pricing_status, search=search, archived=archived)
    return [orders.order_view(row, user) for row in rows]


@router.get('/orders/{identity}', response_model=OrderView)
def get_order(slug: str, identity: UUID, db: DB, user: User = Depends(booking_actor)):
    return orders.order_view(orders.visible_order(db,user,identity),user)


@router.get('/orders/{identity}/tracking', response_model=TrackingView)
def order_tracking(slug: str, identity: UUID, db: DB, user: User = Depends(booking_actor)):
    from .tracking import order_tracking as tracking
    return tracking(db, user, identity)


@router.get('/orders/{identity}/tracking/map', response_class=Response, responses={200: {'content': {'image/png': {}}}})
def order_tracking_map(slug: str, identity: UUID, db: DB, user: User = Depends(booking_actor)):
    """Static map image of the tracking view (same stops and driver visibility); query parameters only bust the browser cache."""
    from .tracking_map import tracking_map
    return Response(tracking_map(db, user, identity), media_type='image/png')


@router.get('/orders/{identity}/road-path', response_model=RoadPathView)
def order_road_path(slug: str, identity: UUID, db: DB, user: User = Depends(booking_actor)):
    """Own-Order road preview before assignment; assigned truck geometry requires its explicit road profile."""
    from .road_display import path
    row = orders.visible_order(db, user, identity)
    return path(db, user, row)


@router.put('/orders/{identity}', response_model=OrderView)
def edit_order(slug: str, identity: UUID, data: OrderUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(booking_actor)):
    return orders.update_order(db,user,identity,data,idempotency_key)


@router.post('/orders/{identity}/papers', response_model=OrderView)
def mark_paper(slug: str, identity: UUID, data: PaperUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Mark a freight load's rate con, BOL or POD received, or missing again."""
    return orders.mark_paper(db,user,identity,data,idempotency_key)


@router.get('/orders/{identity}/paper-files', response_model=list[LoadPaperView])
def list_paper_files(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    from . import load_papers
    return load_papers.list_papers(db, user, identity)


@router.post('/orders/{identity}/paper-files', response_model=OrderView)
def upload_paper_file(slug: str, identity: UUID, data: LoadPaperInput, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Upload a load's rate con, BOL or POD (PDF, JPG or PNG, up to 5 MB): marks it received. The POD may send the carrier invoice."""
    from . import load_papers
    return load_papers.upload(db, user, identity, data, idempotency_key)


@router.get('/orders/{identity}/paper-files/{paper}')
def paper_file(slug: str, identity: UUID, paper: PaperKind, db: DB, user: User = Depends(auth.dispatcher)):
    """The paper file itself, shown inline in the browser."""
    import base64
    from . import load_papers
    row = load_papers.paper_file(db, user, identity, paper)
    name = ''.join(char for char in row.file_name if char.isalnum() or char in ' .-_')[:120] or 'paper'
    return Response(base64.b64decode(row.content), media_type=row.media_type,
        headers={'Content-Disposition': f'inline; filename="{name}"', 'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/orders/{identity}/carrier-invoice', response_model=CarrierInvoiceView)
def carrier_invoice(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    from . import carrier_invoices
    return carrier_invoices.view(db, user, orders.visible_order(db, user, identity))


@router.get('/orders/{identity}/carrier-invoice/pdf')
def carrier_invoice_pdf(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    from . import carrier_invoices
    order = orders.visible_order(db, user, identity)
    return Response(carrier_invoices.invoice_pdf(db, user, order), media_type='application/pdf',
        headers={'Content-Disposition': f'inline; filename="Invoice-{order.number}.pdf"', 'Cache-Control': 'private, no-store'})


@router.post('/orders/{identity}/carrier-invoice/send', response_model=CarrierInvoiceView)
def send_carrier_invoice(slug: str, identity: UUID, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Email the carrier's invoice with the load's papers to the broker or factoring company, from the company mailbox."""
    from . import carrier_invoices
    return carrier_invoices.send(db, user, identity, idempotency_key)


@router.get('/fee-invoices', response_model=list[FeeInvoiceView])
def list_fee_invoices(slug: str, db: DB, user: User = Depends(auth.dispatcher)):
    """Sent and paid fee invoices, plus drafts worked out from delivered loads not invoiced yet."""
    return fee_invoices.list_invoices(db,user)


@router.post('/fee-invoices', response_model=FeeInvoiceView)
def send_fee_invoice(slug: str, data: FeeInvoiceCreate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Freeze a finished week's draft for one carrier as a sent invoice and email it, with its PDF, from the company mailbox."""
    return fee_invoices.send_invoice(db,user,data,idempotency_key)


@router.post('/fee-invoices/{identity}/paid', response_model=FeeInvoiceView)
def mark_fee_invoice_paid(slug: str, identity: UUID, data: FeeInvoicePaid, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return fee_invoices.mark_paid(db,user,identity,data,idempotency_key)


@router.post('/fee-invoices/{identity}/email', response_model=FeeInvoiceView)
def email_fee_invoice(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Email a sent invoice to the carrier again after its email failed."""
    return fee_invoices.resend(db,user,identity,data,idempotency_key)


@router.get('/fee-invoices/{identity}/pdf')
def fee_invoice_pdf(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    """The invoice as the carrier receives it."""
    from fastapi.responses import Response
    invoice, content = fee_invoices.invoice_pdf(db, user, identity)
    return Response(content, media_type='application/pdf', headers={'Content-Disposition': f'inline; filename="Fee-invoice-{invoice.number}.pdf"', 'Cache-Control': 'private, no-store'})


@router.delete('/fee-invoices/{identity}', response_model=dict)
def cancel_fee_invoice(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Cancel a sent, unpaid invoice; its loads go back to the draft."""
    return fee_invoices.cancel_invoice(db,user,identity,data,idempotency_key)


@router.post('/orders/{identity}/cancel', response_model=OrderView)
def cancel(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(booking_actor)):
    return orders.cancel_order(db,user,identity,data,idempotency_key)


@router.post('/orders/{identity}/archive', response_model=OrderView)
def archive(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return orders.archive_order(db,user,identity,data,idempotency_key)


@router.post('/orders/{identity}/restore', response_model=OrderView)
def restore(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return orders.restore_order(db,user,identity,data,idempotency_key)


@router.post('/orders/{identity}/complete', response_model=OrderView)
def complete(slug: str, identity: UUID, data: OrderCompletion, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return orders.complete_order(db,user,identity,data,idempotency_key)


@router.post('/orders/{identity}/assign', response_model=AssignmentView)
def assign(slug: str, identity: UUID, data: Assignment, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return dispatch.assign(db,user,identity,data,idempotency_key)


@router.post('/orders/{identity}/unassign', response_model=AssignmentView)
def unassign(slug: str, identity: UUID, data: Version, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    """Take one Order off its planned Route; the driver keeps the Route's other Orders."""
    return dispatch.unassign_order(db,user,identity,data,idempotency_key)


@router.get('/routes', response_model=list[RouteView])
def routes(slug: str, db: DB, after: UUID | None = None, limit: int = Query(50,ge=1,le=100), user: User = Depends(auth.dispatcher)):
    query = select(Route).where(Route.organization_id == user.organization_id).order_by(Route.id).limit(limit)
    if after: query = query.where(Route.id > after)
    return [dispatch.route_view(db,user,r) for r in db.scalars(query)]


@router.get('/routes/{identity}/road-path', response_model=RoadPathView)
def route_road_path(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    """The Route's road line in planned stop order, from fresh driver GPS or vehicle parking through every remaining visit."""
    from . import driver_route_path
    return driver_route_path.path(db, user, identity)


@router.get('/routes/{identity}/approach', response_model=RoadPathView)
def route_approach(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    """Road segment from fresh driver GPS or vehicle parking to the next pending visit."""
    from .route_approach import path
    return path(db, user, identity)


@router.post('/routes/{identity}/release', response_model=RouteView)
def release(slug: str, identity: UUID, data: RouteCommand, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return dispatch.release(db,user,identity,data,idempotency_key)


@router.get('/email-deliveries/{identity}', response_model=EmailDeliveryView)
def email_delivery(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    return record(db, EmailDelivery, user, identity)


@router.post('/orders/{identity}/issues', response_model=IssueView, status_code=201)
def report_issue(slug: str, identity: UUID, data: IssueInput, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.company_user)):
    return issues.report(db,user,identity,data,idempotency_key)


@router.get('/issues', response_model=list[IssueView])
def list_issues(slug: str, db: DB, after: UUID | None = None, limit: int = Query(50,ge=1,le=100), order_id: UUID | None = None,
        resolved: bool | None = None, user: User = Depends(auth.dispatcher)):
    query = select(Issue).where(Issue.organization_id == user.organization_id).order_by(Issue.id).limit(limit)
    if after: query = query.where(Issue.id > after)
    if order_id: query = query.where(Issue.order_id == order_id)
    if resolved is not None: query = query.where(Issue.resolved.is_(resolved))
    return db.scalars(query).all()


@router.post('/issues/{identity}/resolve', response_model=IssueView)
def resolve_issue(slug: str, identity: UUID, data: IssueResolve, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return issues.resolve(db,user,identity,data,idempotency_key)


@router.get('/orders/{identity}/delivery-proof', response_model=list[DeliveryProofView])
def delivery_proof(slug: str, identity: UUID, db: DB, user: User = Depends(booking_actor)):
    from .models import OrderStop, RouteStop, Evidence
    from .labels import scan_count
    order=orders.visible_order(db,user,identity)
    visits=db.execute(select(RouteStop,OrderStop).join(OrderStop,OrderStop.id == RouteStop.stop_id).where(
        RouteStop.organization_id == user.organization_id,OrderStop.order_id == order.id,
        OrderStop.kind == 'DROPOFF',RouteStop.status == 'COMPLETED')).all()
    result=[]
    for visit,stop in visits:
        if visit.movements.get('outcome') == 'NOT_DELIVERED': continue
        evidence=db.scalars(select(Evidence).where(Evidence.organization_id == user.organization_id,Evidence.stop_id == stop.id,Evidence.kind.in_(('PHOTO','SIGNATURE'))).order_by(Evidence.captured_at)).all()
        accepted=visit.movements.get('evidence_ids')
        if accepted is not None: evidence=[e for e in evidence if str(e.id) in accepted]
        result.append({'stop_id':str(stop.id),'address':stop.data['address'],'completed_at':visit.completed_at,
            'recipient_name':visit.movements.get('recipient_name',''),'unattended':visit.movements.get('unattended',False),
            'completed_by_dispatcher':visit.movements.get('completed_by') == 'DISPATCHER',
            **dict(zip(('labels_scanned','labels'),scan_count(order,stop,visit.movements))),
            'evidence':[{'id':str(e.id),'kind':e.kind,'captured_at':e.captured_at} for e in evidence]})
    return result



@router.get('/orders/{identity}/progress-updates', response_model=list[ProgressUpdateView])
def progress_updates(slug: str, identity: UUID, db: DB, user: User = Depends(auth.dispatcher)):
    """The Order's driver progress feed, newest first: progress questions with their answers, and stop reports (resolved
    ones included) with reasons, responsibility, notes and photos. A report filed by a reply is shown on that reply."""
    from datetime import timedelta
    from .models import Issue, OrderStop
    from . import stop_reasons
    from app.order_watch.models import Incident, Question
    order=orders.visible_order(db,user,identity)
    stops={s.id:s for s in db.scalars(select(OrderStop).where(OrderStop.organization_id == user.organization_id,OrderStop.order_id == order.id))}
    issues=list(db.scalars(select(Issue).where(Issue.organization_id == user.organization_id,Issue.order_id == order.id)))
    def place(stop_id):
        stop=stops.get(stop_id)
        return {'stop_kind':stop.kind if stop else None,'address':stop.data['address']['text'] if stop else ''}
    policy=stop_reasons.company_policy(db,user)
    def said(reasons):
        reasons=[r for r in reasons if r != 'NO_PROBLEM'] or reasons
        return {'reasons':[policy.label(r) for r in reasons],'responsibility':policy.stop_responsibility(reasons) if reasons else None}
    result,shown=[],set()
    for q,incident in db.execute(select(Question,Incident).join(Incident,Incident.id == Question.incident_id).where(
            Question.organization_id == user.organization_id,Question.order_id == order.id)):
        reasons=q.reasons or ([q.reason] if q.reason else [])
        # A reply that needed a report filed it in the same transaction, with the same reasons, at a stop of this Order.
        filed=next((i for i in issues if q.answered_at and i.reasons == reasons and abs(i.created_at-q.answered_at) < timedelta(seconds=5)),None)
        if filed: shown.add(filed.id)
        result.append({'id':q.id,'kind':'QUESTION','at':q.created_at,**place(filed.stop_id if filed else incident.stop_id),
            'prompt':q.prompt.removeprefix(f'{order.number}:').strip(),'status':q.status if q.status in ('OPEN','ANSWERED') else 'CLOSED',
            **(said(reasons) if q.answered_at else {'reasons':[],'responsibility':None}),'notes':q.details if q.answered_at else '',
            'photo_ids':filed.photo_ids if filed else [],'replied_at':q.answered_at,'estimated_ready_at':q.estimated_ready_at,
            'resolution':filed.resolution if filed and filed.resolved else ''})
    for row in issues:
        if row.id in shown: continue
        reasons=row.reasons or [stop_reasons.LEGACY_KIND.get(row.kind,'OTHER')]
        # Reason reports store "<labels>\n\n<notes>" (stop_reasons.describe); older ones are free text.
        notes=row.description.split('\n\n',1)[1] if row.reasons and '\n\n' in row.description else '' if row.reasons else row.description
        result.append({'id':row.id,'kind':'REPORT','at':row.created_at,**place(row.stop_id),'prompt':'','status':'RESOLVED' if row.resolved else 'OPEN',
            **said(reasons),'notes':notes,'photo_ids':row.photo_ids or [],'resolution':row.resolution if row.resolved else ''})
    return sorted(result,key=lambda r:r['at'],reverse=True)


@router.get('/booking-preferences', response_model=BookingPreferences)
def booking_preferences(slug: str, db: DB, user: User = Depends(booking_actor)):
    _, config = settings(db, user)
    values = {field: getattr(config, field) for field in BookingPreferences.model_fields if field != 'dispatch_fee_percent'}
    if user.role == 'SHIPPER' and user.shipper_id:
        from .models import Shipper
        values['dispatch_fee_percent'] = fee_invoices.fee_rate(config, db.get(Shipper, user.shipper_id))
    return BookingPreferences(**values)
