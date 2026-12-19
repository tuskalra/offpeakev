"""The dashboard: one read-only web page with tonight's prices, the plan and what was charged. Standard library only.

It cannot change anything. It shows when you charge and the titles of your trips, so it listens on this computer only
unless you choose otherwise, and it answers only to names that belong to this computer (against DNS rebinding).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from . import __version__
from .config import DashboardCfg
from .model import Slot, Status

log = logging.getLogger("offpeakev")
KEEP = timedelta(hours=48)
MARK = '<script type="application/json" id="data">null</script>'
SERVED = re.compile(r'<link rel="(?:manifest|icon|apple-touch-icon)"[^>]*>\n')  # files only the server has
NO_PLUG = (Status.UNPLUGGED, Status.UNKNOWN, Status.FAULT)
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def naive_cost(slots: list[Slot], start: datetime, kwh: float, power: float) -> float | None:
    """What charging immediately from `start` would have cost for the same energy. None if prices are missing."""
    cost, left, t = 0.0, kwh, start
    for s in sorted(slots):
        if s.end <= t or left <= 1e-9:
            continue
        if s.start > t:
            return None
        take = min(left, power * (s.end - t).total_seconds() / 3600)
        cost, left, t = cost + take * s.price, left - take, s.end
    return cost if left <= 1e-9 else None


class History:
    """Prices and energy per price slot for the last two days, so the page survives a restart."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self.slots: dict[datetime, Slot] = {}
        self.kwh: dict[datetime, float] = {}
        self.plugged_at: datetime | None = None  # when we first saw the car that is plugged in now
        self.last_total: float | None = None
        self._saved: tuple | None = None
        try:
            raw = json.loads(path.read_text()) if path else {}
            for start, minutes, price, kwh in raw.get("slots", []):
                s = Slot(datetime.fromisoformat(start), minutes, price)
                self.slots[s.start] = s
                if kwh:
                    self.kwh[s.start] = float(kwh)
            self.plugged_at = datetime.fromisoformat(raw["plugged_at"]) if raw.get("plugged_at") else None
            self.last_total = raw.get("last_total")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.slots, self.kwh, self.plugged_at, self.last_total = {}, {}, None, None  # only a picture is lost

    def update(self, ctl, res) -> None:
        now = res.now.astimezone(UTC)
        self.slots.update({s.start: s for s in ctl.slots if not s.estimated})
        self.slots = {k: s for k, s in self.slots.items() if s.end > now - KEEP}
        self.kwh = {k: v for k, v in self.kwh.items() if k in self.slots}
        status = res.charger.status if res.charger else Status.UNKNOWN
        if status == Status.UNPLUGGED:
            self.plugged_at = None
        elif status not in NO_PLUG and self.plugged_at is None:
            self.plugged_at = now
        total = ctl.state.total_kwh
        cur = next((s.start for s in self.slots.values() if s.start <= now < s.end), None)
        if self.last_total is not None and cur is not None and total != self.last_total:
            self.kwh[cur] = max(0.0, self.kwh.get(cur, 0.0) + total - self.last_total)
        self.last_total = total
        key = (cur, self.plugged_at, len(self.slots))
        if self.path and key != self._saved:  # once per price slot is enough, and kind to SD cards
            ctl.store.write_history(
                {
                    "slots": [[s.start, s.minutes, s.price, self.kwh.get(k, 0)] for k, s in sorted(self.slots.items())],
                    "plugged_at": self.plugged_at,
                    "last_total": total,
                }
            )
            self._saved = key

    def session(self, power_kw: float) -> dict:
        """Energy since plug-in, what it cost, and what charging right at plug-in would have cost."""
        if self.plugged_at is None:
            return {"kwh": 0.0, "cost": 0.0, "at_once": None}
        since = {k: v for k, v in self.kwh.items() if self.slots[k].end > self.plugged_at}
        kwh = sum(since.values())
        at_once = naive_cost(list(self.slots.values()), self.plugged_at, kwh, power_kw)
        cost = sum(v * self.slots[k].price for k, v in since.items())
        return {"kwh": round(kwh, 3), "cost": round(cost, 3), "at_once": None if at_once is None else round(at_once, 3)}


def headline(ctl, res) -> str:
    """The state in a few words."""
    if res.charger is None or res.charger.status == Status.UNKNOWN:
        return "Cannot read the charger"
    if res.charger.status == Status.FAULT:
        return "The charger reports a fault"
    if res.charger.status == Status.UNPLUGGED:
        return "No car plugged in"
    if res.charger.status == Status.CHARGING:
        return "Pausing" if res.action == "stop" or ctl.state.commanded == "off" else "Charging now"
    if ctl.state.full:
        return "The car stopped charging"
    if res.want_on:
        return "Starting"
    nxt = next((s for s, _ in res.plan.windows() if s > res.now), None)
    if nxt is None:
        return "Nothing to charge"
    far = nxt - res.now > timedelta(hours=18)
    return f"Waiting until {nxt.astimezone(ctl.cfg.tz):{'%a %H:%M' if far else '%H:%M'}}"


