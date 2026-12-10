"""Code version stamp for the journal and the outbox packets."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Mapping


def code_version(env: Mapping[str, str] = os.environ) -> str:
    """Return the build commit: ``BOOK_BUILD_COMMIT`` when set (the container
    image bakes it in), else the short git commit of this checkout, else
    "unknown".  Never raises, because a missing stamp must not stop a run."""
    stamp = (env.get("BOOK_BUILD_COMMIT") or "").strip()
    if stamp:
        return stamp
    try:
        result = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                cwd=Path(__file__).resolve().parent, capture_output=True,
                                text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "unknown"
