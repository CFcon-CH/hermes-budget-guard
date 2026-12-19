"""Fail-open adapters for the tool and dispatcher lifecycle hooks."""

import logging
from datetime import UTC, datetime
from threading import Lock
from time import monotonic

from .errors import is_host_shutdown
from .kanban import board_slug, open_board, read_board_readings, read_parent_assignees
from .routing import (
    LIMITED,
    MARK,
    REVIEW_NOTE,
    assignment_note,
    choose_target,
    is_review,
    profile_reading,
    rewrite_advisors,
    routing_state,
)
from .states import forecast_warnings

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
                return self._create(args, readings, board)
            before = args.get('tasks')
            after = rewrite_advisors(before, readings, self.config)
            if before != after:
                return {'action': 'modify', 'args': {'tasks': after}}
            return None
        except (Exception, SystemExit) as error:
            if is_host_shutdown(error):
                raise
            LOG.warning('Budget guard tool routing unavailable; arguments unchanged.')
            return None

    def _create(self, args, readings, board):
        assignee = args.get('assignee')
        if not isinstance(assignee, str):
            return None
        body = args.get('body')
        if body is not None and not isinstance(body, str):
            return None  # Let the native schema/handler reject invalid input.
        parents = args.get('parents') or ()
        profile = assignee.strip().lower()
        if is_review(args.get('title'), body, bool(parents), self.config):
            if profile not in self.config['profiles'] or self.config.protected(profile):
                return None
            reading = profile_reading(profile, readings, self.config)
            state = routing_state(reading, self.config, self.config['profiles'][profile])
            return self._annotate(body, REVIEW_NOTE) if state in LIMITED else None
        decision = choose_target(profile, readings, self.config,
                                 parents=read_parent_assignees(board, parents))
        notes = list(forecast_warnings(decision.reading))
        if decision.target or decision.warning:
            notes.insert(0, assignment_note(profile, decision))
        if not notes:
            return None
        return self._annotate(body, '\n'.join(f'{MARK} {note}' for note in notes), decision.target)

    @staticmethod
    def _annotate(body, note, target=None):
        changes = {'body': f'{body}\n\n{note}' if body else note}
        if target:
            changes['assignee'] = target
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
        except (Exception, SystemExit) as error:
            if is_host_shutdown(error):
                raise
            LOG.warning('Budget guard dispatch evaluation unavailable; Kanban continues.')
