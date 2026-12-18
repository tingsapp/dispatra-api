from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.operations.labels import label_codes, scan_count
from app.operations.schemas import StopCommand

NOW = datetime(2026, 12, 18, 18, tzinfo=timezone.utc)
PICKUP, FIRST_DROP, SECOND_DROP = uuid4(), uuid4(), uuid4()
ORDER = SimpleNamespace(number='DDO-4297', facts={'items': [
    {'id': str(uuid4()), 'pickup_id': str(PICKUP), 'delivery_id': str(FIRST_DROP), 'quantity': 2},
    {'id': str(uuid4()), 'pickup_id': str(PICKUP), 'delivery_id': str(SECOND_DROP), 'quantity': 1},
]})


def command(**extra):
    return StopCommand.model_validate({'quantities': {}, 'captured_at': NOW, 'version': 1, 'generation': 1, **extra})


def test_scans_are_optional_trimmed_and_counted_once():
    assert command().scanned == []
    assert command(scanned=[' DDO-4297-1-1', 'DDO-4297-1-1', 'DDO-4297-1-2']).scanned == ['DDO-4297-1-1', 'DDO-4297-1-2']
    for bad in ('', 'x' * 121):
        with pytest.raises(ValidationError): command(scanned=[bad])


def test_label_codes_number_items_by_their_place_in_the_order_and_pieces_from_one():
    assert label_codes(ORDER, PICKUP, 'PICKUP') == ['DDO-4297-1-1', 'DDO-4297-1-2', 'DDO-4297-2-1']
    assert label_codes(ORDER, FIRST_DROP, 'DROPOFF') == ['DDO-4297-1-1', 'DDO-4297-1-2']
    assert label_codes(ORDER, SECOND_DROP, 'DROPOFF') == ['DDO-4297-2-1']


def test_scan_count_ignores_other_stops_labels_and_is_none_without_scans():
    stop = SimpleNamespace(id=FIRST_DROP, kind='DROPOFF')
    assert scan_count(ORDER, stop, {'scanned': ['DDO-4297-1-2', 'DDO-4297-2-1', 'OTHER-1-1']}) == (1, 2)
    assert scan_count(ORDER, stop, {}) == (None, 2)
    assert scan_count(ORDER, stop, None) == (None, 2)
