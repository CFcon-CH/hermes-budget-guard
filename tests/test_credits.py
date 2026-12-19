import json
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

from budget_guard.config import load
from budget_guard.notify import notice_reading, notice_text
from budget_guard.routing import choose_target
from budget_guard.states import evaluate_snapshot
from budget_guard.status_tool import status_json
from budget_guard.usage import Usage

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CREDITS = {'has_credits': True, 'unlimited': False, 'overage_limit_reached': False,
           'balance': '5000.000000000001', 'approx_local_messages': [11, 23],
           'approx_cloud_messages': [3, 7]}


def settings(mode='use', **values):
    return load(({'profiles': {'builder-a': 'codex', 'builder-b': 'claude', 'local-a': 'local'},
                  'providers': {'claude': 'fixture-claude'}, 'credits_mode': {'codex': mode}} | values).get)


def snapshot(raw, percent=100):
    return SimpleNamespace(raw=raw, source='fixture', available=True, fetched_at=NOW,
                           windows=[SimpleNamespace(label='Weekly', scope='account', used_percent=percent,
                                                    reset_at=None)])


class CreditTests(unittest.TestCase):
    def reading(self, runtime, raw, **kwargs):
        config = kwargs.get('config', settings())
        return evaluate_snapshot(runtime, config['providers'].get(runtime), snapshot(raw, kwargs.get('percent', 100)),
                                 kwargs.get('stale', False), config, NOW)

    def test_codex_credit_fields_are_allowlisted_and_numeric_balance_is_supported(self):
        for value, expected in [('5000.000000000001', '5000.000000000001'), (5100.25, '5100.25')]:
            with self.subTest(value=value):
                reading = self.reading('codex', {'credits': CREDITS | {'balance': value, 'private': 'secret'}})
                self.assertEqual(CREDITS | {'balance': expected}, reading.credits)

    def test_missing_or_invalid_codex_credits_warn_and_never_authorize(self):
        cases = [None, {}, {'credits': {}}, {'credits': []}]
        for change in ({'balance': 'bad'}, {'balance': True}, {'balance': 'NaN'}, {'balance': float('inf')},
                       {'balance': -1}, {'balance': None}, {'has_credits': 1}, {'approx_cloud_messages': [1, True]},
                       {'approx_local_messages': [1]}, {'approx_local_messages': '12'}):
            cases.append({'credits': CREDITS | change})
        for raw in cases:
            with self.subTest(raw=raw):
                reading = self.reading('codex', raw)
                self.assertIsNone(reading.credits)
                self.assertIn('Codex credits missing or invalid.', reading.warnings)
                self.assertEqual('no available fallback; assignment unchanged',
                                 choose_target('builder-a', {'codex': reading}, settings()).warning)

    def test_claude_credit_details_are_display_only_and_separate_from_codex(self):
        config = settings(credits_mode={'codex': 'use', 'claude': 'use'})
        raw = {'extra_usage': {'is_enabled': True, 'used_credits': 4, 'monthly_limit': '8000', 'currency': 'EUR',
                               'disabled_reason': 'private'},
               'spend': {'used': {'amount_minor': 123, 'currency': 'EUR'},
                         'limit': {'amount_minor': '900', 'currency': 'EUR', 'exponent': 3}}}
        snapshots = {'openai-codex': snapshot({'credits': CREDITS}), 'fixture-claude': snapshot(raw)}
        core = Mock(cached_account_usage=snapshots.get, snapshot_is_stale=lambda _: False)
        usage = Usage(config, cache=lambda: core)
        result = json.loads(status_json(usage, NOW))['runtimes']
        self.assertEqual('on_credits', result['codex']['state'])
        self.assertEqual('on_credits', result['codex']['profiles']['builder-a'])
        self.assertEqual('exhausted', result['claude']['state'])
        self.assertEqual(CREDITS, result['codex']['credits'])
        self.assertEqual({'is_enabled': True, 'used_credits': '4', 'monthly_limit': '8000', 'currency': 'EUR'},
                         result['claude']['credits']['extra_usage'])
        self.assertEqual({'amount_minor': '123', 'currency': 'EUR', 'exponent': 2},
                         result['claude']['credits']['spend']['used'])
        self.assertNotIn('private', json.dumps(result))
        for runtime, reading in usage.evaluate(NOW).items():
            if runtime == 'local':
                continue
            title, body = notice_text(runtime, notice_reading(runtime, reading, config), config)
            self.assertIn(result[runtime]['state'], title)
            self.assertIn(f'{runtime} credits:', body)
            self.assertIn('5000.000000000001' if runtime == 'codex' else '8000', body)
            self.assertNotIn('private', body)

    def test_runtime_status_excludes_model_exhaustion_but_keeps_all_windows(self):
        mixed = snapshot({'credits': CREDITS}, percent=40)
        mixed.windows.append(SimpleNamespace(label='Fixture week', scope='model', used_percent=100, reset_at=None))
        core = Mock(cached_account_usage=lambda _: mixed, snapshot_is_stale=lambda _: False)
        for bindings, builder_state in (({}, 'ok'), ({'builder-b': 'fixture'}, 'on_credits')):
            with self.subTest(bindings=bindings):
                config = settings(profiles={'builder-a': 'codex', 'builder-b': 'codex'}, profile_models=bindings)
                status = json.loads(status_json(Usage(config, cache=lambda: core), NOW))['runtimes']['codex']
                self.assertEqual('ok', status['state'])
                self.assertEqual({'builder-a': 'ok', 'builder-b': builder_state}, status['profiles'])
                self.assertEqual([('account', 40, 'ok'), ('model', 100, 'exhausted')],
                                 [(w['scope'], w['used_percent'], w['state']) for w in status['windows']])

    def test_claude_absent_or_invalid_data_warns_without_repeating_provider_text(self):
        for raw in (None, {}, {'extra_usage': []}, {'extra_usage': {'is_enabled': 1}},
                    {'extra_usage': {'is_enabled': True, 'currency': 'private account'}},
                    {'spend': {}}, {'spend': {'used': {'amount_minor': 1, 'exponent': 7}}},
                    {'spend': {'used': {'amount_minor': 1, 'exponent': True}}}):
            with self.subTest(raw=raw):
                reading = self.reading('claude', raw)
                self.assertIsNone(reading.credits)
                self.assertIn('Claude credit data missing or invalid.', reading.warnings)
        reading = self.reading('claude', {'extra_usage': {'is_enabled': False}})
        self.assertEqual({'extra_usage': {'is_enabled': False}}, reading.credits)
        reading = self.reading('claude', {'spend': {'used': {'amount_minor': 0}}})
        self.assertEqual({'spend': {'used': {'amount_minor': '0', 'exponent': 2}}}, reading.credits)

    def test_local_notice_has_no_credit_section(self):
        from budget_guard.states import Reading

        _, body = notice_text('local', Reading('ok'), settings())
        self.assertNotIn('credits:', body)

    def test_use_only_on_measured_exhaustion_and_strictly_above_reserve(self):
        config = settings(fallback={'codex': ['local-a']})
        cases = [(CREDITS, 100, None), (CREDITS, 99, 'local-a'),
                 (CREDITS | {'balance': '5000.00'}, 100, 'local-a'),
                 (CREDITS | {'balance': '4999.99999'}, 100, 'local-a'),
                 (CREDITS | {'balance': None, 'unlimited': True}, 100, None),
                 (CREDITS | {'overage_limit_reached': True, 'unlimited': True}, 100, 'local-a'),
                 (CREDITS | {'has_credits': False, 'balance': None}, 100, 'local-a')]
        for credits, percent, expected in cases:
            with self.subTest(credits=credits, percent=percent):
                reading = self.reading('codex', {'credits': credits}, config=config, percent=percent)
                self.assertEqual(expected, choose_target('builder-a', {'codex': reading}, config).target)
        reading = self.reading('codex', {'credits': CREDITS}, stale=True)
        self.assertIsNone(reading.credits)
        self.assertEqual('unknown', reading.state)

    def test_configured_exhausted_threshold_does_not_spend_credits_early(self):
        config = settings(thresholds={'watch': 60, 'warn': 75, 'critical': 90, 'exhausted': 95},
                          fallback={'codex': ['local-a']})
        reading = self.reading('codex', {'credits': CREDITS}, config=config, percent=95)
        self.assertEqual('local-a', choose_target('builder-a', {'codex': reading}, config).target)

    def test_reserve_prefers_healthy_target_then_keeps_source_on_credits(self):
        config = settings('reserve', fallback={'codex': ['local-a']})
        readings = {'codex': self.reading('codex', {'credits': CREDITS}),
                    'claude': self.reading('claude', None)}
        self.assertEqual('local-a', choose_target('builder-a', readings, config).target)
        decision = choose_target('builder-a', readings, config, ('local-a',))
        self.assertIsNone(decision.target)
        self.assertIsNone(decision.warning)

    def test_reserved_credit_target_is_last_and_never_mode_is_display_only(self):
        readings = {runtime: self.reading(runtime, raw) for runtime, raw in
                    [('codex', {'credits': CREDITS}), ('claude', None)]}
        for mode, expected in [('reserve', 'local-a'), ('use', 'builder-a'), ('never', 'local-a')]:
            with self.subTest(mode=mode):
                config = settings(mode, fallback={'claude': ['builder-a', 'local-a']})
                self.assertEqual(expected, choose_target('builder-b', readings, config).target)
                expected_without_local = None if mode == 'never' else 'builder-a'
                self.assertEqual(expected_without_local,
                                 choose_target('builder-b', readings, config, ('local-a',)).target)
        self.assertEqual('local-a', choose_target('builder-a', readings,
                                                 settings('never', fallback={'codex': ['local-a']})).target)

    def test_credit_setting_defaults_invalid_values_and_per_runtime_modes(self):
        with self.assertLogs('budget_guard.config', 'WARNING'):
            config = settings(credits_reserve=-1, credits_mode={'codex': 'maybe', 'claude': 'reserve'})
        self.assertEqual({'codex': 'never', 'claude': 'reserve', 'local': 'never'}, config['credits_mode'])
        self.assertEqual(5000, config['credits_reserve'])
        core = Mock(cached_account_usage=lambda _: None)
        status = status_json(Usage(config, cache=lambda: core), NOW)
        for key in ('credits_mode', 'credits_reserve'):
            self.assertIn(f'Invalid budget guard setting: {key}', status)
        self.assertEqual(12.5, settings(credits_reserve=12.5)['credits_reserve'])
