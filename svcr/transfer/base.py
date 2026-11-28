from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Dict, List, Type

_REGISTRY: Dict[str, Type["TransferStrategy"]] = {}


def register(cls: Type["TransferStrategy"]) -> Type["TransferStrategy"]:
    _REGISTRY[cls.method] = cls
    return cls


def available_methods() -> List[dict]:
    return [{"method": k, "available": v.available, "description": v.description,
             "detail": getattr(v, "detail", "")} for k, v in _REGISTRY.items()]


def probe_all(logger: logging.Logger) -> None:
    """Check the external tools of every method once at server start and log the result."""
    for cls in _REGISTRY.values():
        probe = getattr(cls, "probe", None)
        if probe is not None:
            probe(logger)


def effective(method: str) -> str:
    """The method create() will really use ('copy' when the requested one is unavailable)."""
    cls = _REGISTRY.get(method)
    return method if cls is not None and cls.available else "copy"


def create(method: str, channel_name: str, logger: logging.Logger,
           min_free_gb: float) -> "TransferStrategy":
    if effective(method) != method:
        logger.warning("[%s] transfer method '%s' not available, falling back to 'copy'",
                       channel_name, method)
    return _REGISTRY[effective(method)](channel_name, logger, min_free_gb)


class TransferStrategy(ABC):
    """Lifecycle contract driven by the channel thread:

    segment_opened(src, dst_dir, limit_mbps)  ffmpeg started writing src (growing file);
                                  limit_mbps > 0 caps the copy rate (catch-up transfers)
    segment_closed(src)           ffmpeg finished src (segment rollover or stop)
    status()                      JSON-able progress for the UI
    clear_finished()              forget finished/failed jobs (new recording session)
    shutdown()                    server exit
    Implementations must never block the caller: do the I/O on their own thread(s).
    """
    method = "base"
    available = False
    description = ""

    def __init__(self, channel_name: str, logger: logging.Logger, min_free_gb: float):
        self.channel_name = channel_name
        self.log = logger
        self.min_free_gb = min_free_gb

    @abstractmethod
    def segment_opened(self, src: str, dst_dir: str, limit_mbps: float = 0.0) -> None: ...

    @abstractmethod
    def segment_closed(self, src: str) -> None: ...

    @abstractmethod
    def status(self) -> dict: ...

    @abstractmethod
    def shutdown(self) -> None: ...

    def clear_finished(self) -> None:
        pass
