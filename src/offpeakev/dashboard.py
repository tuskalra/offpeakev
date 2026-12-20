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
import socketserver
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from . import __version__
from .config import DashboardCfg
from .model import Slot, Status

log = logging.getLogger("offpeakev")
KEEP = timedelta(hours=48)  # prices and energy shown
LONGEST = timedelta(days=14)  # the same, for a car that stays plugged in
GAP = timedelta(minutes=10)  # nobody looked for this long: what was charged meanwhile has no known price
FORGET = timedelta(hours=12)  # nobody looked for this long: start counting again
PATIENCE = 15  # seconds for one request
CLIENTS = 16  # connections at the same time, so that nobody can use up what the controller needs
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
    """Prices and energy per price slot, so the page can show the money and survives a restart.

    The controller's energy ledger is the truth. Here each change of it is spread over the slots in which the charger
    was seen charging since the last change, because some meters move once an hour. Energy that cannot be tied to a
    price (no price known, or nobody was looking) is counted as `unpriced`, never guessed."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._saved: tuple | None = None
        self._clear()
        try:
            raw = json.loads(path.read_text()) if path else {}
            for start, minutes, price, kwh, session in raw.get("slots", []):
                s = Slot(datetime.fromisoformat(start), minutes, price)
                self.slots[s.start] = s
                if kwh:
                    self.kwh[s.start] = float(kwh)
                if session:
                    self.session_kwh[s.start] = float(session)
            self.unpriced = float(raw.get("unpriced", 0))
            self.plugged_at = _stamp(raw.get("plugged_at"))
            self.last_at = _stamp(raw.get("last_at"))
            self.last_total = None if raw.get("last_total") is None else float(raw["last_total"])
            self.was_charging = raw.get("was_charging") is True
            self.blind = raw.get("blind") is True
            self.charged_in = {_stamp(k): float(h) for k, h in raw.get("charged_in", [])}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self._clear()  # only a picture is lost

    def _clear(self) -> None:
        self.slots: dict[datetime, Slot] = {}
        self.kwh: dict[datetime, float] = {}  # everything delivered, per slot
        self.session_kwh: dict[datetime, float] = {}  # the same, only since the car was plugged in
        self.unpriced = 0.0  # since the car was plugged in, without a known price
        self.plugged_at: datetime | None = None  # when we first saw the car that is plugged in now
        self.last_at: datetime | None = None
        self.last_total: float | None = None
        self.charged_in: dict[datetime | None, float] = {}  # slot: hours seen charging since the ledger last moved
        self.was_charging = False
        self.blind = False  # nobody looked for a while, and the meter has not moved since

    def _new_session(self) -> None:
        self.plugged_at, self.unpriced, self.was_charging = None, 0.0, False
        self.blind = False
        self.session_kwh, self.charged_in = {}, {}

    def update(self, ctl, res) -> None:
        now = res.now.astimezone(UTC)
        self.slots.update({s.start: s for s in ctl.slots if not s.estimated})
        keep = now - KEEP if self.plugged_at is None else max(now - LONGEST, min(now - KEEP, self.plugged_at))
        self.slots = {k: s for k, s in self.slots.items() if s.end > keep}
        for k in [k for k in self.session_kwh if k not in self.slots]:
            self.unpriced += self.session_kwh.pop(k)
        self.kwh = {k: v for k, v in self.kwh.items() if k in self.slots}

        if res.charger is None or res.charger.status == Status.UNKNOWN:
            return  # nobody knows what it did; the next reading says how long that was
        away = now - self.last_at if self.last_at else timedelta(0)
        total, before = ctl.state.total_kwh, self.last_total
        if away > FORGET:  # it may have been another drive, or weeks with the dashboard switched off
            self._new_session()
            before = None
        status = res.charger.status
        if status not in NO_PLUG and self.plugged_at is None:
            self.plugged_at = now
        cur = next((s.start for s in self.slots.values() if s.start <= now < s.end), None)
        was, charging = self.was_charging, status == Status.CHARGING
        self.was_charging = charging and res.action != "stop"
        if (was or charging) and away <= GAP:
            if away > timedelta(0):
                self._charged_between(now - away, now)
            elif not self.charged_in:
                self.charged_in[cur] = 1 / 3600
        self.blind = self.blind or away > GAP  # until the meter moves again, it may still owe us that time
        moved = total - before if before is not None else 0.0
        if moved > 0:
            if not self.charged_in and timedelta(0) < away <= GAP:
                self._charged_between(now - away, now)
            self._credit(moved, {None: 1.0} if self.blind else self.charged_in, cur)
            self.charged_in, self.blind = {}, False
        elif moved < 0:
            self._take_back(-moved)
        if status == Status.UNPLUGGED:
            self._new_session()
        self.last_total, self.last_at = total, now
        key = (cur, self.plugged_at, len(self.slots))
        if self.path and key != self._saved:  # once per price slot is enough, and kind to SD cards
            self.save(ctl.store)
            self._saved = key

    def _charged_between(self, start: datetime, end: datetime) -> None:
        rest = (end - start).total_seconds() / 3600
        for k, s in self.slots.items():
            h = (min(end, s.end) - max(start, s.start)).total_seconds() / 3600
            if h > 0:
                self.charged_in[k] = self.charged_in.get(k, 0.0) + h
                rest -= h
        if rest > 1e-6:
            self.charged_in[None] = self.charged_in.get(None, 0.0) + rest

    def save(self, store) -> None:
        store.write_history(
            {
                "slots": [
                    [s.start, s.minutes, s.price, self.kwh.get(k, 0), self.session_kwh.get(k, 0)]
                    for k, s in sorted(self.slots.items())
                ],
                "unpriced": self.unpriced,
                "plugged_at": self.plugged_at,
                "last_at": self.last_at,
                "last_total": self.last_total,
                "blind": self.blind,
                "was_charging": self.was_charging,
                "charged_in": [[k, h] for k, h in self.charged_in.items()],
            }
        )

    def _credit(self, kwh: float, where: dict, cur: datetime | None) -> None:
        where = where or {cur: 1.0}
        hours = sum(where.values())
        for k, h in where.items():
            part = kwh * h / hours
            if k in self.slots:
                self.kwh[k] = self.kwh.get(k, 0.0) + part
                self.session_kwh[k] = self.session_kwh.get(k, 0.0) + part
            else:
                self.unpriced += part

    def _take_back(self, kwh: float) -> None:
        """The meter is back and shows less than was estimated: correct the newest slots first."""
        for book in (self.kwh, self.session_kwh):
            left = kwh
            if book is self.session_kwh:
                cut = min(left, self.unpriced)
                self.unpriced, left = self.unpriced - cut, left - cut
            for k in sorted(book, reverse=True):
                cut = min(left, book[k])
                book[k], left = book[k] - cut, left - cut

    def session(self, power_kw: float) -> dict:
        """Energy since plug-in, what it cost, and what charging right at plug-in would have cost."""
        priced = sum(self.session_kwh.values())
        cost = sum(v * self.slots[k].price for k, v in self.session_kwh.items())
        at_once = None
        if self.plugged_at and self.unpriced < 0.05:
            at_once = naive_cost(list(self.slots.values()), self.plugged_at, priced, power_kw)
        return {
            "kwh": round(priced, 3),
            "unpriced": round(self.unpriced, 3),
            "cost": round(cost, 3),
            "at_once": None if at_once is None else round(at_once, 3),
        }


def _stamp(text: str | None) -> datetime | None:
    if text is None:
        return None
    d = datetime.fromisoformat(text)
    if d.tzinfo is None:
        raise ValueError("naive time stamp")
    return d.astimezone(UTC)


def headline(ctl, res) -> str:
    """The state in a few words."""
    if res.charger is None or res.charger.status == Status.UNKNOWN:
        return "Cannot read the charger"
    if res.charger.status == Status.FAULT:
        return "The charger reports a fault"
    if res.charger.status == Status.UNPLUGGED:
        return "No car plugged in"
    if res.charger.status == Status.CHARGING:
        ours = ctl.state.commanded == "off" and not ctl.state.manual_since
        return "Pausing" if res.action == "stop" or ours else "Charging now"
    if ctl.state.full:
        return "The car stopped charging"
    if res.want_on:
        return "Starting"
    hold = ctl.store.read_override().get("hold_until")
    if hold and hold > res.now:
        return f"On hold until {_when(hold, ctl, res)}"
    nxt = next((s for s, _ in res.plan.windows() if s > res.now), None)
    if nxt is not None:
        return f"Waiting until {_when(nxt, ctl, res)}"
    if not any(g["remaining_kwh"] > 0.05 for g in res.goals):
        return "Nothing to charge"
    return "Waiting" if res.prices_ok else "Waiting for prices"


def _when(t: datetime, ctl, res) -> str:
    far = t - res.now > timedelta(hours=18)
    return f"{t.astimezone(ctl.cfg.tz):{'%a %H:%M' if far else '%H:%M'}}"


def frame(ctl, res, hist: History) -> dict:
    """One moment, for the page."""
    tz = ctl.cfg.tz
    plan: dict[str, float] = {}
    top = ctl.cfg.charger.power_kw
    power = min(
        top, ctl.state.best_kw or ctl.state.observed_kw or top
    )  # the car may be slower than the charger: do not flatter us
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
                "live": g["id"] in ctl.state.goals and ctl.state.goals[g["id"]].live,
            }
            for g in res.goals
        ],
        "warnings": [w.as_dict() for w in res.warnings],
        "session": hist.session(power),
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
    last = max([res.now + timedelta(hours=30), *(a.end for a in res.plan.allocations)])
    return document(ctl, hist, [frame(ctl, res, hist)], first, last, every=ctl.cfg.safety.tick_seconds)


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
    full = socket.gethostname().lower()
    me = full.split(".")[0]
    return name in {"localhost", full, me, f"{me}.local", *(a.lower() for a in allowed)}


class _Server(ThreadingHTTPServer):
    """A web server that stays small: it shares the process, and so the open-file limit, with the controller."""

    daemon_threads = True

    def __init__(self, *args):
        self.free = threading.BoundedSemaphore(CLIENTS)
        super().__init__(*args)

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)  # without the name lookup of HTTPServer: slow, and it can fail
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        if not self.free.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.free.release()
            raise

    def process_request_thread(self, request, client_address):
        cut = threading.Timer(PATIENCE, _hang_up, [request])  # for the whole request, however slowly it trickles in
        cut.daemon = True
        try:
            cut.start()
            super().process_request_thread(request, client_address)
        finally:
            cut.cancel()
            self.free.release()

    def handle_error(self, request, client_address):
        log.debug("dashboard request failed", exc_info=True)  # usually a phone that went to sleep


def _hang_up(request) -> None:
    try:
        request.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class Dashboard:
    """Serves the latest document from memory. Runs in its own thread and never holds up the charging."""

    def __init__(self, cfg: DashboardCfg):
        self.cfg = cfg
        self.body = b"null"
        self.csp = CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'") if cfg.only_from else CSP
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
            server_version, sys_version, timeout = "offpeakev", "", 5

            def do_GET(self):  # noqa: N802 - name set by the standard library
                path = self.path.split("?", 1)[0]
                proxy = outer.cfg.only_from
                if proxy and self.client_address[0] != proxy:
                    return self._send(403, "text/plain", b"only for the proxy")
                if not proxy and not _own_name(self.headers.get("Host", ""), outer.cfg.allowed_names):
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
                    ("Content-Security-Policy", outer.csp),
                    ("X-Content-Type-Options", "nosniff"),
                    ("Referrer-Policy", "no-referrer"),
                ):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = _Server((cfg.host, cfg.port), Handler)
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
