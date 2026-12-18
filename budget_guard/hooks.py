"""Fail-open adapters for the tool and dispatcher lifecycle hooks."""

import logging
from datetime import UTC, datetime
from threading import Lock
from time import monotonic

from .kanban import board_slug, open_board, read_board_readings
from .routing import MARK, assignment_note, choose_target, rewrite_advisors

LOG = logging.getLogger(__name__)


class Guard:
    def __init__(self, config, usage, clock=monotonic, board_api=open_board, resolve=board_slug):
        self.config = config
        self.usage = usage
        self.clock = clock
        self.board_api = board_api
        self.resolve = resolve
        self._last_tick = {}
        self._lock = Lock()

    def pre_tool_call(self, *, tool_name, args, **_):
        try:
            if tool_name not in ('kanban_create', 'delegate_task'):
                return None
            board = args.get('board') if tool_name == 'kanban_create' else None
            if self.config['enabled_boards'] and self.resolve(board) not in self.config['enabled_boards']:
                return None
            now = datetime.now(UTC)
            readings = read_board_readings(board, self.config, now)
            if self.config.runtimes - readings.keys():
                readings = self.usage.evaluate(now) | readings
            if tool_name == 'kanban_create':
                return self._create(args, readings)
            before = args.get('tasks')
            after = rewrite_advisors(before, readings, self.config)
            if before != after:
                return {'action': 'modify', 'args': {'tasks': after}}
            return None
        except (Exception, SystemExit):
            LOG.warning('Budget guard tool routing unavailable; arguments unchanged.')
            return None

    def _create(self, args, readings):
        assignee = args.get('assignee')
        if not isinstance(assignee, str):
            return None
        profile = assignee.strip().lower()
        decision = choose_target(profile, readings, self.config)
        if not decision.target and not decision.warning:
            return None
        body = args.get('body')
        if body is not None and not isinstance(body, str):
            return None  # Let the native schema/handler reject invalid input.
        note = f'{MARK} {assignment_note(profile, decision)}'
        changes = {'body': f'{body}\n\n{note}' if body else note}
        if decision.target:
            changes['assignee'] = decision.target
        return {'action': 'modify', 'args': changes}

    def _claim_tick(self, board, now):
        with self._lock:
            if now - self._last_tick.get(board, float('-inf')) < self.config['evaluate_every_seconds']:
                return False
            self._last_tick[board] = now
            return True

    def tick(self, *, board=None, dry_run=False, outcome=None, **_):
        try:
            if dry_run or outcome == 'skipped_locked' or not self.config.runtimes:
                return
            board = board or self.resolve(None)
            if self.config['enabled_boards'] and board not in self.config['enabled_boards']:
                return
            now = self.clock()
            if not self._claim_tick(board, now):
                return
            evaluated_at = datetime.now(UTC)
            readings = self.usage.evaluate(evaluated_at, tick=now)
            with self.board_api(board) as store:
                store.apply(self.config, readings, evaluated_at)
        except (Exception, SystemExit):
            LOG.warning('Budget guard dispatch evaluation unavailable; Kanban continues.')
