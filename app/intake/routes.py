"""Company mailbox: Dispatra sends company mail from it. Incoming mail is not read into orders (retired 2026-12-31)."""
import json
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from html import escape
from urllib.parse import urlencode
from sqlalchemy import select
from app import auth
from app.models import User
from app.routes import DB, OperationKey
from app.security import rate_limit
from app.services import audit
from app.operations.common import command
from . import mailbox, oauth, vault
from .models import MailboxConnection
from .schemas import MailboxSignIn, MailboxCheck, MailboxCheckResult, MailboxInput, MailboxView

router = APIRouter(prefix='/api/v1/companies/{slug}/email-intake', tags=['Company mailbox'])
# Microsoft and Google need one fixed redirect URI; it forwards to the company's own finish step, which checks the signed-in dispatcher.
sign_in_router = APIRouter(prefix='/api/v1/mailbox-oauth', tags=['Company mailbox'])


@sign_in_router.get('/callback', response_model=None, responses={200: {'description': 'A page that continues to the finish step', 'content': {'text/html': {'schema': {'type': 'string'}}}}})
def mailbox_sign_in_callback(state: Annotated[str, Query(min_length=20, max_length=2000)],
        code: Annotated[str, Query(max_length=4096)] = '', error: Annotated[str, Query(max_length=200)] = ''):
    from app.connectors.service import origin
    slug = oauth.read_state(state)['s']
    query = urlencode({'state': state, 'code': code, 'error': error})
    # Browsers withhold the strict session cookie on a redirect chain that began at the provider, so the finish step is
    # reached by a navigation from this page instead of a 303.
    url = escape(f'{origin()}/api/v1/companies/{slug}/email-intake/mailbox/sign-in/finish?{query}')
    return HTMLResponse(f'<!doctype html><meta name="referrer" content="no-referrer"><meta http-equiv="refresh" content="0;url={url}"><a href="{url}">Continue</a>',
        headers={'Referrer-Policy': 'no-referrer', 'Cache-Control': 'no-store'})
Dispatcher = Annotated[User, Depends(auth.dispatcher)]
MESSAGES = {'HOST_NOT_FOUND': 'Mailbox server was not found.', 'HOST_NOT_ALLOWED': 'Mailbox server address is not allowed.',
    'CONNECTION_FAILED': 'Could not connect to the mailbox server.', 'AUTHENTICATION_FAILED': 'Mailbox sign-in failed. Check the username and app password.',
    'FOLDER_NOT_FOUND': 'Mailbox folder was not found.', 'FOLDER_STATUS_UNAVAILABLE': 'Mailbox folder could not be read.',
    'SMTP_HOST_NOT_FOUND': 'Outgoing (SMTP) server was not found.', 'SMTP_HOST_NOT_ALLOWED': 'Outgoing (SMTP) server address is not allowed.',
    'SMTP_CONNECTION_FAILED': 'Could not connect to the outgoing (SMTP) server.', 'SMTP_AUTHENTICATION_FAILED': 'Outgoing (SMTP) sign-in failed. Check the server and app password.'}


def saved_secret(row):
    """The saved app password, or a fresh Microsoft/Google token; 422 when that sign-in no longer works."""
    try: return oauth.credential(row)
    except oauth.SignInFailed: raise HTTPException(422, f"The {oauth.PROVIDERS[oauth.BY_KIND[row.auth_kind]]['label']} sign-in expired. Sign in again.") from None


def connection(db, user, lock=False):
    query = select(MailboxConnection).where(MailboxConnection.organization_id == user.organization_id)
    return db.scalar(query.with_for_update() if lock else query)


@router.get('/mailbox', response_model=MailboxView | None)
def get_mailbox(slug: str, db: DB, user: Dispatcher):
    return connection(db, user)


