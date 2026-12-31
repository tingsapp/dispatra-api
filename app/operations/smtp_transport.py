"""Gmail-compatible TLS SMTP transport with explicit acceptance boundaries.

Mail goes out through the company's own mailbox account when one is connected, else the platform `SMTP_*` account.
"""
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
import base64
import os
import smtplib
import ssl
from app.models import now
from app.email_templates import add_html


class TemporaryFailure(Exception):
    def __init__(self, code: str): self.code = code


class PermanentFailure(Exception):
    def __init__(self, code: str): self.code = code


class UnknownAcceptance(Exception):
    def __init__(self, code: str): self.code = code


@dataclass(frozen=True)
class Account:
    host: str
    port: int
    username: str
    password: str
    sender_name: str = ''
    company: bool = False  # company-entered hosts get the public-host check
    sender_address: str = ''  # Optional provider-authorized alias; login stays username.


def configuration():
    host = os.environ.get('SMTP_HOST', '').strip()
    username = os.environ.get('SMTP_USERNAME', '').strip()
    password = os.environ.get('SMTP_APP_PASSWORD', '').replace(' ', '')
    sender = os.environ.get('SMTP_FROM', '').strip()
    sender_name = os.environ.get('SMTP_FROM_NAME', '').strip()
    try: port = int(os.environ.get('SMTP_PORT', '465'))
    except ValueError: raise PermanentFailure('SMTP_CONFIGURATION') from None
    if not host or not username or not password or not sender or not 1 <= port <= 65535 or any(c in sender + sender_name for c in '\r\n'):
        raise PermanentFailure('SMTP_CONFIGURATION')
    return Account(host, port, username, password, sender_name=sender_name, sender_address=sender)


def _open(account, timeout=20):
    """Implicit TLS on 465; STARTTLS (required) on any other port."""
    if account.company:
        from app.intake.mailbox import MailboxError, _public
        try: _public(account.host, account.port)
        except MailboxError as error: raise PermanentFailure('SMTP_' + error.code) from None
    context = ssl.create_default_context()
    try:
        if account.port == 465: return smtplib.SMTP_SSL(account.host, account.port, timeout=timeout, context=context)
        smtp = smtplib.SMTP(account.host, account.port, timeout=timeout)
        smtp.starttls(context=context)
        return smtp
    except (smtplib.SMTPException, OSError):
        raise TemporaryFailure('SMTP_CONNECTION') from None


def _login(smtp, username, password):
    """Password login, or XOAUTH2 for a Microsoft/Google mailbox sign-in."""
    from app.intake.oauth import Bearer, xoauth2
    if not isinstance(password, Bearer): return smtp.login(username, password)
    smtp.ehlo_or_helo_if_needed()
    code, reply = smtp.docmd('AUTH', 'XOAUTH2 ' + base64.b64encode(xoauth2(username, password).encode()).decode())
    if code == 334: code, reply = smtp.docmd('')  # The server sent an error challenge; finish so it reports the failure.
    if code != 235: raise smtplib.SMTPAuthenticationError(code, reply)


def check(account):
    """Log in only; raises PermanentFailure('SMTP_AUTHENTICATION') or TemporaryFailure('SMTP_CONNECTION')."""
    smtp = _open(account)
    try: _login(smtp, account.username, account.password)
    except smtplib.SMTPAuthenticationError: raise PermanentFailure('SMTP_AUTHENTICATION') from None
    except (smtplib.SMTPException, OSError): raise TemporaryFailure('SMTP_CONNECTION') from None
    finally:
        try: smtp.close()
        except OSError: pass


def send(delivery, account=None):
    account = account or configuration()
    username, password = account.username, account.password
    sender = account.sender_address or username
    message = EmailMessage()
    message['From'] = formataddr((account.sender_name, sender)) if account.sender_name else sender
    message['To'] = delivery.recipient
    message['Subject'] = delivery.subject
    message['Message-ID'] = delivery.message_id
    message['Date'] = format_datetime(now())
    cc = getattr(delivery, 'cc', '') or ''
    if cc: message['Cc'] = cc
    message.set_content(delivery.body_text)
    add_html(message, delivery.body_html)
    for item in getattr(delivery, 'attachments', None) or []:
        main, sub = item['media_type'].split('/', 1)
        message.add_attachment(base64.b64decode(item['content']), maintype=main, subtype=sub, filename=item['file_name'])
    smtp = _open(account)
    try:
        try:
            _login(smtp, username, password)
            mail_code, _ = smtp.mail(sender)
            if mail_code != 250:
                raise (PermanentFailure('SMTP_SENDER_REJECTED') if mail_code >= 500 else TemporaryFailure('SMTP_SENDER_TEMPORARY'))
            for address in [delivery.recipient] + ([cc] if cc else []):
                rcpt_code, _ = smtp.rcpt(address)
                if rcpt_code not in (250, 251):
                    raise (PermanentFailure('SMTP_RECIPIENT_REJECTED') if rcpt_code >= 500 else TemporaryFailure('SMTP_RECIPIENT_TEMPORARY'))
        except smtplib.SMTPAuthenticationError:
            raise PermanentFailure('SMTP_AUTHENTICATION') from None
        except smtplib.SMTPResponseException as exc:
            raise (PermanentFailure('SMTP_REJECTED') if exc.smtp_code >= 500 else TemporaryFailure('SMTP_TEMPORARY')) from None
        except (smtplib.SMTPException, OSError):
            raise TemporaryFailure('SMTP_PRE_DATA') from None
        try:
            smtp.data(message.as_bytes())
        except smtplib.SMTPDataError as exc:
            raise (PermanentFailure('SMTP_DATA_REJECTED') if exc.smtp_code >= 500 else TemporaryFailure('SMTP_DATA_TEMPORARY')) from None
        except (smtplib.SMTPException, OSError):
            # DATA may have been accepted before the connection failed. Do not auto-resend.
            raise UnknownAcceptance('SMTP_ACCEPTANCE_UNKNOWN') from None
    finally:
        try: smtp.close()
        except OSError: pass
