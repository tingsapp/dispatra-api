"""Hours of service from the company's connected ELD, used when matching drivers to loads (added 2026-12-31).

Provider-agnostic: each ELD module offers `hos_clocks(credentials) -> list[row]` (see `samsara.hos_clocks` for the row
shape) and is listed in READERS; Samsara is the first. Drivers are matched to ELD drivers by name, spaces and case
ignored. Clocks are cached per company for a few minutes; when the ELD is unreachable, matching carries on without hours.
"""
import json
import time
from dataclasses import dataclass
from sqlalchemy import select
from app.intake import vault
from . import availability, samsara
from .models import Connection

READERS = {'samsara': samsara.hos_clocks}
CACHE_SECONDS = 300
# Average highway speed used to estimate the drive to the pickup from its straight-line distance.
DEADHEAD_KMH = 70
_cache: dict = {}


@dataclass(frozen=True)
class Clock:
    drive_minutes: int | None
    shift_minutes: int | None
    cycle_minutes: int | None
    duty_status: str | None = None

    def driving_left(self) -> int | None:
        """Driving the driver may still do before a reset: the tightest of the drive, shift and cycle clocks."""
        known = [value for value in (self.drive_minutes, self.shift_minutes, self.cycle_minutes) if value is not None]
        return min(known) if known else None


def key(name: str) -> str:
    return ' '.join(name.lower().split())


def clocks(db, organization_id) -> dict[str, Clock]:
    """Driver name key -> Clock for every connected ELD; {} when none is connected or it cannot be read."""
    cached = _cache.get(organization_id)
    if cached and cached[0] > time.monotonic(): return cached[1]
    result: dict[str, Clock] = {}
    rows = db.scalars(select(Connection).where(Connection.organization_id == organization_id, Connection.provider.in_(tuple(READERS)),
        Connection.status == 'CONNECTED', Connection.credentials.is_not(None))).all()
    for row in rows:
        if row.paused or not availability.enabled(db, row.provider): continue
        try:
            for item in READERS[row.provider](json.loads(vault.unseal(row.credentials, 'connector credentials'))):
                result.setdefault(key(item['driver_name']), Clock(item['drive_minutes'], item['shift_minutes'], item['cycle_minutes'], item['duty_status']))
        except Exception as exc:
            # Never log tokens or provider responses.
            print(f'ELD hours unavailable: {type(exc).__name__}', flush=True)
    _cache[organization_id] = (time.monotonic() + CACHE_SECONDS, result)
    return result


def hours(minutes: int) -> str:
    return f'{minutes // 60} h {minutes % 60:02d} min'


def assess(clock: Clock | None, deadhead_km: float | None, trip_minutes: float) -> tuple[str | None, str | None, int]:
    """(why the driver cannot take it, a fact for the dispatcher, a ranking penalty) from the driver's clocks."""
    left = clock.driving_left() if clock else None
    if left is None: return None, None, 0
    to_pickup = round((deadhead_km or 0) / DEADHEAD_KMH * 60)
    if left < to_pickup: return f'Not enough driving hours left to reach the pickup: {hours(left)} on the ELD.', None, 0
    fact = f'ELD: {hours(left)} driving left'
    if left < trip_minutes: return None, fact + '; needs a rest break before delivery', 10
    return None, fact, 0
