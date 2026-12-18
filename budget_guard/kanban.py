"""One compatibility boundary for the private Hermes Kanban v1.0.6 API."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import uuid4

from .notify import OWNER, notice_reading, notice_text
from .routing import LIMITED, MARK, assignment_note, choose_target, profile_reading
from .states import Reading, Window

# Match Hermes 1.0.6's core snapshot staleness limit, even if ticks stop.
READING_MAX_AGE_SECONDS = 900
# Hold only the notice episode, not routing, during a brief cache gap.
NOTICE_GRACE_SECONDS = READING_MAX_AGE_SECONDS


def board_slug(board):
    from hermes_cli import kanban_db

    return kanban_db._slug_or_default(board) if board is not None else kanban_db.get_current_board()


@contextmanager
def open_board(board):
    from hermes_cli import kanban_db, kanban_db_connect

    with kanban_db_connect.connect_closing(board=board) as conn:
        yield Board(kanban_db, conn, board)


def _live_stamp(stamp, now):
    return 0 <= now.timestamp() - stamp <= READING_MAX_AGE_SECONDS


def _window_from_json(window):
    reset = window['reset_at']
    return Window(**(window | {'reset_at': datetime.fromisoformat(reset) if reset else None}))


def read_board_readings(board, config, now):
    """Read just the latest committed slate, without initialization or a lock wait."""
    try:
        from hermes_cli import kanban_db

        path = kanban_db.kanban_db_path(board=board).resolve().as_uri()
        with closing(sqlite3.connect(path + '?mode=ro', uri=True, timeout=0)) as conn:
            row = conn.execute('SELECT evaluated_at, payload FROM budget_guard_readings WHERE slot = 1').fetchone()
        if row is None or not _live_stamp(row[0], now):
            return {}
        return {runtime: Reading(state, provider, windows=tuple(map(_window_from_json, windows)))
                for runtime, (state, provider, fetched_at, windows) in json.loads(row[1]).items()
                if provider == config['providers'].get(runtime)
                and (fetched_at is None or _live_stamp(fetched_at, now))}
    except (ImportError, OSError, sqlite3.Error, AttributeError, KeyError, TypeError, ValueError):
        return {}


def _serialize(readings):
    return json.dumps({runtime: (reading.state, reading.provider,
                                 reading.fetched_at.timestamp() if reading.windows and reading.fetched_at else None,
                                 [asdict(window) for window in reading.windows])
                       for runtime, reading in readings.items()}, default=datetime.isoformat)


class Board:
    def __init__(self, core, conn, slug):
        self.core = core
        self.conn = conn
        self.slug = slug

    def apply(self, config, readings, now=None):
        now = datetime.now(UTC) if now is None else now
        evaluated_at = now.timestamp()
        with self.core.write_txn(self.conn):
            self.conn.execute('''CREATE TABLE IF NOT EXISTS budget_guard_readings (
                                 slot INTEGER PRIMARY KEY CHECK(slot = 1),
                                 evaluated_at REAL NOT NULL, payload TEXT NOT NULL)''')
            cur = self.conn.execute('''INSERT INTO budget_guard_readings VALUES (1, ?, ?)
                ON CONFLICT(slot) DO UPDATE SET evaluated_at=excluded.evaluated_at, payload=excluded.payload
                WHERE excluded.evaluated_at >= budget_guard_readings.evaluated_at''',
                                    (evaluated_at, _serialize(readings)))
            if not cur.rowcount:
                return  # A slower tick must not overwrite a newer evaluation.
            self._ensure_notice_schema()
            episodes = {runtime: self._notice(runtime, notice_reading(runtime, reading, config), config, evaluated_at)
                        for runtime, reading in readings.items()}
        for profile, runtime in config['profiles'].items():
            if not config.protected(profile) and profile_reading(profile, readings, config).state in LIMITED:
                for task in self.core.list_tasks(self.conn, status='ready', assignee=profile):
                    self._move(task, readings, config, f'{runtime}:{episodes[runtime]}')

    def _ensure_notice_schema(self):
        self.conn.execute('''CREATE TABLE IF NOT EXISTS budget_guard_notices (
                             runtime TEXT PRIMARY KEY, state TEXT NOT NULL,
                             episode INTEGER NOT NULL, card_id TEXT, known_at REAL)''')
        columns = {row['name'] for row in self.conn.execute('PRAGMA table_info(budget_guard_notices)')}
        if 'known_at' not in columns:
            # No timestamp can be inferred safely for notices from an older build.
            self.conn.execute('ALTER TABLE budget_guard_notices ADD COLUMN known_at REAL')

    def _notice(self, runtime, reading, config, evaluated_at):
        previous = self.conn.execute(
            'SELECT state, episode, card_id, known_at FROM budget_guard_notices WHERE runtime = ?', (runtime,)
        ).fetchone()
        known_at = None if reading.state == 'unknown' else evaluated_at
        if previous:
            last_known = previous['known_at']
            if reading.cache_gap and last_known is not None and evaluated_at - last_known < NOTICE_GRACE_SECONDS:
                return previous['episode']
            if previous['state'] == reading.state:
                self.conn.execute('UPDATE budget_guard_notices SET known_at = ? WHERE runtime = ?',
                                  (known_at, runtime))
                return previous['episode']
        if previous:
            self._retire(previous['card_id'])
        episode = previous['episode'] + 1 if previous else 1
        card = None
        if reading.state != 'ok' and (previous or reading.state != 'unknown'):
            title, body = notice_text(runtime, reading, config)
            # An opaque suffix prevents collision with a tool-created lookalike:
            # core create_task checks idempotency keys across the entire board.
            card = self.core.create_task(self.conn, title=title, body=body, assignee=config['hub_profile'],
                                         created_by=OWNER, tenant=OWNER, workspace_kind='scratch',
                                         triage=True, initial_status='running', board=self.slug,
                                         idempotency_key=f'{OWNER}:{runtime}:{episode}:{uuid4().hex}')
        self.conn.execute('''INSERT INTO budget_guard_notices (runtime, state, episode, card_id, known_at)
                             VALUES (?, ?, ?, ?, ?)
                             ON CONFLICT(runtime) DO UPDATE SET state=excluded.state,
                                 episode=excluded.episode, card_id=excluded.card_id, known_at=excluded.known_at''',
                          (runtime, reading.state, episode, card, known_at))
        return episode

    def _retire(self, card):
        if card is None:
            return
        row = self.conn.execute('SELECT status FROM tasks WHERE id = ? AND tenant = ? AND created_by = ?',
                                (card, OWNER, OWNER)).fetchone()
        # Native archive_task cannot nest and may terminate a running worker.
        # Only untouched triage notices may be retired by the plugin.
        if row is not None and row['status'] == 'triage':
            self.conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (card,))
            self.core._append_event(self.conn, card, 'archived', None)

    def _move_history(self, task_id, episode):
        moved = f'{MARK} moved '
        visited = set()
        for comment in self.core.list_comments(self.conn, task_id):
            if comment.author != OWNER or not comment.body.startswith(moved):
                continue
            token, source, target, *_ = comment.body[len(moved):].split()
            if token == episode:
                return None
            visited.update((source, target))
        return visited

    def _move(self, task, readings, config, episode):
        if task.created_by == OWNER:
            return
        with self.core.write_txn(self.conn):
            visited = self._move_history(task.id, episode)
            if visited is None:
                return
            decision = choose_target(task.assignee, readings, config, visited)
            if not decision.target or not self._compare_and_assign(task, decision.target):
                return
            note = f'{MARK} moved {episode} {task.assignee} {decision.target} | {assignment_note(task.assignee, decision)}'
            self.core.add_comment(self.conn, task.id, OWNER, note)
        self.core.notify_task_updated(self.conn, task.id, ('assignee',), board=self.slug)

    def _compare_and_assign(self, task, target):
        # Native reassign_task opens its own transaction and only guards claimed
        # running cards, not a ready -> review/blocked race. Match the native
        # reassignment side effects but CAS ready + original assignee under the
        # same lock as the episode marker and the comment.
        cur = self.conn.execute('''UPDATE tasks SET assignee = ?, consecutive_failures = 0, last_failure_error = NULL
            WHERE id = ? AND status = 'ready' AND assignee = ? AND claim_lock IS NULL''',
                                (target, task.id, task.assignee))
        if cur.rowcount != 1:
            return False
        self.core._append_event(self.conn, task.id, 'assigned', {'assignee': target, 'from': task.assignee})
        return True
