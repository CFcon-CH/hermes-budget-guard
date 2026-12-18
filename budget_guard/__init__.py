"""Hermes Budget Guard plugin."""

from .config import load
from .hooks import Guard
from .status_tool import register_status
from .usage import Usage

__version__ = '0.1.0'


def register(ctx):
    config = load(ctx.get_config)
    usage = Usage(config)
    guard = Guard(config, usage)
    ctx.register_hook('pre_tool_call', guard.pre_tool_call)
    ctx.register_hook('on_kanban_dispatch_tick', guard.tick)
    register_status(ctx, usage)
