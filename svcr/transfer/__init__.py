"""Pluggable recorded-file transfer (rec_path -> target_path).

Add a new method by subclassing TransferStrategy and decorating it with @register.
The method is selected globally with config.recording.transfer_method.
"""
from .base import TransferStrategy, available_methods, create, effective, probe_all, register  # noqa: F401
from . import copy as _copy  # noqa: F401  (registers "copy")
from . import bmx as _bmx  # noqa: F401  (registers "bmx": bmxtranswrap rewrap)
