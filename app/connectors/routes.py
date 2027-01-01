from typing import Annotated
from fastapi import APIRouter, Depends
from app import auth
from app.models import User
from app.routes import DB, OperationKey
from app.security import rate_limit
from . import service
from .catalog import PROVIDERS
from .schemas import ConnectorTestResult, ConnectInput, ConnectResult, ConnectorAction, ConnectorView, SignInFinish, SignInStart, SignInUrl

router=APIRouter(prefix='/api/v1/companies/{slug}/integrations/connectors',tags=['Connectors'])
Dispatcher=Annotated[User,Depends(auth.dispatcher)]

@router.get('',response_model=list[ConnectorView])
def list_connectors(slug:str,db:DB,user:Dispatcher):
    return [service.view(db,info.id,service.get(db,user,info.id)) for info in PROVIDERS]

@router.post('/{provider}/test',response_model=ConnectorTestResult)
def test_connection(slug:str,provider:str,data:ConnectInput,db:DB,user:Dispatcher):
    from fastapi import HTTPException
    from . import availability
    rate_limit(f'connector-test:{user.id}',20)
    info=service.require_provider(provider)
    if not availability.enabled(db,provider,lock=True): raise HTTPException(409,'This connector is paused.')
    row=service.get(db,user,provider)
    if row and row.paused: raise HTTPException(409,'This connector is paused.')
    service.guard(row,data.version)
    account,label=service.identity(provider,{name:value.get_secret_value() for name,value in data.credentials.items()})
    if row and row.status != 'DISCONNECTED' and row.account_id and row.account_id != account:
        raise HTTPException(409,service.other_account(info))
    return {'account_id':account,'account':label}

@router.post('/{provider}/connect',response_model=ConnectResult)
def connect(slug:str,provider:str,data:ConnectInput,db:DB,key:OperationKey,user:Dispatcher):
    rate_limit(f'connector-connect:{user.id}',20)
    return service.begin(db,user,slug,provider,data,key)

@router.post('/{provider}/sign-in',response_model=SignInUrl)
def sign_in(slug:str,provider:str,data:SignInStart,db:DB,user:Dispatcher):
    rate_limit(f'connector-sign-in:{user.id}',20)
    return service.sign_in(db,user,slug,provider,data.version)

@router.post('/{provider}/sign-in/finish',response_model=ConnectResult)
def finish_sign_in(slug:str,provider:str,data:SignInFinish,db:DB,key:OperationKey,user:Dispatcher):
    rate_limit(f'connector-connect:{user.id}',20)
    return service.finish_sign_in(db,user,slug,provider,data,key)

@router.post('/{provider}/sync',response_model=ConnectorView)
def sync(slug:str,provider:str,data:ConnectorAction,db:DB,key:OperationKey,user:Dispatcher):
    rate_limit(f'connector-sync:{user.organization_id}:{provider}',10)
    return service.action(db,user,provider,data,key)

@router.post('/{provider}/disconnect',response_model=ConnectorView)
def disconnect(slug:str,provider:str,data:ConnectorAction,db:DB,key:OperationKey,user:Dispatcher):
    return service.action(db,user,provider,data,key,True)
