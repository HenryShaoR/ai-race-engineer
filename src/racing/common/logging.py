"""Structured logging setup for sampler and app processes."""

from __future__ import annotations

import logging
import sys


def configure_logging(level: str = "INFO", process_name: str = "racing") -> logging.Logger:
    """Configure root package logging and return the process logger."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger = logging.getLogger("racing")
    logger.setLevel(numeric_level)

    fmt = f"%(asctime)s | %(levelname)-7s | {process_name} | %(name)s | %(message)s"
    formatter = logging.Formatter(fmt=fmt, datefmt="%Y-%m-%d %H:%M:%S")

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    else:
        for existing in logger.handlers:
            existing.setFormatter(formatter)

    logger.propagate = False
    return logging.getLogger(f"racing.{process_name}")
