import os
import re
from uuid import uuid4
from fastapi import FastAPI, Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from .routes import router
from .database import engine
from .schemas import ErrorEnvelope

app = FastAPI(title='Dispatra API', version='0.2.0', responses={
    status: {'model': ErrorEnvelope} for status in [400,401,403,404,409,422,429,503]
})
origins = {origin.strip() for origin in os.environ.get('WEB_ORIGINS', 'http://localhost:3000,http://127.0.0.1:3000').split(',') if origin.strip()}
origins.add('https://dispatra.vercel.app')
TMS_WEBHOOK = re.compile(r'^/api/v1/companies/[a-z0-9-]{1,63}/integrations/tms/events$')
# Unauthenticated native app calls: driver sign-in and forgotten-password reset (no session or bearer exists yet).
NATIVE_PUBLIC = {'/api/v1/auth/driver/login', '/api/v1/auth/password/reset/request',
                 '/api/v1/auth/password/reset/resend', '/api/v1/auth/password/reset/confirm'}

def error(request, status, message, fields=None):
    return JSONResponse(status_code=status, content={'error': {
        'code': {401:'UNAUTHENTICATED',403:'FORBIDDEN',404:'NOT_FOUND',409:'CONFLICT',422:'VALIDATION',429:'RATE_LIMITED',503:'UNAVAILABLE'}.get(status,'BAD_REQUEST'),
        'message': message, 'details': {}, 'field_errors': fields or [], 'retryable': status in [429,503],
        'request_id': getattr(request.state, 'request_id', str(uuid4()))}})

@app.middleware('http')
async def boundary(request: Request, call_next):
    request.state.request_id = str(uuid4())
    # A 200 KB PNG/JPEG expands to roughly 274 KB when encoded in a profile JSON body.
    logo_profile = re.fullmatch(r'/api/v1/companies/[^/]+/(?:shipper/profile|settings)', request.url.path)
    # Carrier documents: a 5 MB file is about 6.7 MB as base64.
    body_limit = 7_200_000 if request.method == 'POST' and request.url.path.endswith('/documents') and '/shippers/' in request.url.path \
        else 3_000_000 if request.url.path.endswith('/evidence') else 524288 if logo_profile else 262144
    # A TMS webhook authenticates with an HMAC signature of the body, never a session, so browser checks do not apply.
    tms_webhook = request.method == 'POST' and TMS_WEBHOOK.match(request.url.path) is not None
    # API keys are sent explicitly by servers and never attached by browsers, so they carry no CSRF risk.
    stripe_webhook = request.method == 'POST' and request.url.path == '/api/v1/billing/stripe/webhook'
    api_key = not request.cookies.get('dispatra_session') and request.headers.get('authorization', '').startswith('Bearer dsp_')
    native_request = not request.url.path.startswith(('/api/v1/auth/signup', '/api/v1/auth/verification')) and (tms_webhook or stripe_webhook or api_key or (not request.headers.get('origin') and not request.cookies.get('dispatra_session')
        and request.headers.get('x-requested-with') == 'Dispatra'
        and (request.url.path in NATIVE_PUBLIC
             or request.headers.get('authorization', '').startswith('Bearer dm_'))))
    if request.method not in {'GET','HEAD','OPTIONS'} and not native_request and (
        request.headers.get('origin') not in origins or request.headers.get('x-requested-with') != 'Dispatra'
    ):
        response = error(request, 403, 'Request origin could not be verified.')
    elif not request.headers.get('content-length', '0').isdigit() or int(request.headers.get('content-length', '0')) > body_limit:
        response = error(request, 413, 'Request is too large.')
    else:
        try:
            response = await call_next(request)
        except Exception as exc:
            from .agents.diagnostics import api_failure
            await run_in_threadpool(api_failure, getattr(request.state, 'organization_id', None), exc)
            raise
    # Availability failures are infrastructure signals, not new application-code faults.
    if response.status_code >= 500 and request.url.path not in {'/ready', '/health', '/api/v1/availability'}:
        from .agents.diagnostics import api_failure
        await run_in_threadpool(api_failure, getattr(request.state, 'organization_id', None))
    response.headers.update({'Cache-Control':'no-store', 'X-Content-Type-Options':'nosniff',
                             'X-Request-ID':request.state.request_id})
    return response

@app.exception_handler(HTTPException)
async def http_error(request, exc): return error(request, exc.status_code, str(exc.detail))

@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Never echo submitted passwords or other input values in validation responses.
    fields = [{'field': '.'.join(map(str,e['loc'])), 'message': e['msg']} for e in exc.errors()]
    return error(request, 422, 'Check the entered information.', fields)

@app.exception_handler(IntegrityError)
async def conflict(request, exc):
    constraint = getattr(getattr(exc.orig, 'diag', None), 'constraint_name', '')
    if constraint in {'users_role_login_unique', 'users_role_phone_unique'}:
        return error(request, 409, 'That email or phone is already used by an account with this role.')
    return error(request, 409, 'A record with those identifiers already exists, or a relationship is invalid.')

