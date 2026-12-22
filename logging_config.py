"""Logging setup with secret redaction.

Every record passes through a filter that masks the configured bot token and anything
shaped like a Discord token, including inside exception tracebacks.
"""
from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

REDACTED = "[REDACTED]"
_DISCORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}")
_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self._secrets = [s for s in secrets if s and len(s) >= 8]
        self._formatter = logging.Formatter(_FORMAT)

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return _DISCORD_TOKEN_RE.sub(REDACTED, text)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = self.redact(self._formatter.formatException(record.exc_info))
            record.exc_info = None
        return True


def configure_logging(log_file: Path, secrets: Iterable[str] = (), level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    log_file.parent.mkdir(parents=True, exist_ok=True)
    redactor = RedactingFilter(secrets)
    formatter = logging.Formatter(_FORMAT)
    for handler in (
        logging.StreamHandler(),
        RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8"),
    ):
        handler.setFormatter(formatter)
        handler.addFilter(redactor)
        root.addHandler(handler)
    # discord.py logs at DEBUG when configured; keep its HTTP traces out of the file.
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.http").setLevel(logging.WARNING)
