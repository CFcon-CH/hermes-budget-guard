import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock


class CoreTests(unittest.TestCase):
    def test_status_with_scoped_model_and_no_sensitive_fields(self):
        from budget_guard.config import load
        from budget_guard.status_tool import status_json
        from budget_guard.usage import Usage

        now = datetime.now(UTC)
        settings = dict(profiles={'builder-a': 'claude', 'builder-b': 'claude', 'local-a': 'local'},
                        providers={'claude': 'example-provider'}, profile_models={'builder-b': 'fable'})
        config = load(settings.get)
        snapshot = NS(available=True, fetched_at=now, source='claude_code_get_usage',
                      raw={'limits': [{'kind': 'weekly_scoped', 'scope': {'model': 'Fable'}}]},
                      identity='private', windows=[NS(label='Current week', used_percent=59.99,
                                                     scope='account', reset_at=None),
                                                   NS(label='Fable week', used_percent=95,
                                                      scope='account', reset_at=None)])
        core = Mock()
        core.cached_account_usage.return_value = snapshot
        core.snapshot_is_stale.return_value = False
        usage = Usage(config, cache=lambda: core)
        result = json.loads(status_json(usage, now))
        claude = result['runtimes']['claude']
        self.assertEqual('ok', claude['state'])
        self.assertEqual({'builder-a': 'ok', 'builder-b': 'critical'}, claude['profiles'], claude)
        # A limiting window without a known reset leaves the profile's reset unknown.
        self.assertEqual({'builder-a': {'model': None, 'resets_at': None},
                          'builder-b': {'model': 'fable', 'resets_at': None}}, claude['profile_details'])
        self.assertEqual('model', claude['windows'][1]['scope'])
        self.assertEqual('ok', result['runtimes']['local']['state'])
        self.assertNotIn('private', json.dumps(result))
        core.refresh_account_usage_async.assert_not_called()

    def test_profile_reset_is_the_latest_limiting_relevant_window(self):
        from budget_guard.config import load
        from budget_guard.status_tool import status_json
        from budget_guard.usage import Usage

        now = datetime(2026, 12, 21, 12, tzinfo=UTC)
        session, week, fable = (now + timedelta(hours=h) for h in (3, 26, 50))
        config = load(dict(profiles={'builder-a': 'claude', 'builder-b': 'claude'},
                           providers={'claude': 'example-provider'}, profile_models={'builder-b': ' Fable '}).get)
        snapshot = NS(available=True, fetched_at=now, source='claude_code_get_usage',
                      raw={'limits': [{'kind': 'weekly_scoped', 'scope': {'model': 'Fable'}}]},
                      windows=[NS(label='Current session', used_percent=100, scope='account', reset_at=session),
                               NS(label='Current week', used_percent=95, scope='account', reset_at=week),
                               NS(label='Fable week', used_percent=100, scope='account', reset_at=fable)])
        core = Mock()
        core.cached_account_usage.return_value = snapshot
        core.snapshot_is_stale.return_value = False
        details = json.loads(status_json(Usage(config, cache=lambda: core), now))['runtimes']['claude']['profile_details']
        self.assertEqual({'builder-a': {'model': None, 'resets_at': week.isoformat()},
                          'builder-b': {'model': 'fable', 'resets_at': fable.isoformat()}}, details)
        # Windows below critical do not hold the profile, so they set no reset.
        snapshot.windows = [NS(label='Current session', used_percent=10, scope='account', reset_at=session)]
        details = json.loads(status_json(Usage(config, cache=lambda: core), now))['runtimes']['claude']['profile_details']
        self.assertIsNone(details['builder-a']['resets_at'])

    def test_thresholds_forecast_and_hysteresis(self):
        from budget_guard.config import load
        from budget_guard.states import project, severity

        config = load({}.get)
        now = datetime(2026, 1, 1, tzinfo=UTC)
        self.assertEqual(list(range(5)), [severity(x, config) for x in (59.99, 60, 75, 90, 100)])
        self.assertEqual(3, severity(89, config, previous=3))
        self.assertEqual(2, severity(88, config, previous=3))
        self.assertTrue(project(50, (now + timedelta(seconds=50)).replace(tzinfo=None), 100, now))
        self.assertFalse(project(49.99, now + timedelta(seconds=50), 100, now))
        for value, offset, length in ((50, 100, 100), (50, 0, 100), (0, 50, 100), (50, 50, None)):
            self.assertFalse(project(value, now + timedelta(seconds=offset), length, now))

    def test_refresh_paced_and_only_explicit(self):
        from budget_guard.config import load
        from budget_guard.usage import Usage

        config = load({'profiles': {'builder-a': 'codex'}, 'refresh_min_seconds': 10}.get)
        core = Mock()
        core.cached_account_usage.return_value = None
        usage = Usage(config, cache=lambda: core)
        now = datetime.now(UTC)
        self.assertEqual('unknown', usage.evaluate(now)['codex'].state)
        self.assertEqual(0, core.refresh_account_usage_async.call_count)
        for elapsed in (0, 9, 10):
            usage.evaluate(now, tick=elapsed)
        self.assertEqual(2, core.refresh_account_usage_async.call_count)

    def test_refresh_starts_while_snapshot_is_still_fresh(self):
        from budget_guard.config import load
        from budget_guard.usage import Usage

        config = load({'profiles': {'builder-a': 'codex'}, 'refresh_min_seconds': 300}.get)
        core = Mock()
        core.snapshot_is_stale.return_value = False
        now = datetime.now(UTC)
        core.cached_account_usage.return_value = NS(available=True, fetched_at=now, source='fixture', raw=None,
            windows=[NS(label='Weekly', scope='account', used_percent=95, reset_at=None)])
        usage = Usage(config, cache=lambda: core)
        for elapsed, count in ((299, 0), (300, 1), (599, 1), (600, 2)):
            self.assertEqual('critical', usage.evaluate(now + timedelta(seconds=elapsed), tick=elapsed)['codex'].state)
            self.assertEqual(count, core.refresh_account_usage_async.call_count)
        usage.evaluate(now + timedelta(seconds=899))
        self.assertEqual(2, core.refresh_account_usage_async.call_count)

    def test_invalid_percent_and_legacy_claude_fail_open(self):
        from budget_guard.config import load
        from budget_guard.states import evaluate_snapshot

        now = datetime.now(UTC)
        config = load({}.get)
        snapshot = NS(available=True, fetched_at=now, source='claude_code_get_usage',
                      raw={}, windows=[NS(label='Current week', used_percent=100,
                                          scope='account', reset_at=None)])
        self.assertEqual('unknown', evaluate_snapshot('claude', 'example', snapshot, False, config, now).state)
        snapshot.source = 'usage_api'
        for value in (-1, 101, float('nan'), None):
            snapshot.windows[0].used_percent = value
            self.assertEqual('unknown', evaluate_snapshot('codex', 'example', snapshot, False, config, now).state)
