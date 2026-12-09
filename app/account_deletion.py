"""Dispatcher self-service deletion of the company account.

A company has one dispatcher, so deleting that account closes the workspace. Deletion is refused
while operational work is open. Records stay for retention; access, credentials and billing end.
"""
import secrets
from fastapi import HTTPException
from sqlalchemy import select, delete, func, update
from app.models import Organization, User, LoginSession, now
from app.security import verify, hash_password, rate_limit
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
        end_company_access(db, org.id)
        # Release the dispatcher's sign-in email and phone so the person can register again.
        account = db.get(User, user.id)
        account.login_id, account.phone = f'deleted-{account.id}@deleted.invalid', ''
        account.password_hash = hash_password(secrets.token_urlsafe(32))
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
    """Deactivate every company sign-in, API key and mailbox, and have the billing worker cancel the subscription."""
    from app.integrations.models import ApiKey
    from app.intake.models import MailboxConnection
    from app.company_billing.models import CompanyBilling
    from app.company_billing.recurring import request_sync
    db.execute(update(User).where(User.organization_id == organization_id, User.active.is_(True)).values(active=False, version=User.version + 1, updated_at=now()))
    db.execute(update(ApiKey).where(ApiKey.organization_id == organization_id, ApiKey.revoked_at.is_(None)).values(revoked_at=now()))
    db.execute(update(MailboxConnection).where(MailboxConnection.organization_id == organization_id).values(enabled=False))
    billing = db.get(CompanyBilling, organization_id)
    if billing: request_sync(billing)
