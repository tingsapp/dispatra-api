from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.operations import execution
from app.operations.reporting import verified_proof
from app.operations.schemas import DriverOrderStop, StopInput

ADDRESS = {'text': '123 Main Street, Vancouver', 'city': 'Vancouver', 'province': 'BC', 'postal_code': 'V6A 2S5'}
NOW = datetime(2026, 12, 9, 18, tzinfo=timezone.utc)


def stop(kind, **extra):
    return {'id': str(uuid4()), 'kind': kind, 'address': ADDRESS, **extra}


def test_every_drop_off_allows_unattended_delivery_including_saved_ones():
    assert StopInput.model_validate(stop('DROPOFF')).unattended_allowed is True
    assert StopInput.model_validate(stop('DROPOFF', unattended_allowed=False)).unattended_allowed is True
    assert StopInput.model_validate(stop('PICKUP', unattended_allowed=True)).unattended_allowed is False
    saved = {**stop('DROPOFF'), 'contact_name': '', 'phone': '', 'instructions': '', 'window_start': None, 'window_end': None,
        'unattended_allowed': False, 'photo_required': False}
    assert DriverOrderStop.model_validate(saved).unattended_allowed is True


def pod(kinds, safe_placement):
    stop_id, driver_id = uuid4(), uuid4()
    evidence = [SimpleNamespace(id=uuid4(), kind=kind, stop_id=stop_id, driver_id=driver_id, captured_at=NOW) for kind in kinds]
    data = SimpleNamespace(evidence_ids=[e.id for e in evidence], unattended=True, safe_placement=safe_placement, recipient_name='')
    # A drop-off booked before every drop-off allowed it.
    saved = SimpleNamespace(id=stop_id, data={'unattended_allowed': False, 'photo_required': False})
    with patch.object(execution, 'record', side_effect=lambda _db, _model, _actor, identity: next(e for e in evidence if e.id == identity)):
        execution.validate_pod(None, SimpleNamespace(driver_id=driver_id), saved, SimpleNamespace(started_at=NOW - timedelta(hours=1)), data)
    return saved, SimpleNamespace(movements={'unattended': True, 'safe_placement': safe_placement, 'evidence_ids': [str(e.id) for e in evidence]}), evidence, driver_id


def test_unattended_completion_needs_only_safe_placement_and_a_photo():
    assert verified_proof(*pod(['PHOTO'], True))
    with pytest.raises(HTTPException, match='safe placement and a photo'):
        pod([], True)
    with pytest.raises(HTTPException, match='safe placement and a photo'):
        pod(['PHOTO'], False)
