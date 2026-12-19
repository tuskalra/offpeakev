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

    async def warn(
        self, w: Warn, key: str, sent: dict[str, str], now: datetime, cooldown: timedelta | None = None
    ) -> bool:
        """Send once per cooldown per `key`. `sent` is State.warn_sent (mutated). False if it could not be sent."""
        if w.severity == "info":
            return True
        cooldown = cooldown or timedelta(minutes=self.cfg.cooldown_minutes)
        last = sent.get(key)
        if last and now - datetime.fromisoformat(last) < cooldown:
            return True
        sent[key] = now.isoformat()
        log.warning("%s: %s", w.code, w.message)
        try:
            await self._send(w)
            return True
        except Exception as e:  # noqa: BLE001 - a failing notifier must never stop charging logic
            log.error("notification failed: %s", e)
            sent[key] = (now - cooldown + timedelta(minutes=5)).isoformat()  # try again in 5 minutes
            return False

    async def _send(self, w: Warn) -> None:
        if not self.cfg.ntfy_url:
            return
        headers = {
            "Title": f"offpeakev {w.code}",
            "Priority": PRIORITY.get(w.severity, "default"),
            "Tags": "warning,electric_plug",
        }
        token = http.read_token(self.cfg.token_env)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        await http.post_text(self.cfg.ntfy_url, w.message, headers, allow_http=self.cfg.allow_http)
