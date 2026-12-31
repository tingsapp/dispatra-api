from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4
from sqlalchemy import Date, DateTime, ForeignKey, ForeignKeyConstraint, UniqueConstraint, CheckConstraint, Numeric, String, Text, Index, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, declared_attr
from app.models import Base, now


class TenantRecord:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey('organizations.id'), index=True)
    version: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    @declared_attr.directive
    def __table_args__(cls):
        return (UniqueConstraint('organization_id', 'id'),)


class Settings(TenantRecord, Base):
    __tablename__ = 'company_settings'
    __table_args__ = (UniqueConstraint('organization_id'),
        ForeignKeyConstraint(['organization_id', 'native_rate_card_id'], ['rate_cards.organization_id', 'rate_cards.id'], name='settings_native_rate_company'))
    native_rate_card_id: Mapped[UUID | None]
    data: Mapped[dict] = mapped_column(JSONB)


class Catalog(TenantRecord, Base):
    __tablename__ = 'catalog_entries'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'kind', 'code'))
    kind: Mapped[str] = mapped_column(String(20))
    code: Mapped[str] = mapped_column(String(60))
    active: Mapped[bool] = mapped_column(default=True)
    data: Mapped[dict] = mapped_column(JSONB)


class EquipmentType(Base):
    """One platform equipment type (Dry van, Reefer…), managed by the platform owner. Companies get a `catalog_entries`
    VEHICLE_TYPE copy with the same `code` (`app.platform.equipment.sync`), which their trucks reference."""
    __tablename__ = 'equipment_types'
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(60), unique=True)
    position: Mapped[int] = mapped_column(default=0)
    active: Mapped[bool] = mapped_column(default=True)
    data: Mapped[dict] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class RateCard(TenantRecord, Base):
    __tablename__ = 'rate_cards'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'code'))
    code: Mapped[str] = mapped_column(String(60))
    active: Mapped[bool] = mapped_column(default=True)
    is_default: Mapped[bool] = mapped_column(default=False)
    data: Mapped[dict] = mapped_column(JSONB)


class Shipper(TenantRecord, Base):
    """Shipper identity, login profile and commercial defaults (merged with the former `customers` table in 0016).
    A NULL warehouse marks a legacy account-only record without an operational profile."""
    __tablename__ = 'shippers'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'number'),
        CheckConstraint("status IN ('ACTIVE','INACTIVE','ON_HOLD')", name='shippers_status_check'),
        ForeignKeyConstraint(['organization_id', 'rate_card_id'], ['rate_cards.organization_id', 'rate_cards.id']),
        ForeignKeyConstraint(['organization_id', 'assigned_driver_id'], ['drivers.organization_id', 'drivers.id'], name='shippers_assigned_driver_company'))
    number: Mapped[str] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(160))
    logo_url: Mapped[str] = mapped_column(Text, default='', server_default='')
    contact_name: Mapped[str] = mapped_column(String(160), default='')
    email: Mapped[str] = mapped_column(String(254), default='')
    phone: Mapped[str] = mapped_column(String(50), default='')
    address: Mapped[str] = mapped_column(String(500), default='')
    status: Mapped[str] = mapped_column(String(20), default='ACTIVE')
    kind: Mapped[str] = mapped_column(String(20), default='BUSINESS')
    company_name: Mapped[str] = mapped_column(String(160), default='')
    warehouse: Mapped[dict | None] = mapped_column(JSONB)
    rate_card_id: Mapped[UUID | None]
    assigned_driver_id: Mapped[UUID | None]
    discount: Mapped[dict] = mapped_column(JSONB, default=lambda: {'kind': 'NONE', 'value': '0'})
    instructions: Mapped[str] = mapped_column(Text, default='')
    # Freight desk: CarrierProfile (authority numbers, fee, factoring, rates, lanes); {} for local-delivery shippers.
    freight: Mapped[dict] = mapped_column(JSONB, default=dict, server_default='{}')
    # Order-update emails from the company mailbox; quotes are sent on request regardless.
    email_updates: Mapped[bool] = mapped_column(default=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ShipperRateCard(Base):
    """Rate Cards attached to a Shipper, in the dispatcher's order; `position` 0 mirrors `shippers.rate_card_id`."""
    __tablename__ = 'shipper_rate_cards'
    __table_args__ = (UniqueConstraint('shipper_id', 'position'),
        ForeignKeyConstraint(['organization_id', 'shipper_id'], ['shippers.organization_id', 'shippers.id'], ondelete='CASCADE'),
        ForeignKeyConstraint(['organization_id', 'rate_card_id'], ['rate_cards.organization_id', 'rate_cards.id']))
    organization_id: Mapped[UUID] = mapped_column(ForeignKey('organizations.id'), index=True)
    shipper_id: Mapped[UUID] = mapped_column(primary_key=True)
    rate_card_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int]


