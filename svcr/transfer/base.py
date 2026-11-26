from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Dict, List, Type

_REGISTRY: Dict[str, Type["TransferStrategy"]] = {}


def register(cls: Type["TransferStrategy"]) -> Type["TransferStrategy"]:
    _REGISTRY[cls.method] = cls
    return cls


def available_methods() -> List[dict]:
    return [{"method": k, "available": v.available, "description": v.description}
            for k, v in _REGISTRY.items()]


def create(method: str, channel_name: str, logger: logging.Logger,
           min_free_gb: float) -> "TransferStrategy":
    cls = _REGISTRY.get(method)
    if cls is None or not cls.available:
        logger.warning("[%s] transfer method '%s' not available, falling back to 'copy'",
                       channel_name, method)
        cls = _REGISTRY["copy"]
    return cls(channel_name, logger, min_free_gb)


class TransferStrategy(ABC):
    """Lifecycle contract driven by the channel thread:

    segment_opened(src, dst_dir)  ffmpeg started writing src (growing file)
    segment_closed(src)           ffmpeg finished src (segment rollover or stop)
    status()                      JSON-able progress for the UI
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
    def segment_opened(self, src: str, dst_dir: str) -> None: ...

    @abstractmethod
    def segment_closed(self, src: str) -> None: ...

    @abstractmethod
    def status(self) -> dict: ...

    @abstractmethod
    def shutdown(self) -> None: ...
