"""Hermes usage adapter. Only the dispatcher schedules a core refresh."""

import logging
from threading import RLock

from .config import RUNTIMES
from .errors import is_host_shutdown
from .states import Reading, evaluate_snapshot, utc

LOG = logging.getLogger(__name__)


def _core_cache():
    from agent import account_usage_cache

    return account_usage_cache


class Usage:
    def __init__(self, config, cache=_core_cache):
        self.config = config
        self.cache = cache
        self._attempts = {}
        self._history = {}
        self._lock = RLock()

    def _schedule(self, core, provider, tick):
        if tick is not None and tick - self._attempts.get(provider, float('-inf')) >= self.config['refresh_min_seconds']:
            self._attempts[provider] = tick
            core.refresh_account_usage_async([provider])

    def _refresh_due(self, snapshot, stale, now):
        if snapshot is None or stale or not snapshot.available:
            return True
        age = (now - utc(snapshot.fetched_at)).total_seconds()
        return age >= self.config['refresh_min_seconds']

    def _read(self, runtime, now, tick):
        provider = self.config['providers'].get(runtime)
        snapshot, stale = None, False
        history = self._history.setdefault(runtime, {})
        try:
            if runtime != 'local' and provider:
                core = self.cache()
                snapshot = core.cached_account_usage(provider)
                stale = snapshot is not None and core.snapshot_is_stale(snapshot)
                if tick is not None and self._refresh_due(snapshot, stale, now):
                    self._schedule(core, provider, tick)
            reading = evaluate_snapshot(runtime, provider, snapshot, stale, self.config, now, history)
        except (Exception, SystemExit) as error:
            if is_host_shutdown(error):
                raise
            LOG.warning('Hermes usage cache or refresh unavailable.')
            reading = Reading('unknown', provider, warnings=('Hermes usage cache or refresh unavailable.',),
                              cache_gap=True)
        if not reading.windows and not reading.cache_gap:
            history.clear()
        return reading

    def evaluate(self, now, *, tick=None):
        with self._lock:
            mapped = self.config.runtimes
            return {runtime: self._read(runtime, now, tick) for runtime in RUNTIMES if runtime in mapped}
