"""One compatibility boundary for the private Hermes Kanban v1.0.6 API."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from uuid import uuid4

from .notify import OWNER, notice_reading, notice_text
from .routing import (
    LIMITED,
    MARK,
    REVIEW_NOTE,
    assignment_note,
    choose_target,
    is_review,
    profile_reading,
    routing_state,
)
from .states import Reading, Window, forecast_warnings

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


def _slate_reading(state, provider, windows, credits=None):
    return Reading(state, provider, windows=tuple(map(_window_from_json, windows)), credits=credits)


def _readonly_board(board):
    from hermes_cli import kanban_db

    path = kanban_db.kanban_db_path(board=board).resolve().as_uri()
    return closing(sqlite3.connect(path + '?mode=ro', uri=True, timeout=0))


def read_parent_assignees(board, parents):
    if not parents:
        return ()
    ids = (parents,) if isinstance(parents, str) else parents
    with _readonly_board(board) as conn:
        conn.execute('BEGIN')  # All parent assignees must come from the same board snapshot.
        return tuple(row[0] for parent in ids for row in conn.execute(
            'SELECT assignee FROM tasks WHERE id = ?', (parent,)))


def read_board_readings(board, config, now):
    """Read just the latest committed slate, without initialization or a lock wait."""
    try:
        with _readonly_board(board) as conn:
            row = conn.execute('SELECT evaluated_at, payload FROM budget_guard_readings WHERE slot = 1').fetchone()
        if row is None or not _live_stamp(row[0], now):
            return {}
        return {runtime: _slate_reading(state, provider, windows, *credits)
                for runtime, (state, provider, fetched_at, windows, *credits) in json.loads(row[1]).items()
                if provider == config['providers'].get(runtime)
                and (fetched_at is None or _live_stamp(fetched_at, now))}
    except (ImportError, OSError, sqlite3.Error, AttributeError, KeyError, TypeError, ValueError):
        return {}


def _serialize(readings):
    return json.dumps({runtime: (reading.state, reading.provider,
                                 reading.fetched_at.timestamp() if reading.windows and reading.fetched_at else None,
                                 [asdict(window) for window in reading.windows], reading.credits)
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
            reading = profile_reading(profile, readings, config)
            warnings = forecast_warnings(reading)
            if not config.protected(profile) and (routing_state(reading, config, runtime) in LIMITED or warnings):
                for task in self.core.list_tasks(self.conn, status='ready', assignee=profile):
                    self._move(task, readings, config, f'{runtime}:{episodes[runtime]}', warnings)

    def _ensure_notice_schema(self):
        self.conn.execute('''CREATE TABLE IF NOT EXISTS budget_guard_notices (
                             runtime TEXT PRIMARY KEY, state TEXT NOT NULL,
                             episode INTEGER NOT NULL, card_id TEXT, known_at REAL,
                             forecast TEXT NOT NULL DEFAULT '')''')
        columns = {row['name'] for row in self.conn.execute('PRAGMA table_info(budget_guard_notices)')}
        if 'known_at' not in columns:
            # No timestamp can be inferred safely for notices from an older build.
            self.conn.execute('ALTER TABLE budget_guard_notices ADD COLUMN known_at REAL')
        if 'forecast' not in columns:
            self.conn.execute("ALTER TABLE budget_guard_notices ADD COLUMN forecast TEXT NOT NULL DEFAULT ''")

    def _notice(self, runtime, reading, config, evaluated_at):
        previous = self.conn.execute(
            'SELECT state, episode, card_id, known_at, forecast FROM budget_guard_notices WHERE runtime = ?', (runtime,)
        ).fetchone()
        known_at = None if reading.state == 'unknown' else evaluated_at
        forecast = '\n'.join(forecast_warnings(reading))
        same_state = previous is not None and previous['state'] == reading.state
        if previous:
            if self._within_notice_grace(reading, previous, evaluated_at):
                return previous['episode']
            if same_state and previous['forecast'] == forecast:
                self.conn.execute('UPDATE budget_guard_notices SET known_at = ? WHERE runtime = ?',
                                  (known_at, runtime))
                return previous['episode']
            self._retire(previous['card_id'])
        episode = previous['episode'] + int(not same_state) if previous else 1
        show = forecast or (reading.state != 'ok' and (previous or reading.state != 'unknown'))
        card = self._create_notice(runtime, reading, config, episode, forecast) if show else None
        self.conn.execute('''INSERT INTO budget_guard_notices (runtime, state, episode, card_id, known_at, forecast)
                             VALUES (?, ?, ?, ?, ?, ?)
                             ON CONFLICT(runtime) DO UPDATE SET state=excluded.state,
                                 episode=excluded.episode, card_id=excluded.card_id, known_at=excluded.known_at,
                                 forecast=excluded.forecast''',
                          (runtime, reading.state, episode, card, known_at, forecast))
        return episode

    @staticmethod
    def _within_notice_grace(reading, previous, evaluated_at):
        last_known = previous['known_at']
        return reading.cache_gap and last_known is not None and evaluated_at - last_known < NOTICE_GRACE_SECONDS

    def _create_notice(self, runtime, reading, config, episode, forecast):
        title, body = notice_text(runtime, reading, config)
        if forecast:
            body += f'\n\n{forecast}'
        # An opaque suffix prevents collision with a tool-created lookalike:
        # core create_task checks idempotency keys across the entire board.
        return self.core.create_task(self.conn, title=title, body=body, assignee=config['hub_profile'],
                                     created_by=OWNER, tenant=OWNER, workspace_kind='scratch',
                                     initial_status='blocked', board=self.slug,
                                     idempotency_key=f'{OWNER}:{runtime}:{episode}:{uuid4().hex}')

    def _retire(self, card):
        if card is None:
            return
        # Native archive_task cannot nest and may terminate a running worker.
        # Only creation, the original block, and comments are compatible with
        # retaining ownership. Reassignments and unblock/reblock cycles are not.
        cur = self.conn.execute('''UPDATE tasks SET status = 'archived'
            WHERE id = ? AND tenant = ? AND created_by = ? AND status = 'blocked' AND claim_lock IS NULL
              AND NOT EXISTS (SELECT 1 FROM task_runs WHERE task_id = tasks.id)
              AND EXISTS (
                  SELECT COUNT(*) FROM task_events
                  WHERE task_id = tasks.id AND kind NOT IN ('created', 'commented')
                  HAVING COUNT(*) = 1 AND MAX(CASE WHEN kind = 'blocked' AND json_valid(payload)
                                                  THEN json_extract(payload, '$.reason') END) = 'initial_status'
              )''', (card, OWNER, OWNER))
        if cur.rowcount:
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

    def _note_once(self, task_id, note):
        if not any(c.author == OWNER and c.body == note for c in self.core.list_comments(self.conn, task_id)):
            self.core.add_comment(self.conn, task_id, OWNER, note)

    def _move(self, task, readings, config, episode, warnings=()):
        with self.core.write_txn(self.conn):
            current = self.conn.execute('''SELECT title, body, created_by FROM tasks
                WHERE id = ? AND status = 'ready' AND assignee = ? AND claim_lock IS NULL''',
                                        (task.id, task.assignee)).fetchone()
            if current is None or current['created_by'] == OWNER:
                return
            parents = tuple(row[0] for row in self.conn.execute('''SELECT tasks.assignee FROM task_links
                JOIN tasks ON tasks.id = task_links.parent_id WHERE task_links.child_id = ?''', (task.id,)))
            if is_review(current['title'], current['body'], bool(parents), config):
                self._note_once(task.id, REVIEW_NOTE)
                return
            for warning in warnings:
                self._note_once(task.id, f'{MARK} {warning}')
            visited = self._move_history(task.id, episode)
            if visited is None:
                return
            decision = choose_target(task.assignee, readings, config, visited, parents=parents)
            if not decision.target:
                return
            self._assign(task, decision.target)
            note = f'{MARK} moved {episode} {task.assignee} {decision.target} | {assignment_note(task.assignee, decision)}'
            self.core.add_comment(self.conn, task.id, OWNER, note)
        self.core.notify_task_updated(self.conn, task.id, ('assignee',), board=self.slug)

    def _assign(self, task, target):
        # Native reassign_task opens its own transaction and only guards claimed
        # running cards, not a ready -> review/blocked race. Match the native
        # reassignment side effects under the same write lock that checked the
        # card's current review signals, ready state, assignee and claim.
        self.conn.execute('''UPDATE tasks SET assignee = ?, consecutive_failures = 0, last_failure_error = NULL
            WHERE id = ?''', (target, task.id))
        self.core._append_event(self.conn, task.id, 'assigned', {'assignee': target, 'from': task.assignee})
