"""Service levels were retired with local-delivery pricing (2026-12-31): every load keeps its booked stop times as
deadlines, so there is no service to choose. Kept so older tests read the same."""


def timed_service(w):
    return None
