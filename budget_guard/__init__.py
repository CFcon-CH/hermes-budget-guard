"""Hermes Budget Guard plugin."""

from .config import load
from .status_tool import register_status
from .usage import Usage

__version__ = '0.1.0'


def register(ctx):
    config = load(ctx.get_config)
    register_status(ctx, Usage(config))
