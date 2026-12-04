"""One candidate order shared by proposals, AI ranking and AUTO assignment: morning home zone, then direction, then route consolidation."""

def zone_tier(candidate):
    """Morning pass: vehicles parked outside the first pickup's zone come after every feasible home-zone vehicle, however far."""
    return 1 if candidate['metrics'].get('home_zone_match') is False else 0


def added_minutes(candidate):
    """Total added route time: extra driving plus any extra idle waiting between stops."""
    metrics = candidate['metrics']
    return metrics['extra_minutes'] + metrics.get('extra_wait_minutes', 0)


# An on-the-way driver ranks first only while adding at most this many minutes more than the quickest driver.
ON_THE_WAY_MINUTES = 15


def direction_tier(candidate, candidates):
    """0: on the Order's way (see CandidateMetrics.on_the_way) within ON_THE_WAY_MINUTES of the quickest driver; 2: heading the
    opposite way; 1: everyone else. A ranking, never a refusal: an opposite-way driver still takes the Order when no one else can."""
    metrics = candidate['metrics']
    if metrics.get('heading_match') == 'OPPOSITE': return 2
    if not metrics.get('on_the_way'): return 1
    return 0 if added_minutes(candidate) <= min(added_minutes(c) for c in candidates) + ON_THE_WAY_MINUTES else 1


def priority(candidate, candidates):
    """Prefer a feasible existing-route insertion when it uses no more total added time (driving + wait) than a new route.

    Capacity, timing, duty, custody and road restrictions are checked by the planner
    before candidates reach this policy. Workload only breaks ties within a tier.
    """
    metrics = candidate['metrics']
    if not metrics.get('route_orders') or metrics.get('awaiting_duty'):
        return 1
    standalone = [added_minutes(c) for c in candidates
                  if not c['metrics'].get('route_orders') and not c['metrics'].get('awaiting_duty')]
    return 0 if not standalone or added_minutes(candidate) <= min(standalone) else 1


def tier(candidate, candidates):
    """(zone tier, direction tier, consolidation priority); each compares only candidates in the same earlier tiers."""
    zone = zone_tier(candidate)
    peers = [c for c in candidates if zone_tier(c) == zone]
    way = direction_tier(candidate, peers)
    return zone, way, priority(candidate, [c for c in peers if direction_tier(c, peers) == way])


def ordered(candidates):
    return sorted(candidates, key=lambda c: (*tier(c, candidates), c['score'], c['driver_number']))


def prefer_proposal(candidates, driver_id):
    """An estimated fleet proposal cannot displace a better road-verified tier."""
    if not candidates or not driver_id:
        return candidates
    best = min(tier(c, candidates) for c in candidates)
    threshold = min(c['score'] for c in candidates if tier(c, candidates) == best) + 5
    return sorted(candidates, key=lambda c: not (c['driver_id'] == driver_id
                  and tier(c, candidates) == best and c['score'] <= threshold))
