"""Serialize only allowlisted status fields."""

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime

from .errors import is_host_shutdown
from .routing import display_state
from .states import forecast_warnings

LOG = logging.getLogger(__name__)
SCHEMA = {'name': 'budget_status', 'description': 'Read current runtime budget states without refreshing usage.',
          'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}


def _iso(value):
    return value.isoformat() if value is not None else None


def _reading_payload(reading, state, profiles):
    windows = [asdict(window) | {'reset_at': _iso(window.reset_at)} for window in reading.windows]
    return {'state': state, 'provider': reading.provider, 'fetched_at': _iso(reading.fetched_at),
            'stale': reading.stale, 'windows': windows, 'warnings': reading.warnings + forecast_warnings(reading),
            'profiles': profiles, 'credits': reading.credits}


def status_json(usage, now):
    config = usage.config
    try:
        runtimes = {}
        for runtime, reading in usage.evaluate(now).items():
            profiles = {p: display_state(runtime, reading.for_model(config['profile_models'].get(p)), config)
                        for p, r in config['profiles'].items() if r == runtime}
            account_state = display_state(runtime, reading.for_model(None), config)
            runtimes[runtime] = _reading_payload(reading, account_state, profiles)
        return json.dumps({'evaluated_at': _iso(now), 'runtimes': runtimes, 'warnings': config.warnings})
    except (Exception, SystemExit) as error:
        if is_host_shutdown(error):
            raise
        LOG.warning('Budget status evaluation failed.')
        return json.dumps({'ok': False, 'error': 'Budget status unavailable.'})


def register_status(ctx, usage):
    ctx.register_tool(name='budget_status', toolset='budget-guard', schema=SCHEMA,
                      handler=lambda _args, **_kw: status_json(usage, datetime.now(UTC)),
                      check_fn=lambda: True)
