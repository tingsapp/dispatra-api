"""Bounded fleet planning. Tentative allocations never mutate Orders or bypass assignment checks."""
from collections import defaultdict
from sqlalchemy import select
from app.operations.models import Vehicle
from .candidates import evaluate, blocker
from .geography import company_zones, delivery_zone, first_pickup, zone_card, zone_id


def plan(db, actor, orders):
    allocations, result = defaultdict(list), []
    company = company_zones(db, actor.organization_id)
    parking = {str(v.id): v.data.get('parking_address') for v in db.scalars(select(Vehicle).where(Vehicle.organization_id == actor.organization_id))}

    def outbound(order, candidates):
        """0 when the Order leaves a zone where one of its candidate trucks parks: the day's outbound runs are planned
        before return loads, so an Order coming back finds the Route that went out to its pickup zone."""
        card = zone_card(order, company)
        pickup = zone_id(card, first_pickup(order))
        return 0 if pickup is not None and any(zone_id(card, parking.get(c['vehicle_id'])) == pickup for c in candidates) else 1

    # Scarce/special requirements first, then outbound before return loads, then geography and booked time, with all
    # eligible drivers compared.
    pending = []
    for order in orders:
        if blocker(order): continue
        candidates, excluded = evaluate(db, actor, order, road=False)
        pending.append((len(candidates), outbound(order, candidates), order, candidates, excluded))
    pending.sort(key=lambda row:(row[0], row[1], min((s.get('window_end') or '9999' for s in row[2].facts['stops'] if s['kind']=='DROPOFF'),default='9999'),
        delivery_zone(row[2]) or '',row[2].scheduled_at,str(row[2].id)))
    for _, _, order, _, _ in pending:
        candidates, excluded = evaluate(db, actor, order, allocations, road=False)
        if candidates: allocations[candidates[0]['driver_id']].append(order)
        result.append((order,candidates,excluded))
    return result