class Vehicle(TenantRecord, Base):
    __tablename__ = 'vehicles'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'number', name='vehicles_company_number'), UniqueConstraint('organization_id', 'plate', 'province'),
        CheckConstraint("length(btrim(coalesce(data->>'unit_number', ''))) BETWEEN 1 AND 50", name='vehicles_unit_required'),
        ForeignKeyConstraint(['organization_id', 'type_id'], ['catalog_entries.organization_id', 'catalog_entries.id']),
        ForeignKeyConstraint(['organization_id', 'carrier_id'], ['shippers.organization_id', 'shippers.id'], name='vehicles_carrier_company'))
    number: Mapped[str] = mapped_column(String(54))
    carrier_id: Mapped[UUID | None]
    type_id: Mapped[UUID]
    plate: Mapped[str] = mapped_column(String(30))
    province: Mapped[str] = mapped_column(String(30))
    active: Mapped[bool] = mapped_column(default=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(JSONB)


Index('vehicles_company_unit', Vehicle.organization_id, func.upper(func.btrim(Vehicle.data['unit_number'].astext)), unique=True)


class Driver(TenantRecord, Base):
    __tablename__ = 'drivers'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'email'),
        UniqueConstraint('organization_id', 'number'),
        ForeignKeyConstraint(['organization_id', 'vehicle_id'], ['vehicles.organization_id', 'vehicles.id']),
        ForeignKeyConstraint(['organization_id', 'carrier_id'], ['shippers.organization_id', 'shippers.id'], name='drivers_carrier_company'))
    number: Mapped[str] = mapped_column(String(30))
    carrier_id: Mapped[UUID | None]
    name: Mapped[str] = mapped_column(String(160))
    email: Mapped[str] = mapped_column(String(254))
    phone: Mapped[str] = mapped_column(String(50))
    address: Mapped[dict] = mapped_column(JSONB)
    service_city: Mapped[str] = mapped_column(String(160))
    active: Mapped[bool] = mapped_column(default=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vehicle_id: Mapped[UUID | None]
    data: Mapped[dict] = mapped_column(JSONB)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    location_permission: Mapped[str] = mapped_column(String(20), default='UNKNOWN')


class Route(TenantRecord, Base):
    __tablename__ = 'routes'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'driver_id'], ['drivers.organization_id', 'drivers.id']),
        ForeignKeyConstraint(['organization_id', 'vehicle_id'], ['vehicles.organization_id', 'vehicles.id']),
        CheckConstraint("status IN ('PLANNED','IN_PROGRESS','COMPLETED','CANCELLED')"))
    driver_id: Mapped[UUID]
    vehicle_id: Mapped[UUID]
    status: Mapped[str] = mapped_column(String(20), default='PLANNED')
    locked: Mapped[bool] = mapped_column(default=False)
    generation: Mapped[int] = mapped_column(default=1)
    planned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan: Mapped[dict] = mapped_column(JSONB)


class Order(TenantRecord, Base):
    __tablename__ = 'orders'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'number'),
        ForeignKeyConstraint(['organization_id', 'shipper_id'], ['shippers.organization_id', 'shippers.id']),
        ForeignKeyConstraint(['organization_id', 'billing_shipper_id'], ['shippers.organization_id', 'shippers.id']),
        ForeignKeyConstraint(['organization_id', 'service_id'], ['catalog_entries.organization_id', 'catalog_entries.id']),
        ForeignKeyConstraint(['organization_id', 'route_id'], ['routes.organization_id', 'routes.id']),
        CheckConstraint("status IN ('NEW','ASSIGNED','IN_PROGRESS','COMPLETED','CANCELLED')"),
        CheckConstraint("archived_at IS NULL OR status IN ('COMPLETED','CANCELLED')", name='orders_archived_closed'))
    number: Mapped[str] = mapped_column(String(50))
    shipper_id: Mapped[UUID]
    billing_shipper_id: Mapped[UUID]
    # NULL only for full truckloads, which have no service level.
    service_id: Mapped[UUID | None]
    route_id: Mapped[UUID | None]
    source: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20), default='NEW')
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    facts: Mapped[dict] = mapped_column(JSONB)
    booking: Mapped[dict] = mapped_column(JSONB)
    pricing: Mapped[dict] = mapped_column(JSONB)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrderStop(TenantRecord, Base):
    __tablename__ = 'order_stops'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'order_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'order_id'], ['orders.organization_id', 'orders.id']))
    order_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(12))
    data: Mapped[dict] = mapped_column(JSONB)


