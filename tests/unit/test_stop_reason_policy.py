import pytest
from pydantic import ValidationError
from app.operations.pricing import extra_time_status
from app.operations.schemas import SettingsData, SettingsUpdate
from app.operations.stop_reasons import DEFAULT, PLATFORM, REASONS, Policy, with_added

CUSTOM = {'code': 'CUSTOM_DOCK_BUSY', 'base': 'WAITING_FOR_STAFF', 'label': 'Dock busy', 'stops': 'PICKUP', 'responsibility': 'SHIPPER', 'charge': 'AUTO'}
row = lambda code, label, side='UNDECIDED', charge='AUTO', **extra: {'code': code, 'label': label, 'responsibility': side, 'charge': charge, **extra}


def test_defaults_keep_the_built_in_meanings():
    assert [c['value'] for c in DEFAULT.choices()] == [r[0] for r in REASONS if r[0] != 'NO_PROBLEM']
    assert DEFAULT.charge(['VEHICLE_PROBLEM']) == 'NEVER' and DEFAULT.charge(['TRAFFIC']) == 'AUTO' and DEFAULT.charge(['UNSAFE']) == 'REVIEW'
    # Company settings list every built-in except the platform reasons, which drivers still get.
    assert [r.code for r in SettingsData().stop_reasons] == [r[0] for r in REASONS if r[0] != 'NO_PROBLEM' and r[0] not in PLATFORM]
    assert next(c for c in DEFAULT.choices() if c['value'] == 'OTHER')['notes_required'] is True
    assert DEFAULT.choices(report=False)[-1]['value'] == 'NO_PROBLEM'


def test_a_saved_list_is_complete_renames_and_adds_custom_reasons_in_a_fixed_order():
    policy = Policy([row('OTHER', 'Another issue'), CUSTOM, row('TRAFFIC', 'Road congestion', charge='REVIEW'), row('ITEMS_NOT_READY', 'Goods ready late', 'SHIPPER')])
    # Built-ins in Dispatra's order, custom reasons by name, Another issue last; deleted reasons are gone.
    # Platform reasons are always offered with Dispatra's names and rules; saved rows for them are ignored.
    assert [c['value'] for c in policy.choices()] == ['ITEMS_NOT_READY', 'TRAFFIC', 'UNSAFE', 'CUSTOM_DOCK_BUSY', 'OTHER']
    assert [r.code for r in policy.company_rows()] == ['ITEMS_NOT_READY', 'CUSTOM_DOCK_BUSY']
    assert policy.label('TRAFFIC') == 'Traffic delay' and policy.label('ITEMS_NOT_READY') == 'Goods ready late' and policy.label('CUSTOM_DOCK_BUSY') == 'Dock busy'
    # A custom reason files like its base; Issue kind and seriousness never change per company.
    assert policy.issue_kind(['CUSTOM_DOCK_BUSY']) == 'OTHER' and policy.serious(['CUSTOM_DOCK_BUSY']) is False
    assert 'CUSTOM_DOCK_BUSY' not in [c['value'] for c in policy.choices(stop_kind='DROPOFF')]
    # Deleted and removed reasons on old reports still read by name but cannot be sent again.
    assert policy.label('VEHICLE_PROBLEM') == 'Vehicle issue' and policy.label('CUSTOM_OLD_GATE') == 'Old gate'
    assert policy.check(['VEHICLE_PROBLEM'], '', []) == 'Vehicle issue is no longer offered. Refresh and choose again.'
    assert policy.check(['OTHER'], '', []) == 'Describe the issue when choosing Other issue.'
    assert policy.check(['NO_PROBLEM'], '', []) is not None and policy.check(['NO_PROBLEM'], '', [], report=False) is None


def test_extra_time_follows_responsibility_and_the_reason_charge_rule():
    policy = Policy([row('HANDLING_IN_PROGRESS', 'Loading or unloading', charge='REVIEW'), row('NEED_HELPER', 'Need handling assistance', charge='NEVER'),
        row('VEHICLE_PROBLEM', 'Vehicle problem', 'CARRIER', 'NEVER'), row('ITEMS_NOT_READY', 'Goods not ready', 'SHIPPER'), CUSTOM])
    assert extra_time_status(policy, ['CUSTOM_DOCK_BUSY']) == ('SHIPPER', 'CHARGED')
    assert extra_time_status(policy, ['VEHICLE_PROBLEM', 'ITEMS_NOT_READY']) == ('CARRIER', 'EXCLUDED')
    assert extra_time_status(policy, ['NEED_HELPER']) == ('UNDECIDED', 'EXCLUDED')
    assert extra_time_status(policy, ['HANDLING_IN_PROGRESS', 'ITEMS_NOT_READY']) == ('UNDECIDED', 'REVIEW')
    # Platform rules: Traffic delay leaves the stop to its other reasons; Unsafe situation and Another issue go to review.
    assert extra_time_status(policy, ['TRAFFIC', 'ITEMS_NOT_READY']) == ('SHIPPER', 'CHARGED')
    assert extra_time_status(policy, ['TRAFFIC']) == ('UNDECIDED', 'CHARGED')
    assert extra_time_status(policy, ['UNSAFE', 'ITEMS_NOT_READY']) == ('UNDECIDED', 'REVIEW')
    assert extra_time_status(policy, ['OTHER']) == ('UNDECIDED', 'REVIEW')
    assert extra_time_status(policy, []) == ('UNDECIDED', 'CHARGED')


