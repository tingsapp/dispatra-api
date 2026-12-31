"""Dispatch hours and driver ranking: drivers who arrive on time always come before late ones, then consolidation and
distance. Pricing zones were retired with local-delivery rate cards (2026-12-31)."""
from datetime import datetime
from zoneinfo import ZoneInfo
from app.dispatch.policy import ordered
from app.operations.calendar import day_bounds, dispatch_window, next_dispatch_start, outside_dispatch_hours
from app.operations.schemas import SettingsData

VANCOUVER = ZoneInfo('America/Vancouver')
CONFIG = SettingsData()
NOW = datetime(2030, 1, 2, 10, tzinfo=VANCOUVER)


def local(day, hour, minute=0):
    return datetime(2030, 1, day, hour, minute, tzinfo=VANCOUVER)


def candidate(identity, extra, score, orders=0, late=0):
    return dict(driver_id=identity, driver_number=identity, score=score, facts=['feasible'],
                metrics=dict(extra_minutes=extra, route_orders=orders, late_minutes=late))


def test_auto_dispatch_runs_six_to_seven_every_day_in_company_time():
    assert dispatch_window(CONFIG, NOW) == (local(2, 6), local(2, 19))
    assert day_bounds(CONFIG, NOW) == (local(2, 0), local(3, 0))
    assert outside_dispatch_hours(CONFIG, local(2, 6)) is None and outside_dispatch_hours(CONFIG, local(2, 18, 59)) is None
    assert outside_dispatch_hours(CONFIG, local(2, 5, 59)) and outside_dispatch_hours(CONFIG, local(2, 19))
    # Company work hours, weekends and holidays never pause it: 2030-01-05 is a Saturday, 2030-01-01 a holiday here.
    closed = SettingsData(work_hours=[{'day': d, 'open': False, 'start': '08:00', 'end': '17:00'} for d in ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')],
        holidays=[{'date': '2030-01-01', 'name': 'New Year'}])
    assert outside_dispatch_hours(closed, local(5, 10)) is None and outside_dispatch_hours(closed, local(1, 10)) is None
    assert next_dispatch_start(CONFIG, local(2, 5)) == local(2, 6) and next_dispatch_start(CONFIG, local(2, 20)) == local(3, 6)


def test_on_time_drivers_come_first_and_late_drivers_go_least_late_first():
    late_home = candidate('late_home', 5, 5, late=20)
    later = candidate('later', 1, 1, late=45)
    on_time = candidate('on_time', 60, 80)
    assert [c['driver_id'] for c in ordered([later, late_home, on_time])] == ['on_time', 'late_home', 'later']
    # With nobody on time the order still goes to a driver.
    assert ordered([later, late_home])[0] is late_home


def test_consolidation_and_score_order_drivers():
    idle = candidate('idle', 9, 10)
    merge = candidate('merge', 2, 25, orders=1)
    assert ordered([idle, merge])[0] is merge
    near, far = candidate('near', 3, 5), candidate('far', 30, 35)
    assert [c['driver_id'] for c in ordered([far, near])] == ['near', 'far']


def test_nearest_driver_ranks_first():
    far, near = candidate('far', 55, 70), candidate('near', 3, 5)
    assert ordered([far, near])[0] is near
