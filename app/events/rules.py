"""Which events become inbox notifications, for whom, and with what text.

Text never contains addresses, contact details, prices or private dispatcher notes; drivers and
Shippers see Order numbers only. Clients reauthorize through normal reads before opening a record.
"""
from dataclasses import dataclass
from sqlalchemy import select
from app.models import User


@dataclass(frozen=True)
class Note:
    user: User
    severity: str
    title: str
    body: str


class Recipients:
    """Active accounts per audience, loaded at most once per commit."""
    def __init__(self, db, organization_id):
        self.db, self.organization_id, self._dispatchers = db, organization_id, None

    def dispatchers(self):
        if self._dispatchers is None:
            self._dispatchers = list(self.db.scalars(select(User).where(User.organization_id == self.organization_id,
                User.role == 'DISPATCHER', User.active.is_(True)).order_by(User.created_at, User.id)))
        return self._dispatchers

    def account(self, column, value):
        if value is None: return []
        user = self.db.scalar(select(User).where(User.organization_id == self.organization_id, column == value, User.active.is_(True)))
        return [user] if user else []

    def shipper(self, audience): return self.account(User.shipper_id, audience.shipper_id)

    def driver(self, audience): return self.account(User.driver_id, audience.driver_id)


def _order(db, audience):
    from app.operations.models import Order
    return db.get(Order, audience.order_id) if audience.order_id else None


