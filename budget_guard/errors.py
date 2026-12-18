"""Distinguish Hermes configuration failures from a host shutdown."""

import sys


def is_host_shutdown(error):
    if not isinstance(error, SystemExit):
        return False
    # Hermes' recoverable backend failure is a SystemExit subclass. If it was
    # raised, its module is already loaded; do not import or read config here.
    backend = sys.modules.get('hermes_cli.config_backend')
    return not isinstance(error, getattr(backend, 'ConfigBackendUnavailable', ()))