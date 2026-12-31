"""Freight load pricing: a load is billed at the rate agreed with the broker, plus any tax the dispatcher entered.

Local-delivery pricing (rate cards, zones, service levels, accessorials, fuel surcharge, discounts, minimums, quotes and
extra time) was retired 2026-12-31. Older Orders keep the price snapshot they were saved with."""
from decimal import Decimal, ROUND_HALF_UP
from fastapi import HTTPException
from .models import Catalog
from .schemas import Booking
from .common import record, settings

ZERO = Decimal('0')
CENT = Decimal('0.01')


def money(value):
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def line(group, label, amount, taxable=True, fuel=False):
    return {'group': group, 'label': label, 'amount': str(money(amount)), 'taxable': taxable, 'fuel_eligible': fuel}


def catalog(db, actor, identity, kind):
    row = record(db, Catalog, actor, identity)
    if row.kind != kind or not row.active: raise HTTPException(409, 'Selected ' + kind.lower() + ' is unavailable.')
    return row


# Small parcel: no pallets, each piece up to 70 lb and the whole order up to 150 lb.
PARCEL_PIECE_KG, PARCEL_TOTAL_KG = Decimal('31.75'), Decimal('68.04')
LOAD_SIZE_NAMES = {'FTL': 'a full truckload', 'LTL': 'less than truckload loads'}


def suggested_load_size(booking):
    """Load size for a booking that names none (older clients). FTL is never guessed."""
    weight = sum((item.weight_kg * item.quantity for item in booking.items), ZERO)
    parcel = all(item.pallets == 0 and item.weight_kg <= PARCEL_PIECE_KG for item in booking.items) and weight <= PARCEL_TOTAL_KG
    return 'SMALL_PARCEL' if parcel else 'LTL'


def planned_stop_minutes(db, actor, booking):
    """Every stop takes the company's planned stop time for the booking's load size; a sent value is ignored (2026-12-10)."""
    _, config = settings(db, actor)
    minutes = {'SMALL_PARCEL': config.stop_minutes_small_parcel, 'LTL': config.stop_minutes_ltl, 'FTL': config.stop_minutes_ftl}[booking.load_size]
    return booking.model_copy(update={'stops': [stop.model_copy(update={'service_minutes': minutes}) for stop in booking.stops]})


def prepare_booking(db, actor, booking):
    """Complete load facts before pricing or saving: a missing load size is suggested, a stated FTL/LTL load refuses vehicle
    types not offered for it, and a full truckload takes the chosen vehicle type's payload and cargo space for lines without
    a weight or size (the load fills the truck)."""
    stated = booking.load_size
    if stated is None: booking = booking.model_copy(update={'load_size': suggested_load_size(booking)})
    booking = planned_stop_minutes(db, actor, booking)
    bay = catalog(db, actor, booking.vehicle_type_id, 'VEHICLE_TYPE').data if booking.vehicle_type_id else None
    # A stated FTL or LTL load only takes vehicle types offered for it; a suggested load size refuses nothing.
    if bay and stated in ('FTL', 'LTL') and stated not in bay.get('load_sizes', ['FTL', 'LTL']):
        raise HTTPException(422, f"{bay['name']} isn’t offered for {LOAD_SIZE_NAMES[stated]}. Choose another vehicle type.")
    if booking.load_size != 'FTL': return booking
    payload = Decimal(str(bay['payload_kg'])) if bay.get('payload_kg') else None
    given = sum((item.weight_kg * item.quantity for item in booking.items if item.weight_kg is not None), ZERO)
    if payload is not None and given > payload:
        raise HTTPException(422, f'This load is heavier than the vehicle type can carry ({payload.normalize():f} kg).')
    blank = [item for item in booking.items if item.weight_kg is None]
    if blank and payload is None:
        raise HTTPException(422, 'Add a payload to this vehicle type before booking a full truckload.')
    sized = all(None not in (i.length_cm, i.width_cm, i.height_cm) for i in booking.items)
    if not sized and not all(bay.get(key) for key in ('length_cm', 'width_cm', 'height_cm')):
        raise HTTPException(422, 'Add cargo length, width and height to this vehicle type before booking a full truckload.')
    size = {} if sized else {key: Decimal(str(bay[key])) for key in ('length_cm', 'width_cm', 'height_cm')}
    share = ((payload - given) / sum(item.quantity for item in blank)).quantize(Decimal('0.000001')) if blank else None
    items = [item.model_copy(update={**({'weight_kg': share} if item.weight_kg is None else {}),
        **({k: v for k, v in size.items() if getattr(item, k) is None})}) for item in booking.items]
    return booking.model_copy(update={'items': items})


def quote(db, actor, booking: Booking):
    """The agreed broker rate as the freight line, then the tax the dispatcher entered (none by default)."""
    booking = prepare_booking(db, actor, booking)
    if booking.imported_total is None: raise HTTPException(409, 'Enter the rate agreed with the broker.')
    tax = money(booking.imported_tax or 0)
    if tax > booking.imported_total: raise HTTPException(422, 'Tax cannot exceed the agreed rate.')
    subtotal = money(booking.imported_total - tax)
    _, config = settings(db, actor)
    vehicle = catalog(db, actor, booking.vehicle_type_id, 'VEHICLE_TYPE').data if booking.vehicle_type_id else None
    lines = [line('FREIGHT', 'Agreed broker rate', subtotal)] + ([line('TAX', 'Tax', tax, False)] if tax else [])
    return {'status': 'PRICED', 'currency': config.currency, 'method': 'IMPORTED', 'lines': lines,
        'subtotal': str(subtotal), 'tax': str(tax), 'total': str(money(subtotal + tax)), 'expires_at': None,
        'stage': 'FINAL', 'context': {'settings': config.model_dump(mode='json'), 'vehicle': vehicle}, 'review_reason': None}


def retain_price(db, order):
    """Preserve the previous price snapshot on an explicit Order revision."""
    from .models import PricingRevision
    db.add(PricingRevision(organization_id=order.organization_id, order_id=order.id,
        order_version=order.version, snapshot=order.pricing))
