import json
import unittest
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from budget_guard import __version__, register
from budget_guard.config import DEFAULTS, load
from budget_guard.states import evaluate_snapshot
from budget_guard.status_tool import status_json
from budget_guard.usage import Usage


class SettingsTests(unittest.TestCase):
    def test_each_invalid_setting_warns_and_keeps_default(self):
        with self.assertLogs('budget_guard.config', 'WARNING'):
            config = load(dict.fromkeys(DEFAULTS, None).get)
        self.assertEqual(len(DEFAULTS), len(config.warnings))
        self.assertEqual(DEFAULTS, config.values)
        self.assertEqual({}, config['profiles'])
        self.assertEqual({}, config['advisor_reroute'])

    def test_invalid_entries_do_not_drop_valid_neighbours(self):
        settings = {'profiles': {'one': 'local', 'UPPER': 'local', 'two': 'not-a-runtime'},
                    'profile_models': {'one': ' Fable ', 'two': 'not a model'},
                    'providers': {'local': False}, 'window_lengths': {'special': 10, 'bad': True},
                    'advisor_reroute': {'claude': {'not canonical': 'x'}}, 'reserved_profiles': ['not canonical']}
        with self.assertLogs('budget_guard.config', 'WARNING'):
            config = load(settings.get)
        self.assertEqual({'one': 'local'}, config['profiles'])
        self.assertEqual({'one': ' Fable '}, config['profile_models'])
        self.assertEqual(10, config['window_lengths']['special'])
        self.assertEqual({'codex': 'openai-codex'}, config['providers'])

    def test_reject_bad_thresholds_and_unsafe_title_fields(self):
        for title in ('{window', '{runtime.__class__}', '{runtime:1000000}', '{runtime!r}'):
            settings = {'notice_title': title, 'thresholds': {'watch': 90, 'warn': 75, 'critical': 90, 'exhausted': 100}}
            with self.assertLogs('budget_guard.config', 'WARNING'):
                config = load(settings.get)
            self.assertEqual(DEFAULTS['thresholds'], config['thresholds'])
            self.assertEqual(DEFAULTS['notice_title'], config['notice_title'])
        self.assertEqual('Budget {state}', load({'notice_title': 'Budget {state}'}.get)['notice_title'])
        self.assertEqual({**DEFAULTS['thresholds'], 'watch': 55}, load(
            {'thresholds': {**DEFAULTS['thresholds'], 'watch': 55}}.get)['thresholds'])


class UsageEdges(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(UTC)
        self.config = load({'profiles': {'one': 'codex', 'two': 'claude'}}.get)

    def reading(self, snapshot, stale=False):
        return evaluate_snapshot('codex', 'openai-codex', snapshot, stale, self.config, self.now)

    def test_stale_or_unavailable_cannot_route(self):
        for stale in (True, False):
            reading = self.reading(NS(available=False, fetched_at=self.now), stale=stale)
            self.assertIs(reading.stale, stale)
            self.assertEqual('unknown', reading.state)

    def test_null_and_raw_scoped_variants(self):
        cases = (None, {}, {'model': {'display_name': 'Fable'}})
        for scope in cases:
            raw = {'limits': [None, {'kind': 'weekly_scoped', 'scope': scope}]}
            window = NS(label='Fable week', scope='model', used_percent=95, reset_at=None)
            reading = self.reading(NS(available=True, fetched_at=self.now, source='fixture', raw=raw, windows=[window]))
            self.assertEqual('unknown', reading.state)
            self.assertEqual('critical', reading.for_model('Fable').state)

    def test_forecast_only_raises_a_nonexhausted_window(self):
        self.config = load((self.config.values | {'forecast_mode': 'raise'}).get)
        for percent, state, forecast in ((50, 'watch', True), (100, 'exhausted', False)):
            w = NS(label='Weekly', scope='account', used_percent=percent,
                   reset_at=self.now + timedelta(seconds=302400))
            reading = self.reading(NS(available=True, fetched_at=self.now, source='fixture', raw=None, windows=[w]))
            self.assertEqual(state, reading.state)
            self.assertEqual(forecast, reading.windows[0].forecast_raised)

    def test_refresh_failure_and_missing_slug_report_unknown(self):
        core = Mock()
        core.cached_account_usage.return_value = None
        core.refresh_account_usage_async.side_effect = RuntimeError('hidden')
        usage = Usage(self.config, cache=lambda: core)
        with self.assertLogs('budget_guard.usage', 'WARNING') as logs:
            readings = usage.evaluate(self.now, tick=0)
        self.assertNotIn('hidden', str(logs.output))
        self.assertEqual('unknown', readings['codex'].state)
        self.assertEqual(('No usage provider configured.',), readings['claude'].warnings)

    def test_default_adapter_resolves_core_only_when_needed(self):
        core = Mock()
        core.cached_account_usage.return_value = None
        with patch.dict('sys.modules', {'agent': NS(account_usage_cache=core)}):
            self.assertEqual('unknown', Usage(self.config).evaluate(self.now)['codex'].state)
        core.cached_account_usage.assert_called_once_with('openai-codex')
        with patch.dict('sys.modules', {'agent': None}), self.assertLogs('budget_guard.usage', 'WARNING'):
            self.assertEqual('unknown', Usage(self.config).evaluate(self.now)['codex'].state)

    def test_status_failure_redacts_the_exception(self):
        usage = Mock(config=self.config)
        usage.evaluate.side_effect = RuntimeError('hidden')
        with self.assertLogs('budget_guard.status_tool', 'WARNING') as logs:
            status = json.loads(status_json(usage, self.now))
        self.assertFalse(status['ok'])
        self.assertNotIn('hidden', str(logs.output))

    def test_registered_boundaries_have_no_direct_network_or_credential_reads(self):
        ctx = Mock()
        ctx.get_config.side_effect = {'profiles': {'one': 'codex'}}.get
        core = Mock()
        core.cached_account_usage.return_value = None
        extensions = ('socket.socket', 'socket.create_connection', 'urllib.request.urlopen',
                      'http.client.HTTPConnection', 'builtins.open', 'io.open', 'os.open')
        with ExitStack() as stack:
            stack.enter_context(patch.dict('sys.modules', {'agent': NS(account_usage_cache=core)}))
            monitors = [stack.enter_context(patch(name, side_effect=AssertionError(name))) for name in extensions]
            register(ctx)
            status = ctx.register_tool.call_args.kwargs
            self.assertTrue(status['check_fn']())
            self.assertEqual('unknown', json.loads(status['handler']({}))['runtimes']['codex']['state'])
            hooks = dict(call.args for call in ctx.register_hook.call_args_list)
            self.assertEqual({'pre_tool_call', 'on_kanban_dispatch_tick'}, hooks.keys())
            self.assertEqual('modify', hooks['pre_tool_call'](tool_name='kanban_create', args={'assignee': 'one'})['action'])
            tick = hooks['on_kanban_dispatch_tick'].__self__
            board = Mock()
            tick.board_api = lambda name: nullcontext(board)
            hooks['on_kanban_dispatch_tick'](board='test')
            board.apply.assert_called_once()
            core.refresh_account_usage_async.assert_called_once_with(['openai-codex'])
            for monitor in monitors:
                monitor.assert_not_called()
        from pathlib import Path

        self.assertIn(f'version: {__version__}', Path('plugin.yaml').read_text(encoding='utf-8').splitlines())
