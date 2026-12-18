"""One compatibility boundary for the private Hermes Kanban v1.0.6 API."""

from contextlib import contextmanager
from uuid import uuid4

from .notify import OWNER, notice_reading, notice_text
from .routing import LIMITED, MARK, assignment_note, choose_target, profile_reading


def board_slug(board):
    from hermes_cli import kanban_db

    return kanban_db._slug_or_default(board) if board is not None else kanban_db.get_current_board()


@contextmanager
def open_board(board):
    from hermes_cli import kanban_db, kanban_db_connect

    with kanban_db_connect.connect_closing(board=board) as conn:
        yield Board(kanban_db, conn, board)


class Board:
    def __init__(self, core, conn, slug):
        self.core = core
        self.conn = conn
        self.slug = slug

    def apply(self, config, readings):
        with self.core.write_txn(self.conn):
            self.conn.execute('''CREATE TABLE IF NOT EXISTS budget_guard_notices (
                                 runtime TEXT PRIMARY KEY, state TEXT NOT NULL,
                                 episode INTEGER NOT NULL, card_id TEXT)''')
            episodes = {runtime: self._notice(runtime, notice_reading(runtime, reading, config), config)
                        for runtime, reading in readings.items()}
        for profile, runtime in config['profiles'].items():
            if not config.protected(profile) and profile_reading(profile, readings, config).state in LIMITED:
                for task in self.core.list_tasks(self.conn, status='ready', assignee=profile):
                    self._move(task, readings, config, f'{runtime}:{episodes[runtime]}')

    def _notice(self, runtime, reading, config):
        previous = self.conn.execute('SELECT state, episode, card_id FROM budget_guard_notices WHERE runtime = ?',
                                     (runtime,)).fetchone()
        if previous and previous['state'] == reading.state:
            return previous['episode']
        if previous and not self._retire(previous['card_id']):
            return previous['episode']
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
        self.conn.execute('''INSERT INTO budget_guard_notices VALUES (?, ?, ?, ?)
                             ON CONFLICT(runtime) DO UPDATE SET state=excluded.state,
                                 episode=excluded.episode, card_id=excluded.card_id''',
                          (runtime, reading.state, episode, card))
        return episode

    def _retire(self, card):
        if card is None:
            return True
        row = self.conn.execute('SELECT status FROM tasks WHERE id = ? AND tenant = ? AND created_by = ?',
                                (card, OWNER, OWNER)).fetchone()
        if row is None or row['status'] in ('done', 'archived'):
            return True
        # Native archive_task cannot nest and may terminate a running worker.
        # Only untouched triage notices may be retired by the plugin.
        if row['status'] != 'triage':
            return False
        self.conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (card,))
        self.core._append_event(self.conn, card, 'archived', None)
        return True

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
