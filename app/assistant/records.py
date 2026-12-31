"""What dispatcher chat may change. Each entry is an existing workspace command with its request schema, so a confirmed
chat change runs the same authorization, validation, idempotency, audit and events as the workspace form. Actions outside
this table cannot be reached from chat. Deleting an order, shipper, driver or vehicle,
even "permanently", archives it so its history stays. New passwords are generated on confirmation; integration secrets never pass through chat."""
import importlib
import re
from dataclasses import dataclass
from typing import Callable
from pydantic import BaseModel
from app.events.routes import mark_all_read, delete_all, inbox
from sqlalchemy import select, func, or_
from app.operations import orders, directory, archive, dispatch, issues
from app.operations.common import settings
from app.operations.models import Order, Shipper, Driver, Vehicle, Catalog, Issue
from app.operations.schemas import (Booking, OrderUpdate, Version, RouteCommand, IssueResolve, IssueBatch, ShipperData, ShipperUpdate,
    DriverData, DriverUpdate, VehicleData, VehicleUpdate, CatalogCreate, CatalogUpdate, SettingsUpdate,
    IssueInput)
from app.intake.models import MailboxConnection
from app.intake.schemas import MailboxInput
from app.order_watch import commands as watch_commands
from app.order_watch.schemas import Acknowledge
from .schemas import NoFields, AlertClear, ConnectorChange, OrderBatchUpdate, OrderBatchClose, OrderBatchUnassign, AssistantSendMessage
from .search import pattern

CHOICES = 5
BATCH = 200  # most issues one chat confirmation resolves; IssueBatch accepts no more
CATALOG = {'VEHICLE_TYPE': 'equipment'}
NOUNS = {'ORDER': 'order', 'SHIPPER': 'shipper', 'DRIVER': 'driver', 'VEHICLE': 'vehicle', 'ISSUE': 'issue',
    'INCIDENT': 'operational issue',
    'MESSAGE': 'message',
    'SETTINGS': 'company settings', 'NOTIFICATION': 'notification', 'ALERT': 'alert',
    'MAILBOX': 'company mailbox', 'CONNECTOR': 'connector', **CATALOG}


@dataclass(frozen=True)
class Operation:
    verb: str
    body: type[BaseModel]
    run: Callable  # (db, actor, target_id, body, key) -> workspace response
    drafted: bool = False  # the dispatcher supplies field values, so the AI drafts the body
    destructive: bool = False
    title: str = ''  # card title when "<verb> <noun>" does not read well
    whole: bool = False  # acts on the company or the dispatcher's own records: no target record
    past: str = ''  # "is <past>" in the confirmation reply when the verb's own past tense does not fit


def later(module, name, *names):
    """Runner calling `module.name` (imported on first use, avoiding import cycles) with the arguments it names."""
    def run(db, actor, target, body, key):
        values = {'db': db, 'actor': actor, 'target': target, 'body': body, 'key': key, 'slug': None}
        return getattr(importlib.import_module(module), name)(*[values[n] for n in names])
    return run


def _directory(save, archive_command, create, update):
    return {'CREATE': Operation('Add', create, lambda db, a, t, b, k: save(db, a, b, k), True),
        'UPDATE': Operation('Edit', update, lambda db, a, t, b, k: save(db, a, b, k, t), True),
        'DELETE': Operation('Archive', Version, archive_command, destructive=True)}


