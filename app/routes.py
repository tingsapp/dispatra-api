from uuid import UUID
from typing import Annotated
from fastapi import APIRouter, Depends, Header, Query, Request, Response, HTTPException
from sqlalchemy import select, delete
from sqlalchemy.orm import Session
from . import auth, services
from .database import session
from .models import User, LoginSession
from .operations.models import Shipper
from .schemas import (Login, AccountView, CustomerCreate, TrialSignup,
                      CustomerAccessView, CustomerView, ProfileUpdate, PasswordChange, PasswordReset, DriverLogin, DriverSession,
                      VerificationView, VerificationCode, PasswordResetRequest, PasswordResetView, PasswordResetCode, PasswordResetResend,
                      AccountDeletionCheck, AccountDeletion, AccountDeletionResult)
from .security import digest

router = APIRouter(prefix='/api/v1')
DB = Annotated[Session, Depends(session)]
OperationKey = Annotated[str, Header(alias='Idempotency-Key', min_length=16, max_length=80, pattern=r'^[a-zA-Z0-9-]+$')]

@router.post('/auth/signup', response_model=AccountView | VerificationView, status_code=201)
def signup(data: TrialSignup, request: Request, response: Response, db: DB, idempotency_key: OperationKey):
    from .registration import start_trial
    return start_trial(db, data, request, response, idempotency_key)

@router.post('/auth/login', response_model=AccountView | VerificationView)
def login(data: Login, request: Request, response: Response, db: DB):
    return auth.login(db, data, request, response)

@router.get('/auth/verification', response_model=VerificationView)
def verification_status(request: Request, db: DB):
    from .verification import current, view
    row, _, org = current(db, request)
    if not org.verification_pending: raise HTTPException(409, 'Email is already verified. Please sign in.')
    return view(row)

@router.post('/auth/verification/resend', response_model=VerificationView)
def verification_resend(request: Request, response: Response, db: DB, idempotency_key: OperationKey):
    from .verification import resend
    return resend(db, request, response, idempotency_key)

@router.post('/auth/verification/confirm', response_model=AccountView)
def verification_confirm(data: VerificationCode, request: Request, response: Response, db: DB, idempotency_key: OperationKey):
    from .verification import confirm
    return confirm(db, data, request, response, idempotency_key)

@router.post('/auth/password/reset/request', response_model=PasswordResetView)
def password_reset_request(data: PasswordResetRequest, request: Request, response: Response, db: DB):
    from .password_reset import request_reset
    return request_reset(db, request, response, data)

@router.get('/auth/password/reset/status', response_model=PasswordResetView)
def password_reset_status(request: Request, db: DB):
    from .password_reset import status
    return status(db, request)

@router.post('/auth/password/reset/resend', response_model=PasswordResetView)
def password_reset_resend(data: PasswordResetResend, request: Request, response: Response, db: DB):
    from .password_reset import resend
    return resend(db, request, response, data.reset_token)

@router.post('/auth/password/reset/confirm')
def password_reset_confirm(data: PasswordResetCode, request: Request, response: Response, db: DB):
    from .password_reset import confirm
    return confirm(db, request, response, data)

@router.post('/auth/driver/login', response_model=DriverSession)
def driver_login(data: DriverLogin, request: Request, response: Response, db: DB):
    response.headers['Cache-Control'] = 'no-store'
    return auth.login(db, data, request, response, mobile=True)

@router.post('/auth/driver/password', response_model=DriverSession)
def driver_password(data: PasswordChange, response: Response, db: DB, user: User = Depends(auth.authenticated)):
    response.headers['Cache-Control'] = 'no-store'
    if user.role != 'DRIVER': raise HTTPException(403, 'Driver access required.')
    return auth.change_password(db, user, data, response, mobile=True)

@router.get('/auth/me', response_model=AccountView)
def me(db: DB, user: User = Depends(auth.authenticated)):
    return auth.account_view(db, user)

@router.post('/auth/logout', status_code=204)
def logout(request: Request, response: Response, db: DB):
    token = auth.request_token(request)
    if token:
        login_session = db.get(LoginSession,digest(token))
        if login_session:
            from .database import context
            context(db,login_session.organization_id)
            account = db.get(User,login_session.user_id)
            # Browser sign-out ends access, not the driver's operational availability.
            # Native sign-out retains its explicit End Duty / sensor-stop boundary.
            if token.startswith('dm_') and account and account.driver_id:
                from .operations.execution import close_duty_on_logout
                close_duty_on_logout(db,account)
            db.delete(login_session)
    response.delete_cookie(auth.COOKIE, path='/', secure=auth.SECURE, httponly=True, samesite='strict')

@router.post('/auth/password', status_code=204)
def password(data: PasswordChange, response: Response, db: DB, user: User = Depends(auth.authenticated)):
    auth.change_password(db, user, data, response)

@router.get('/companies/{slug}/account/deletion', response_model=AccountDeletionCheck)
def account_deletion_check(slug: str, db: DB, user: User = Depends(auth.dispatcher)):
    from .account_deletion import pending_work
    return pending_work(db, user.organization_id)

@router.post('/companies/{slug}/account/deletion', response_model=AccountDeletionResult,
             description='Delete the company account. Refused while orders, routes, issues or email orders are open; requires the dispatcher password.')
def delete_account(slug: str, data: AccountDeletion, response: Response, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    from .account_deletion import delete_company_account
    return delete_company_account(db, user, data, response, idempotency_key)

@router.get('/companies/{slug}/customers', response_model=list[CustomerAccessView])
def customers(slug: str, db: DB, after: UUID | None = None, limit: int = Query(50, ge=1, le=100), user: User = Depends(auth.dispatcher)):
    query = select(Shipper, User.login_id).join(User, User.shipper_id == Shipper.id).where(Shipper.organization_id == user.organization_id).order_by(Shipper.id).limit(limit)
    if after: query = query.where(Shipper.id > after)
    return [{**CustomerView.model_validate(c).model_dump(), 'login_id': login} for c, login in db.execute(query)]

@router.post('/companies/{slug}/customers', response_model=CustomerAccessView, status_code=201)
def create_customer(slug: str, data: CustomerCreate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.dispatcher)):
    return services.create_customer(db, user, data, idempotency_key)

@router.post('/companies/{slug}/customers/{customer_id}/password', status_code=204)
def reset_password(slug: str, customer_id: UUID, data: PasswordReset, db: DB, user: User = Depends(auth.dispatcher)):
    services.reset_customer_password(db, user, customer_id, data.password)

@router.get('/companies/{slug}/profile', response_model=CustomerView)
def profile(slug: str, db: DB, user: User = Depends(auth.customer)):
    return db.scalar(select(Shipper).where(Shipper.id == user.shipper_id, Shipper.organization_id == user.organization_id))

@router.patch('/companies/{slug}/profile', response_model=CustomerView)
def update_profile(slug: str, data: ProfileUpdate, db: DB, idempotency_key: OperationKey, user: User = Depends(auth.customer)):
    return services.update_profile(db, user, data, idempotency_key)
