import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from budget_guard.config import load
from budget_guard.states import Reading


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
                           (kwargs['title'], kwargs['body'], 'triage', kwargs['assignee'], kwargs['created_by'],
                            kwargs['tenant'], kwargs['idempotency_key']))
        return cur.lastrowid

    def _append_event(self, conn, task, kind, _payload):
        conn.execute('INSERT INTO events VALUES (?, ?)', (task, kind))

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
            conn.executescript('''CREATE TABLE tasks (id INTEGER PRIMARY KEY, title, body, status, assignee,
                                     created_by, tenant, idempotency_key, claim_lock, consecutive_failures,
                                     last_failure_error);
                                  CREATE TABLE events (task, kind);
                                  CREATE TABLE comments (task, author, body);''')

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
            self.assertEqual([('triage', 'hub')], [tuple(row) for row in rows])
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

    def test_tick_filters_and_fail_open(self):
        from budget_guard.hooks import Guard

        usage = Mock()
        usage.evaluate.side_effect = SystemExit('do not leak')
        with self.assertLogs('budget_guard.hooks', 'WARNING') as logs:
            guard = Guard(self.config, usage, clock=lambda: 1)
            guard.tick(board='test', dry_run=True)
            guard.tick(board='test', outcome='skipped_locked')
            guard.tick(board='test')
            guard.tick(board='test')
        self.assertEqual(1, usage.evaluate.call_count)
        self.assertNotIn('do not leak', str(logs.output))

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
            self.assertEqual(0, conn.execute('SELECT COUNT(*) FROM events').fetchone()[0])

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
            self.assertEqual(['running'], [r[0] for r in conn.execute('SELECT status FROM tasks')])
            with conn:
                conn.execute('DELETE FROM tasks')
            board.apply(self.config, {'codex': Reading('critical')})
            self.assertEqual(['triage'], [r[0] for r in conn.execute('SELECT status FROM tasks')])