def test_settings_validate_sort_and_read_the_first_page_saves():
    for bad in [[row('DOCK', 'Dock')], [row('CUSTOM_A', 'Ab')], [row('NO_PROBLEM', 'Fine')], [CUSTOM, {**CUSTOM, 'label': 'Other name'}], [CUSTOM, {**CUSTOM, 'code': 'CUSTOM_B'}], []]:
        with pytest.raises(ValidationError): SettingsData(stop_reasons=bad)
    # Saving may not reuse a platform reason's name; reading such a list still works.
    with pytest.raises(ValidationError): SettingsUpdate(version=1, data={'stop_reasons': [{**CUSTOM, 'label': 'Safety concern'}]})
    assert SettingsData(stop_reasons=[{**CUSTOM, 'label': 'Safety concern'}], stop_reasons_version=2).stop_reasons[0].label == 'Safety concern'
    assert [r.code for r in SettingsData(stop_reasons=[CUSTOM, row('OTHER', 'Another issue'), row('ITEMS_NOT_READY', 'Late goods')], stop_reasons_version=2).stop_reasons] == ['ITEMS_NOT_READY', 'CUSTOM_DOCK_BUSY']
    # The first page saved active, notes and photo flags and a review amount: off reasons were deletions.
    saved = SettingsData.model_validate({'extra_time_review_above': '100', 'stop_reasons': [row('WAITING_FOR_STAFF', 'Staff', active=False, notes_required=False, photo_required=True),
        row('ITEMS_NOT_READY', 'Goods not ready', active=True, notes_required=True, photo_required=False), row('OTHER', 'Another issue', active=True)]})
    # Those saves predate Location closed and Failed attempt, so they get them.
    assert [r.code for r in saved.stop_reasons] == ['ITEMS_NOT_READY', 'LOCATION_CLOSED', 'FAILED_ATTEMPT']
    assert len(SettingsData.model_validate({'stop_reasons': [row('WAITING_FOR_STAFF', 'Staff', active=False)]}).stop_reasons) == 13


def test_former_default_names_read_as_todays_names_and_own_names_stay():
    saved = [row('ITEMS_NOT_READY', 'Goods not ready', 'SHIPPER'), row('VEHICLE_PROBLEM', 'Truck trouble', 'CARRIER', 'NEVER'),
        row('WAITING_FOR_STAFF', 'Waiting for staff', 'SHIPPER'), {**CUSTOM, 'label': 'Waiting for site staff'}]
    policy = Policy(saved)
    assert [policy.label(code) for code in ('ITEMS_NOT_READY', 'VEHICLE_PROBLEM', 'WAITING_FOR_STAFF')] == ['Shipment not ready', 'Truck trouble', 'Waiting for staff']
    # A custom reason already holds the new name, so the built-in keeps its old one; settings read the same way.
    assert [r.label for r in SettingsData(stop_reasons=saved, stop_reasons_version=2).stop_reasons] == ['Shipment not ready', 'Waiting for staff', 'Truck trouble', 'Waiting for site staff']
    assert DEFAULT.label('NO_PROBLEM') == 'On schedule' and DEFAULT.label('OTHER') == 'Other issue'


def test_location_closed_and_failed_attempt_are_failed_stops_the_shipper_pays_for():
    assert [DEFAULT.label(code) for code in ('LOCATION_CLOSED', 'FAILED_ATTEMPT')] == ['Location closed', 'Failed attempt: no one on site']
    for code in ('LOCATION_CLOSED', 'FAILED_ATTEMPT'):
        assert DEFAULT.serious([code]) is True and extra_time_status(DEFAULT, [code]) == ('SHIPPER', 'CHARGED')
        # The stop kind decides which failure it files as.
        assert DEFAULT.issue_kind([code]) == 'FAILED_DELIVERY' and DEFAULT.issue_kind([code], 'DROPOFF') == 'FAILED_DELIVERY'
        assert DEFAULT.issue_kind([code], 'PICKUP') == 'FAILED_PICKUP'
    # A more serious reason still wins at a pickup.
    assert DEFAULT.issue_kind(['LOCATION_CLOSED', 'UNSAFE'], 'PICKUP') == 'UNSAFE'


def test_lists_saved_before_the_new_built_ins_get_them_once():
    old = [row('ITEMS_NOT_READY', 'Shipment not ready', 'SHIPPER'), {**CUSTOM, 'label': 'Location closed'}]
    # Added on read, except where a reason already has the name; the list is then current.
    upgraded = SettingsData.model_validate({'stop_reasons': old})
    assert [r.code for r in upgraded.stop_reasons] == ['ITEMS_NOT_READY', 'FAILED_ATTEMPT', 'CUSTOM_DOCK_BUSY'] and upgraded.stop_reasons_version == 2
    assert next(r for r in upgraded.stop_reasons if r.code == 'FAILED_ATTEMPT').responsibility == 'SHIPPER'
    # Driver lists read the same way.
    assert 'FAILED_ATTEMPT' in Policy(with_added({'stop_reasons': old})['stop_reasons']).rows
    # A current list that leaves them out has deleted them.
    current = SettingsData.model_validate(upgraded.model_dump(mode='json') | {'stop_reasons': old})
    assert [r.code for r in current.stop_reasons] == ['ITEMS_NOT_READY', 'CUSTOM_DOCK_BUSY']
    assert with_added({'stop_reasons_version': 2, 'stop_reasons': old})['stop_reasons'] == old
    # A full list is left as it is rather than made invalid.
    full = [{**CUSTOM, 'code': f'CUSTOM_R{i}', 'label': f'Reason {i}'} for i in range(59)]
    assert len(SettingsData.model_validate({'stop_reasons': full}).stop_reasons) == 59
