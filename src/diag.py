"""Diagnostics for the last-resort exception handlers.

The services answer such failures with a generic 500, which is right for the client
but leaves the operator blind. This writes the exception TYPE and WHERE it happened
to the log (stderr -> the journal). The exception message is left out by default
because it can carry request data; set ``RITSU_LOG_EXCEPTION_MESSAGES=1`` (for
example in a systemd drop-in while diagnosing) to include a truncated message.
"""

from __future__ import annotations

import logging
import os
import traceback
from pathlib import Path


def describe(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)[-4:]
    where = " <- ".join(
        f"{Path(f.filename).name}:{f.lineno} in {f.name}" for f in reversed(frames)
    )
    text = f"{type(exc).__name__} at {where or 'unknown'}"
    if os.environ.get("RITSU_LOG_EXCEPTION_MESSAGES") == "1":
        text += f": {str(exc)[:200]}"
    return text


def log_internal_error(component: str, exc: BaseException) -> None:
    logging.getLogger(f"ritsu.{component}").error("internal error: %s", describe(exc))