OPERATIONS = {
    'MESSAGE': {'SEND': Operation('Send', AssistantSendMessage,
        later('app.assistant.workspace', 'send_message', 'db', 'actor', 'target', 'body', 'key'),
        title='Send message', past='sent')},
    'ORDER': {'CREATE': Operation('Create', Booking, lambda db, a, t, b, k: orders.create_order(db, a, b, k), True),
        'UPDATE': Operation('Edit', OrderUpdate, orders.update_order, True),
        'UPDATE_MANY': Operation('Edit', OrderBatchUpdate, later('app.assistant.changes', 'run_order_batch_update', 'db', 'actor', 'body', 'key'),
            title='Edit orders', whole=True, past='updated'),
        'CANCEL': Operation('Cancel', Version, orders.cancel_order, destructive=True),
        'CANCEL_MANY': Operation('Cancel', OrderBatchClose, later('app.assistant.changes', 'run_order_batch_cancel', 'db', 'actor', 'body', 'key'),
            destructive=True, title='Cancel orders', whole=True, past='cancelled'),
        'ARCHIVE': Operation('Archive', Version, orders.archive_order, destructive=True),
        'ARCHIVE_MANY': Operation('Archive', OrderBatchClose, later('app.assistant.changes', 'run_order_batch_archive', 'db', 'actor', 'body', 'key'),
            destructive=True, title='Archive orders', whole=True, past='archived'),
        'RESTORE': Operation('Restore', Version, orders.restore_order),
        'RESTORE_MANY': Operation('Restore', OrderBatchClose, later('app.assistant.changes', 'run_order_batch_restore', 'db', 'actor', 'body', 'key'),
            title='Restore orders', whole=True, past='restored'),
        'COMPLETE': Operation('Complete', Version, orders.complete_order, destructive=True),
        'COMPLETE_MANY': Operation('Complete', OrderBatchClose, later('app.assistant.changes', 'run_order_batch_complete', 'db', 'actor', 'body', 'key'),
            destructive=True, title='Complete orders', whole=True, past='completed'),
        'UNASSIGN': Operation('Unassign', Version, dispatch.unassign_order),
        # A driver's whole planned Route ("unassign Alex's orders"); the target is the Route.
        'UNASSIGN_ROUTE': Operation('Unassign', RouteCommand, dispatch.release),
        # Every assigned order ('unassign all orders') or the ones last named in chat ('unassign them').
        'UNASSIGN_MANY': Operation('Unassign', OrderBatchUnassign, later('app.assistant.changes', 'run_order_batch_unassign', 'db', 'actor', 'body', 'key'),
            title='Unassign orders', whole=True, past='unassigned')},
    'SHIPPER': {**_directory(directory.save_shipper, archive.archive_shipper, ShipperData, ShipperUpdate),
        'RESET_PASSWORD': Operation('Reset password for', Version, later('app.assistant.workspace', 'reset_shipper', 'db', 'actor', 'target', 'body', 'key'),
            past='given a new password')},
    'DRIVER': {**_directory(directory.save_driver, archive.archive_driver, DriverData, DriverUpdate),
        'RESET_PASSWORD': Operation('Reset password for', Version, later('app.assistant.workspace', 'reset_driver', 'db', 'actor', 'target', 'key'),
            past='given a new password')},
    'VEHICLE': _directory(directory.save_vehicle, archive.archive_vehicle, VehicleData, VehicleUpdate),
    'ISSUE': {'CREATE': Operation('Report', IssueInput, issues.report, title='Report issue', past='reported'),
        'RESOLVE': Operation('Resolve', IssueResolve, issues.resolve, True),
        'RESOLVE_ALL': Operation('Resolve', IssueBatch, lambda db, a, t, b, k: issues.resolve_many(db, a, b, k), title='Resolve open issues', whole=True)},
    'INCIDENT': {'ACKNOWLEDGE': Operation('Acknowledge', Acknowledge, watch_commands.acknowledge,
        title='Acknowledge operational issue', past='acknowledged')},
    'NOTIFICATION': {'READ_ALL': Operation('Mark read', NoFields, lambda db, a, t, b, k: mark_all_read(db, a, k), title='Mark all notifications read', whole=True),
        'DELETE_ALL': Operation('Delete', NoFields, lambda db, a, t, b, k: delete_all(db, a, k), destructive=True, title='Delete all notifications', whole=True)},
    'ALERT': {'CLEAR_ALL': Operation('Clear', AlertClear, later('app.assistant.cleanup', 'run_clear', 'db', 'actor', 'body', 'key'),
        title='Clear Needs Attention', whole=True, past='cleared')},
    'MAILBOX': {'UPDATE': Operation('Edit', MailboxInput, later('app.intake.routes', 'save_mailbox', 'slug', 'body', 'db', 'key', 'actor'), True, whole=True)},
    'CONNECTOR': {'SYNC': Operation('Sync', ConnectorChange, later('app.assistant.workspace', 'connector_sync', 'db', 'actor', 'body', 'key'), whole=True,
            past='syncing'),
        'DISCONNECT': Operation('Disconnect', ConnectorChange, later('app.assistant.workspace', 'connector_disconnect', 'db', 'actor', 'body', 'key'),
            destructive=True, whole=True)},
    **{kind: {'CREATE': Operation('Add', CatalogCreate, lambda db, a, t, b, k: directory.save_catalog(db, a, b, k), True),
        'UPDATE': Operation('Edit', CatalogUpdate, lambda db, a, t, b, k: directory.save_catalog(db, a, b, k, t), True),
        'DELETE': Operation('Delete', Version, directory.remove_catalog, destructive=True)} for kind in CATALOG},
    'SETTINGS': {'UPDATE': Operation('Edit', SettingsUpdate, lambda db, a, t, b, k: directory.save_settings(db, a, b, k), True, whole=True)},
}
# Orders are archived, never erased: an unassigned one is cancelled first.
ALIASES = {('ORDER', 'DELETE'): 'ARCHIVE'}


def operation(entity, verb):
    """`(name, Operation)` for an allowed pair such as ('DRIVER', 'UPDATE'), else None."""
    verb = ALIASES.get((entity, verb), verb)
    found = OPERATIONS.get(entity, {}).get(verb)
    return (f'{entity}.{verb}', found) if found else None


