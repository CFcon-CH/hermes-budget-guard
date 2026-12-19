"""Validate operator settings without importing Hermes."""

import logging
import math
import re
from dataclasses import dataclass
from string import Formatter

LOG = logging.getLogger(__name__)
RUNTIMES = ('claude', 'codex', 'local')
LEVELS = ('ok', 'watch', 'warn', 'critical', 'exhausted')
TITLE = 'Budget: {runtime} {state}, {left} % {window} left, reset {reset_local}'
REVIEW_PATTERNS = [r'^\s*review\b', r'^\s*zweitmeinung\b', r'^\s*second opinion\b']
DEFAULTS = {
    'profiles': {}, 'providers': {'codex': 'openai-codex'}, 'fallback': {},
    'thresholds': dict(zip(LEVELS[1:], (60, 75, 90, 100))),
    'window_lengths': dict.fromkeys(('session', 'current session'), 18000)
    | dict.fromkeys(('weekly', 'current week', 'week'), 604800),
    'hub_profile': 'default', 'reserved_profiles': [], 'advisor_parameter': 'option',
    'advisor_reroute': {}, 'refresh_min_seconds': 300, 'evaluate_every_seconds': 60,
    'hysteresis_percent': 2, 'enabled_boards': [], 'notice_title': TITLE,
    'profile_models': {}, 'review_patterns': REVIEW_PATTERNS, 'forecast_mode': 'warn',
    'credits_mode': dict.fromkeys(RUNTIMES, 'never'), 'credits_reserve': 5000,
}


def slug(value):
    return isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value) is not None


def model_key(value):
    return value.strip().lower() if isinstance(value, str) else ''


def model(value):
    return slug(model_key(value))


def number(value):
    return type(value) in (int, float) and -math.inf < value < math.inf


def positive_int(value):
    return type(value) is int and 0 < value <= 2**31 - 1


def runtime(value):
    return value in RUNTIMES


def slug_list(value):
    return isinstance(value, list) and all(map(slug, value))


def advisor_map(value):
    return isinstance(value, dict) and all(slug(k) and slug(v) for k, v in value.items())


def window_label(value):
    return isinstance(value, str) and bool(value.strip())


def thresholds(value):
    if not isinstance(value, dict) or value.keys() != DEFAULTS['thresholds'].keys():
        return False
    values = [value[key] for key in LEVELS[1:]]
    return all(map(number, values)) and 0 < values[0] < values[1] < values[2] < values[3] <= 100


def title(value):
    if not isinstance(value, str) or not value.strip() or '\n' in value or '\r' in value:
        return False
    try:
        return all(field is None or (field in ('runtime', 'state', 'left', 'window', 'reset_local')
                                     and not spec and conversion is None)
                   for _, field, spec, conversion in Formatter().parse(value))
    except ValueError:
        return False


def review_patterns(value):
    if not isinstance(value, list) or not all(map(window_label, value)):
        return False
    try:
        for pattern in value:
            re.compile(pattern, re.IGNORECASE)
    except (re.error, OverflowError):
        return False
    return True


MAPPINGS = {
    'profiles': (slug, runtime), 'providers': (runtime, slug), 'fallback': (runtime, slug_list),
    'window_lengths': (window_label, positive_int), 'advisor_reroute': (runtime, advisor_map),
    'profile_models': (slug, model),
    'credits_mode': (runtime, lambda value: value in ('use', 'reserve', 'never')),
}
VALIDATORS = {
    'thresholds': thresholds, 'hub_profile': slug, 'reserved_profiles': slug_list,
    'advisor_parameter': slug, 'refresh_min_seconds': positive_int,
    'evaluate_every_seconds': positive_int, 'enabled_boards': slug_list,
    'hysteresis_percent': lambda v: number(v) and 0 <= v <= 100, 'notice_title': title,
    'review_patterns': review_patterns,
    'forecast_mode': lambda value: value in ('warn', 'raise'),
    'credits_reserve': lambda value: number(value) and value >= 0,
}


@dataclass(frozen=True)
class Config:
    values: dict
    warnings: tuple[str, ...]

    def __getitem__(self, key):
        return self.values[key]

    @property
    def runtimes(self):
        return set(self['profiles'].values()) | self['advisor_reroute'].keys()

    def protected(self, profile):
        return profile == self['hub_profile'] or profile in self['reserved_profiles']


def _mapping(value, key):
    if not isinstance(value, dict):
        return dict(DEFAULTS[key]), False
    key_ok, value_ok = MAPPINGS[key]
    clean = {k: v for k, v in value.items() if key_ok(k) and value_ok(v)}
    return DEFAULTS[key] | clean, len(clean) == len(value)


def load(get):
    values, warnings = {}, []
    for key, default in DEFAULTS.items():
        value = get(key, default)
        if key in MAPPINGS:
            value, valid = _mapping(value, key)
        else:
            valid = VALIDATORS[key](value)
            value = value if valid else default
        values[key] = value
        if not valid:
            warning = f'Invalid budget guard setting: {key}; ignored invalid values.'
            warnings.append(warning)
            LOG.warning(warning)
    return Config(values, tuple(warnings))
