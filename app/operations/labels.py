"""Shipping label barcodes: `{order number}-{item}-{piece}`, the item's position in the Order and the piece within it,
both from 1. The web client prints them and the driver app scans them; scans are a check and never block a stop."""


def label_codes(order, stop_id, kind: str) -> list[str]:
    link = 'pickup_id' if kind == 'PICKUP' else 'delivery_id'
    return [f'{order.number}-{n}-{piece}' for n, item in enumerate(order.facts['items'], 1)
        if item[link] == str(stop_id) for piece in range(1, item['quantity'] + 1)]


def scan_count(order, stop, movements) -> tuple[int | None, int]:
    """(labels scanned that belong to the stop, labels it has); the first is None when nothing was scanned."""
    expected = label_codes(order, stop.id, stop.kind)
    scanned = (movements or {}).get('scanned')
    return (len(set(scanned) & set(expected)) if scanned else None), len(expected)
