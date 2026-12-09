"""Dispatcher self-service deletion of the company account.

A company has one dispatcher, so deleting that account closes the workspace. Deletion is refused
while operational work is open. Records stay for retention; access and billing end. What deletion
switched off is kept in `deletion_restore` so the platform owner can recover the account.
"""
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import select, delete, func, update
from app.models import Organization, User, LoginSession, now
from app.security import verify, rate_limit
from app.services import audit, once
from app.operations.common import company_lock
from app.operations.models import Order, Route, Issue

REVIEW = ('RECEIVED', 'NEEDS_REVIEW', 'UNKNOWN_SENDER')


def pending_work(db, organization_id):
    from app.intake.models import EmailIntake
    def count(model, *where):
        return db.scalar(select(func.count()).select_from(model).where(model.organization_id == organization_id, *where)) or 0
    work = {
        'open_orders': count(Order, Order.status.in_(['NEW', 'ASSIGNED', 'IN_PROGRESS'])),
        'open_routes': count(Route, Route.status.in_(['PLANNED', 'IN_PROGRESS'])),
        'unresolved_issues': count(Issue, Issue.resolved.is_(False)),
        'email_orders_to_review': count(EmailIntake, EmailIntake.status.in_(REVIEW)),
    }
    return {**work, 'can_delete': not any(work.values())}


def delete_company_account(db, user, data, response, key):
    def run():
        company_lock(db, user)
        org = db.scalar(select(Organization).where(Organization.id == user.organization_id).with_for_update())
        if org.deleted_at: raise HTTPException(409, 'This account is already deleted.')
        if not pending_work(db, org.id)['can_delete']:
            raise HTTPException(409, 'Finish or cancel all open orders, routes, issues and email orders before deleting the account.')
        org._active, org.billing_access_until = False, None
        org.deleted_at, org.deletion_reason, org.deletion_note = now(), data.reason, data.details
        org.version += 1; org.updated_at = now()
        db.execute(delete(LoginSession).where(LoginSession.organization_id == org.id))
        from app.platform.service import close_open_duty
        close_open_duty(db, user, org.id)
        account = db.get(User, user.id)
        users, mailboxes = end_company_access(db, org.id)
        org.deletion_restore = {'dispatcher': str(account.id), 'login_id': account.login_id, 'phone': account.phone,
                                'users': users, 'mailboxes': mailboxes}
        # Release the dispatcher's sign-in email and phone so the person can register again.
        account.login_id, account.phone = f'deleted-{account.id}@deleted.invalid', ''
        account.version += 1; account.updated_at = now()
        audit(db, user, 'organization.deleted', org.id, org.id)
        db.flush()
        return {'deleted_at': org.deleted_at.isoformat()}
    db.refresh(user, with_for_update=True)
    rate_limit('account-delete:' + str(user.id), 10)
    if not verify(data.password, user.password_hash): raise HTTPException(400, 'Password is incorrect.')
    result = once(db, user, key, 'company-account-delete', data.model_dump(exclude={'password'}), run)
    from app.auth import COOKIE, SECURE
    response.delete_cookie(COOKIE, path='/', secure=SECURE, httponly=True, samesite='strict')
    return result


def end_company_access(db, organization_id):
    """Deactivate every company sign-in, API key and mailbox, and have the billing worker cancel the subscription.
    Returns the ids of the users and mailboxes it switched off."""
    from app.integrations.models import ApiKey
    from app.intake.models import MailboxConnection
    from app.company_billing.models import CompanyBilling
    from app.company_billing.recurring import request_sync
    users = db.scalars(update(User).where(User.organization_id == organization_id, User.active.is_(True))
        .values(active=False, version=User.version + 1, updated_at=now()).returning(User.id)).all()
    db.execute(update(ApiKey).where(ApiKey.organization_id == organization_id, ApiKey.revoked_at.is_(None)).values(revoked_at=now()))
    mailboxes = db.scalars(update(MailboxConnection).where(MailboxConnection.organization_id == organization_id, MailboxConnection.enabled.is_(True))
        .values(enabled=False).returning(MailboxConnection.id)).all()
    billing = db.get(CompanyBilling, organization_id)
    if billing: request_sync(billing)
    return [str(id) for id in users], [str(id) for id in mailboxes]


def recover_company_account(db, actor, org, login_id):
    """Platform-owner recovery: reopen the workspace with the users and mailboxes deletion switched off.
    Revoked API keys stay revoked and the subscription stays cancelled until it is resumed."""
    from app.intake.models import MailboxConnection
    from app.platform.service import unique_login
    if not org.deleted_at: raise HTTPException(409, 'This company account is not deleted.')
    restore = org.deletion_restore or {}
    login_id = login_id or restore.get('login_id')
    if not login_id: raise HTTPException(409, 'Enter the dispatcher login to recover this account.')
    query = select(User).where(User.organization_id == org.id, User.role == 'DISPATCHER')
    if restore.get('dispatcher'): query = query.where(User.id == UUID(restore['dispatcher']))
    account = db.scalar(query.order_by(User.created_at).limit(1).with_for_update())
    if account is None: raise HTTPException(409, 'This company has no dispatcher account to recover.')
    unique_login(db, org.id, login_id, account.id)
    # Shipper and driver sign-ins come back; deletions from before the snapshot reopen all of them.
    reopen = update(User).where(User.organization_id == org.id, User.role != 'DISPATCHER', User.active.is_(False))
    if 'users' in restore: reopen = reopen.where(User.id.in_([UUID(id) for id in restore['users']]))
    db.execute(reopen.values(active=True, version=User.version + 1, updated_at=now()))
    if restore.get('mailboxes'):
        db.execute(update(MailboxConnection).where(MailboxConnection.organization_id == org.id, MailboxConnection.id.in_([UUID(id) for id in restore['mailboxes']])).values(enabled=True))
    phone = restore.get('phone') or ''
    # The phone may have been registered again meanwhile; the dispatcher can add it back from the profile.
    taken = phone and db.scalar(select(User.id).where(User.role == 'DISPATCHER', User.id != account.id,
        func.account_phone(User.phone) == func.account_phone(phone)).limit(1))
    account.login_id, account.phone, account.active = login_id, '' if taken else phone, True
    account.version += 1; account.updated_at = now()
    org._active = True
    org.deleted_at = org.deletion_reason = org.deletion_restore = None
    org.deletion_note = ''
    audit(db, actor, 'organization.recovered', org.id, org.id)
