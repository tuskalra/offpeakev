"""Notifications: log always; optionally an ntfy-style HTTP POST (https://docs.ntfy.sh/publish/)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from . import http
from .config import NotifyCfg
from .model import Warn

log = logging.getLogger("offpeakev")
PRIORITY = {"info": "default", "warning": "high", "critical": "urgent"}


class Notifier:
    def __init__(self, cfg: NotifyCfg):
        self.cfg = cfg

    async def warn(self, w: Warn, key: str, sent: dict[str, str], now: datetime) -> None:
        """Send once per cooldown per `key`. `sent` is State.warn_sent (mutated)."""
        if w.severity == "info":
            return
        last = sent.get(key)
        if last and now - datetime.fromisoformat(last) < timedelta(minutes=self.cfg.cooldown_minutes):
            return
        sent[key] = now.isoformat()
        log.warning("%s: %s", w.code, w.message)
        if not self.cfg.ntfy_url:
            return
        headers = {
            "Title": f"offpeakev {w.code}",
            "Priority": PRIORITY.get(w.severity, "default"),
            "Tags": "warning,electric_plug",
        }
        try:
            token = http.read_token(self.cfg.token_env)
            if token:
                headers["Authorization"] = f"Bearer {token}"
            await http.post_text(
                self.cfg.ntfy_url, w.message, headers, allow_http=True
            )  # your own local server is fine
        except Exception as e:  # noqa: BLE001 - a failing notifier must never stop charging logic
            log.error("notification failed, retrying in 5 minutes: %s", e)
            sent[key] = (now - timedelta(minutes=self.cfg.cooldown_minutes - 5)).isoformat()