@router.put('/mailbox', response_model=MailboxView)
def save_mailbox(slug: str, data: MailboxInput, db: DB, key: OperationKey, user: Dispatcher):
    def run():
        row = connection(db, user, lock=True)
        if row and data.version != row.version: raise HTTPException(409, 'Mailbox settings changed. Reload before saving.')
        if row is None and data.password is None: raise HTTPException(422, 'Enter the mailbox app password.')
        smtp_host = data.outgoing()
        if row and row.auth_kind != 'PASSWORD' and data.password is None and (row.host, row.port, row.username, row.smtp_host, row.smtp_port) != (data.host, data.port, data.username, smtp_host, data.smtp_port):
            raise HTTPException(422, 'Sign in again to use another mailbox, or enter its app password.')
        password = data.password if data.password is not None else saved_secret(row)
        moved = row is None or (row.host, row.port, row.username, row.folder) != (data.host, data.port, data.username, data.folder)
        sending = row is None or (row.smtp_host, row.smtp_port, row.username) != (smtp_host, data.smtp_port, data.username)
        try:
            if data.enabled and (moved or data.password is not None): mailbox.check(data.host, data.port, data.username, password, data.folder)
            # Sending does not depend on the reading switch: quotes and order updates always go out from here.
            if sending or data.password is not None: mailbox.check_smtp(smtp_host, data.smtp_port, data.username, password)
        except mailbox.MailboxError as error: raise HTTPException(422, MESSAGES.get(error.code, 'Mailbox could not be reached.')) from None
        if row is None:
            row = MailboxConnection(organization_id=user.organization_id, secret='', version=0)
            db.add(row)
        row.host, row.port, row.username, row.folder = data.host, data.port, data.username, data.folder
        row.smtp_host, row.smtp_port = smtp_host, data.smtp_port
        row.enabled = data.enabled
        # A new app password replaces a Microsoft/Google sign-in; otherwise the saved secret (and token set) is kept.
        if data.password is not None: row.secret, row.auth_kind = vault.seal(password), 'PASSWORD'
        # A different mailbox starts at its current end; earlier mail is never imported.
        if moved: row.uid_validity, row.last_uid = None, 0
        row.last_error, row.version = None, row.version + 1
        db.flush()
        audit(db, user, 'mailbox.updated', row.id, user.organization_id)
        return MailboxView.model_validate(row).model_dump(mode='json')
    return command(db, user, key, 'mailbox-save', data.model_dump(mode='json', exclude={'password'}) | {'password_changed': data.password is not None}, run)


@router.post('/mailbox/sign-in/{provider}', response_model=MailboxSignIn)
def start_mailbox_sign_in(slug: str, provider: str, db: DB, user: Dispatcher):
    """The Microsoft or Google sign-in page for the company mailbox; it returns through /api/v1/mailbox-oauth/callback."""
    rate_limit(f'mailbox-sign-in:{user.id}', 20)
    from app.connectors.service import origin
    return {'authorization_url': oauth.begin(user, slug, provider, origin())}


@router.get('/mailbox/sign-in/finish', response_class=RedirectResponse)
def finish_mailbox_sign_in(slug: str, db: DB, user: Dispatcher, state: Annotated[str, Query(min_length=20, max_length=2000)],
        code: Annotated[str, Query(max_length=4096)] = '', error: Annotated[str, Query(max_length=200)] = ''):
    """Exchange the code, check IMAP and SMTP with the token, then save the mailbox and return to Settings → Mailbox."""
    from app.connectors.service import origin
    value = oauth.read_state(state)
    if (value['o'], value['u'], value['s']) != (str(user.organization_id), str(user.id), slug): raise HTTPException(400, 'This sign-in belongs to another account. Start again.')
    def back(**query): return RedirectResponse(f"{origin()}/{slug}/settings?" + urlencode({'tab': 'mailbox', **query}), status_code=303, headers={'Referrer-Policy': 'no-referrer'})
    if error or not code: return back(mailbox='DECLINED')
    provider, spec = value['p'], oauth.PROVIDERS[value['p']]
    try:
        address, tokens = oauth.exchange(provider, code, value['v'], origin())
        bearer = oauth.Bearer(tokens['access_token'])
        mailbox.check(spec['imap'][0], spec['imap'][1], address, bearer, 'INBOX')
        mailbox.check_smtp(spec['smtp'][0], spec['smtp'][1], address, bearer)
    except oauth.SignInFailed as failure: return back(mailbox=failure.code)
    except mailbox.MailboxError as failure: return back(mailbox=failure.code)
    row = connection(db, user, lock=True)
    if row is None:
        row = MailboxConnection(organization_id=user.organization_id, secret='', version=0, folder='INBOX')
        db.add(row)
    moved = (row.host, row.port, row.username) != (spec['imap'][0], spec['imap'][1], address)
    row.host, row.port, row.username = spec['imap'][0], spec['imap'][1], address
    row.smtp_host, row.smtp_port = spec['smtp']
    if moved: row.folder, row.uid_validity, row.last_uid = 'INBOX', None, 0
    row.auth_kind, row.secret, row.enabled = spec['kind'], vault.seal(json.dumps(tokens)), True
    row.last_error, row.version = None, (row.version or 0) + 1
    db.flush()
    audit(db, user, 'mailbox.updated', row.id, user.organization_id)
    return back(mailbox='CONNECTED')


@router.post('/mailbox/test', response_model=MailboxCheckResult)
def test_mailbox(slug: str, data: MailboxCheck, db: DB, user: Dispatcher):
    rate_limit(f'mailbox-test:{user.id}', 10)
    row = connection(db, user)
    if data.password is None and row is None: raise HTTPException(422, 'Enter the mailbox app password.')
    password = data.password if data.password is not None else saved_secret(row)
    try:
        mailbox.check(data.host, data.port, data.username, password, data.folder)
        mailbox.check_smtp(data.outgoing(), data.smtp_port, data.username, password)
    except mailbox.MailboxError as error: return {'ok': False, 'error': MESSAGES.get(error.code, 'Mailbox could not be reached.')}
    return {'ok': True}
