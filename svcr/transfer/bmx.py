"""Placeholder for a bmxtranswrap based growing-file transfer.

Not implemented yet (available=False, so create() falls back to "copy").
Implementation sketch (from the previous svcr2026):
  segment_opened -> spawn `bmxtranswrap -t op1a --growing ... -o <dst> <src>` in a
                    worker thread with real-time pacing; watch its stderr for progress
  segment_closed -> let bmxtranswrap reach EOF of the finished source and exit; retry on failure
  status         -> per-file progress, same shape as CopyTransfer.status()
"""
from __future__ import annotations

import shutil

from .base import TransferStrategy, register


@register
class BmxTranswrapTransfer(TransferStrategy):
    method = "bmx"
    available = False
    description = "bmxtranswrap growing-file rewrap (not implemented yet)"
    binary = shutil.which("bmxtranswrap")

    def segment_opened(self, src: str, dst_dir: str, limit_mbps: float = 0.0) -> None:
        raise NotImplementedError

    def segment_closed(self, src: str) -> None:
        raise NotImplementedError

    def status(self) -> dict:
        return {"method": self.method, "jobs": []}

    def shutdown(self) -> None:
        pass
