"""Chat assignment preparation without a database: resolution, plain-language refusals and the checked proposal."""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from app.models import now
from app.assistant import actions, service, provider
from app.assistant.schemas import SearchPlan, AssistantReply

ORG = uuid4()
ACTOR = SimpleNamespace(organization_id=ORG, role='DISPATCHER', id=uuid4())


def plan(order='1042', driver='Alex'):
    return SearchPlan(include_records=False, query='', kinds=[], order_statuses=[], action='ASSIGN', order_number=order, driver=driver,
        entity='NONE', operation='NONE', target='', request='')


def order(status='NEW', route_id=None, priced=True):
    return SimpleNamespace(id=uuid4(), number='ORD-1042', status=status, version=3, route_id=route_id, booking={'shipper': {'name': 'Acme'}},
        pricing={'status': 'PRICED' if priced else 'REVIEW', 'expires_at': (now() + timedelta(hours=1)).isoformat()})


def driver(name='Alex Chen'):
    return SimpleNamespace(id=uuid4(), name=name, number='D-1', vehicle_id=uuid4())


class PrepareTests(unittest.TestCase):
    def run_prepare(self, orders, drivers, route=None, current=None, candidates=(), excluded=()):
        with patch.object(actions, 'matches', side_effect=[orders, drivers]), \
             patch.object(actions, 'driver_on', return_value=(route, current)), \
             patch.object(actions, 'movable', return_value=None), \
             patch('app.dispatch.candidates.evaluate', return_value=(list(candidates), list(excluded))) as evaluate, \
             patch.object(actions, 'record', return_value=SimpleNamespace(data={'name': 'Truck 12'}, number='T-12', plate='ABC123')):
            return actions.prepare(None, ACTOR, plan()), evaluate

    def test_missing_terms_ask_a_plain_question(self):
        from unittest.mock import Mock
        db = Mock(); db.scalars.return_value.all.return_value = ['ORD-1', 'ORD-2']
        self.assertIn('order number', actions.prepare(db, ACTOR, plan(order=''))['message'])
        self.assertIn('driver’s name', actions.prepare(None, ACTOR, plan(driver=' '))['message'])

    def test_that_order_means_the_only_unassigned_order(self):
        from unittest.mock import Mock
        db = Mock(); db.scalars.return_value.all.return_value = ['ORD-1042']
        with patch.object(actions, 'matches', return_value=[]) as found:
            actions.prepare(db, ACTOR, plan(order=''))
        self.assertEqual(found.call_args.args[4], 'ORD-1042')

    def test_ambiguous_driver_lists_names_and_proposes_nothing(self):
        result, _ = self.run_prepare([order()], [driver('Alex Chen'), driver('Alex Park')])
        self.assertIn('Alex Chen or Alex Park', result['message'])
        self.assertIsNone(result['action'])
        self.assertEqual([ref.kind for ref in result['references']], ['DRIVER', 'DRIVER'])

    def test_unavailable_driver_reason_is_plain_language(self):
        result, evaluate = self.run_prepare([order()], [driver()], excluded=[{'reason': 'Driver must be On Duty before assignment.'}])
        self.assertIn('Alex Chen is off duty', result['message'])
        self.assertIsNone(result['action'])
        self.assertEqual(evaluate.call_args.kwargs['road'], False)

    def test_feasible_assignment_returns_a_proposal_only(self):
        target = order(); person = driver()
        result, evaluate = self.run_prepare([target], [person], candidates=[{'vehicle_id': str(uuid4())}])
        action = result['action']
        self.assertEqual((action.order_id, action.order_version, action.driver_id), (target.id, 3, person.id))
        self.assertEqual(action.vehicle_name, 'Truck 12 (ABC123)')
        self.assertIn('Confirm below', result['message'])
        self.assertEqual(evaluate.call_args.kwargs['driver_id'], person.id)

    def test_unpriced_or_started_orders_are_refused_before_planning(self):
        result, evaluate = self.run_prepare([order(priced=False)], [driver()])
        self.assertIn('price reviewed', result['message']); evaluate.assert_not_called()
        result, evaluate = self.run_prepare([order('IN_PROGRESS', uuid4())], [driver()], current=driver('Sam Lee'))
        self.assertIn('on the road with Sam Lee', result['message']); evaluate.assert_not_called()

    def test_same_driver_needs_no_change(self):
        person = driver()
        result, _ = self.run_prepare([order('ASSIGNED', uuid4())], [person], route=SimpleNamespace(), current=person)
        self.assertIn('already assigned to Alex Chen', result['message'])
        self.assertIsNone(result['action'])

    def test_chat_routes_assignment_requests_to_prepare_without_answer_call(self):
        calls = []
        def generate(schema, *_):
            calls.append(schema)
            return plan()
        prepared = {'message': 'Which one?', 'references': [], 'action': None}
        with patch.object(provider, 'generate', side_effect=generate), patch.object(actions, 'prepare', return_value=prepared), \
             patch('app.assistant.service.monitor_run') as run:
            run.return_value.__enter__.return_value = SimpleNamespace(step=lambda *a, **k: None)
            question = SimpleNamespace(kind='CHAT', history=[], message='assign 1042 to Alex')
            result = service.ask(None, ACTOR, question)
        self.assertIsInstance(result, AssistantReply)
        self.assertEqual((result.message, calls), ('Which one?', [SearchPlan]))

    def test_best_driver_assignment_picks_top_eligible_candidate(self):
        target = order(); best_person = driver('Ali Khan'); vehicle_id = uuid4()
        with patch.object(actions, 'matches', return_value=[target]), \
             patch.object(actions, 'driver_on', return_value=(None, None)), \
             patch('app.dispatch.candidates.evaluate', return_value=([{'driver_id': str(best_person.id), 'vehicle_id': str(vehicle_id)}], [])), \
             patch.object(actions, 'record', side_effect=[best_person, SimpleNamespace(data={'name': 'Van 3'}, number='V-3', plate='VAN3')]):
            result = actions.prepare(None, ACTOR, plan(order='#1042', driver='best'))
        action = result['action']
        self.assertEqual((action.order_id, action.driver_id, action.driver_name), (target.id, best_person.id, 'Ali Khan'))
        self.assertIn('best match', result['message'])
        self.assertIn('Confirm below', result['message'])

    def test_unavailable_driver_suggests_eligible_alternative_when_available(self):
        from unittest.mock import Mock
        target = order(); alex = driver('Alex Chen'); ali = driver('Ali Khan')
        db = Mock(); db.scalar.return_value = ali
        with patch.object(actions, 'matches', side_effect=[[target], [alex]]), \
             patch.object(actions, 'driver_on', return_value=(None, None)), \
             patch('app.dispatch.candidates.evaluate', side_effect=[
                 ([], [{'reason': 'Driver must be On Duty before assignment.'}]),
                 ([{'driver_id': str(ali.id), 'driver_name': 'Ali Khan', 'vehicle_name': 'Van 3'}], []),
             ]):
            result = actions.prepare(db, ACTOR, plan(order='1042', driver='Alex'))
        self.assertIsNone(result['action'])
        self.assertIn('Alex Chen is off duty', result['message'])
        self.assertIn('Ali Khan (Van 3) can take it instead', result['message'])
        self.assertEqual([ref.label for ref in result['references']], ['ORD-1042', 'Alex Chen', 'Ali Khan'])

    def test_expired_dropoff_window_is_explained_explicitly(self):
        from zoneinfo import ZoneInfo
        from app.assistant.search import stop_window_problem
        observed = now()
        bad_order = SimpleNamespace(scheduled_at=observed + timedelta(hours=1),
            facts={'stops': [{'kind': 'DROPOFF', 'window_end': (observed - timedelta(days=2)).isoformat()}]})
        problem = stop_window_problem(bad_order, ZoneInfo('America/Vancouver'), observed)
        self.assertIn('Drop-off deadline', problem)
        self.assertIn('earlier than the scheduled pickup', problem)

    def test_passed_deadline_is_dispatched_late_and_explained(self):
        from zoneinfo import ZoneInfo
        from app.dispatch.candidates import blocker
        from app.assistant.search import stop_window_problem
        observed = now()
        order = SimpleNamespace(status='NEW', number='DTO-8371', scheduled_at=observed - timedelta(hours=9),
            pricing={'status': 'PRICED', 'expires_at': (observed + timedelta(days=7)).isoformat()},
            facts={'stops': [{'kind': 'PICKUP', 'window_end': None}, {'kind': 'DROPOFF', 'window_end': (observed - timedelta(hours=4)).isoformat()}]})
        # A passed deadline no longer blocks: assigning late beats leaving the order waiting.
        self.assertIsNone(blocker(order, ZoneInfo('America/Vancouver')))
        reason = stop_window_problem(order, ZoneInfo('America/Vancouver'), observed)
        self.assertIn('Drop-off deadline', reason)
        self.assertIn('will arrive late', reason)
        self.assertRegex(reason, r'\d:\d\d [AP]M [A-Z]{3,4}\)')
        order.facts['stops'][1]['window_end'] = (observed + timedelta(hours=1)).isoformat()
        self.assertIsNone(stop_window_problem(order, ZoneInfo('America/Vancouver'), observed))


class MovableTests(unittest.TestCase):
    def test_locked_routes_cannot_move_and_shared_routes_can(self):
        from unittest.mock import Mock
        db = Mock()
        self.assertIn('locked', actions.movable(db, ORG, order(), SimpleNamespace(status='PLANNED', locked=True)))
        # Moving takes only this order off the route, so other orders on it do not block the move.
        db.scalars.return_value.all.return_value = ['ORD-7']
        self.assertIsNone(actions.movable(db, ORG, order(), SimpleNamespace(status='PLANNED', locked=False, id=uuid4())))


if __name__ == '__main__': unittest.main()
