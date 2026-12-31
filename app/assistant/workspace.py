"""Chat cards for the rest of the dispatcher workspace: messages, sign-in passwords and the Samsara connector.

Each card's body is the workspace command's own request, and confirmation runs that command as the dispatcher.
Secrets never pass through chat: new passwords are generated on confirmation and shown once on the card, and
connector credentials and mailbox passwords stay out of drafts (the saved ones are kept)."""
import re
import secrets
from fastapi import HTTPException
from sqlalchemy import select
from app.connectors import service as connectors
from app.connectors.catalog import BY_ID
from app.connectors.schemas import ConnectorAction
from app.operations import directory
from app.operations.models import Driver, Route, Order
from app.operations.schemas import DirectoryPasswordChange
from . import records
from .cards import reply, proposal, reference

SECRETS = {'credential', 'webhook_secret', 'password'}


def message_proposal(db, actor, plan, operation, context=None):
    """Resolve one recipient inside the company and show the full message before sending."""
    name, op = operation('MESSAGE', 'SEND')
    target = plan.target.strip()
    body = plan.request.strip()
    if not body: return reply('What exactly should the message say?')
    if not target and context and getattr(context, 'selected_order_id', None):
        selected = db.scalar(select(Order).where(Order.organization_id == actor.organization_id,
            Order.id == context.selected_order_id, Order.archived_at.is_(None)))
        if selected: target = f'order {selected.number}'
    if not target and context and getattr(context, 'selected_driver_id', None):
        selected_driver = db.scalar(select(Driver).where(Driver.organization_id == actor.organization_id,
            Driver.id == context.selected_driver_id, Driver.archived_at.is_(None)))
        if selected_driver: target = f'driver {selected_driver.name}'
    if not target: return reply('Who should receive the message? Name a driver, shipper, order, or Admin.')
    lowered = target.lower()
    if lowered in {'admin', 'support', 'dispatra admin'}:
        channel, identity, label = 'ADMIN', actor.id, 'Admin'
    else:
        order_channel = next((channel for prefix, channel in (('order driver ', 'ORDER_DRIVER'),
            ('order shipper ', 'ORDER_SHIPPER')) if lowered.startswith(prefix)), None)
        kind = 'ORDER' if order_channel else next((kind for prefix, kind in (('driver ', 'DRIVER'),
            ('shipper ', 'SHIPPER'), ('customer ', 'SHIPPER'), ('order ', 'ORDER')) if lowered.startswith(prefix)), None)
        term = target[len('order driver '):] if order_channel == 'ORDER_DRIVER' else (
            target[len('order shipper '):] if order_channel == 'ORDER_SHIPPER' else
            target.split(' ', 1)[1] if kind and ' ' in target else target)
        if kind is None:
            matches = [(candidate, row) for candidate in ('ORDER', 'DRIVER', 'SHIPPER')
                for row in records.find(db, actor.organization_id, candidate, term)]
            if len(matches) != 1: return reply('Which order, driver or shipper should receive this message? Give the type and name or number.')
            kind, row = matches[0]
        else:
            matches = records.find(db, actor.organization_id, kind, term)
            if len(matches) != 1: return reply(f'I could not identify one {kind.lower()} matching “{term}”.')
            row = matches[0]
        identity, label = row.id, records.label(kind, row)
        if kind == 'ORDER':
            instruction = (plan.request + ' ' + plan.target).lower()
            if order_channel == 'ORDER_DRIVER' or re.search(r'\b(driver|mover)\b', instruction):
                channel = 'ORDER_DRIVER'
            elif order_channel == 'ORDER_SHIPPER' or re.search(r'\b(shipper|customer)\b', instruction):
                channel = 'ORDER_SHIPPER'
            else:
                return reply(f'Should this message about order {label} go to its driver or shipper?')
        else:
            channel = kind
    expected_driver_id = None
    if channel == 'ORDER_DRIVER':
        route = db.scalar(select(Route).where(Route.organization_id == actor.organization_id, Route.id == row.route_id)) if row.route_id else None
        expected_driver_id = route.driver_id if route else None
        if expected_driver_id is None: return reply(f'Order {label} has no assigned driver to message.')
    payload = {'channel': channel, 'body': body, 'expected_driver_id': str(expected_driver_id) if expected_driver_id else None}
    recipient = (f'order {label}’s driver' if channel == 'ORDER_DRIVER' else
        f'order {label}’s shipper' if channel == 'ORDER_SHIPPER' else
        'Dispatra Admin' if channel == 'ADMIN' else f'{channel.lower()} {label}')
    return proposal(name, op, recipient, payload,
        [{'field': 'To', 'after': recipient}, {'field': 'Message', 'after': body}], identity)


def send_message(db, actor, target, body, key):
    from app.chat import company, service, support
    from app.chat.schemas import MessageCreate
    message = MessageCreate(body=body.body, expected_driver_id=body.expected_driver_id)
    if body.channel == 'ADMIN':
        if target != actor.id: raise HTTPException(409, 'Admin recipient changed.')
        return support.send(db, actor, actor.id, message, key)
    if body.channel == 'DRIVER': return company.send(db, actor, target, message, key)
    if body.channel == 'SHIPPER': return company.send(db, actor, target, message, key, kind='shipper')
    return service.send(db, actor, target, 'DISPATCH_DRIVER' if body.channel == 'ORDER_DRIVER' else 'DISPATCH_SHIPPER', message, key)


def reset_password(db, actor, entity, name, op, row):
    if getattr(row, 'archived_at', None): return reply(f'{records.label(entity, row)} is archived, so their sign-in can’t be changed.')
    lines = [{'field': 'Password', 'before': 'Current', 'after': 'New temporary password, shown once after you confirm'},
        {'field': 'Signed out', 'after': 'Everywhere they are signed in now'}]
    return proposal(name, op, records.label(entity, row), {'version': row.version}, lines, row.id, reference(entity, row))


def reset_driver(db, actor, target, key):
    return directory.reset_driver_password(db, actor, target, key)


def reset_shipper(db, actor, target, body, key):
    """The new password is generated on confirmation, returned once and never kept in chat or idempotent results."""
    password = secrets.token_urlsafe(12)
    result = directory.change_directory_password(db, actor, target, DirectoryPasswordChange(version=body.version, new_password=password), key, 'shipper')
    return {**result, 'initial_password': password}


def connector(db, actor, name, op, plan):
    term = plan.target.strip().lower()
    matches = [info for info in BY_ID.values() if term and (term in info.name.lower() or term == info.id)]
    if len(matches) != 1: return reply('Which connector? For example Samsara.' if not matches else
        f'More than one connector matches: {", ".join(info.name for info in matches)}. Which one?')
    info = matches[0]
    row = connectors.get(db, actor, info.id)
    if row is None: return reply(f'{info.name} isn’t connected. Connect it in Integrations first.')
    after = 'Disconnected' if name.endswith('DISCONNECT') else 'Sync started'
    return proposal(name, op, info.name, {'provider': info.id, 'version': row.version}, [{'field': info.name, 'before': row.status.title(), 'after': after}])


def connector_sync(db, actor, body, key):
    return connectors.action(db, actor, body.provider, ConnectorAction(version=body.version), key)


def connector_disconnect(db, actor, body, key):
    return connectors.action(db, actor, body.provider, ConnectorAction(version=body.version), key, True)


def strip_secrets(body):
    """Drafts never carry credentials: an omitted secret keeps the saved one."""
    return {key: value for key, value in body.items() if key not in SECRETS}
