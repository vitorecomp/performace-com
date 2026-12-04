"""UTC structured logging helpers for the runner and host agents."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path


class _UtcFormatter(logging.Formatter):
    """Format log timestamps in UTC ISO-8601."""

    converter = time.gmtime

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)sZ [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )


def setup_logging(
    *,
    verbose: bool = False,
    log_file: Path | None = None,
    name: str = "perfbench",
) -> logging.Logger:
    """Configure logger with stderr output and optional DEBUG-level file log."""
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    formatter = _UtcFormatter()
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(formatter)
    logger.addHandler(console)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


def get_logger(name: str = "perfbench") -> logging.Logger:
    """Return a child logger under perfbench (or the root perfbench logger)."""
    if name == "perfbench" or name.startswith("perfbench."):
        return logging.getLogger(name)
    return logging.getLogger(f"perfbench.{name}")
