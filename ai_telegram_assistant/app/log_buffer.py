"""In-memory ring buffer of log records for the live log window in the Web UI."""

from __future__ import annotations

import logging
import re
from collections import deque
from datetime import datetime

_TOKEN_RE = re.compile(r"(\d{6,}:[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{20,})")


class RingBufferHandler(logging.Handler):
    def __init__(self, capacity: int = 500) -> None:
        super().__init__()
        self.records: deque[dict] = deque(maxlen=capacity)
        self._seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + logging.Formatter().formatException(record.exc_info)
            self._seq += 1
            self.records.append(
                {
                    "seq": self._seq,
                    "time": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": redact(msg),
                }
            )
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)

    def since(self, seq: int = 0) -> list[dict]:
        return [r for r in self.records if r["seq"] > seq]


def redact(text: str) -> str:
    """Hide Telegram bot tokens and Google API keys if they ever leak into a log line."""
    return _TOKEN_RE.sub("***", text)


buffer_handler = RingBufferHandler()


def setup_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.handlers = [console, buffer_handler]
    for noisy in ("httpx", "httpcore", "aiogram.event", "google_genai.models"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
