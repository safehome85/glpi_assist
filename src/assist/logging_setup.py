"""Единая настройка логирования."""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from datetime import datetime

from .paths import BASE_DIR


def setup_logging() -> logging.Logger:
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = os.getenv(
        "ASSIST_LOG_FILE", str(log_dir / f"assist_{datetime.now():%Y%m}.log")
    )
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        # RotatingFileHandler поверх помесячного имени файла: без этого один
        # контур за месяц активной работы (поллинг каждые 90с) мог разрастись
        # без ограничения — здесь дополнительный потолок по размеру с ротацией.
        fh = logging.handlers.RotatingFileHandler(
            log_file, encoding="utf-8", maxBytes=50 * 1024 * 1024, backupCount=5,
        )
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(fh)
        root.addHandler(sh)
    return logging.getLogger("assist")
