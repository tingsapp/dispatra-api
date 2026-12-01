"""Unit tests for comprehensive dispatcher chat diagnostics (no database required)."""
import json
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from app.assistant import diagnostics, search
from app.operations.schemas import Holiday, SettingsData, WorkDay

ORG = uuid4()
ACTOR = SimpleNamespace(organization_id=ORG, role='DISPATCHER', id=uuid4())


def make_config(dispatch_mode='AUTO', tz='America/Vancouver', start='06:00', end='19:00', closed_days=(), holidays=()):
    days = ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN']
    work_hours = [WorkDay(day=d, open=(d not in closed_days), start=start, end=end) for d in days]
    return SettingsData(dispatch_mode=dispatch_mode, time_zone=tz, work_hours=work_hours, holidays=list(holidays))


def make_order(number='DTO-8371', status='NEW', scheduled_at=None, created_at=None, updated_at=None, priced=True,
               review_reason=None, expired=False, archived_at=None, version=1, stops=None, items=None,
               standing_driver=None, route_id=None):
    now_dt = datetime(2026, 11, 30, 10, 55, tzinfo=timezone.utc)
    scheduled_at = scheduled_at or datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)
    created_at = created_at or (now_dt - timedelta(minutes=30))
    updated_at = updated_at or created_at
    expires = (now_dt - timedelta(hours=1)) if expired else (now_dt + timedelta(days=14))
    pricing = {'status': 'PRICED', 'expires_at': expires.isoformat()} if priced else {'status': 'NEEDS_ATTENTION', 'review_reason': review_reason or 'No matching rate card.'}
    stops = stops or [
        {'id': str(uuid4()), 'kind': 'PICKUP', 'window_start': scheduled_at.isoformat(), 'window_end': None, 'address': {'text': '1055 Canada Place', 'postal_code': 'V6C 0C3'}},
        {'id': str(uuid4()), 'kind': 'DROPOFF', 'window_start': None, 'window_end': (scheduled_at + timedelta(hours=5)).isoformat(), 'address': {'text': '4398 Hastings St', 'postal_code': 'V5C 2J9'}},
    ]
    items = items or [{'id': str(uuid4()), 'quantity': 1, 'weight_kg': 2.0, 'dangerous_goods': False}]
    booking = {'shipper': {'name': 'Pacific Office Supply'}}
    if standing_driver: booking['assigned_driver'] = {'id': str(uuid4()), 'name': standing_driver}
    return SimpleNamespace(
        id=uuid4(), number=number, status=status, version=version, source='DISPATCHER',
        scheduled_at=scheduled_at, created_at=created_at, updated_at=updated_at, archived_at=archived_at,
        route_id=route_id, pricing=pricing, booking=booking,
        facts={'stops': stops, 'items': items, 'load_size': 'SMALL_PARCEL'},
    )


def healthy_worker(at):
    return {'status': 'HEALTHY', 'last_run_at': at.isoformat(), 'last_run_dt': at, 'last_run_age_seconds': 5, 'recent_company_error': None}


def sample_candidate(name='Naqib'):
    return {
        'driver_id': str(uuid4()), 'driver_name': name, 'driver_number': 'D-1', 'vehicle_name': 'Van 1',
        'metrics': {'extra_minutes': 17.0, 'deadhead_km': 1.4, 'live_insertion': False},
        'facts': ['New route, about 17 min driving with the trip to pickup'],
    }


