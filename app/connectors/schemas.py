from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, SecretStr

class CredentialField(BaseModel):
    key: str
    label: str
    secret: bool

class ConnectorView(BaseModel):
    id: str
    name: str
    initials: str
    description: str
    auth: Literal['oauth', 'bearer', 'api_key', 'session', 'client_credentials', 'request_setup']
    kind: Literal['eld', 'load_board'] = 'eld'
    ready: bool
    status: Literal['ACTIVATION_REQUIRED','NOT_CONNECTED','CONNECTING','CONNECTED','SYNCING','RECONNECT_REQUIRED','SYNC_FAILED','DISCONNECTED','PAUSED']
    paused: bool = False
    account: str | None = None
    version: int | None = None
    last_sync_at: datetime | None = None
    message: str | None = None
    imported: int = 0
    review_count: int = 0
    sign_in: bool = False
    credential_fields: list[CredentialField] = Field(default_factory=list)

class ConnectInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int | None = Field(default=None, ge=1)
    credentials: dict[str, SecretStr] = Field(default_factory=dict, max_length=4)

class ConnectorAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=1)

class ConnectResult(BaseModel):
    connector: ConnectorView
    authorization_url: str | None = None

class ConnectorTestResult(BaseModel):
    account_id: str
    account: str

class SignInStart(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int | None = Field(default=None, ge=1)

class SignInUrl(BaseModel):
    authorization_url: str

class SignInFinish(BaseModel):
    model_config = ConfigDict(extra='forbid')
    code: str = Field(min_length=1, max_length=4096, pattern=r'^[A-Za-z0-9._~-]+$')
    state: str = Field(min_length=1, max_length=4096, pattern=r'^[A-Za-z0-9_=-]+$')
