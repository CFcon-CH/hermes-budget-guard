"""Board notice policy and presentation without direct Hermes imports."""

import json
from dataclasses import replace

from .config import model_key
from .credits import MISSING
from .routing import describe_window, display_state
from .states import worst

OWNER = 'hermes-budget-guard'


def notice_reading(runtime, reading, config):
    profiles = {p for p, r in config['profiles'].items() if r == runtime}
    profiles.update(config['advisor_reroute'].get(runtime, {}))
    models = {model_key(config['profile_models'].get(p)) for p in profiles} - {''}
    windows = tuple(w for w in reading.windows if w.scope == 'account' or w.model in models)
    window = worst(windows)
    relevant = replace(reading, state=window.state, windows=windows) if window else reading
    return replace(relevant, state=display_state(runtime, relevant, config))


def notice_text(runtime, reading, config):
    left, window, reset = describe_window(reading)
    title = config['notice_title'].format(runtime=runtime, state=reading.state, left=left,
                                          window=window, reset_local=reset)
    body = f'Budget guard: {runtime} is {reading.state}. This blocked card is informational; do not unblock it.'
    if runtime in MISSING:
        summary = json.dumps(reading.credits, sort_keys=True) if reading.credits is not None else MISSING[runtime]
        body += f'\n\n{runtime} credits: {summary}'
    return title, body
