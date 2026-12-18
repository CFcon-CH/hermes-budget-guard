import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from budget_guard.config import load
from budget_guard.states import Reading, Window


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = load(dict(profiles={'builder-a': 'codex', 'builder-b': 'claude', 'local-a': 'local',
                                          'hub': 'codex', 'reviewer': 'codex', 'advisor-a': 'claude'},
                                profile_models={'advisor-a': 'fable'}, hub_profile='hub', reserved_profiles=['reviewer'],
                                fallback={'codex': ['builder-b', 'local-a'], 'claude': ['local-a']},
                                advisor_reroute={'claude': {'advisor-a': 'local-a'}}).get)
        self.readings = {'codex': Reading('critical'), 'claude': Reading('warn'), 'local': Reading('ok')}

    def test_ordered_fallback_and_protected_profiles(self):
        from budget_guard.routing import choose_target

        self.assertEqual('builder-b', choose_target('builder-a', self.readings, self.config).target)
        self.readings['claude'] = Reading('exhausted')
        self.assertEqual('local-a', choose_target('builder-a', self.readings, self.config).target)
        for source in ('hub', 'reviewer', 'external', 'local-a'):
            self.assertIsNone(choose_target(source, self.readings, self.config).target)
        self.assertIsNone(choose_target('builder-a', self.readings, self.config, {'local-a'}).target)

    def test_create_only_changes_assignee_and_body(self):
        from budget_guard.hooks import Guard

        usage = Mock()
        usage.evaluate.return_value = self.readings
        hook = Guard(self.config, usage).pre_tool_call
        args = dict(assignee='  BUILDER-A ', body='Original', model='caller-model', provider='caller-provider')
        result = hook(tool_name='kanban_create', args=args)
        self.assertEqual('modify', result['action'])
        self.assertEqual({'body', 'assignee'}, set(result['args']))
        self.assertEqual('builder-b', result['args']['assignee'])
        self.assertTrue(result['args']['body'].startswith('Original\n\n[budget-guard]'))
        self.assertEqual('caller-model', args['model'])
        for name in ('kanban_request_review', 'unrelated'):
            self.assertIsNone(hook(tool_name=name, args=args))
        self.readings['codex'] = Reading('unknown')
        self.assertEqual({'body'}, set(hook(tool_name='kanban_create', args=args)['args']))

    def test_model_budget_rewrites_only_matching_advisor(self):
        from budget_guard.routing import choose_target, rewrite_advisors

        window = Window('Fable week', 'model', 97, datetime.now(UTC), 'critical', False, 'fable')
        self.readings['claude'] = Reading('warn', windows=(window,))
        self.assertEqual('local-a', choose_target('advisor-a', self.readings, self.config).target)
        self.assertIsNone(choose_target('builder-b', self.readings, self.config).target)
        source = [{'option': 'advisor-a', 'goal': 'example'}, {}, {'option': 'different'}]
        selected = rewrite_advisors(source, self.readings, self.config)
        self.assertEqual([{'option': 'local-a', 'goal': 'example'}, {}, {'option': 'different'}], selected)
        self.assertEqual('advisor-a', source[0]['option'])

    def test_hook_delegation_preserves_non_matching_or_invalid_input(self):
        from budget_guard.hooks import Guard

        usage = Mock()
        usage.evaluate.return_value = self.readings | {'claude': Reading('exhausted')}
        hook = Guard(self.config, usage).pre_tool_call
        for args in ({}, {'tasks': 'bad'}, {'tasks': [{'option': 'other'}, None, {'option': {}}]}):
            self.assertIsNone(hook(tool_name='delegate_task', args=args))
        tasks = [{'option': 'advisor-a', 'context': 'fixture'}, {'goal': 'Untouched'}]
        self.assertEqual({'action': 'modify', 'args': {'tasks': [
            {'option': 'local-a', 'context': 'fixture'}, {'goal': 'Untouched'}]}},
            hook(tool_name='delegate_task', args={'tasks': tasks}))

    def test_hook_board_exclusion_invalid_create_and_exception(self):
        from budget_guard.hooks import Guard

        config = load((self.config.values | {'enabled_boards': ['included']}).get)
        usage = Mock()
        usage.evaluate.return_value = self.readings
        guard = Guard(config, usage, resolve=lambda board: board or 'included')
        hook = guard.pre_tool_call
        self.assertIsNone(hook(tool_name='kanban_create', args={'board': 'elsewhere', 'assignee': 'builder-a'}))
        guard.tick(board='elsewhere')
        usage.evaluate.assert_not_called()
        for args in ({}, {'assignee': 'hub'}, {'assignee': 'builder-a', 'body': []}):
            self.assertIsNone(hook(tool_name='kanban_create', args=args))
        usage.evaluate.side_effect = RuntimeError('hidden')
        with self.assertLogs('budget_guard.hooks', 'WARNING') as logs:
            self.assertIsNone(hook(tool_name='kanban_create', args={'assignee': 'builder-a'}))
        self.assertNotIn('hidden', str(logs.output))

    def test_window_note_includes_window_and_reset(self):
        from budget_guard.routing import describe_window

        reset = datetime.now(UTC) + timedelta(hours=1)
        for stamp in (None, reset):
            reading = Reading('critical', windows=(Window('Weekly', 'account', 93, stamp, 'critical', False),))
            left, label, shown_reset = describe_window(reading)
            self.assertEqual(('7', 'weekly'), (left, label))
            self.assertEqual(stamp is None, shown_reset == 'unknown')

    def test_configured_review_patterns_and_invalid_regex_fallback(self):
        from budget_guard.hooks import Guard

        usage = Mock(evaluate=Mock(return_value=self.readings))
        config = load((self.config.values | {'review_patterns': [r'^QA verdict\b']}).get)
        hook = Guard(config, usage).pre_tool_call
        args = {'title': 'qa VERDICT', 'assignee': 'builder-a'}
        self.assertEqual({'body': '[budget-guard] review work, not rerouted'},
                         hook(tool_name='kanban_create', args=args)['args'])
        with self.assertLogs('budget_guard.config'):
            config = load((self.config.values | {'review_patterns': ['[']}).get)
        self.assertIn('review_patterns', config.warnings[0])
        args['title'] = 'ZWEITMEINUNG: Fix'
        self.assertNotIn('assignee', Guard(config, usage).pre_tool_call(tool_name='kanban_create', args=args)['args'])

    def test_review_create_leaves_out_of_scope_bodies_unchanged(self):
        from budget_guard.hooks import Guard

        window = Window('Weekly', 'account', 89, datetime.now(UTC), 'critical', True, projected_full=True)
        for reason, config, assignee, reading in (
            ('default config', load({}.get), 'builder-a', self.readings['codex']),
            ('protected hub', self.config, '  HUB  ', self.readings['codex']),
            ('reserved reviewer', self.config, 'reviewer', self.readings['codex']),
            ('unmapped', self.config, 'external', self.readings['codex']),
            ('healthy', self.config, 'builder-a', Reading('ok')),
            ('unknown', self.config, 'builder-a', Reading('unknown')),
            ('forecast only', self.config, 'builder-a', Reading('critical', windows=(window,))),
        ):
            with self.subTest(reason=reason):
                usage = Mock(evaluate=Mock(return_value=self.readings | {'codex': reading}))
                hook = Guard(config, usage).pre_tool_call
                args = {'title': 'Review: PR 12', 'body': 'Original', 'assignee': assignee}
                self.assertIsNone(hook(tool_name='kanban_create', args=args))

    def test_forecast_cannot_trigger_advisor_routing_or_disqualify_a_healthy_target(self):
        from budget_guard.routing import choose_target, rewrite_advisors

        tasks = [{'option': 'advisor-a'}]
        window = Window('Fable week', 'model', 89.99, None, 'critical', True, 'fable')
        account = Window('Weekly', 'account', 89.99, None, 'critical', True)
        readings = self.readings | {'claude': Reading('critical', windows=(window, account))}
        config = load((self.config.values | {'forecast_mode': 'raise'}).get)
        self.assertEqual(tasks, rewrite_advisors(tasks, readings, config))
        self.assertEqual('builder-b', choose_target('builder-a', readings, config).target)
