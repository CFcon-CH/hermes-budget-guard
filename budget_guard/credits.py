"""Normalize only structured credit fields; Claude data never authorizes routing."""

import re
from decimal import Decimal, InvalidOperation

MISSING = {'codex': 'Codex credits missing or invalid.', 'claude': 'Claude credit data missing or invalid.'}


def _object(value):
    if not isinstance(value, dict):
        raise TypeError('Expected credit object')
    return value


def _flag(value):
    if type(value) is not bool:
        raise ValueError('Expected credit flag')
    return value


def _amount(value):
    if type(value) not in (str, int, float):
        raise ValueError('Expected credit amount')
    parsed = Decimal(str(value))
    if not parsed.is_finite() or parsed < 0:
        raise ValueError('Expected finite nonnegative credit amount')
    return str(parsed)


def _message_range(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError('Expected approximate message range')
    if not all(type(item) is int and item >= 0 for item in value):
        raise ValueError('Expected nonnegative message counts')
    return list(value)


def _fields(value, converters):
    return {key: parse(value[key]) for key, parse in converters.items() if value.get(key) is not None}


def _codex(raw):
    value = _object(raw.get('credits'))
    flags = {key: _flag(value.get(key)) for key in ('has_credits', 'unlimited', 'overage_limit_reached')}
    balance = value.get('balance')
    if balance is None and flags['has_credits'] and not flags['unlimited']:
        raise ValueError('Missing credit balance')
    ranges = _fields(value, dict.fromkeys(('approx_local_messages', 'approx_cloud_messages'), _message_range))
    return flags | {'balance': _amount(balance) if balance is not None else None} | ranges


def _currency(value):
    if not isinstance(value, str) or re.fullmatch('[A-Z]{3}', value) is None:
        raise ValueError('Expected three-letter currency')
    return value


def _extra_usage(raw):
    value = _object(raw)
    fields = _fields(value, {'used_credits': _amount, 'monthly_limit': _amount, 'currency': _currency})
    return {'is_enabled': _flag(value.get('is_enabled'))} | fields


def _money(raw):
    value = _object(raw)
    exponent = value.get('exponent', 2)
    if type(exponent) is not int or not 0 <= exponent <= 6:
        raise ValueError('Invalid spend exponent')
    return {'amount_minor': _amount(value.get('amount_minor')), 'exponent': exponent} | _fields(
        value, {'currency': _currency})


def _spend(raw):
    value = _fields(_object(raw), {'used': _money, 'limit': _money})
    if not value:
        raise ValueError('Missing spend figures')
    return value


def read_credits(runtime, raw):
    try:
        value = _object(raw)
        credits = _codex(value) if runtime == 'codex' else _fields(
            value, {'extra_usage': _extra_usage, 'spend': _spend})
        return (credits, ()) if credits else (None, (MISSING[runtime],))
    except (InvalidOperation, TypeError, ValueError):
        return None, (MISSING[runtime],)


def can_use_credits(runtime, reading, config):
    credits = reading.credits
    if runtime != 'codex' or not credits or not credits['has_credits'] or credits['overage_limit_reached']:
        return False
    if not any(window.used_percent >= 100 for window in reading.windows):
        return False
    return credits['unlimited'] or Decimal(credits['balance']) > Decimal(str(config['credits_reserve']))