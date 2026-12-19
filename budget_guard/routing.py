"""Pure routing; never translate model/provider pins or review requests."""

import re
from dataclasses import dataclass

from .config import LEVELS
from .credits import can_use_credits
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


def routing_state(reading, config, runtime=None):
    if not reading.windows:
        return reading.state
    # Display states can reflect a forecast or hysteresis. Only measured use can route work.
    percent = max(w.used_percent for w in reading.windows)
    state = LEVELS[severity(percent, config)]
    if state == 'exhausted' and config['credits_mode'].get(runtime) == 'use' and can_use_credits(runtime, reading, config):
        return 'on_credits'
    return state


def display_state(runtime, reading, config):
    return 'on_credits' if routing_state(reading, config, runtime) == 'on_credits' else reading.state


def _reserved_credits(runtime, state, reading, config):
    return state == 'exhausted' and config['credits_mode'].get(runtime) == 'reserve' and can_use_credits(runtime, reading, config)


def _candidate_profiles(profile, runtime, config, excluded, parents):
    preferred = config['advisor_reroute'].get(runtime, {}).get(profile)
    candidates = ([preferred] if preferred else []) + config['fallback'].get(runtime, [])
    parent_runtimes = {config['profiles'].get(parent) for parent in parents}
    for target in candidates:
        if target == profile or target in excluded or config.protected(target):
            continue
        target_runtime = config['profiles'].get(target)
        if target_runtime not in parent_runtimes:
            yield target, target_runtime


def _fallback(profile, runtime, readings, config, excluded, parents):
    reserve_target = None
    for target, target_runtime in _candidate_profiles(profile, runtime, config, excluded, parents):
        reading = profile_reading(target, readings, config)
        state = routing_state(reading, config, target_runtime)
        if state in HEALTHY or state == 'on_credits':
            return target, None
        if reserve_target is None and _reserved_credits(target_runtime, state, reading, config):
            reserve_target = target
    return None, reserve_target


def choose_target(profile, readings, config, excluded=(), *, parents=()):
    runtime = config['profiles'].get(profile)
    if runtime is None or config.protected(profile):
        return Decision()
    reading = profile_reading(profile, readings, config)
    state = routing_state(reading, config, runtime)
    if state == 'unknown':
        return Decision(warning='usage unknown; assignment unchanged', reading=reading)
    if state not in LIMITED:
        return Decision(reading=reading)
    target, reserve = _fallback(profile, runtime, readings, config, excluded, parents)
    if target:
        return Decision(target=target, reading=reading)
    if _reserved_credits(runtime, state, reading, config):
        return Decision(reading=reading)
    if reserve:
        return Decision(target=reserve, reading=reading)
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