def named(name):
    entity, _, verb = name.partition('.')
    found = OPERATIONS.get(entity, {}).get(verb)
    return (entity, found) if found and ALIASES.get((entity, verb)) is None else (None, None)


def label(entity, row):
    """Plain name of a record for chat text and change lines."""
    if entity == 'ORDER': return row.number
    if entity == 'SHIPPER': return row.company_name or row.name
    if entity == 'DRIVER': return row.name
    if entity == 'VEHICLE':
        name = row.data.get('name') or row.number
        return f'{name} ({row.plate})' if row.plate and row.plate != name else name
    if entity in CATALOG: return row.data.get('name') or row.code
    return str(row.id)


def query(entity, org, archived=False):
    """Tenant-filtered live records of one entity (archived Orders on request) and the fields a dispatcher may name them by."""
    if entity == 'ORDER':
        return select(Order).where(Order.organization_id == org, Order.archived_at.is_not(None) if archived else Order.archived_at.is_(None)), [Order.number]
    if entity == 'SHIPPER':
        return (select(Shipper).where(Shipper.organization_id == org, Shipper.archived_at.is_(None), Shipper.warehouse.is_not(None)),
            [Shipper.name, Shipper.company_name, Shipper.number, Shipper.email])
    if entity == 'DRIVER':
        return select(Driver).where(Driver.organization_id == org, Driver.archived_at.is_(None)), [Driver.name, Driver.number, Driver.email]
    if entity == 'VEHICLE':
        return (select(Vehicle).where(Vehicle.organization_id == org, Vehicle.archived_at.is_(None)),
            [Vehicle.number, Vehicle.plate, Vehicle.data['name'].astext])
    if entity in CATALOG:
        return (select(Catalog).where(Catalog.organization_id == org, Catalog.kind == entity, Catalog.active.is_(True)),
            [Catalog.code, Catalog.data['name'].astext])
    raise ValueError(entity)


def clean_order_term(term):
    """Normalize '#123' or 'order #123' to '123' while preserving literal codes like 'ORD-123'."""
    cleaned = re.sub(r'^(?:order\s*)?#+\s*', '', term.strip(), flags=re.I)
    cleaned = re.sub(r'^order\s+(?=[a-z0-9-])', '', cleaned, flags=re.I).strip()
    return cleaned or term.strip()


def find(db, org, entity, term, archived=False):
    """Exact (case-insensitive) matches first; otherwise up to CHOICES partial matches, all inside the company."""
    if entity == 'ORDER': term = clean_order_term(term)
    base, fields = query(entity, org, archived)
    model = base.column_descriptions[0]['entity']
    exact = db.scalars(base.where(or_(*[func.lower(f) == term.lower() for f in fields])).limit(CHOICES)).all()
    if exact: return exact
    return db.scalars(base.where(or_(*[f.ilike(pattern(term), escape='\\') for f in fields]))
        .order_by(model.updated_at.desc(), model.id).limit(CHOICES)).all()


def by_id(db, org, entity, identity):
    base, _ = query(entity, org)
    return db.scalar(base.where(base.column_descriptions[0]['entity'].id == identity))


def open_issues(db, org, order=None):
    """Unresolved reported issues, newest first: one Order's, or the company's (at most BATCH)."""
    query = select(Issue).where(Issue.organization_id == org, Issue.resolved.is_(False))
    if order is not None: query = query.where(Issue.order_id == order.id)
    return db.scalars(query.order_by(Issue.created_at.desc(), Issue.id).limit(BATCH)).all()


def company_record(db, org, entity):
    """The company's mailbox, or None before it is set up."""
    return db.scalar(select(MailboxConnection).where(MailboxConnection.organization_id == org))


def notifications(actor):
    return inbox(actor)


def editable(db, actor, entity, row):
    """The current record shaped as its workspace update request, without `version`."""
    if entity == 'ORDER': return {'booking': row.facts}
    if entity == 'SHIPPER':
        view = directory.shipper_view(db, actor, row)
        return {'data': {field: view[field] for field in ShipperData.model_fields if field in view}, 'status': view['status']}
    if entity == 'DRIVER':
        data = {**row.data, 'name': row.name, 'email': row.email, 'phone': row.phone, 'address': row.address,
            'vehicle_id': str(row.vehicle_id) if row.vehicle_id else None, 'active': row.active}
        return {'data': {field: data[field] for field in DriverData.model_fields if field in data}}
    if entity == 'VEHICLE': return {'data': {field: row.data[field] for field in VehicleData.model_fields if field in row.data}}
    if entity in CATALOG: return {'data': row.data}
    if entity == 'SETTINGS': return {'data': settings(db, actor)[0].data}
    if entity == 'MAILBOX':
        return {field: getattr(row, field) for field in MailboxInput.model_fields if field not in {'password', 'version'}}
    raise ValueError(entity)
