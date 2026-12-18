"""Pure routing; never translate model/provider pins or review requests."""

import re
from dataclasses import dataclass

from .config import LEVELS
from .states import Reading, severity, worst

LIMITED = ('critical', 'exhausted')
HEALTHY = ('ok', 'watch', 'warn')
MARK = '[budget-guard]'
REVIEW_NOTE = f'{MARK} review work, not rerouted'
UNKNOWN = Reading('unknown')


@dataclass(frozen=True)
class Decision:
    target: str | None = None
    warning: str | None = None
    reading: Reading = UNKNOWN


def profile_reading(profile, readings, config):
    runtime = config['profiles'].get(profile)
    if runtime == 'local':
        return Reading('ok')
    return readings.get(runtime, UNKNOWN).for_model(config['profile_models'].get(profile))


def is_review(title, body, linked, config):
    texts = (title, body) if linked else (title,)
    return any(re.search(pattern, text or '', re.IGNORECASE)
               for pattern in config['review_patterns'] for text in texts)


def routing_state(reading, config):
    if not reading.windows:
        return reading.state
    # Display states can reflect a forecast or hysteresis. Only measured use can route work.
    percent = max(w.used_percent for w in reading.windows)
    return LEVELS[severity(percent, config)]


def choose_target(profile, readings, config, excluded=(), *, parents=()):
    runtime = config['profiles'].get(profile)
    if runtime is None or config.protected(profile):
        return Decision()
    reading = profile_reading(profile, readings, config)
    state = routing_state(reading, config)
    if state == 'unknown':
        return Decision(warning='usage unknown; assignment unchanged', reading=reading)
    if state not in LIMITED:
        return Decision(reading=reading)
    preferred = config['advisor_reroute'].get(runtime, {}).get(profile)
    candidates = ([preferred] if preferred else []) + config['fallback'].get(runtime, [])
    parent_runtimes = {config['profiles'].get(parent) for parent in parents}
    for target in candidates:
        if target == profile or target in excluded or config.protected(target):
            continue
        if config['profiles'].get(target) in parent_runtimes:
            continue
        if routing_state(profile_reading(target, readings, config), config) in HEALTHY:
            return Decision(target=target, reading=reading)
    return Decision(warning='no available fallback; assignment unchanged', reading=reading)


def _rewrite_task(task, param, options, reading, config):
    if not isinstance(task, dict) or not isinstance(task.get(param), str):
        return task
    source = task[param]
    target = options.get(source)
    if target and target != source and routing_state(reading.for_model(config['profile_models'].get(source)), config) in LIMITED:
        return task | {param: target}
    return task


def rewrite_advisors(tasks, readings, config):
    if not isinstance(tasks, list):
        return tasks
    reading = readings.get('claude', UNKNOWN)
    options = config['advisor_reroute'].get('claude', {})
    param = config['advisor_parameter']
    return [_rewrite_task(task, param, options, reading, config) for task in tasks]


def describe_window(reading):
    window = worst(reading.windows)
    if window is None:
        return 'n/a', 'window', 'unknown'
    reset = window.reset_at.astimezone().strftime('%a %H:%M %Z') if window.reset_at else 'unknown'
    return f'{100 - window.used_percent:g}', window.label.lower(), reset


def assignment_note(profile, decision):
    _, label, reset = describe_window(decision.reading)
    change = f'{profile} -> {decision.target}' if decision.target else f'{profile}: {decision.warning}'
    return f'{change}; {decision.reading.state}, {label}, reset {reset}.'
