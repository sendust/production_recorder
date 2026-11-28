"""Which code is running: the git commit of the source tree, read once when the server starts.

The UI shows it (main page, settings, gang) so an operator can tell whether a restart picked
up the latest code. The server may run as root on a tree owned by another user, so git is
called with safe.directory to avoid its "dubious ownership" refusal.
"""
from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime

SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(*args: str) -> str:
    r = subprocess.run(["git", "-c", f"safe.directory={SRC_DIR}", "-C", SRC_DIR, *args],
                       capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"git {args[0]} failed")
    return r.stdout.strip()


def read_build() -> dict:
    """{"commit", "short", "date" (ISO, committer time), "subject", "dirty", "started"}.
    commit is None when the tree is not a git checkout (or git is missing)."""
    out = {"commit": None, "short": None, "date": None, "subject": "", "dirty": False,
           "started": datetime.fromtimestamp(time.time()).astimezone().isoformat(timespec="seconds"),
           "error": ""}
    try:
        h, short, date, subject = _git("log", "-1", "--format=%H%n%h%n%cI%n%s").split("\n", 3)
        out.update(commit=h, short=short, date=date, subject=subject)
        # tracked files changed after that commit: the running code is not exactly the commit
        out["dirty"] = bool(_git("status", "--porcelain", "--untracked-files=no"))
    except Exception as e:    # no git, not a checkout, timeout
        out["error"] = str(e)[:200]
    return out


BUILD = read_build()