class OperatingHoursAndScheduleTests(unittest.TestCase):
    def test_dto_8371_closed_before_opening_hours_explains_exact_pause_and_resume(self):
        observed = datetime(2026, 11, 30, 10, 55, tzinfo=timezone.utc)  # 2:55 AM PST
        config = make_config(dispatch_mode='AUTO', tz='America/Vancouver', start='06:00', end='19:00')
        order = make_order(number='DTO-8371', scheduled_at=datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc))
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed - timedelta(seconds=10))), \
             patch.object(diagnostics, '_latest_decisions', return_value=(None, None)), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]), \
             patch.object(diagnostics, 'evaluate', return_value=([sample_candidate('Naqib')], [{'driver_name': 'Alext', 'reason': 'Driver must be On Duty before assignment.'}])):
            status = diagnostics.company_dispatch_status(None, ORG, observed, config)
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config, company_status=status)
        self.assertFalse(status['company_open'])
        self.assertIn('06:00–19:00', status['closed_reason'])
        self.assertIn('6:00 AM', status['next_open_at'])
        joined = ' '.join(report['unassigned_reasons'])
        self.assertIn('closed right now', joined)
        self.assertIn('6:00 AM', joined)
        self.assertEqual(report['candidates']['eligible'][0]['driver_name'], 'Naqib')
        self.assertIn('off duty', report['candidates']['excluded'][0]['reason'])

    def test_next_opening_skips_holidays_and_closed_weekdays(self):
        observed = datetime(2026, 12, 5, 4, 0, tzinfo=timezone.utc)  # Fri Dec 4, 8:00 PM PST
        config = make_config(closed_days=('SAT', 'SUN'), holidays=[Holiday(date=date(2026, 12, 7), name='Company Day')])
        opens = diagnostics.next_opening(config, observed)
        self.assertEqual((opens.year, opens.month, opens.day, opens.hour), (2026, 12, 8, 6))

    def test_future_day_order_explains_pickup_day_hold(self):
        observed = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)  # Mon 10:00 AM PST (open)
        config = make_config(dispatch_mode='AUTO')
        order = make_order(scheduled_at=datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc))
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed - timedelta(seconds=10))), \
             patch.object(diagnostics, '_latest_decisions', return_value=(None, None)), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]), \
             patch.object(diagnostics, 'evaluate', return_value=([sample_candidate()], [])):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        joined = ' '.join(report['unassigned_reasons'])
        self.assertIn('future day', joined)
        self.assertIn('wait until its pickup day', joined)

    def test_manual_mode_and_pricing_blocker_reported(self):
        observed = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        config = make_config(dispatch_mode='MANUAL')
        order = make_order(priced=False, review_reason='Missing zone match.')
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed)), \
             patch.object(diagnostics, '_latest_decisions', return_value=(None, None)), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        joined = ' '.join(report['unassigned_reasons'])
        self.assertIn('Missing zone match.', joined)
        self.assertIn('Manual', joined)