class OrderItem(TenantRecord, Base):
    __tablename__ = 'order_items'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'order_id'], ['orders.organization_id', 'orders.id']),
        ForeignKeyConstraint(['organization_id', 'order_id', 'pickup_id'], ['order_stops.organization_id', 'order_stops.order_id', 'order_stops.id']),
        ForeignKeyConstraint(['organization_id', 'order_id', 'delivery_id'], ['order_stops.organization_id', 'order_stops.order_id', 'order_stops.id']))
    order_id: Mapped[UUID]
    pickup_id: Mapped[UUID]
    delivery_id: Mapped[UUID]
    quantity: Mapped[int]
    data: Mapped[dict] = mapped_column(JSONB)


class RouteStop(TenantRecord, Base):
    __tablename__ = 'route_stops'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('route_id', 'position'),
        UniqueConstraint('route_id', 'stop_id'),
        ForeignKeyConstraint(['organization_id', 'route_id'], ['routes.organization_id', 'routes.id']),
        ForeignKeyConstraint(['organization_id', 'stop_id'], ['order_stops.organization_id', 'order_stops.id']))
    route_id: Mapped[UUID]
    stop_id: Mapped[UUID]
    position: Mapped[int]
    status: Mapped[str] = mapped_column(String(20), default='PENDING')
    planned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    arrived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    movements: Mapped[dict] = mapped_column(JSONB, default=dict)


class Evidence(TenantRecord, Base):
    __tablename__ = 'delivery_evidence'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'stop_id'], ['order_stops.organization_id', 'order_stops.id']),
        ForeignKeyConstraint(['organization_id', 'driver_id'], ['drivers.organization_id', 'drivers.id']))
    stop_id: Mapped[UUID]
    driver_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(20))
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    digest: Mapped[str] = mapped_column(String(64))
    media_type: Mapped[str] = mapped_column(String(80))
    # Bounded evidence bytes are stored as base64, protected by tenant/stop RLS.
    content: Mapped[str] = mapped_column(Text)


class DutySession(TenantRecord, Base):
    __tablename__ = 'duty_sessions'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'driver_id'], ['drivers.organization_id', 'drivers.id']))
    driver_id: Mapped[UUID]
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Location(TenantRecord, Base):
    __tablename__ = 'driver_locations'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'driver_id'], ['drivers.organization_id', 'drivers.id']),
        ForeignKeyConstraint(['organization_id', 'duty_id'], ['duty_sessions.organization_id', 'duty_sessions.id']))
    driver_id: Mapped[UUID]
    duty_id: Mapped[UUID]
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(JSONB)


class Issue(TenantRecord, Base):
    __tablename__ = 'operation_issues'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'order_id'], ['orders.organization_id', 'orders.id']))
    order_id: Mapped[UUID]
    stop_id: Mapped[UUID | None]
    kind: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(Text)
    resolved: Mapped[bool] = mapped_column(default=False)
    resolution: Mapped[str] = mapped_column(Text, default='')
    # Driver reasons (`stop_reasons`) and ISSUE_PHOTO evidence.
    reasons: Mapped[list] = mapped_column(JSONB, default=list)
    photo_ids: Mapped[list] = mapped_column(JSONB, default=list)
    # Legacy name: a serious report (critical Monitor incident). Since 2026-12-09 no report holds Order completion.
    holds_completion: Mapped[bool] = mapped_column(default=True)


class Quote(TenantRecord, Base):
    __tablename__ = 'quotes'
    facts: Mapped[dict] = mapped_column(JSONB)
    pricing: Mapped[dict] = mapped_column(JSONB)


class PricingRevision(TenantRecord, Base):
    __tablename__ = 'pricing_revisions'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('order_id', 'order_version'),
        ForeignKeyConstraint(['organization_id', 'order_id'], ['orders.organization_id', 'orders.id']))
    order_id: Mapped[UUID]
    order_version: Mapped[int]
    snapshot: Mapped[dict] = mapped_column(JSONB)


