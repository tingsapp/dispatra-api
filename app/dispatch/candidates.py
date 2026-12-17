"""Shared feasible candidates, dispatch zones, geographic affinity and observed/committed workload."""
from datetime import datetime
from types import SimpleNamespace
from fastapi import HTTPException
from sqlalchemy import select
from app.models import now
from app.operations.common import settings
from app.operations import same_day
from app.operations.dispatch import mergeable_route, plan_route, deadline_problem, direct_delay
from app.operations.live_dispatch import fixes
from app.operations.models import Driver, Order, Vehicle
from .geography import km, movement, delivery_zone, alignment, corridor, trip_bearing, zone_card, company_zones, zone_fit, near
from .workload import measure
from .policy import ordered


def position(db, actor, driver, vehicle):
    points = fixes(db, actor, driver)
    if points: return points[0].data, 'GPS'
    parking = vehicle.data.get('parking_address') or {}
    if parking.get('latitude') is not None and parking.get('longitude') is not None: return parking, 'PARKING'
    return None, None


def blocker(order, zone=None):
    """Order-level refusal before any driver is checked; `zone` (company time zone) also checks deadlines set before pickup."""
    if order.status != 'NEW': return 'Only unassigned Orders can be dispatched.'
    if order.pricing.get('status') != 'PRICED': return 'Order needs pricing review before assignment.'
    if datetime.fromisoformat(order.pricing['expires_at']) < now(): return 'Order quote has expired; reprice it before assignment.'
    return deadline_problem(order, zone) if zone is not None else None


def wait_minutes(plan, orders):
    """Idle waiting time inside a planned route (elapsed span minus driving and stop service)."""
    if not plan or not plan.get('stops'): return 0.0
    stop_map = {s['id']: s for o in orders for s in o.facts['stops']}
    start = datetime.fromisoformat(plan['planned_at'])
    last = plan['stops'][-1]
    span = max(0.0, (datetime.fromisoformat(last['planned_at']) - start).total_seconds() / 60) + stop_map[last['stop_id']].get('service_minutes', 0)
    service = sum(stop_map[v['stop_id']].get('service_minutes', 0) for v in plan['stops'])
    return max(0.0, span - float(plan['travel_minutes']) - service)


def way_fact(order, match, on_the_way, pickup_near, dropoff_near, routed=False):
    """One line on whether the Order lies in the direction of the driver's Route (`routed`: the driver has one)."""
    if on_the_way: return 'On the way: same direction, ' + ('pickup and drop-off near the route' if dropoff_near else 'pickup nearby')
    if match == 'SAME': return 'Same direction, but the ' + ('pickup' if not pickup_near else 'drop-off') + ' is off the route'
    if match == 'SIDEWAYS': return 'Route heads across the order’s direction; ranked after drivers with no route'
    if match == 'OPPOSITE': return 'Route heads the opposite way; ranked last'
    if trip_bearing(order) is None: return 'Short trip; direction not counted'
    return 'Route of short trips; no direction yet' if routed else 'No route yet; any direction fits'


def zone_fact(fit, pickup, drops):
    """One line on how the driver's zones fit the Order's pickup and drop-off zones."""
    trip = f'{pickup or "unzoned pickup"} → {", ".join(drops) or "unzoned drop-off"}'
    return {'RETURN_LOAD': f'Return load: delivers in {pickup}, then takes this order home to {", ".join(drops)}',
        'BOTH': f'Pickup and drop-off zones are the driver’s zones ({trip})',
        'ONE': f'One of the order’s zones is the driver’s ({trip})',
        'NONE': f'Works other zones than the order’s ({trip}); used when no zone driver fits'}[fit]


def planned_start(order, route):
    """When the driver's Route would begin with this Order: an existing Route keeps its time (a planned one never earlier than
    now); a new one waits for the schedule."""
    return (max(route.planned_at, now()) if route.status == 'PLANNED' else route.planned_at) if route else max(order.scheduled_at, now())


