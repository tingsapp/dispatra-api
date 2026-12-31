"""Sign-in checks for a company mailbox (IMAP and SMTP); company mail is sent from it.

Incoming mail is not read into orders (retired 2026-12-31). Error codes are stable identifiers
only; server responses and credentials are never logged.
"""
import imaplib
import ipaddress
import os
import re
import socket
import ssl



class MailboxError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _public(host, port):
    """Mailbox hosts are entered by company users: refuse private, loopback and other internal addresses."""
    if os.environ.get('MAILBOX_ALLOW_PRIVATE_HOSTS', '').lower() == 'true': return
    try: addresses = {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError): raise MailboxError('HOST_NOT_FOUND') from None
    if not addresses or any(not ipaddress.ip_address(a.split('%')[0]).is_global for a in addresses): raise MailboxError('HOST_NOT_ALLOWED')


def connect(host, port, username, password, timeout=20):
    _public(host, port)
    try:
        client = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=timeout)
    except (OSError, ssl.SSLError): raise MailboxError('CONNECTION_FAILED') from None
    try:
        from .oauth import Bearer, xoauth2
        if isinstance(password, Bearer): client.authenticate('XOAUTH2', lambda _: xoauth2(username, password).encode())
        else: client.login(username, password)
    except imaplib.IMAP4.error:
        _close(client)
        raise MailboxError('AUTHENTICATION_FAILED') from None
    return client


def _close(client):
    try: client.logout()
    except (OSError, imaplib.IMAP4.error): pass


def _quoted(folder):
    return '"' + folder.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _status(client, folder):
    typ, data = client.status(_quoted(folder), '(UIDNEXT UIDVALIDITY)')
    if typ != 'OK' or not data or not data[0]: raise MailboxError('FOLDER_NOT_FOUND')
    text = data[0].decode(errors='replace')
    values = {key: int(value) for key, value in re.findall(r'(UIDNEXT|UIDVALIDITY) (\d+)', text)}
    if 'UIDNEXT' not in values or 'UIDVALIDITY' not in values: raise MailboxError('FOLDER_STATUS_UNAVAILABLE')
    return values['UIDVALIDITY'], values['UIDNEXT']


def check(host, port, username, password, folder):
    client = connect(host, port, username, password)
    try: _status(client, folder)
    except (OSError, imaplib.IMAP4.error): raise MailboxError('CONNECTION_FAILED') from None
    finally: _close(client)


def check_smtp(host, port, username, password):
    """Sign in to the outgoing server; failures raise MailboxError with an `SMTP_` code."""
    from app.operations import smtp_transport
    try: smtp_transport.check(smtp_transport.Account(host, port, username, password, company=True))
    except smtp_transport.PermanentFailure as error:
        raise MailboxError('SMTP_AUTHENTICATION_FAILED' if error.code == 'SMTP_AUTHENTICATION' else error.code) from None
    except smtp_transport.TemporaryFailure: raise MailboxError('SMTP_CONNECTION_FAILED') from None
