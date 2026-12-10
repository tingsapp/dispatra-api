"""The Same-Day service: its booked pickup and delivery times are suggestions only, so time never drives attention,
dispatch, route planning, next-stop checks, Order Watch, tracking or analytics for its Orders (2026-12-10).
Other services keep their booked times as deadlines."""
from sqlalchemy import inspect, select
from .models import Catalog

CODE = 'SAME_DAY'


def service_ids(db, organization_id) -> set:
    """The company's Same-Day service ids, retired ones included so saved Orders keep the rule; read once per session."""
    key = ('same_day_services', organization_id)
    if key not in db.info:
        db.info[key] = set(db.scalars(select(Catalog.id).where(Catalog.organization_id == organization_id,
            Catalog.kind == 'SERVICE', Catalog.code == CODE)))
    return db.info[key]


def flexible(order) -> bool:
    """Whether a saved Order is on Same-Day; an object outside a database session (a preview or test stand-in) is not."""
    state = inspect(order, raiseerr=False)
    db = state.session if state is not None else None
    return bool(db is not None and order.service_id and order.service_id in service_ids(db, order.organization_id))


def untimed(stop: dict) -> dict:
    """A planning copy of a Same-Day stop without its suggested times, so they never constrain a route."""
    return {key: value for key, value in stop.items() if key not in ('window_start', 'window_end')}