def frame(ctl, res, hist: History) -> dict:
    """One moment, for the page."""
    tz = ctl.cfg.tz
    plan: dict[str, float] = {}
    starts = {**{s.start: s for s in ctl.planned_on}, **hist.slots}
    for a in res.plan.allocations:  # an allocation can begin inside a slot: show it on that slot
        a_start = a.start.astimezone(UTC)
        k = next((s.start for s in starts.values() if s.start <= a_start < s.end), a_start)
        plan[_key(k, tz)] = round(plan.get(_key(k, tz), 0) + a.kwh, 3)
    return {
        "now": res.now.astimezone(tz).isoformat(timespec="seconds"),
        "headline": headline(ctl, res),
        "reason": res.reason,
        "charging": bool(res.charger and res.charger.status == Status.CHARGING),
        "plugged": hist.plugged_at is not None,
        "goals": [
            {
                "label": g["label"] or g["id"],
                "deadline": datetime.fromisoformat(g["deadline"]).astimezone(tz).isoformat(timespec="minutes"),
                "left": g["remaining_kwh"],
                "of": g["energy_kwh"],
            }
            for g in res.goals
        ],
        "warnings": [w.as_dict() for w in res.warnings],
        "session": hist.session(ctl.cfg.charger.power_kw),
        "plan": plan,
        "done": {_key(k, tz): round(v, 3) for k, v in hist.kwh.items() if v > 0.0005},
    }


def _key(t: datetime, tz) -> str:
    return t.astimezone(tz).isoformat(timespec="minutes")


def document(ctl, hist: History, frames: list[dict], first: datetime, last: datetime, **extra) -> dict:
    """Everything the page needs: the prices between two moments and one or more frames."""
    tz = ctl.cfg.tz
    slots = {**{s.start: s for s in ctl.planned_on}, **hist.slots}
    return {
        "version": __version__,
        "currency": ctl.cfg.prices.currency,
        "source": getattr(ctl.feed, "attribution", "") or "",
        "slots": [
            [_key(s.start, tz), s.minutes, round(s.price, 4), s.estimated]
            for _, s in sorted(slots.items())
            if s.end > first and s.start < last
        ],
        "frames": frames,
        **extra,
    }


def live_document(ctl, res, hist: History) -> dict:
    first = max(hist.plugged_at or res.now, res.now - timedelta(hours=14))
    first = min(first, res.now - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    return document(ctl, hist, [frame(ctl, res, hist)], first, res.now + timedelta(hours=30))


def page(doc: dict | None = None) -> str:
    """The page. With a document inside it needs no server: one file you can open or share."""
    html = resources.files("offpeakev").joinpath("dashboard.html").read_text(encoding="utf-8")
    assert MARK in html
    if doc is None:
        return html
    data = json.dumps(doc, separators=(",", ":"), ensure_ascii=True).replace("<", "\\u003c")
    return SERVED.sub("", html).replace(MARK, MARK.replace("null", data))


def _own_name(host: str, allowed: list[str]) -> bool:
    """Is this Host header an address or a name of this computer?"""
    name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
    name = name.strip("[]").rstrip(".").lower()
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    me = socket.gethostname().lower().split(".")[0]
    return name in {"localhost", me, f"{me}.local", *(a.lower() for a in allowed)}


class Dashboard:
    """Serves the latest document from memory. Runs in its own thread and never holds up the charging."""

    def __init__(self, cfg: DashboardCfg):
        self.cfg = cfg
        self.body = b"null"
        files = resources.files("offpeakev")
        manifest = {
            "name": "offpeakev",
            "short_name": "offpeakev",
            "start_url": ".",
            "display": "standalone",
            "background_color": "#141a3d",
            "theme_color": "#141a3d",
            "icons": [{"src": "icon.png", "sizes": "512x512", "type": "image/png"}],
        }
        self.fixed = {
            "/": ("text/html; charset=utf-8", page().encode()),
            "/icon.png": ("image/png", files.joinpath("icon.png").read_bytes()),
            "/manifest.webmanifest": ("application/manifest+json", json.dumps(manifest).encode()),
        }
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version, sys_version, timeout = "offpeakev", "", 15

            def do_GET(self):  # noqa: N802 - name set by the standard library
                path = self.path.split("?", 1)[0]
                if not _own_name(self.headers.get("Host", ""), outer.cfg.allowed_names):
                    return self._send(403, "text/plain", b"unknown host name: add it to allowed_names in [dashboard]")
                if path == "/data.json":
                    return self._send(200, "application/json", outer.body)
                if path in outer.fixed:
                    return self._send(200, *outer.fixed[path])
                return self._send(404, "text/plain", b"not found")

            def _send(self, code: int, kind: str, body: bytes) -> None:
                self.send_response(code)
                for k, v in (
                    ("Content-Type", kind),
                    ("Content-Length", str(len(body))),
                    ("Cache-Control", "no-store"),
                    ("Content-Security-Policy", CSP),
                    ("X-Content-Type-Options", "nosniff"),
                    ("Referrer-Policy", "no-referrer"),
                ):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer((cfg.host, cfg.port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host = "localhost" if self.cfg.host in ("127.0.0.1", "0.0.0.0") else self.cfg.host
        return f"http://{host}:{self.server.server_address[1]}/"

    def start(self) -> None:
        self.thread.start()

    def show(self, doc: dict) -> None:
        self.body = json.dumps(doc, separators=(",", ":")).encode()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
