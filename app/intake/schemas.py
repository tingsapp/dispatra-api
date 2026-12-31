from datetime import datetime
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field
from app.schemas import Input

Host = Annotated[str, Field(min_length=3, max_length=253, pattern=r'^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$')]
Password = Annotated[str, Field(min_length=1, max_length=500)]


class MailboxCheck(Input):
    host: Host
    port: int = Field(default=993, ge=1, le=65535)
    username: Annotated[str, Field(min_length=3, max_length=254)]
    password: Password | None = None
    folder: Annotated[str, Field(min_length=1, max_length=120)] = 'INBOX'
    smtp_host: Host | None = None
    smtp_port: int = Field(default=465, ge=1, le=65535)

    def outgoing(self):
        """The SMTP server; without one, the IMAP host with `imap.` swapped for `smtp.` (Gmail, Outlook, most hosts)."""
        return self.smtp_host or (('smtp.' + self.host[5:]) if self.host.lower().startswith('imap.') else self.host)


class MailboxInput(MailboxCheck):
    """`password` is required the first time; omit it later to keep the saved one."""
    enabled: bool = True
    version: int | None = Field(default=None, ge=1)


class MailboxView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    # PASSWORD (app password), or MICROSOFT/GOOGLE when the mailbox signed in with that account.
    auth_kind: Literal['PASSWORD', 'MICROSOFT', 'GOOGLE'] = 'PASSWORD'
    host: str
    port: int
    username: str
    folder: str
    smtp_host: str
    smtp_port: int
    enabled: bool
    last_polled_at: datetime | None
    last_error: str | None
    version: int


class MailboxSignIn(BaseModel):
    authorization_url: str


class MailboxCheckResult(BaseModel):
    ok: bool
    error: str | None = None
