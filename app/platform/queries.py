"""Platform-owner read projections, always filtered by explicit organization IDs."""
from sqlalchemy import select, func, or_, tuple_, case
from app.models import Organization, User, LoginSession, AuditEvent, now
from app.operations.models import Shipper, Driver, Order, Settings
from .schemas import CompanySummary, CompanyDetail, DispatcherView, AuditEntry

AUDITED = ('organization.%', 'dispatcher.%', 'subscription.company_%')


def _role_count(role, active_only=False):
    query = select(func.count()).select_from(User).where(User.organization_id == Organization.id, User.role == role)
    if active_only: query = query.where(User.active.is_(True))
    return query.correlate(Organization).scalar_subquery()


def _escape(text):
    return text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def companies(db, search=None, status=None, after=None, limit=50):
    query = (select(Organization, _role_count('DISPATCHER').label('dispatchers'), _role_count('DISPATCHER', True).label('active_dispatchers'),
                    func.coalesce(Settings.data['logo_url'].astext, '').label('logo_url'), Settings.data['tms_workspace'].label('tms_workspace'))
             .outerjoin(Settings, Settings.organization_id == Organization.id))
    if search:
        pattern = f'%{_escape(search.strip().lower())}%'
        query = query.where(or_(func.lower(Organization.name).like(pattern, escape='\\'), Organization.slug.like(pattern, escape='\\')))
    if status: query = query.where(Organization.active.is_(status == 'ACTIVE'))
    if after:
        anchor = db.execute(select(func.lower(Organization.name), Organization.id).where(Organization.id == after)).first()
        if anchor: query = query.where(tuple_(func.lower(Organization.name), Organization.id) > tuple(anchor))
    query = query.order_by(func.lower(Organization.name), Organization.id).limit(limit)
    return [CompanySummary.model_validate({**_org(org), 'dispatcher_count': total, 'active_dispatcher_count': active, 'logo_url': logo, 'tms_workspace': external is True})
            for org, total, active, logo, external in db.execute(query)]


def _org(org):
    return {key: getattr(org, key) for key in ('id', 'slug', 'name', 'active', 'workspace_enabled', 'payment_required', 'version', 'created_at', 'updated_at', 'trial_started_at', 'trial_ends_at', 'trial_activated_at', 'deleted_at', 'deletion_reason', 'deletion_note')} | {
        'deleted_login_id': (org.deletion_restore or {}).get('login_id') if org.deleted_at else None}


def company_detail(db, org):
    roles = dict(db.execute(select(User.role, func.count()).where(User.organization_id == org.id).group_by(User.role)).all())
    active = db.scalar(select(func.count()).select_from(User).where(User.organization_id == org.id, User.role == 'DISPATCHER', User.active.is_(True)))
    sessions = db.scalar(select(func.count()).select_from(LoginSession).where(LoginSession.organization_id == org.id, LoginSession.expires_at > now()))
    return CompanyDetail.model_validate({**_org(org), 'dispatcher_count': roles.get('DISPATCHER', 0), 'active_dispatcher_count': active,
        'shipper_account_count': roles.get('SHIPPER', 0), 'driver_account_count': roles.get('DRIVER', 0),
        'active_session_count': sessions, **company_totals(db, org.id), **company_contact(db, org.id)}).model_dump(mode='json')


TOTAL_FIELDS = ('shipper_count', 'driver_count', 'order_count')


def company_totals(db, organization_id):
    # Count saved records in every status, including archived directory records.
    counts = db.execute(select(*[
        select(func.count()).select_from(model).where(model.organization_id == organization_id).scalar_subquery()
        for model in (Shipper, Driver, Order)
    ])).one()
    return dict(zip(TOTAL_FIELDS, counts))


def company_contact(db, organization_id):
    row = db.scalar(select(Settings).where(Settings.organization_id == organization_id))
    data = row.data if row else {}
    address = data.get('address')
    return {'tms_workspace': data.get('tms_workspace') is True, 'logo_url': data.get('logo_url', ''), 'phone': data.get('phone', ''), 'address': address.get('text', '') if isinstance(address, dict) else address or '',
            'settings_version': row.version if row else None}


def include_company_details(db, organization_id, detail):
    # Older idempotent results predate these fields; enrich without reapplying writes.
    if all(field in detail for field in (*TOTAL_FIELDS, 'phone', 'address', 'settings_version', 'logo_url', 'tms_workspace', 'workspace_enabled', 'payment_required')): return detail
    org = db.get(Organization, organization_id)
    return {**company_totals(db, organization_id), **company_contact(db, organization_id), **detail,
        'workspace_enabled': org.workspace_enabled, 'payment_required': org.payment_required, 'active': org.active}


def _sessions():
    return select(func.count()).select_from(LoginSession).where(LoginSession.user_id == User.id, LoginSession.expires_at > now()).correlate(User).scalar_subquery()


def dispatcher_view(db, account):
    sessions = db.scalar(select(func.count()).select_from(LoginSession).where(LoginSession.user_id == account.id, LoginSession.expires_at > now()))
    return DispatcherView.model_validate({**_account(account), 'active_session_count': sessions}).model_dump(mode='json')


def _account(account):
    return {key: getattr(account, key) for key in ('id', 'login_id', 'display_name', 'active', 'version', 'created_at', 'updated_at', 'last_login_at')}


def dispatchers(db, organization_id):
    query = (select(User, _sessions()).where(User.organization_id == organization_id, User.role == 'DISPATCHER')
             .order_by(case((User.active.is_(True), 0), else_=1), User.created_at, User.id))
    return [DispatcherView.model_validate({**_account(account), 'active_session_count': sessions}) for account, sessions in db.execute(query)]


def audit_history(db, organization_id, limit=50):
    query = (select(AuditEvent, User.login_id, User.role).outerjoin(User, User.id == AuditEvent.actor_id)
             .where(AuditEvent.organization_id == organization_id, or_(*[AuditEvent.action.like(prefix) for prefix in AUDITED]))
             .order_by(AuditEvent.created_at.desc(), AuditEvent.id).limit(limit))
    return [AuditEntry(id=event.id, action=event.action, entity_id=event.entity_id, actor_login_id=login or 'Payment service', actor_role=role or 'SYSTEM', created_at=event.created_at)
            for event, login, role in db.execute(query)]
