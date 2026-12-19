"""Pure budget classification, with separate account and model limits."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from .config import LEVELS, model_key, number, slug
from .credits import read_credits

LABELS = {name.lower(): name for name in ('Session', 'Weekly', 'Current session', 'Current week', 'Week')}


def utc(value):
    if not isinstance(value, datetime):
        return None
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def project(used_percent, reset_at, window_seconds, now):
    reset = utc(reset_at)
    if reset is None or not window_seconds or used_percent <= 0:
        return False
    remaining = (reset - utc(now)).total_seconds()
    elapsed = window_seconds - remaining
    return remaining > 0 and elapsed > 0 and used_percent * window_seconds / elapsed >= 100


def severity(percent, config, previous=None, forecast=False):
    limits = [config['thresholds'][key] for key in LEVELS[1:]]
    level = min(len(limits), sum(percent >= limit for limit in limits) + forecast)
    if previous is not None and level < previous:
        boundary = max(0, previous - 1 - forecast)
        if percent > limits[boundary] - config['hysteresis_percent']:
            return previous
    return level


@dataclass(frozen=True)
class Window:
    label: str
    scope: str
    used_percent: float
    reset_at: datetime | None
    state: str
    forecast_raised: bool
    model: str = ''
    projected_full: bool = False


@dataclass(frozen=True)
class Reading:
    state: str
    provider: str | None = None
    fetched_at: datetime | None = None
    stale: bool = False
    windows: tuple[Window, ...] = ()
    warnings: tuple[str, ...] = ()
    cache_gap: bool = False
    credits: dict | None = None

    def relevant(self, model=''):
        return tuple(w for w in self.windows if w.scope == 'account' or (model and w.model == model))

    def for_model(self, model):
        windows = self.relevant(model_key(model))
        best = worst(windows)
        return replace(self, windows=windows, state=best.state if best else self.state)


def worst(windows):
    return max(windows, key=lambda w: (LEVELS.index(w.state), w.used_percent), default=None)


def forecast_warnings(reading):
    return tuple(sorted({f'{w.label.lower()} projected full before reset ({w.reset_at:%a %H:%M UTC, %Y-%m-%d})'
                         for w in reading.windows if w.projected_full and w.reset_at is not None}))


def _scoped_models(limits):
    models = set()
    for item in limits or ():
        if not isinstance(item, dict) or item.get('kind') != 'weekly_scoped':
            continue
        scope = item.get('scope')
        if isinstance(scope, dict):
            model = scope.get('model')
            if isinstance(model, dict):
                model = model.get('display_name')
            models.add(model_key(model))
    return models - {''}


def _scope(window, models, infer):
    family, _, suffix = window.label.lower().rpartition(' ')
    family = family if suffix == 'week' and slug(family) else ''
    scoped = window.scope == 'model' or family in models or (infer and family not in ('', 'current'))
    return ('model', family) if scoped else ('account', '')


def _length(label, config):
    lengths = config['window_lengths']
    key = label.lower()
    return lengths.get(key, lengths.get('week') if key.endswith(' week') else None)


def _window(window, models, infer, config, now, history):
    scope, family = _scope(window, models, infer)
    label = f'{family.title()} week' if family else LABELS.get(window.label.lower(), 'Other window')
    key = (scope, family, window.label.lower())
    reset = utc(window.reset_at)
    projected = window.used_percent < 100 and project(window.used_percent, reset, _length(window.label, config), now)
    forecast = config['forecast_mode'] == 'raise' and projected
    base = severity(window.used_percent, config)
    level = severity(window.used_percent, config, history.get(key), forecast)
    return key, level, Window(label, scope, window.used_percent, reset, LEVELS[level],
                              forecast and base < 4, family, projected)


def _limits(snapshot):
    if isinstance(snapshot.raw, dict) and isinstance(snapshot.raw.get('limits'), list):
        return snapshot.raw['limits'] or None
    return None


def _unreliable(snapshot, limits):
    return snapshot.source == 'oauth_usage_api' or (
        snapshot.source == 'claude_code_get_usage' and snapshot.raw is not None and limits is None)


def _known_reading(provider, snapshot, config, now, history):
    limits = _limits(snapshot)
    if _unreliable(snapshot, limits):
        return Reading('unknown', provider, utc(snapshot.fetched_at), warnings=('Unreliable usage source.',))
    models = _scoped_models(limits)
    infer = snapshot.source == 'claude_code_get_usage' and snapshot.raw is None
    windows, next_history = [], {}
    for window in snapshot.windows:
        value = window.used_percent
        if value is None:
            continue
        if not number(value) or not 0 <= value <= 100:
            return Reading('unknown', provider, utc(snapshot.fetched_at), warnings=('Invalid usage percentage.',))
        key, level, normalized = _window(window, models, infer, config, now, history)
        next_history[key] = level
        windows.append(normalized)
    history.clear()
    history.update(next_history)
    best = worst(w for w in windows if w.scope == 'account')
    state = best.state if best else 'unknown'
    warnings = () if best else ('No usable account window.',)
    return Reading(state, provider, utc(snapshot.fetched_at), windows=tuple(windows), warnings=warnings)


def evaluate_snapshot(runtime, provider, snapshot, stale, config, now, history=None):
    if runtime == 'local':
        return Reading('ok')
    if not provider:
        return Reading('unknown', warnings=('No usage provider configured.',))
    if snapshot is None:
        return Reading('unknown', provider, warnings=('No cached usage snapshot.',), cache_gap=True)
    if stale or not snapshot.available:
        warning = 'Stale usage snapshot.' if stale else 'Usage snapshot unavailable.'
        return Reading('unknown', provider, utc(snapshot.fetched_at), stale, warnings=(warning,), cache_gap=True)
    reading = _known_reading(provider, snapshot, config, now, {} if history is None else history)
    credits, warnings = read_credits(runtime, snapshot.raw)
    return replace(reading, credits=credits, warnings=reading.warnings + warnings)
