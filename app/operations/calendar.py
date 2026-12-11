"""The fixed pickup and AUTO dispatch hours, and weekends and holidays for off-day charges, in the company time zone."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

DAY_NAMES = {'MON': 'Monday', 'TUE': 'Tuesday', 'WED': 'Wednesday', 'THU': 'Thursday', 'FRI': 'Friday', 'SAT': 'Saturday', 'SUN': 'Sunday'}


def day_bounds(config, at: datetime) -> tuple[datetime, datetime]:
    """Company-local start of `at`'s day and of the next day, as aware datetimes."""
    zone = ZoneInfo(config.time_zone)
    day = at.astimezone(zone).date()
    return datetime.combine(day, time.min, zone), datetime.combine(day + timedelta(days=1), time.min, zone)


# Pickups and AUTO dispatch run from 06:00 to 19:00 company time every day, weekends and holidays included, whatever
# the company's work hours; weekend and holiday work is billed through the HOLIDAY_WEEKEND Accessorial instead.
DISPATCH_START, DISPATCH_END = time(6), time(19)
DISPATCH_HOURS = '6:00 AM–7:00 PM'


def dispatch_window(config, at: datetime) -> tuple[datetime, datetime]:
    """Company-local 06:00 and 19:00 of `at`'s day."""
    midnight, _ = day_bounds(config, at)
    return (midnight.replace(hour=DISPATCH_START.hour, minute=DISPATCH_START.minute),
        midnight.replace(hour=DISPATCH_END.hour, minute=DISPATCH_END.minute))


def outside_dispatch_hours(config, at: datetime) -> str | None:
    """Why `at` falls outside the 06:00–19:00 pickup and AUTO dispatch hours, or None inside them."""
    start, end = dispatch_window(config, at)
    return None if start <= at < end else f'Pickups and dispatch run {DISPATCH_HOURS}.'


def next_dispatch_start(config, at: datetime) -> datetime:
    """The next 06:00 at or after `at`, company time."""
    start, _ = dispatch_window(config, at)
    return start if at <= start else dispatch_window(config, day_bounds(config, at)[1])[0]


def off_day(config, at: datetime) -> bool:
    """Whether `at` falls on a Saturday, Sunday or company holiday, whatever the company's work hours."""
    local = at.astimezone(ZoneInfo(config.time_zone))
    return local.weekday() >= 5 or any(h.date == local.date() for h in config.holidays)


def works_off_day(config, booking) -> bool:
    """Whether the pickup or any drop-off falls on an off day: the scheduled pickup day, and each drop-off's window start,
    else its deadline, else the pickup day."""
    return off_day(config, booking.scheduled_at) or any(off_day(config, stop.window_start or stop.window_end or booking.scheduled_at)
        for stop in booking.stops if stop.kind == 'DROPOFF')
