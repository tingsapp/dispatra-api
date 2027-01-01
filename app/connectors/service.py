"""Transactional connection state for account links (Samsara ELD, load boards); public projections never include secrets."""
import hashlib
import json
import os
from urllib.parse import urlsplit
from fastapi import HTTPException
from app.intake import vault
from app.operations.common import command
from app.services import audit
from .catalog import BY_ID
from .models import Connection
from .schemas import ConnectorView
from . import availability, samsara, testboard

# Each provider module offers identity(credentials) -> (account id, account label) and REVISION.
MODULES = {'samsara': samsara, 'testboard': testboard}
MESSAGES = {'samsara': 'Connected. Drivers’ hours of service are checked when matching loads, by driver name.',
    'testboard': 'Connected. Loads near your trucks appear on the Monitor as drafts.'}


def identity(provider, credentials):
    return MODULES[provider].identity(credentials)


def other_account(info):
    return f'These credentials are for another {info.name} account. Disconnect first.'


def require_provider(provider):
    if provider not in BY_ID: raise HTTPException(404,'Connector not found.')
    return BY_ID[provider]

def get(db,user,provider,lock=False):
    from sqlalchemy import select
    query=select(Connection).where(Connection.organization_id==user.organization_id,Connection.provider==provider)
    return db.scalar(query.with_for_update() if lock else query)

def view(db,provider,row=None):
    info=require_provider(provider)
    status=row.status if row else 'NOT_CONNECTED'
    paused=bool(row and row.paused) or not availability.enabled(db,provider)
    if paused: status='PAUSED'
    return ConnectorView(id=provider,name=info.name,initials=info.initials,description=info.description,auth=info.auth,kind=info.kind,
        ready=True,status=status,paused=paused,account=row.account_label if row else None,version=row.version if row else None,
        last_sync_at=row.last_sync_at if row else None,
        message='Synchronization is paused by the administrator.' if paused else MESSAGES.get(provider) if status == 'CONNECTED' else None,
        credential_fields=[{'key':key,'label':label,'secret':secret} for key,label,secret in info.credential_fields])

def origin():
    value=os.environ.get('CONNECTOR_PUBLIC_ORIGIN','').rstrip('/')
    p=urlsplit(value)
    # Must be explicitly configured: Host headers and submitted redirect URLs are not trusted. Plain http only for a local
    # server (localhost), which Google and Microsoft also accept as a redirect.
    if (p.scheme!='https' and not (p.scheme=='http' and p.hostname in ('localhost','127.0.0.1'))) or not p.hostname or p.path or p.query or p.fragment or p.username:raise HTTPException(503,'Connector authorization is not activated yet.')
    return value

def guard(row,version):
    if (row.version if row else None)!=version:raise HTTPException(409,'Connection changed. Reload before continuing.')
    if row and row.lease:raise HTTPException(409,'Synchronization is running. Try again after it finishes.')

def begin(db,user,slug,provider,data,key):
    info=require_provider(provider)
    if not availability.enabled(db,provider,lock=True): raise HTTPException(409, 'This connector is paused.')
    credentials={name:value.get_secret_value() for name,value in data.credentials.items()}
    if set(credentials)!={field[0] for field in info.credential_fields} or any(not value or len(value)>2048 for value in credentials.values()):
        raise HTTPException(422,'Enter the connection credentials.')
    # Bound retries to exact credential bytes without persisting those bytes in operation results.
    digest=hashlib.sha256(json.dumps(credentials,sort_keys=True).encode()).hexdigest()
    def run():
        row=get(db,user,provider,True);guard(row,data.version)
        if row and row.paused:raise HTTPException(409,'Synchronization is paused by the administrator.')
        account,label=identity(provider,credentials)
        if row and row.status != 'DISCONNECTED' and row.account_id and row.account_id != account:
            raise HTTPException(409, other_account(info))
        if row is None:
            row=Connection(organization_id=user.organization_id,provider=provider,summary={},version=0)
            db.add(row)
        row.credentials=vault.seal(json.dumps(credentials));row.profile_revision=MODULES[provider].REVISION
        row.account_id=account;row.account_label=label
        row.status='CONNECTED';row.last_error=None;row.next_attempt_at=None;row.version+=1
        db.flush()
        audit(db,user,'connector.connection_requested',row.id,user.organization_id);db.flush()
        return {'connector':view(db,provider,row).model_dump(mode='json'),'authorization_url':None}
    return command(db,user,key,'connector-connect:'+provider,{'version':data.version,'credential_digest':digest},run)

def action(db,user,provider,data,key,disconnect=False):
    info=require_provider(provider)
    def run():
        row=get(db,user,provider,True)
        if row is None:raise HTTPException(404,'Connection not found.')
        if row.version!=data.version:raise HTTPException(409,'Connection changed. Reload before continuing.')
        if disconnect:
            row.status='DISCONNECTED';row.credentials=None;row.lease=None;row.lease_until=None;row.next_attempt_at=None;row.last_error=None
        else:
            if row.paused or not availability.enabled(db,provider,lock=True): raise HTTPException(409, 'This connector is paused.')
            if not row.credentials: raise HTTPException(409, 'Reconnect before testing.')
            try:
                account,label=identity(provider,json.loads(vault.unseal(row.credentials,'connector credentials')))
                if account != row.account_id: raise HTTPException(409, f'The {info.name} account changed. Reconnect to continue.')
                row.account_label=label;row.status='CONNECTED';row.last_error=None
            except HTTPException:
                row.status='RECONNECT_REQUIRED';row.last_error='UNAUTHORIZED'
            row.next_attempt_at=None
        row.version+=1;audit(db,user,'connector.disconnected' if disconnect else 'connector.sync_requested',row.id,user.organization_id)
        return view(db,provider,row).model_dump(mode='json')
    return command(db,user,key,'connector-disconnect' if disconnect else 'connector-sync',{'provider':provider,'version':data.version},run)