@app.exception_handler(SQLAlchemyError)
async def unavailable(request, exc): return error(request, 503, 'Database unavailable. Please try again.')

@app.get('/')
def root() -> dict[str,str]: return {'message':'Welcome to the Dispatra API'}

@app.get('/health')
def health() -> dict[str,str]: return {'status':'ok'}

@app.get('/ready')
def ready() -> dict[str,str]:
    with engine.connect() as connection:
        role = connection.execute(text('SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user')).one()
        if role.rolsuper or role.rolbypassrls: raise HTTPException(503, 'Runtime database role is not restricted.')
        connection.execute(text('SELECT id, verification_pending, payment_method_valid_until, billing_enrolled, billing_access_until FROM organizations LIMIT 0'))
        connection.execute(text('SELECT id FROM email_verifications LIMIT 0'))
        connection.execute(text('SELECT id FROM support_tickets LIMIT 0'))
        connection.execute(text('SELECT id, pricing FROM orders LIMIT 0'))
        connection.execute(text('SELECT id, arrived_at FROM route_stops LIMIT 0'))
        connection.execute(text('SELECT id, status FROM email_deliveries LIMIT 0'))
        connection.execute(text('SELECT seq, tx FROM events LIMIT 0'))
        connection.execute(text('SELECT id, status FROM agent_runs LIMIT 0'))
        connection.execute(text('SELECT id, status FROM technical_issues LIMIT 0'))
        connection.execute(text('SELECT id, status FROM order_watch_incidents LIMIT 0'))
        connection.execute(text('SELECT id, monthly_price FROM subscription_plans LIMIT 0'))
        connection.execute(text('SELECT organization_id, status FROM company_subscriptions LIMIT 0'))
        connection.execute(text('SELECT organization_id, consented_at, stripe_subscription, pending, lease_until FROM company_billing LIMIT 0'))
        connection.execute(text('SELECT id, paused FROM connector_connections LIMIT 0'))
        connection.execute(text('SELECT id, enabled FROM connector_providers LIMIT 0'))
        connection.execute(text('SELECT id, status FROM connector_setup_requests LIMIT 0'))
    return {'status':'ready'}

app.include_router(router)
from .operations.routes_directory import router as directory_router
from .operations.routes_orders import router as orders_router
from .operations.routes_driver import router as driver_router
from .operations.reporting import router as reporting_router
for operational_router in [directory_router, orders_router, driver_router, reporting_router]:
    app.include_router(operational_router)

from .platform.routes import router as platform_router
app.include_router(platform_router)
from .platform.billing import router as billing_router, public_router as subscription_router
app.include_router(billing_router)
app.include_router(subscription_router)
from .platform.subscription_routes import router as company_subscription_router
app.include_router(company_subscription_router)
from .platform.notification_routes import router as platform_notifications_router
app.include_router(platform_notifications_router)
from .agents.routes import router as agent_monitor_router, client_router as diagnostic_router, company_router as company_activity_router
app.include_router(agent_monitor_router)
app.include_router(diagnostic_router)
app.include_router(company_activity_router)
from .events.routes import router as events_router
app.include_router(events_router)
from .events.websocket import router as websocket_router
app.include_router(websocket_router)
from .intake.routes import router as intake_router, sign_in_router as mailbox_sign_in_router
app.include_router(intake_router)
app.include_router(mailbox_sign_in_router)
from .dispatch.routes import router as dispatch_router
app.include_router(dispatch_router)
from .chat.routes import router as chat_router
app.include_router(chat_router)
from .chat.admin_routes import router as admin_chat_router
app.include_router(admin_chat_router)
from .push.routes import router as push_router
app.include_router(push_router)
from .integrations.routes import api_keys as api_key_router, receiver as tms_receiver, router as integrations_router, webhooks as webhook_router
for integration_router in [integrations_router, tms_receiver, webhook_router, api_key_router]:
    app.include_router(integration_router)

from .order_watch.routes import owner_router as order_watch_owner, company_router as order_watch_company
app.include_router(order_watch_owner)
app.include_router(order_watch_company)

from .connectors.routes import router as connectors_router
app.include_router(connectors_router)
from .connectors.admin_routes import router as connector_admin_router
app.include_router(connector_admin_router)
from .connectors.privacy import CallbackPrivacyMiddleware
app.add_middleware(CallbackPrivacyMiddleware)

from .assistant.routes import router as assistant_router
app.include_router(assistant_router)

from .company_billing.routes import router as company_payment_router
app.include_router(company_payment_router)

from .assistant.public import router as public_assistant_router
app.include_router(public_assistant_router)
from .agents.availability import router as availability_router
app.include_router(availability_router)
