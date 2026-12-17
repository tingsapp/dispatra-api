"""Deterministic planning with precedence, physical capacity and time windows.

Travel uses a supplied server-side matrix when configured. The built-in demo
estimator is explicitly identified; it never supplies authoritative quote distance.
"""
import math
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import permutations
from fastapi import HTTPException


# Without a road provider, driving is estimated from straight-line distance: streets add about 40% to it, and city
# driving averages about 30 km/h. A straight line at highway-like speed made a driver across downtown look minutes away.
ROAD_FACTOR = 1.4
CITY_KPH = 30


def travel_minutes(a, b):
    if any(p.get('latitude') is None or p.get('longitude') is None for p in (a,b)):
        raise HTTPException(409, 'Every stop needs verified coordinates for route planning.')
    lat1, lat2 = math.radians(a['latitude']), math.radians(b['latitude'])
    delta_lat = lat2 - lat1
    delta_lon = math.radians(b['longitude'] - a['longitude'])
    h = math.sin(delta_lat/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(delta_lon/2)**2
    km = 6371 * 2 * math.asin(min(1, math.sqrt(h)))
    return km * ROAD_FACTOR / CITY_KPH * 60


def fits_item(item, vehicle):
    dims = [Decimal(str(item[k])) for k in ['length_cm','width_cm','height_cm']]
    bay = [Decimal(str(vehicle[k])) for k in ['length_cm','width_cm','height_cm']]
    return any(all(a <= b for a,b in zip(rotation,bay)) for rotation in permutations(dims))


# Each minute late at a stop weighs like this many minutes of driving, so a late plan keeps lateness as small as it can.
LATE_WEIGHT = 10
# A Direct Order's late minute weighs this much more, so other Orders on its Route take the lateness first.
DIRECT_LATE_WEIGHT = 100


def optimize(stops, items, vehicle, start, deadline, max_work_minutes, travel_table=None, *,
             initial_load=None, visited=(), first_stop=None, origin=None, origin_minutes=None, allow_late=False):
    """Bounded search finds the shortest estimated feasible sequence among explored paths. `deadline` (optional) caps
    the work further than `max_work_minutes`. With `allow_late`, when no sequence meets every time window, the one with
    the least weighted lateness is returned instead; capacity, precedence, Maximum stops and work time stay hard.
    A stop marked `direct` (its Direct Order's id) shares the truck with other cargo; its late minutes weigh the most."""
    stop_map = {s['id']: s for s in stops}
    if vehicle.get('maximum_stops') and len(stops) > vehicle['maximum_stops']:
        raise HTTPException(409, 'Route exceeds vehicle Maximum stops.')
    if any(not fits_item(item, vehicle) for item in items): raise HTTPException(409, 'A package does not fit the vehicle dimensions.')
    for stop in stops:
        travel_minutes(stop['address'], stop['address'])
    capacities = (Decimal(str(vehicle['payload_kg'])), Decimal(str(vehicle['volume_m3'])), Decimal(vehicle.get('pallet_capacity', 0)))
    pickup_items = {s['id']: [i for i in items if i['pickup_id'] == s['id']] for s in stops}
    delivery_items = {s['id']: [i for i in items if i['delivery_id'] == s['id']] for s in stops}
    limit = min(filter(None, (start + timedelta(minutes=max_work_minutes), deadline)))
    best = None
    best_score = best_travel = float('inf')
    explored = 0
    budget = 15000
    late_ok = False

    def visit(path, remaining, clock, load, score, schedule, travel=0):
        nonlocal best, best_score, best_travel, explored
        explored += 1
        if explored > budget or score >= best_score: return
        if not remaining:
            best, best_score, best_travel = list(schedule), score, travel
            return
        candidates = []
        for identity in remaining:
            stop = stop_map[identity]
            if any(i['pickup_id'] not in path and i['pickup_id'] not in visited for i in delivery_items[identity]): continue
            if not path and first_stop and identity != first_stop: continue
            duration = (travel_table.get((path[-1],identity)) if travel_table is not None else travel_minutes(stop_map[path[-1]]['address'], stop['address'])) if path else (origin_minutes.get(identity) if origin_minutes is not None else travel_minutes(origin, stop['address']) if origin else 0)
            if duration is None: continue
            arrival = clock + timedelta(minutes=duration)
            if stop.get('window_start'): arrival = max(arrival, datetime.fromisoformat(stop['window_start']))
            late = max(0.0, (arrival - datetime.fromisoformat(stop['window_end'])).total_seconds() / 60) if stop.get('window_end') else 0.0
            if late and not late_ok: continue
            finish = arrival + timedelta(minutes=stop.get('service_minutes', 0))
            if finish > limit: continue
            next_load = list(load)
            for sign, cargo in [(1,pickup_items[identity]),(-1,delivery_items[identity])]:
                for item in cargo:
                    q = Decimal(item['quantity'])
                    next_load[0] += sign * q * Decimal(str(item['weight_kg']))
                    next_load[1] += sign * q * Decimal(str(item['length_cm'])) * Decimal(str(item['width_cm'])) * Decimal(str(item['height_cm'])) / 1000000
                    next_load[2] += sign * q * Decimal(item.get('pallets', 0))
            if any(value < 0 or value > capacity for value,capacity in zip(next_load,capacities)): continue
            candidates.append((duration + late * LATE_WEIGHT * (DIRECT_LATE_WEIGHT if stop.get('direct') else 1), duration, identity, arrival, finish, next_load, late))
        for cost, duration, identity, arrival, finish, next_load, late in sorted(candidates, key=lambda value: (value[0],value[2])):
            visit(path + [identity], remaining - {identity}, finish, next_load, score + cost,
                schedule + [{'stop_id': identity, 'planned_at': arrival.isoformat(), 'load_kg': str(next_load[0]), 'volume_m3': str(next_load[1]), 'pallets': str(next_load[2]),
                    **({'late_minutes': round(late, 1)} if late else {})}], travel + duration)
    load = [Decimal(str(v)) for v in initial_load] if initial_load is not None else [Decimal(0)]*3
    if any(value < 0 or value > capacity for value, capacity in zip(load, capacities)):
        raise HTTPException(409, 'Confirmed cargo exceeds vehicle capacity.')
    visit([], set(stop_map), start, load, 0, [])
    if best is None and allow_late:
        late_ok, explored = True, 0
        visit([], set(stop_map), start, load, 0, [])
    if best is None: raise HTTPException(409, 'No route fits the capacity, time windows and work time.')
    return {'stops': best, 'travel_minutes': round(best_travel,2), 'late_minutes': round(sum(v.get('late_minutes', 0) for v in best), 1), 'travel_basis': 'GOOGLE_ROADS_NO_TRAFFIC' if travel_table is not None else 'DEMO_CITY_ESTIMATE',
        'is_road_eta': travel_table is not None, 'search_complete': explored <= budget, 'explored': min(explored,budget), 'planned_at': start.isoformat()}