class DecisionWorkerAndProblemsTests(unittest.TestCase):
    def test_road_verified_refusal_and_retry_cooldown_explained(self):
        observed = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)  # Mon 10:00 AM PST (open)
        config = make_config(dispatch_mode='AUTO')
        order = make_order(version=2)
        decision = SimpleNamespace(
            mode='AUTO', status='NO_CANDIDATE', order_version=2, created_at=observed - timedelta(minutes=2),
            ranked_by='RULES', summary='', error_code=None, candidates=[], driver_id=None,
            excluded=[{'driver_name': 'Naqib', 'reason': 'No feasible stop order meets the booked time windows.'}],
        )
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed - timedelta(seconds=10))), \
             patch.object(diagnostics, '_latest_decisions', return_value=(decision, decision)), \
             patch.object(diagnostics, 'resource_changed', return_value=False), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]), \
             patch.object(diagnostics, 'evaluate', return_value=([sample_candidate('Naqib')], [])):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        joined = ' '.join(report['unassigned_reasons'])
        self.assertIn('road-verified routing', joined)
        self.assertIn('5-minute retry cooldown', joined)
        self.assertIn('Straight-line screening', joined)
        self.assertIsNotNone(report['retry_cooldown_until'])
        self.assertEqual(report['last_dispatch_decision']['status'], 'NO_CANDIDATE')

    def test_morning_awaiting_duty_hold_explained(self):
        observed = datetime(2026, 11, 30, 14, 15, tzinfo=timezone.utc)  # Mon 6:15 AM PST (open)
        config = make_config(dispatch_mode='AUTO')
        order = make_order(version=1)
        decision = SimpleNamespace(
            mode='AUTO', status='NO_CANDIDATE', order_version=1, created_at=observed - timedelta(minutes=6),
            ranked_by='RULES', summary='', error_code=None, candidates=[], driver_id=None,
            excluded=[{'driver_name': 'Expected driver', 'reason': diagnostics.AWAITING_DUTY_MARKER}],
        )
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed - timedelta(seconds=10))), \
             patch.object(diagnostics, '_latest_decisions', return_value=(decision, decision)), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]), \
             patch.object(diagnostics, 'evaluate', return_value=([], [{'driver_name': 'Naqib', 'reason': 'Driver must be On Duty before assignment.'}])):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        self.assertIn('Morning roster allocation is waiting for the scheduled driver to confirm On Duty', ' '.join(report['unassigned_reasons']))

    def test_stale_worker_and_queued_next_cycle_explained(self):
        observed = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        config = make_config(dispatch_mode='AUTO')
        order = make_order(updated_at=observed - timedelta(minutes=5))
        stale = {'status': 'STALE', 'last_run_at': (observed - timedelta(minutes=10)).isoformat(),
                 'last_run_dt': observed - timedelta(minutes=10), 'last_run_age_seconds': 600, 'recent_company_error': None}
        with patch.object(diagnostics, 'worker_health', return_value=stale), \
             patch.object(diagnostics, '_latest_decisions', return_value=(None, None)), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]), \
             patch.object(diagnostics, 'evaluate', return_value=([sample_candidate()], [])):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        self.assertIn('has not completed a cycle recently', ' '.join(report['unassigned_reasons']))
        fresh_order = make_order(updated_at=observed - timedelta(seconds=2))
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed - timedelta(seconds=20))), \
             patch.object(diagnostics, '_latest_decisions', return_value=(None, None)), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]), \
             patch.object(diagnostics, 'evaluate', return_value=([sample_candidate()], [])):
            report = diagnostics.diagnose_order(None, ACTOR, fresh_order, observed, config=config)
        self.assertIn('waiting for the next 30-second cycle', ' '.join(report['unassigned_reasons']))

    def test_in_progress_order_includes_route_status_problems_and_events(self):
        observed = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        config = make_config(dispatch_mode='AUTO')
        order = make_order(status='IN_PROGRESS', route_id=uuid4())
        route_info = {'status': 'IN_PROGRESS', 'locked': False, 'requires_acknowledgement': True, 'driver_name': 'Naqib', 'driver_gps_status': 'STALE'}
        problems = [{'source': 'order_watch', 'kind': 'traffic_risk', 'title': 'Arrival window at risk', 'description': 'Expected about 14 min late.'}]
        events = [{'event': 'Driver assigned', 'actor': 'agent', 'at': 'Mon Nov 30, 2026 9:00 AM PST'}]
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed)), \
             patch.object(diagnostics, '_route_status', return_value=route_info), \
             patch.object(diagnostics, '_order_problems', return_value=problems), \
             patch.object(diagnostics, '_recent_events', return_value=events):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        self.assertEqual(report['route_status']['requires_acknowledgement'], True)
        self.assertEqual(report['problems'][0]['kind'], 'traffic_risk')
        self.assertEqual(report['recent_events'][0]['event'], 'Driver assigned')

    def test_company_dispatch_status_contains_no_contact_pii(self):
        observed = datetime(2026, 11, 30, 10, 55, tzinfo=timezone.utc)
        config = make_config(dispatch_mode='AUTO')
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed)):
            payload = json.dumps(diagnostics.public_company_status(diagnostics.company_dispatch_status(None, ORG, observed, config)))
        self.assertNotIn('email', payload.lower())
        self.assertNotIn('phone', payload.lower())

    def test_dispatch_words_cover_diagnostic_questions(self):
        for phrase in ('why is order stuck?', 'what is the problem?', 'auto dispatch not working', 'any issues or delays?', 'company hours closed?'):
            self.assertIsNotNone(search.DISPATCH_WORDS.search(phrase), phrase)