class EmailDelivery(TenantRecord, Base):
    __tablename__ = 'email_deliveries'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'quote_id'], ['quotes.organization_id', 'quotes.id']),
        ForeignKeyConstraint(['organization_id', 'notification_id'], ['notifications.organization_id', 'notifications.id']),
        ForeignKeyConstraint(['organization_id', 'intake_id'], ['email_intakes.organization_id', 'email_intakes.id']),
        ForeignKeyConstraint(['organization_id', 'order_id'], ['orders.organization_id', 'orders.id'], ondelete='CASCADE'),
        ForeignKeyConstraint(['organization_id', 'fee_invoice_id'], ['fee_invoices.organization_id', 'fee_invoices.id'], ondelete='CASCADE', name='email_delivery_fee_invoice'),
        CheckConstraint('num_nonnulls(quote_id, notification_id, intake_id, order_id, fee_invoice_id) = 1', name='email_delivery_source'),
        CheckConstraint("status IN ('PENDING','SENDING','SENT','FAILED','UNKNOWN')", name='email_delivery_status'))
    quote_id: Mapped[UUID | None]
    intake_id: Mapped[UUID | None]
    # An order-update email to a Shipper, copied from their inbox notification.
    notification_id: Mapped[UUID | None]
    # A carrier's invoice to the broker or factoring company for one load (0089).
    order_id: Mapped[UUID | None]
    # A carrier's weekly dispatch fee invoice, with its PDF (0090).
    fee_invoice_id: Mapped[UUID | None]
    # NULL when sent automatically (the company's automatic sending, not a person).
    requested_by: Mapped[UUID | None] = mapped_column(ForeignKey('users.id'))
    recipient: Mapped[str] = mapped_column(String(254))
    cc: Mapped[str] = mapped_column(String(254), default='', server_default='')
    # [{file_name, media_type, content}] with base64 content, frozen when the email is queued.
    attachments: Mapped[list] = mapped_column(JSONB, default=list, server_default='[]')
    subject: Mapped[str] = mapped_column(String(300))
    body_text: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default='PENDING')
    message_id: Mapped[str] = mapped_column(String(200), unique=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(80))


class AttentionDismissal(TenantRecord, Base):
    """A Needs Attention warning the dispatcher hid; it shows again once the Order changes or the incident gets worse."""
    __tablename__ = 'attention_dismissals'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'order_id', 'key', name='attention_dismissal_once'),
        ForeignKeyConstraint(['organization_id', 'order_id'], ['orders.organization_id', 'orders.id']))
    order_id: Mapped[UUID]
    key: Mapped[str] = mapped_column(String(80))
    order_version: Mapped[int]
    severity: Mapped[str | None] = mapped_column(String(12))
    dismissed_by: Mapped[UUID] = mapped_column(ForeignKey('users.id'))


class FeeInvoice(TenantRecord, Base):
    """A carrier's weekly dispatch fee invoice, stored once sent; amounts and loads are frozen at send time."""
    __tablename__ = 'fee_invoices'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'number', name='fee_invoices_company_number'),
        UniqueConstraint('organization_id', 'carrier_id', 'week_start', name='fee_invoices_carrier_week'),
        CheckConstraint("status IN ('SENT','PAID')", name='fee_invoices_status_check'),
        ForeignKeyConstraint(['organization_id', 'carrier_id'], ['shippers.organization_id', 'shippers.id']))
    number: Mapped[str] = mapped_column(String(50))
    carrier_id: Mapped[UUID]
    week_start: Mapped[date] = mapped_column(Date)
    week_end: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default='SENT')
    fee_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    gross: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    fee: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    tax: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    loads: Mapped[list] = mapped_column(JSONB)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_on: Mapped[date] = mapped_column(Date)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CarrierDocument(TenantRecord, Base):
    """A carrier's paperwork file (agreement, authority, insurance...). Bytes are bounded base64 under carrier RLS."""
    __tablename__ = 'carrier_documents'
    __table_args__ = (UniqueConstraint('organization_id', 'id'),
        ForeignKeyConstraint(['organization_id', 'carrier_id'], ['shippers.organization_id', 'shippers.id'], ondelete='CASCADE'))
    carrier_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(30))
    file_name: Mapped[str] = mapped_column(String(200))
    media_type: Mapped[str] = mapped_column(String(80))
    size: Mapped[int]
    digest: Mapped[str] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(Text)
    expires_on: Mapped[date | None] = mapped_column(Date)


class LoadPaper(TenantRecord, Base):
    """A freight load's rate con, BOL or POD file: one per kind, uploading again replaces it. Bounded base64 under order RLS."""
    __tablename__ = 'load_papers'
    __table_args__ = (UniqueConstraint('organization_id', 'id'), UniqueConstraint('organization_id', 'order_id', 'kind', name='load_papers_one_per_kind'),
        CheckConstraint("kind IN ('rate_con','bol','pod')", name='load_papers_kind'),
        ForeignKeyConstraint(['organization_id', 'order_id'], ['orders.organization_id', 'orders.id'], ondelete='CASCADE'))
    order_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(20))
    file_name: Mapped[str] = mapped_column(String(200))
    media_type: Mapped[str] = mapped_column(String(80))
    size: Mapped[int]
    digest: Mapped[str] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(Text)
