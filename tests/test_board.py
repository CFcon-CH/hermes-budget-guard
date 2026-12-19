import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from budget_guard.config import load
from budget_guard.states import Reading, Window


class FixtureBoard:
    @contextmanager
    def write_txn(self, conn):
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            yield conn

    def list_tasks(self, conn, *, status, assignee):
        return [SimpleNamespace(**dict(row)) for row in conn.execute(
            'SELECT * FROM tasks WHERE status = ? AND assignee = ?', (status, assignee))]

    def create_task(self, conn, **kwargs):
        cur = conn.execute('INSERT INTO tasks (title, body, status, assignee, created_by, tenant, idempotency_key)'
                           ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (kwargs['title'], kwargs['body'], 'triage' if kwargs.get('triage') else kwargs['initial_status'],
                            kwargs['assignee'], kwargs['created_by'],
                            kwargs['tenant'], kwargs['idempotency_key']))
        card = cur.lastrowid
        self._append_event(conn, card, 'created', {'assignee': kwargs['assignee']})
        if kwargs['initial_status'] == 'blocked':
            self._append_event(conn, card, 'blocked', {'reason': 'initial_status'})
        return card

    def _append_event(self, conn, task, kind, payload):
        conn.execute('INSERT INTO task_events (task_id, kind, payload) VALUES (?, ?, ?)',
                     (task, kind, json.dumps(payload)))

    def notify_task_updated(self, _conn, _task, _fields, *, board):
        pass

    def add_comment(self, conn, task, author, body):
        conn.execute('INSERT INTO comments VALUES (?, ?, ?)', (task, author, body))

    def list_comments(self, conn, task):
        return [SimpleNamespace(**dict(row)) for row in conn.execute('SELECT * FROM comments WHERE task = ?', (task,))]


class BoardTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'board.db'
        self.config = load(dict(profiles={'builder-a': 'codex', 'local-a': 'local'},
                                hub_profile='hub', fallback={'codex': ['local-a']}).get)
        with self.connect(None) as conn:
            conn.executescript('''CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title, body, status, assignee,
                                     created_by, tenant, idempotency_key, claim_lock, consecutive_failures,
                                     last_failure_error);
                                  CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind, payload);
                                  CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT);
                                  CREATE TABLE comments (task, author, body);
                                  CREATE TABLE task_links (parent_id, child_id, PRIMARY KEY (parent_id, child_id));''')

    @contextmanager
    def connect(self, _board):
        conn = sqlite3.connect(self.path, isolation_level='DEFERRED')
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def test_two_dispatchers_create_one_notice_and_recovery_archives_it(self):
        from budget_guard.kanban import Board

        def tick(state):
            with self.connect('test') as conn:
                Board(FixtureBoard(), conn, 'test').apply(self.config, {'codex': Reading(state)})

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual([None, None], list(pool.map(tick, ['critical', 'critical'])))
        with self.connect(None) as conn:
            rows = conn.execute('SELECT status, assignee FROM tasks').fetchall()
            self.assertEqual([('blocked', 'hub')], [tuple(row) for row in rows])
        tick('unknown')
        tick('unknown')
        tick('ok')
        with self.connect(None) as conn:
            self.assertEqual(['archived', 'archived'], [r[0] for r in conn.execute('SELECT status FROM tasks')])

    def test_only_ready_is_moved_and_audit_is_durable(self):
        from budget_guard.kanban import Board

        with self.connect(None) as conn:
            with conn:
                conn.executemany('INSERT INTO tasks (status, assignee) VALUES (?, ?)',
                                 [(x, 'builder-a') for x in ('ready', 'running', 'review')])
            board = Board(FixtureBoard(), conn, 'test')
            for _ in range(2):
                board.apply(self.config, {'codex': Reading('critical'), 'local': Reading('ok')})
            self.assertEqual(['local-a', 'builder-a', 'builder-a'], [r[0] for r in conn.execute(
                'SELECT assignee FROM tasks WHERE id <= 3 ORDER BY id')])
            self.assertEqual(1, conn.execute('SELECT COUNT(*) FROM comments').fetchone()[0])

    def test_review_and_parent_runtime_protection_at_create_and_tick(self):
        from budget_guard.hooks import Guard

        config = load({'profiles': {'builder-a': 'codex', 'builder-b': 'claude', 'builder-c': 'claude', 'local-a': 'local'},
                       'fallback': {'codex': ['builder-b', 'local-a']}}.get)
        readings = {'codex': Reading('critical'), 'claude': Reading('ok'), 'local': Reading('ok')}
        fixture = FixtureBoard()
        ticks = iter((1, 61))
        guard = Guard(config, Mock(evaluate=Mock(return_value=readings)), clock=lambda: next(ticks))
        native = SimpleNamespace(kanban_db_path=lambda board: self.path)
        cases = [
            ('  REviEW: changes', '', None, 'builder-a', True),
            ('Assess the change', 'Second opinion requested', 1, 'builder-a', True),
            ('Verify inputs', 'Build work', 1, 'local-a', False),
            ('Build next step', 'Build work', 2, 'builder-b', False),
            ('Build next step', 'Second opinion requested', None, 'builder-b', False),
        ]
        from budget_guard.kanban import Board

        @contextmanager
        def open_fixture(board):
            with self.connect(board) as conn:
                yield Board(fixture, conn, board)

        guard.board_api = open_fixture
        with (self.connect(None) as conn,
              patch.dict('sys.modules', {'hermes_cli': SimpleNamespace(kanban_db=native)})):
            with conn:
                conn.executemany("INSERT INTO tasks(status, assignee) VALUES ('done', ?)",
                                 [('builder-c',), ('builder-a',)])
                for card_id, (title, body, parent, _, _) in enumerate(cases, start=3):
                    conn.execute("INSERT INTO tasks(title, body, status, assignee) VALUES (?, ?, 'ready', 'builder-a')",
                                 (title, body))
                    if parent:
                        conn.execute('INSERT INTO task_links VALUES (?, ?)', (parent, card_id))
            for title, body, parent, target, review in cases:
                with self.subTest(title=title, parent=parent):
                    args = dict(title=title, body=body, assignee='builder-a', parents=[str(parent)] if parent else [])
                    changes = guard.pre_tool_call(tool_name='kanban_create', args=args)['args']
                    self.assertEqual(target, changes.get('assignee', 'builder-a'))
                    self.assertEqual(review, 'review work, not rerouted' in changes['body'])
            guard.tick(board='test')
            guard.tick(board='test')
            self.assertEqual([case[3] for case in cases], [r[0] for r in conn.execute(
                'SELECT assignee FROM tasks WHERE status = ? ORDER BY id', ('ready',))])
            comments = [r[0] for r in conn.execute('SELECT body FROM comments WHERE task IN (3, 4)')]
            self.assertEqual(['[budget-guard] review work, not rerouted'] * 2, comments)

    def test_forecast_warns_in_status_new_cards_ready_cards_and_notices_without_moving(self):
        from budget_guard.hooks import Guard
        from budget_guard.kanban import Board
        from budget_guard.status_tool import status_json
        from budget_guard.usage import Usage

        now = datetime.now(UTC)
        reset = now + timedelta(days=6)
        expected = f'weekly projected full before reset ({reset:%a %H:%M UTC, %Y-%m-%d})'
        window = SimpleNamespace(label='Weekly', used_percent=50, scope='account', reset_at=reset)
        snapshot = SimpleNamespace(available=True, fetched_at=now, source='fixture', raw=None, windows=[window])
        core = Mock(cached_account_usage=Mock(return_value=snapshot), snapshot_is_stale=Mock(return_value=False))
        native = SimpleNamespace(kanban_db_path=lambda board: self.path)
        with (self.connect(None) as conn,
              patch.dict('sys.modules', {'hermes_cli': SimpleNamespace(kanban_db=native)})):
            with conn:
                conn.execute("INSERT INTO tasks(title, status, assignee) VALUES ('Build', 'ready', 'builder-a')")
            usage = Usage(self.config, cache=lambda: core)
            hook = Guard(self.config, usage).pre_tool_call
            readings = usage.evaluate(now)
            self.assertEqual('ok', readings['codex'].state)
            self.assertIn(expected, json.loads(status_json(usage, now))['runtimes']['codex']['warnings'])
            board = Board(FixtureBoard(), conn, 'test')
            for _ in range(2):
                board.apply(self.config, readings, now)
            with patch.object(usage, 'evaluate', side_effect=AssertionError('expected board reading')):
                result = hook(tool_name='kanban_create', args={'assignee': 'builder-a', 'title': 'Build'})
            self.assertEqual({'body': f'[budget-guard] {expected}'}, result['args'])
            self.assertEqual('builder-a', conn.execute('SELECT assignee FROM tasks WHERE id = 1').fetchone()[0])
            self.assertEqual([f'[budget-guard] {expected}'], [r[0] for r in conn.execute('SELECT body FROM comments')])
            notice, = conn.execute("SELECT body FROM tasks WHERE status = 'blocked'")
            self.assertIn(expected, notice[0])
            window.reset_at = now + timedelta(hours=1)
            board.apply(self.config, usage.evaluate(now), now)
            self.assertEqual('archived', conn.execute('SELECT status FROM tasks WHERE id = 2').fetchone()[0])

        raise_config = load((self.config.values | {'forecast_mode': 'raise'}).get)
        window.used_percent, window.reset_at = 80, reset
        usage = Usage(raise_config, cache=lambda: core)
        readings = usage.evaluate(now)
        self.assertEqual('critical', readings['codex'].state)
        self.assertTrue(readings['codex'].windows[0].forecast_raised)
        from budget_guard.routing import choose_target
        self.assertIsNone(choose_target('builder-a', readings, raise_config).target)

    def test_invalid_forecast_mode_falls_back_and_is_reported_in_status(self):
        from budget_guard.status_tool import status_json
        from budget_guard.usage import Usage

        with self.assertLogs('budget_guard.config', 'WARNING'):
            config = load({'forecast_mode': 'maybe'}.get)
        self.assertEqual('warn', config['forecast_mode'])
        self.assertIn('Invalid budget guard setting: forecast_mode', status_json(Usage(config), datetime.now(UTC)))

    def test_tick_checks_links_after_the_ready_scan(self):
        from budget_guard.kanban import Board

        with self.connect(None) as conn:
            with conn:
                conn.execute("INSERT INTO tasks(status, assignee) VALUES ('done', 'local-a')")
                conn.execute("INSERT INTO tasks(body, status, assignee) VALUES ('Review this', 'ready', 'builder-a')")
            fixture = FixtureBoard()
            ready, = fixture.list_tasks(conn, status='ready', assignee='builder-a')
            with conn:
                conn.execute('INSERT INTO task_links VALUES (1, 2)')
            Board(fixture, conn, 'test')._move(ready, {'codex': Reading('critical')}, self.config, 'codex:1')
            self.assertEqual('builder-a', conn.execute('SELECT assignee FROM tasks WHERE id = 2').fetchone()[0])
            self.assertIn('review work, not rerouted', fixture.list_comments(conn, 2)[0].body)

    def test_tick_filters_and_fail_open(self):
        from budget_guard.hooks import Guard

        class ConfigBackendUnavailable(SystemExit):
            pass

        usage = Mock()
        usage.evaluate.side_effect = ConfigBackendUnavailable('do not leak')
        backend = SimpleNamespace(ConfigBackendUnavailable=ConfigBackendUnavailable)
        with (patch.dict('sys.modules', {'hermes_cli.config_backend': backend}),
              self.assertLogs('budget_guard.hooks', 'WARNING') as logs):
            guard = Guard(self.config, usage, clock=lambda: 1)
            guard.tick(board='test', dry_run=True)
            guard.tick(board='test', outcome='skipped_locked')
            guard.tick(board='test')
            guard.tick(board='test')
        self.assertEqual(1, usage.evaluate.call_count)
        self.assertNotIn('do not leak', str(logs.output))

    def test_host_shutdown_is_not_a_budget_error(self):
        from budget_guard.hooks import Guard
        from budget_guard.status_tool import status_json
        from budget_guard.usage import Usage

        now = datetime.now(UTC)
        usage = Mock(config=self.config, evaluate=Mock(side_effect=SystemExit(42)))
        guard = Guard(self.config, usage, clock=lambda: 1)
        adapter = Usage(self.config, cache=Mock(side_effect=SystemExit(42)))
        for call in (lambda: guard.tick(board='test'),
                     lambda: guard.pre_tool_call(tool_name='kanban_create', args={}),
                     lambda: status_json(usage, now),
                     lambda: adapter.evaluate(now)):
            with self.assertRaises(SystemExit) as raised:
                call()
            self.assertEqual(42, raised.exception.code)

    def test_private_adapter_resolves_board_names_and_closes_connection(self):
        from budget_guard.kanban import board_slug, open_board

        core, db = Mock(), Mock()
        core._slug_or_default.return_value = 'named'
        core.get_current_board.return_value = 'current'
        db.connect_closing.side_effect = lambda board: self.connect(board)
        with patch.dict('sys.modules', {'hermes_cli': SimpleNamespace(kanban_db=core, kanban_db_connect=db)}):
            self.assertEqual('named', board_slug(' Named '))
            self.assertEqual('current', board_slug(None))
            with open_board('named') as board:
                self.assertIs(core, board.core)
            db.connect_closing.assert_called_once_with(board='named')
            with self.assertRaises(sqlite3.ProgrammingError):
                board.conn.execute('SELECT 1')

    def test_ready_race_and_audit_failure_leave_assignment_untouched(self):
        from budget_guard.kanban import Board

        with self.connect(None) as conn:
            with conn:
                conn.execute("INSERT INTO tasks(status, assignee) VALUES ('ready', 'builder-a')")
            fixture = FixtureBoard()
            ready, = fixture.list_tasks(conn, status='ready', assignee='builder-a')
            readings = {'codex': Reading('critical')}
            with conn:
                conn.execute("UPDATE tasks SET status = 'review'")
            board = Board(fixture, conn, 'test')
            board._move(ready, readings, self.config, 'codex:1')
            with conn:
                conn.execute("UPDATE tasks SET status = 'ready'")
            with (patch.object(fixture, 'add_comment', side_effect=RuntimeError('audit unavailable')),
                  self.assertRaises(RuntimeError)):
                board._move(ready, readings, self.config, 'codex:1')
            self.assertEqual('builder-a', conn.execute('SELECT assignee FROM tasks').fetchone()[0])
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM task_events').fetchone()[0])

    def test_moves_skip_owned_cards_and_never_return_to_old_profiles(self):
        from budget_guard.kanban import Board
        from budget_guard.notify import OWNER

        config = load({'profiles': {'a': 'codex', 'b': 'claude'}, 'fallback': {'codex': ['b'], 'claude': ['a']}}.get)
        readings = {'codex': Reading('critical'), 'claude': Reading('ok')}
        with self.connect(None) as conn:
            with conn:
                conn.executemany("INSERT INTO tasks(status, assignee, created_by) VALUES ('ready', 'a', ?)",
                                 [('operator',), (OWNER,)])
            fixture = FixtureBoard()
            with conn:
                fixture.add_comment(conn, 1, 'operator', '[budget-guard] moved codex:1 a b')
                fixture.add_comment(conn, 1, OWNER, 'Unrelated comment.')
            board = Board(fixture, conn, 'test')
            board.apply(config, readings)
            # Operator returns the card mid-episode; the plugin must not move it again.
            with conn:
                conn.execute("UPDATE tasks SET assignee = 'a' WHERE id = 1")
            board.apply(config, readings)
            self.assertEqual(['a', 'a'], [row[0] for row in conn.execute('SELECT assignee FROM tasks WHERE id < 3')])
            with conn:
                conn.execute("UPDATE tasks SET assignee = 'b' WHERE id = 1")
            # New episode on B: A is healthy but was visited already.
            board.apply(config, {'codex': Reading('ok'), 'claude': Reading('critical')})
            self.assertEqual('b', conn.execute('SELECT assignee FROM tasks WHERE id = 1').fetchone()[0])
            self.assertEqual(3, conn.execute('SELECT COUNT(*) FROM comments').fetchone()[0])

    def test_initial_unknown_and_operator_moved_or_deleted_notice(self):
        from budget_guard.kanban import Board

        with self.connect(None) as conn:
            board = Board(FixtureBoard(), conn, 'test')
            board.apply(self.config, {'codex': Reading('unknown')})
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0])
            board.apply(self.config, {'codex': Reading('warn')})
            with conn:
                conn.execute("UPDATE tasks SET status = 'running'")
            board.apply(self.config, {'codex': Reading('critical')})
            board.apply(self.config, {'codex': Reading('critical')})
            self.assertEqual(['running', 'blocked'], [r[0] for r in conn.execute('SELECT status FROM tasks ORDER BY id')])
            with conn:
                conn.execute("DELETE FROM tasks WHERE status = 'blocked'")
            board.apply(self.config, {'codex': Reading('exhausted')})
            board.apply(self.config, {'codex': Reading('ok')})
            self.assertEqual(['running', 'archived'], [r[0] for r in conn.execute('SELECT status FROM tasks ORDER BY id')])
            self.assertEqual(('ok', 5), tuple(conn.execute('SELECT state, episode FROM budget_guard_notices').fetchone()))

    def test_only_notices_with_original_block_and_no_run_are_archived(self):
        from budget_guard.kanban import Board

        core = FixtureBoard()
        cases = {'reblocked': 'blocked', 'reassigned': 'blocked', 'run': 'blocked',
                 'missing_initial_block': 'blocked', 'untouched': 'archived', 'commented': 'archived'}
        with self.connect(None) as conn:
            Board(core, conn, 'test').apply(self.config, dict.fromkeys(cases, Reading('warn')))
            cards = dict(conn.execute('SELECT runtime, card_id FROM budget_guard_notices'))
            with conn:
                card = cards['reblocked']
                conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (card,))
                core._append_event(conn, card, 'unblocked', None)
                conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (card,))
                core._append_event(conn, card, 'blocked', {'reason': 'operator decision'})
                card = cards['reassigned']
                for profile in ('operator', 'hub'):
                    conn.execute('UPDATE tasks SET assignee = ? WHERE id = ?', (profile, card))
                    core._append_event(conn, card, 'assigned', {'assignee': profile})
                conn.execute('INSERT INTO task_runs (task_id) VALUES (?)', (cards['run'],))
                conn.execute("DELETE FROM task_events WHERE task_id = ? AND kind = 'blocked'",
                             (cards['missing_initial_block'],))
                core._append_event(conn, cards['commented'], 'commented', {'len': 12})

        with self.connect(None) as conn:
            Board(core, conn, 'test').apply(self.config, dict.fromkeys(cases, Reading('ok')))
            for runtime, expected in cases.items():
                with self.subTest(runtime=runtime):
                    card = cards[runtime]
                    self.assertEqual(expected, conn.execute('SELECT status FROM tasks WHERE id = ?', (card,)).fetchone()[0])
                    archives = conn.execute("SELECT kind FROM task_events WHERE task_id = ? AND kind = 'archived'",
                                            (card,)).fetchall()
                    self.assertEqual(int(expected == 'archived'), len(archives))

    def test_alternating_fresh_and_stale_cache_keeps_one_episode(self):
        from budget_guard.kanban import Board
        from budget_guard.usage import Usage

        core = Mock()
        now = datetime.now(UTC)
        core.cached_account_usage.return_value = SimpleNamespace(
            available=True, fetched_at=now, source='fixture', raw=None,
            windows=[SimpleNamespace(label='Weekly', scope='account', used_percent=95, reset_at=None)])
        core.snapshot_is_stale.side_effect = [False, True, False, True, False]
        with self.connect(None) as conn:
            board = Board(FixtureBoard(), conn, 'test')
            for expected in ('critical', 'unknown', 'critical', 'unknown', 'critical'):
                # Restart the adapter to prove the episode is stable across processes.
                readings = Usage(self.config, cache=lambda: core).evaluate(now)
                self.assertEqual(expected, readings['codex'].state)
                board.apply(self.config, readings)
            self.assertEqual(['blocked'], [r[0] for r in conn.execute('SELECT status FROM tasks')])
            row = conn.execute("SELECT state, episode FROM budget_guard_notices WHERE runtime = 'codex'").fetchone()
            self.assertEqual(('critical', 1), tuple(row))

    def test_prolonged_cache_gap_opens_one_unknown_notice_at_deadline(self):
        from budget_guard.kanban import NOTICE_GRACE_SECONDS, Board
        from budget_guard.usage import Usage

        core = Mock()
        start = datetime(2026, 1, 1, tzinfo=UTC)
        deadline = timedelta(seconds=NOTICE_GRACE_SECONDS)
        last_known = start + timedelta(minutes=5)
        window = SimpleNamespace(label='Weekly', scope='account', used_percent=95,
                                 reset_at=last_known + timedelta(hours=12))

        def tick(now, snapshot):
            core.cached_account_usage.return_value = snapshot
            core.snapshot_is_stale.return_value = False
            readings = Usage(self.config, cache=lambda: core).evaluate(now)
            with self.connect(None) as conn:
                Board(FixtureBoard(), conn, 'test').apply(self.config, readings, now)

        for now in (start, last_known):
            tick(now, SimpleNamespace(available=True, fetched_at=now, windows=[window],
                                      source='fixture', raw=None))
        unavailable = SimpleNamespace(available=False, fetched_at=last_known)
        tick(last_known + timedelta(seconds=1), unavailable)
        tick(last_known + deadline - timedelta(seconds=1), None)
        with self.connect(None) as conn:
            self.assertEqual(['blocked'], [r[0] for r in conn.execute('SELECT status FROM tasks')])
            row = conn.execute("SELECT state, episode FROM budget_guard_notices WHERE runtime = 'codex'").fetchone()
            self.assertEqual(('critical', 1), tuple(row))
        tick(last_known + deadline, unavailable)
        with self.connect(None) as conn:
            self.assertEqual(['archived', 'blocked'], [r[0] for r in conn.execute('SELECT status FROM tasks ORDER BY id')])
        for hour in range(1, 13):
            tick(last_known + timedelta(hours=hour), unavailable if hour <= 6 else None)
        with self.connect(None) as conn:
            rows = conn.execute('SELECT status, title FROM tasks ORDER BY id').fetchall()
            self.assertEqual(['archived', 'blocked'], [r['status'] for r in rows])
            self.assertIn('codex unknown', rows[1]['title'])
            row = conn.execute("SELECT state, episode FROM budget_guard_notices WHERE runtime = 'codex'").fetchone()
            self.assertEqual(('unknown', 2), tuple(row))

    def test_legacy_notice_has_no_grace_without_a_known_timestamp(self):
        from budget_guard.kanban import Board

        with self.connect(None) as conn:
            conn.executescript('''CREATE TABLE budget_guard_notices (
                runtime TEXT PRIMARY KEY, state TEXT NOT NULL, episode INTEGER NOT NULL, card_id TEXT);
                INSERT INTO budget_guard_notices VALUES ('codex', 'exhausted', 4, '1');
                INSERT INTO tasks (id, status, created_by, tenant)
                    VALUES (1, 'blocked', 'hermes-budget-guard', 'hermes-budget-guard');
                INSERT INTO task_events (task_id, kind, payload) VALUES
                    (1, 'created', '{}'), (1, 'blocked', '{"reason":"initial_status"}');''')
            Board(FixtureBoard(), conn, 'test').apply(self.config, {'codex': Reading('unknown', cache_gap=True)})
            row = conn.execute('SELECT state, episode FROM budget_guard_notices').fetchone()
            self.assertEqual(('unknown', 5), tuple(row))
            self.assertEqual(['archived', 'blocked'], [r[0] for r in conn.execute('SELECT status FROM tasks ORDER BY id')])

    def test_worker_uses_only_fresh_readings_from_selected_board(self):
        from budget_guard.hooks import Guard
        from budget_guard.kanban import Board
        from budget_guard.usage import Usage

        core = Mock()
        core.cached_account_usage.return_value = None
        worker = Usage(self.config, cache=lambda: core)
        now = datetime.now(UTC)
        window = Window('Weekly', 'account', 95, now + timedelta(hours=1), 'critical', False)
        readings = {'codex': Reading('critical', 'openai-codex', now, windows=(window,)), 'local': Reading('ok')}
        other = self.path.with_name('other.db')
        native = SimpleNamespace(kanban_db_path=lambda board: other if board == 'other' else self.path)
        with (self.connect(None) as conn,
              patch.dict('sys.modules', {'hermes_cli': SimpleNamespace(kanban_db=native)})):
            board = Board(FixtureBoard(), conn, 'test')
            board.apply(self.config, readings)
            hook = Guard(self.config, worker).pre_tool_call

            def create(**kwargs):
                return hook(tool_name='kanban_create', args={'assignee': 'builder-a', **kwargs})['args']

            self.assertEqual('local-a', create()['assignee'])
            self.assertIn('critical, weekly, reset ', create()['body'])
            core.cached_account_usage.assert_not_called()
            self.assertNotIn('assignee', create(board='other'))
            self.assertFalse(other.exists())
            board.apply(self.config, {'codex': Reading('critical', 'openai-codex', now - timedelta(seconds=901),
                                                      windows=(window,))})
            self.assertNotIn('assignee', create())
            board.apply(self.config, readings)
            with conn:
                conn.execute('UPDATE budget_guard_readings SET evaluated_at = ?', (now.timestamp() - 901,))
            self.assertNotIn('assignee', create())
            # A fresh board observation of a cache gap must not reuse an old routing decision.
            board.apply(self.config, readings | {'codex': Reading('unknown', 'openai-codex', cache_gap=True)})
            core.cached_account_usage.return_value = SimpleNamespace(
                available=True, fetched_at=now, source='fixture', raw=None, windows=[window])
            core.snapshot_is_stale.return_value = False
            self.assertNotIn('assignee', create())
        core.refresh_account_usage_async.assert_not_called()

    def test_tick_and_cold_worker_use_the_same_credit_policy(self):
        from budget_guard.hooks import Guard
        from budget_guard.kanban import Board
        from budget_guard.usage import Usage

        now = datetime.now(UTC)
        window = Window('Weekly', 'account', 100, None, 'exhausted', False)
        credit = {'has_credits': True, 'unlimited': False, 'overage_limit_reached': False, 'balance': '5010'}
        readings = {'codex': Reading('exhausted', 'openai-codex', now, windows=(window,), credits=credit),
                    'local': Reading('ok')}
        native = SimpleNamespace(kanban_db_path=lambda board: self.path)
        cold = Mock(side_effect=AssertionError('expected persisted board readings'))
        with (self.connect(None) as conn,
              patch.dict('sys.modules', {'hermes_cli': SimpleNamespace(kanban_db=native)})):
            conn.execute("INSERT INTO tasks(title, status, assignee) VALUES ('Build', 'ready', 'builder-a')")
            conn.commit()
            board = Board(FixtureBoard(), conn, 'test')
            for mode, expected in (('use', 'builder-a'), ('reserve', 'local-a')):
                config = load((self.config.values | {'credits_mode': {'codex': mode}}).get)
                board.apply(config, readings, now)
                hook = Guard(config, Usage(config, cache=cold)).pre_tool_call
                result = hook(tool_name='kanban_create', args={'assignee': 'builder-a'})
                chosen = 'builder-a' if result is None else result['args']['assignee']
                self.assertEqual(expected, chosen)
                self.assertEqual(expected, conn.execute('SELECT assignee FROM tasks WHERE id = 1').fetchone()[0])
            self.assertEqual(['archived', 'blocked'], [row[0] for row in conn.execute(
                'SELECT status FROM tasks WHERE id > 1 ORDER BY id')])
        cold.assert_not_called()

    def test_older_tick_cannot_replace_current_board_evaluation(self):
        from budget_guard.kanban import Board

        now = datetime.now(UTC)
        with self.connect(None) as conn:
            board = Board(FixtureBoard(), conn, 'test')
            board.apply(self.config, {'codex': Reading('critical')}, now)
            board.apply(self.config, {'codex': Reading('ok')}, now - timedelta(seconds=1))
            row = conn.execute('SELECT state, episode FROM budget_guard_notices').fetchone()
            self.assertEqual(('critical', 1), tuple(row))
            self.assertEqual(now.timestamp(), conn.execute('SELECT evaluated_at FROM budget_guard_readings').fetchone()[0])

    def test_unavailable_board_read_does_not_initialize_or_wait_for_writer(self):
        from budget_guard.kanban import Board, read_board_readings

        now = datetime.now(UTC)
        native = SimpleNamespace(kanban_db_path=lambda board: self.path)
        with (self.connect(None) as conn,
              patch.dict('sys.modules', {'hermes_cli': SimpleNamespace(kanban_db=native)})):
            self.assertEqual({}, read_board_readings('test', self.config, now))
            board = Board(FixtureBoard(), conn, 'test')
            board.apply(self.config, {'codex': Reading('critical', 'openai-codex')}, now)
            with conn:
                conn.execute('BEGIN EXCLUSIVE')
                self.assertEqual({}, read_board_readings('test', self.config, now))
            self.assertEqual('critical', read_board_readings('test', self.config, now)['codex'].state)
            with conn:
                legacy = json.dumps({'codex': ['critical', 'openai-codex', None, []]})
                conn.execute('UPDATE budget_guard_readings SET payload = ?', (legacy,))
            reading = read_board_readings('test', self.config, now)['codex']
            self.assertEqual('critical', reading.state)
            self.assertIsNone(reading.credits)
            other_provider = load({'providers': {'codex': 'other'}}.get)
            self.assertEqual({}, read_board_readings('test', other_provider, now))