class WorkspaceKnowledgeTests(unittest.TestCase):
    def test_company_settings_summary_exposes_weekly_hours_holidays_taxes_fuel_and_no_pii(self):
        from zoneinfo import ZoneInfo
        from app.assistant import knowledge
        observed = datetime(2026, 11, 30, 10, 55, tzinfo=timezone.utc)
        config = make_config(closed_days=('SUN',), holidays=[Holiday(date=date(2026, 12, 25), name='Christmas Day')])
        summary = knowledge.company_settings_summary(config, observed, ZoneInfo('America/Vancouver'))
        self.assertEqual(summary['weekly_work_hours']['Sunday'], 'Closed')
        self.assertEqual(summary['weekly_work_hours']['Monday'], '6:00 AM–7:00 PM')
        self.assertEqual(summary['upcoming_holidays'][0]['name'], 'Christmas Day')
        self.assertEqual(summary['tms_mode'], 'Built-in Dispatra TMS')
        self.assertIsNotNone(summary['fuel_surcharge_percent'])
        self.assertNotIn('email', json.dumps(summary).lower())
        self.assertNotIn('phone', json.dumps(summary).lower())

    def test_order_diagnosis_includes_cargo_pricing_and_stops_detail(self):
        observed = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        config = make_config(dispatch_mode='AUTO')
        order = make_order(number='DTO-9001')
        order.pricing = {
            'status': 'PRICED', 'currency': 'CAD', 'total': '45.50', 'method': 'ZONE',
            'expires_at': (observed + timedelta(days=5)).isoformat(),
            'context': {'card': {'name': 'Metro Zone'}, 'service': {'name': 'Same Day'}},
            'lines': [{'label': 'Base Zone', 'amount': '35.00'}, {'label': 'Fuel', 'amount': '10.50'}],
        }
        order.facts['internal_notes'] = 'Call receiver on arrival'
        with patch.object(diagnostics, 'worker_health', return_value=healthy_worker(observed)), \
             patch.object(diagnostics, '_latest_decisions', return_value=(None, None)), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]), \
             patch.object(diagnostics, 'evaluate', return_value=([sample_candidate()], [])):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        self.assertEqual(report['cargo']['pieces'], 1)
        self.assertEqual(report['cargo']['internal_notes'], 'Call receiver on arrival')
        self.assertEqual(report['pricing']['rate_card'], 'Metro Zone')
        self.assertEqual(len(report['pricing']['charge_lines']), 2)
        self.assertEqual(len(report['stops']), 2)
        self.assertEqual(report['stops'][0]['kind'], 'pickup')

    def test_entity_deep_diagnoses_for_driver_vehicle_and_shipper(self):
        from zoneinfo import ZoneInfo
        from app.assistant import knowledge
        zone = ZoneInfo('America/Vancouver')
        observed = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        drv = SimpleNamespace(
            id=uuid4(), name='Naqib', number='D-1', active=True, service_city='Vancouver',
            vehicle_id=None, last_seen_at=observed - timedelta(seconds=30), location_permission='GRANTED',
            data={'crew_size': 2, 'qualifications': ['DG'], 'load_sizes': ['LTL', 'SMALL_PARCEL'], 'maximum_work_minutes': 600},
        )
        d_info = knowledge.diagnose_driver(None, ORG, drv, observed, zone)
        self.assertEqual(d_info['crew_size'], 2)
        self.assertEqual(d_info['qualifications'], ['DG'])
        self.assertEqual(d_info['app_connectivity'], 'CONNECTED')

        veh = SimpleNamespace(
            id=uuid4(), number='V-1', plate='ABC123', province='BC', type_id=None, active=True,
            data={'name': 'Sprinter 1', 'unit_number': 'U1', 'availability': 'AVAILABLE',
                  'payload_kg': 1200, 'volume_m3': 10, 'length_cm': 300, 'width_cm': 170, 'height_cm': 180,
                  'pallets': 3, 'maximum_stops': 20, 'equipment': ['liftgate'], 'parking_address': {'text': 'Vancouver, BC'}},
        )
        v_info = knowledge.diagnose_vehicle(None, ORG, veh, zone)
        self.assertEqual(v_info['equipment'], ['liftgate'])
        self.assertEqual(v_info['payload_kg'], 1200)

        ship = SimpleNamespace(
            id=uuid4(), name='Pacific Office Supply', company_name='Pacific Office Supply Ltd', number='S-1',
            status='ACTIVE', kind='BUSINESS', email_updates=True, assigned_driver_id=None, rate_card_id=None,
            discount={'kind': 'PERCENT', 'value': '10'}, warehouse={'text': '1055 Canada Place'}, instructions='Back dock only',
        )
        s_info = knowledge.diagnose_shipper(None, ORG, ship, zone)
        self.assertEqual(s_info['discount'], {'kind': 'PERCENT', 'value': '10'})
        self.assertEqual(s_info['instructions'], 'Back dock only')