def evaluate(db, actor, order, allocations=None, *, road=True, driver_id=None):
    """The same planner is used for recommendations, fleet proposals and actual assignment checks; `driver_id` checks one driver."""
    _, config = settings(db, actor)
    query = select(Driver).where(Driver.organization_id == actor.organization_id, Driver.active.is_(True), Driver.archived_at.is_(None))
    if driver_id: query = query.where(Driver.id == driver_id)
    drivers = db.scalars(query.order_by(Driver.number)).all()
    card = zone_card(order, company_zones(db, actor.organization_id))
    candidates, excluded = [], []
    for driver in drivers:
        base = {'driver_id': str(driver.id), 'driver_name': driver.name, 'driver_number': driver.number}
        vehicle = db.scalar(select(Vehicle).where(Vehicle.organization_id == actor.organization_id,
            Vehicle.id == driver.vehicle_id)) if driver.vehicle_id else None
        if vehicle is None:
            excluded.append({**base, 'reason': 'No vehicle is attached to this driver.'}); continue
        try:
            route = mergeable_route(db, actor, driver, vehicle, allow_live=True)
            on_route = list(db.scalars(select(Order).where(Order.organization_id == actor.organization_id,
                Order.route_id == route.id).order_by(Order.scheduled_at, Order.created_at, Order.id))) if route else []
            additions = (allocations or {}).get(str(driver.id), [])
            on_route += additions
            if route and route.status == 'IN_PROGRESS' and additions:
                raise HTTPException(409, 'Review the first live route update before adding another Order.')
            if route is None and additions:
                route = SimpleNamespace(id=None, status='PLANNED', planned_at=max(now(),min(o.scheduled_at for o in additions)), plan={})
            start = planned_start(order, route)
            here, source = position(db, actor, driver, vehicle)
            if here is None: raise HTTPException(409, 'No vehicle location. Set a parking address or get fresh driver GPS.')
            pickups = [s for s in order.facts['stops'] if s['kind']=='PICKUP']
            direction, bearing = movement(fixes(db, actor, driver), pickups[0]['address'])
            origin = {**here, **({'heading':bearing} if bearing is not None else {})} if here else None
            live = route is not None and route.status == 'IN_PROGRESS'
            if live:
                from app.operations.live_dispatch import plan as live_plan
                baseline = live_plan(db, actor, route, on_route, driver, vehicle, road=road)
                plan = live_plan(db, actor, route, on_route+[order], driver, vehicle, road=road)
            else:
                baseline = plan_route(db, actor, on_route, driver, vehicle, start, road=road, origin=origin) if on_route else None
                plan = plan_route(db, actor, on_route+[order], driver, vehicle, start, road=road, origin=origin)
            direct_delay(baseline, plan, on_route+[order])
            mine = {s['id']:s for s in order.facts['stops']}
            visits = [v for v in plan['stops'] if v['stop_id'] in mine]
            # A Same-Day delivery time is a suggestion, so it has no slack to rank by.
            slack = [] if same_day.flexible(order) else [(datetime.fromisoformat(mine[v['stop_id']]['window_end'])-datetime.fromisoformat(v['planned_at'])).total_seconds()/60
                for v in visits if mine[v['stop_id']]['kind']=='DROPOFF' and mine[v['stop_id']].get('window_end')]
            extra = max(0, plan['travel_minutes']-(baseline['travel_minutes'] if baseline else 0))
            extra_wait = max(0.0, wait_minutes(plan, on_route+[order])-(wait_minutes(baseline, on_route) if baseline else 0.0))
            # Lateness this Order adds to the Route: its own late stops or later arrivals it causes on the Route.
            late = round(max(0.0, plan.get('late_minutes', 0)-(baseline.get('late_minutes', 0) if baseline else 0)), 1)
            worked, remaining, completed, utilization = measure(db, actor, driver, config, route, plan, on_route+[order])
            # Direction compares the Order with the Route's corridor (its first long Order, fixed as Orders join); a driver with
            # no Route has none, whatever their GPS heading. On the way: same corridor, the pickup is near the driver or a
            # remaining stop, and a drop-off is near a remaining drop-off.
            by_id = {s['id']: s for o in on_route for s in o.facts['stops']}
            ahead = [by_id[v['stop_id']] for v in (baseline or {}).get('stops', []) if v['stop_id'] in by_id]
            lane = corridor([o for o in on_route if o.status not in {'COMPLETED','CANCELLED'}])
            heading_match = alignment(lane[0], order, here if live else lane[1]) if lane else None
            fit, pickup_zone, dropoff_zones = zone_fit(card, order, vehicle.data.get('parking_address'), here, ahead)
            pickup_near = near(pickups[0]['address'], [here] + [s['address'] for s in ahead], card)
            route_drops = [s['address'] for s in ahead if s['kind'] == 'DROPOFF']
            dropoff_near = any(near(s['address'], route_drops, card) for s in order.facts['stops'] if s['kind'] == 'DROPOFF') if route_drops else None
            on_the_way = heading_match == 'SAME' and bool(pickup_near) and dropoff_near is not False
            area = delivery_zone(order)
            same_area = bool(on_route and area in {delivery_zone(o) for o in on_route})
            preferred = str(driver.id) == str(order.facts.get('preferred_driver_id') or '')
            exact = not order.facts.get('vehicle_type_id') or str(vehicle.type_id)==str(order.facts['vehicle_type_id'])
            deadhead = round(km(here,pickups[0]['address']),1) if here else None
            active = sum(o.status not in {'COMPLETED','CANCELLED'} for o in on_route)
            spread = 1 if config.spread_work and active else 0
            score = extra + extra_wait + (8 if on_route and not same_area else 0) + min(utilization*15,30) + (completed+active)*0.5 + (0 if exact else 2) - (1 if preferred else 0)
            facts = []
            if late: facts.append(f'Arrives about {round(late)} min late; used only when no driver arrives on time')
            if fit: facts.append(zone_fact(fit, pickup_zone, dropoff_zones))
            if (order.booking or {}).get('assigned_driver'): facts.append('Shipper’s assigned driver')
            elif preferred: facts.append('Shipper requested this driver')
            wait_note = f', +{round(extra_wait)} min wait' if extra_wait >= 5 else ''
            if live: facts.append(f'Joins the live route, +{round(extra)} min driving{wait_note}; driver must review')
            elif route: facts.append(f'Joins the planned route ({active} orders), +{round(extra)} min driving{wait_note}')
            else: facts.append(f'New route, about {round(extra)} min driving with the trip to pickup')
            if spread: facts.append('Has open orders; drivers with none come first while Spread work is on')
            facts.append(way_fact(order, heading_match, on_the_way, pickup_near, dropoff_near, bool(active)))
            if area: facts.append('Nearby delivery area' + (' · compatible delivery area' if same_area else ' · delivery area'))
            facts.append(f'Today: {round(worked)} min worked, about {round(remaining)} min booked, {completed} done')
            if live: facts.append({'APPROACHING':'Approaching the new pickup', 'MOVING_AWAY':'Moving away; detour counted',
                'CROSSING':'Travelling across the pickup direction', 'STATIONARY':'Stationary; planned route used', 'UNKNOWN':'Direction unknown; planned route used'}[direction])
            elif source == 'PARKING': facts.append('Start estimated from parking address, not live GPS')
            if slack: facts.append(f'Delivery slack: {round(min(slack))} min')
            candidates.append({**base, 'vehicle_id':str(vehicle.id), 'vehicle_name':vehicle.data.get('name') or vehicle.number,
                'route_id':str(route.id) if route and route.id else None, 'route_version':getattr(route,'version',None),
                'planned_at':start.isoformat(), 'first_arrival':visits[0]['planned_at'], 'score':round(score,2), 'reason':'', 'facts':facts,
                'metrics':{'extra_minutes':round(extra,1), 'extra_wait_minutes':round(extra_wait,1), 'deadhead_km':deadhead, 'position':source,
                    'route_orders':active, 'slack_minutes':round(min(slack)) if slack else None, 'preferred':preferred,
                    'exact_vehicle_type':exact, 'zone':area, 'zone_match':same_area, 'direction':direction,
                    'heading_match':heading_match, 'pickup_near':pickup_near, 'dropoff_near':dropoff_near, 'on_the_way':on_the_way,
                    'worked_minutes':worked, 'remaining_minutes':remaining, 'completed_orders':completed,
                    'workload_ratio':utilization, 'zone_fit':fit, 'pickup_zone':pickup_zone, 'dropoff_zones':dropoff_zones, 'late_minutes':late,
                    'spread_tier':spread, 'live_insertion':live, 'road_verified':plan['is_road_eta']}})
        except HTTPException as error:
            excluded.append({**base,'reason':str(error.detail)})
    return ordered(candidates), excluded