def notes(db, action, entity_id, audience, actor, recipients):
    from app.operations import models as m
    order = _order(db, audience)
    number = order.number if order else ''
    by_shipper = actor.role == 'SHIPPER'
    dispatch, shipper, driver = recipients.dispatchers, lambda: recipients.shipper(audience), lambda: recipients.driver(audience)

    def to(users, severity, title, body): return [Note(user, severity, title, body) for user in users]

    if action == 'message.created':
        from app.chat.models import Conversation, Message
        message = db.get(Message, entity_id)
        conversation = db.get(Conversation, message.conversation_id) if message else None
        if not conversation: return []
        if conversation.kind == 'ADMIN_DISPATCHER':
            if message.sender_role == 'ADMIN':
                users = recipients.account(User.id, conversation.dispatcher_id)
            else:
                from app.database import context
                from sqlalchemy import text
                saved = db.execute(text("SELECT current_setting('app.organization_id',true),current_setting('app.platform',true),current_setting('app.shipper_id',true),current_setting('app.driver_id',true)")).one()
                try:
                    context(db)
                    users = list(db.scalars(select(User).where(User.role == 'ADMIN', User.active.is_(True))))
                finally:
                    context(db, saved[0] or None, saved[1] == 'true', saved[2] or None, saved[3] or None)
        elif conversation.kind == 'DRIVER_SHIPPER':
            users = driver() if message.sender_role == 'SHIPPER' else shipper()
        elif message.sender_role == 'DISPATCHER':
            users = driver() if conversation.kind == 'DISPATCH_DRIVER' else shipper()
        else:
            users = dispatch()
        sender = {'ADMIN': 'Admin', 'DISPATCHER': 'Dispatch', 'SHIPPER': 'Shipper', 'DRIVER': 'driver'}[message.sender_role]
        return to(users, 'INFO', f'New message from {sender}', f'{number}: open chat to reply.' if number else 'Open chat to reply.')

    if action in {'watch.detected','watch.escalated','watch.driver_replied','watch.update_requested'}:
        from app.order_watch.models import Incident
        incident = db.get(Incident, entity_id)
        if incident: return to(dispatch(), incident.severity, incident.title, f'{number}: {incident.description}')
    if action == 'watch.question_created':
        return to(driver(), 'WARNING', 'Order progress question', f'{number}: please send a progress update.')
    if action == 'order.created' and order:
        # One note per dispatcher per event: the notification dedupe key is the event, so a price review joins the booking note.
        review = order.pricing.get('status') != 'PRICED'
        severity, needs = ('WARNING', ' Needs a price review.') if review else ('INFO', '')
        result = []
        if actor.kind == 'AGENT':
            owner = db.get(m.Shipper, order.shipper_id)
            result += to(dispatch(), severity, 'New order from email', f'{number} from {owner.name if owner else "a Shipper"}.{needs}')
            result += to(shipper(), 'INFO', 'Order received', f'{number} created from your email.')
        elif by_shipper:
            owner = db.get(m.Shipper, order.shipper_id)
            result += to(dispatch(), severity, 'New order booked', f'{number} from {owner.name if owner else "a Shipper"}.{needs}')
        elif review:
            result += to(dispatch(), 'WARNING', 'Price review needed', f'{number} needs a price review.')
        return result
    if action in {'order.updated', 'order.cancelled'} and order:
        verb = 'changed' if action == 'order.updated' else 'cancelled'
        title, severity = ('Order updated', 'INFO') if action == 'order.updated' else ('Order cancelled', 'WARNING')
        if by_shipper: return to(dispatch(), severity, title, f'{number} {verb} by the Shipper.')
        return to(shipper(), severity, title, f'{number} {verb} by dispatch.')
    if action == 'order.assigned' and order:
        # Other dispatchers hear about manual (re)assignments; auto dispatch has its own notice and the actor never notifies themself.
        assignee = db.get(m.Route, order.route_id) if order.route_id else None
        chosen = db.get(m.Driver, assignee.driver_id) if assignee else None
        return (to(driver(), 'INFO', 'Order assigned', f'{number} assigned to you.')
            + to(shipper(), 'INFO', 'Driver assigned', f'{number} has a driver.')
            + (to(dispatch(), 'INFO', 'Order assigned', f'{number} assigned to {chosen.name if chosen else "a driver"}.') if actor.kind == 'USER' else []))
    if action == 'order.unassigned' and order:
        return (to(shipper(), 'INFO', 'Assignment changed', f'{number} is waiting for a new driver.')
            + (to(dispatch(), 'INFO', 'Order unassigned', f'{number} is waiting for a driver.') if actor.kind == 'USER' else []))
    if action == 'route.updated':
        return to(driver(), 'WARNING', 'Route updated', 'New stops added. Review your route when safe.')
    if action == 'route.resequenced':
        route = db.get(m.Route, entity_id)
        moved = (route.plan.get('driver_moves') or [{}])[-1] if route else {}
        stop = db.get(m.OrderStop, moved['stop_id']) if moved.get('stop_id') else None
        target = db.get(m.Order, stop.order_id) if stop else None
        chosen = db.get(m.Driver, route.driver_id) if route else None
        what = f"the {'pickup' if stop.kind == 'PICKUP' else 'drop-off'} for {target.number}" if stop and target else 'another stop'
        return to(dispatch(), 'INFO', 'Stop order changed', f'{chosen.name if chosen else "The driver"} is going to {what} next.')
    if action == 'route.order_cancelled':
        return to(driver(), 'WARNING', 'Order cancelled', 'Dispatch cancelled an order on your route. Review your route when safe.')
    if action == 'route.order_removed':
        return to(driver(), 'INFO', 'Route updated', 'Dispatch took an order off your planned route. Review your route.')
    if action == 'route.released':
        return to(driver(), 'INFO', 'Assignment changed', 'A planned route was removed.')
    if action == 'order.started' and order:
        return to(shipper(), 'INFO', 'Order in progress', f'{number} is on the way.')
    if action == 'order.completed' and order and (order.booking or {}).get('outcome') == 'NOT_DELIVERED':
        return (to(shipper(), 'WARNING', 'Order not delivered', f'{number} could not be delivered. Dispatch will contact you to arrange delivery.')
            + to(dispatch(), 'WARNING', 'Order not delivered', f'{number} was closed as not delivered. Arrange re-delivery or return.'))
    if action == 'order.completed' and order:
        return (to(shipper(), 'INFO', 'Order delivered', f'{number} delivered. Proof of delivery is available.')
            + to(dispatch(), 'INFO', 'Order delivered', f'{number} delivered.'))
    if action == 'order.completion_held' and order:
        return to(dispatch(), 'WARNING', 'Completion on hold', f'{number}: open issue needs review.')
    if action == 'issue.reported':
        from app.operations.tracking import ISSUE_LABELS
        issue = db.get(m.Issue, entity_id)
        label = ISSUE_LABELS.get(issue.kind, 'Issue reported') if issue else 'Issue reported'
        return to(dispatch(), 'CRITICAL', 'Issue reported', f'{number}: {label}.' if number else f'{label}.')
    if action in {'email.failed', 'email.unknown'}:
        delivery = db.get(m.EmailDelivery, entity_id)
        if delivery and delivery.notification_id:
            # A possibly-duplicated order update is harmless; only a definite failure needs attention.
            if action == 'email.unknown': return []
            return to(dispatch(), 'WARNING', 'Order update email not sent', 'A Shipper update email failed. Check Settings → Mailbox.')
        document = ('fee invoice' if delivery and delivery.fee_invoice_id else 'carrier invoice' if delivery and delivery.order_id
            else 'draft completion' if delivery and delivery.intake_id else 'quote')
        if action == 'email.failed':
            return to(dispatch(), 'WARNING', 'Email not sent', f'A {document} email failed. Send it again.')
        return to(dispatch(), 'CRITICAL', 'Email status unknown', f'A {document} email may have sent. Check before resending.')
    if action == 'intake.needs_review':
        from app.intake.models import EmailIntake
        intake = db.get(EmailIntake, entity_id)
        owner = db.get(m.Shipper, intake.shipper_id) if intake and intake.shipper_id else None
        return to(dispatch(), 'WARNING', 'Email order needs review', f'Email from {owner.name if owner else "a Shipper"} needs more details.')
    if action == 'intake.details_submitted':
        return to(dispatch(), 'INFO', 'Draft details received', 'A Shipper completed a draft. Review it in Orders.')
    if action == 'intake.unknown_sender':
        return to(dispatch(), 'WARNING', 'Email from unknown sender', 'Order email from an unknown address needs review.')
    if action == 'intake.failed':
        return to(dispatch(), 'WARNING', 'Order email not processed', 'An email could not be read. See Settings → Mailbox.')
    if action == 'mailbox.failed':
        return to(dispatch(), 'CRITICAL', 'Load mailbox disconnected', 'Cannot read the load mailbox. Check its settings.')
    if action == 'dispatch.auto_assigned' and order:
        from app.dispatch.models import DispatchDecision
        decision = db.get(DispatchDecision, entity_id)
        chosen = db.get(m.Driver, decision.driver_id) if decision and decision.driver_id else None
        return to(dispatch(), 'INFO', 'Order auto-assigned', f'{number} assigned to {chosen.name if chosen else "a driver"}.')
    if action == 'dispatch.no_candidate' and order:
        return to(dispatch(), 'WARNING', 'No driver available', f'{number}: no eligible driver.')
    if action in {'duty.started_by_dispatcher', 'duty.ended_by_dispatcher'}:
        on = action == 'duty.started_by_dispatcher'
        return to(driver(), 'INFO', 'On duty' if on else 'Off duty', f'Dispatch set you {"on" if on else "off"} duty.')
    return []