class AssignmentDecisionTests(unittest.TestCase):
    def test_assigned_order_explains_the_recorded_morning_zone_ranking(self):
        observed = datetime(2026, 11, 30, 15, 31, tzinfo=timezone.utc)  # 7:31 AM PST
        config = make_config(dispatch_mode='AUTO')
        order = make_order(status='ASSIGNED', version=8)
        maya, naqib = uuid4(), uuid4()
        record = lambda identity, name, score, extra, km, zone: {'driver_id': str(identity), 'driver_name': name, 'vehicle_name': 'Van',
            'score': score, 'reason': '', 'facts': ['Start estimated from parking address, not live GPS'],
            'metrics': {'home_zone_match': zone, 'extra_minutes': extra, 'deadhead_km': km, 'position': 'PARKING', 'route_orders': 0}}
        decision = SimpleNamespace(mode='AUTO', status='ASSIGNED', order_version=8, created_at=observed - timedelta(minutes=91),
            ranked_by='AI', summary='Only home-zone candidate.', error_code=None, driver_id=maya, excluded=[],
            candidates=[record(maya, 'Maya', 49.98, 47.9, 10.7, True), record(naqib, 'Naqib', 24.12, 22.8, 1.4, False)])
        with patch.object(diagnostics, '_assigning_decision', return_value=decision), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]):
            report = diagnostics.diagnose_order(None, ACTOR, order, observed, config=config)
        view = report['assignment_decision']
        self.assertEqual(view['chosen_driver'], 'Maya')
        self.assertIn('first drop-off', view['zone_basis'])  # saved before the pickup rule
        first, second = view['ranking']
        self.assertEqual((first['rank'], first['chosen'], first['morning_zone']), (1, True, 'parks in the morning zone'))
        self.assertEqual((second['driver_name'], second['morning_zone'], second['score'], second['distance_to_pickup_km'], second['start_position']),
            ('Naqib', 'parks outside the morning zone', 24.12, 1.4, 'vehicle parking address'))
        decision.created_at = diagnostics.PICKUP_ZONE_SINCE
        with patch.object(diagnostics, '_assigning_decision', return_value=decision), \
             patch.object(diagnostics, '_order_problems', return_value=[]), \
             patch.object(diagnostics, '_recent_events', return_value=[]):
            later = diagnostics.diagnose_order(None, ACTOR, order, observed + timedelta(days=1), config=config)
        self.assertEqual(later['assignment_decision']['zone_basis'], "the Order's first pickup")


class NamedOrderTests(unittest.TestCase):
    def test_order_number_typed_in_any_case_targets_that_order(self):
        from app.assistant import search
        identity = uuid4()
        class Rows:
            def __init__(self, rows): self.rows, self.calls = rows, 0
            def scalars(self, query): self.calls += 1; return iter(self.rows)
        self.assertEqual(search._named_order(Rows([identity]), ORG, 'why maya? who assigned order dto-8371'), identity)
        self.assertIsNone(search._named_order(Rows([identity, uuid4()]), ORG, 'DTO-8371 or DTO-8372'))
        self.assertIsNone(search._named_order(Rows([]), ORG, 'DTO-9999'))
        untouched = Rows([identity])
        self.assertIsNone(search._named_order(untouched, ORG, 'why Maya and not Naqib?'))
        self.assertEqual(untouched.calls, 0)


if __name__ == '__main__': unittest.main()

