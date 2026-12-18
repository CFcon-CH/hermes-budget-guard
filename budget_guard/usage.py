"""Hermes usage adapter. Only the dispatcher schedules a core refresh."""

import logging
from threading import RLock

from .config import RUNTIMES
from .states import Reading, evaluate_snapshot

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

    def _read(self, runtime, now, tick):
        provider = self.config['providers'].get(runtime)
        snapshot, stale = None, False
        history = self._history.setdefault(runtime, {})
        try:
            if runtime != 'local' and provider:
                core = self.cache()
                snapshot = core.cached_account_usage(provider)
                stale = snapshot is not None and core.snapshot_is_stale(snapshot)
                if snapshot is None or stale or not snapshot.available:
                    self._schedule(core, provider, tick)
            reading = evaluate_snapshot(runtime, provider, snapshot, stale, self.config, now, history)
        except (Exception, SystemExit):
            LOG.warning('Hermes usage cache or refresh unavailable.')
            reading = Reading('unknown', provider, warnings=('Hermes usage cache or refresh unavailable.',))
        if not reading.windows:
            history.clear()
        return reading

    def evaluate(self, now, *, tick=None):
        with self._lock:
            mapped = set(self.config['profiles'].values()) | self.config['advisor_reroute'].keys()
            return {runtime: self._read(runtime, now, tick) for runtime in RUNTIMES if runtime in mapped}
