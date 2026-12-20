"""Calendar-aware trip fill: an event whose title or description contains `offpeakev: 40 kWh` (or `offpeakev: 80%`)
becomes a goal "be ready before the event starts". Reads an .ics file or https URL (read-only, no account).
Not supported: recurring events (RRULE). A tagged recurring event is reported as skipped, never silently dropped."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import http
from .config import CalendarCfg, parse_time
from .model import Warn


@dataclass(frozen=True)
class Trip:
    id: str
    start: datetime  # when the event starts
    energy_kwh: float | None  # None when given as a percentage
    percent: float | None
    label: str
    all_day: bool = False

    def dump(self) -> dict:
        return {**asdict(self), "start": self.start.isoformat()}

    @classmethod
    def load(cls, d: dict) -> Trip:
        trip = cls(**{**d, "start": datetime.fromisoformat(d["start"])})
        if not isinstance(trip.id, str) or not isinstance(trip.label, str):
            raise ValueError("not a usable trip")
        amounts = [x for x in (trip.energy_kwh, trip.percent) if x is not None]
        if (
            trip.start.tzinfo is None
            or len(amounts) != 1
            or type(amounts[0]) not in (int, float)
            or not 0 < amounts[0] <= (100 if trip.energy_kwh is None else 1000)
        ):
            raise ValueError("not a usable trip")
        return trip


def unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def _unescape(v: str) -> str:
    return v.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


HEAD = re.compile(r'((?:[^":]|"[^"]*")+):')  # up to the first colon that is not in quotes
PARTS = re.compile(r'(?:[^";]|"[^"]*")+')  # the same for semicolons


def _props(lines: list[str]):
    for ln in lines:
        m = HEAD.match(ln)
        if not m:
            continue
        name, *params = [p for p in PARTS.findall(m[1]) if p]
        yield name.upper(), {k.upper(): v for k, _, v in (p.partition("=") for p in params)}, ln[m.end() :]


def _parse_dt(
    value: str, params: dict, tz: ZoneInfo, all_day_ready: time, warns: list[Warn], label: str
) -> datetime | None:
    try:
        if params.get("VALUE", "").upper() == "DATE" or (len(value) == 8 and value.isdigit()):
            d = date(int(value[:4]), int(value[4:6]), int(value[6:8]))
            return datetime.combine(d, all_day_ready, tzinfo=tz)
        naive = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
        if value.endswith("Z"):
            return naive.replace(tzinfo=UTC)
        if "TZID" in params:
            try:
                return naive.replace(tzinfo=ZoneInfo(params["TZID"].strip('"')))
            except Exception:
                warns.append(
                    Warn("CALENDAR_TZ_UNKNOWN", f"{label}: unknown time zone {params['TZID']!r}, used {tz.key}")
                )
        return naive.replace(tzinfo=tz)
    except ValueError:
        return None


TAG_KWH = re.compile(r"{tag}\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*kwh", re.I)
TAG_ANY = r"{tag}\s*(?:[:=]|\d)"  # looks like someone meant to plan a charge
TAG_PCT = re.compile(r"{tag}\s*[:=]?\s*(\d+(?:[.,]\d+)?)\s*%", re.I)


def parse_ics(text: str, cfg: CalendarCfg, tz: ZoneInfo, now: datetime | None = None) -> tuple[list[Trip], list[Warn]]:
    """With `now`, events that began more than a day before it are left out: nobody can act on them."""
    warns: list[Warn] = []
    trips: list[Trip] = []
    all_day = parse_time(cfg.all_day_ready_by, "calendar.all_day_ready_by")
    if "BEGIN:VCALENDAR" not in text.upper() or "END:VCALENDAR" not in text.upper():
        raise ValueError("this is not a complete calendar file (a sign-in page, or a cut-off download?)")
    lines = unfold(text)
    kwh_re = re.compile(TAG_KWH.pattern.replace("{tag}", re.escape(cfg.tag)), re.I)
    pct_re = re.compile(TAG_PCT.pattern.replace("{tag}", re.escape(cfg.tag)), re.I)
    block: list[str] | None = None
    alarm = False  # a reminder inside an event has a text of its own
    for ln in lines:
        u = ln.strip().upper()
        if u == "BEGIN:VEVENT":
            block, alarm = [], False
        elif u == "END:VEVENT" and block is not None:
            _event(block, kwh_re, pct_re, cfg, tz, all_day, trips, warns, now)
            block = None
        elif u in ("BEGIN:VALARM", "END:VALARM"):
            alarm = u.startswith("BEGIN")
        elif block is not None and not alarm:
            block.append(ln)
    seen: set[str] = set()
    for i, t in enumerate(trips):  # some calendars give two events the same UID
        if t.id in seen:
            trips[i] = t = replace(t, id=f"{t.id}-{t.start.astimezone(UTC):%Y%m%dT%H%M}")
        seen.add(t.id)
    return trips, warns


def _over(props, start: datetime | None, tz: ZoneInfo, now: datetime | None) -> bool:
    rules = [v for nm, _, v in props if nm in ("RRULE", "RDATE")]
    if rules:  # it goes on for ever, unless every rule names an end
        ends = [re.search(r"UNTIL=(\w+)", v, re.I) for v in rules]
        dates = [_parse_dt(m[1], {}, tz, time(23, 59), [], "") if m else None for m in ends]
        last = None if None in dates else max(d for d in dates if d)
    else:
        last = start
    return bool(now and last and last < now - timedelta(days=1))


def _event(block, kwh_re, pct_re, cfg, tz, all_day, trips, warns, now):
    props = list(_props(block))
    get = lambda n: next(((p, v) for nm, p, v in props if nm == n), ({}, ""))  # noqa: E731
    summary = _unescape(get("SUMMARY")[1])
    desc = _unescape(get("DESCRIPTION")[1])
    text = f"{summary}\n{desc}"
    m_kwh, m_pct = kwh_re.search(text), pct_re.search(text)
    label = summary or "calendar event"
    if get("STATUS")[1].strip().upper() == "CANCELLED":
        return
    params, value = get("DTSTART")
    tz_warns: list[Warn] = []
    start = _parse_dt(value.strip(), params, tz, all_day, tz_warns, label)
    if _over(props, start, tz, now):
        return
    if not (m_kwh or m_pct):
        if re.search(TAG_ANY.replace("{tag}", re.escape(cfg.tag)), text, re.I):
            warns.append(
                Warn(
                    "CALENDAR_TAG_UNREADABLE",
                    f"'{label}': no amount understood, so no charging is planned for it. Write it like {cfg.tag}: 40 kWh",
                    "warning",
                    label,
                )
            )
        return
    amount = float((m_kwh or m_pct).group(1).replace(",", "."))
    if not 0 < amount <= (1000 if m_kwh else 100):
        warns.append(
            Warn(
                "CALENDAR_TAG_UNREADABLE", f"'{label}': {amount:g} is not a possible amount, skipped", "warning", label
            )
        )
        return
    if any(nm in ("RRULE", "RDATE") for nm, _, _ in props):
        warns.append(
            Warn(
                "CALENDAR_RECURRING_SKIPPED",
                f"'{label}': recurring events are not supported yet, so no charging is planned for it. "
                "Add the individual dates as separate events.",
                "warning",
                label,
            )
        )
        return
    warns += tz_warns
    if start is None:
        warns.append(
            Warn(
                "CALENDAR_EVENT_UNREADABLE",
                f"'{label}': cannot read the start time {value!r}, skipped",
                "warning",
                label,
            )
        )
        return
    # the same event keeps its id when it is moved, so what was charged for it still counts
    uid = get("UID")[1] or f"{label}|{start.isoformat()}"
    tid = "cal-" + hashlib.sha1(f"{uid}|{get('RECURRENCE-ID')[1]}".encode()).hexdigest()[:12]
    trips.append(
        Trip(tid, start, amount if m_kwh else None, None if m_kwh else amount, label, all_day=len(value.strip()) == 8)
    )


async def load_trips(cfg: CalendarCfg, tz: ZoneInfo, now: datetime | None = None) -> tuple[list[Trip], list[Warn]]:
    """Raises http.HttpError / OSError / ValueError if the calendar cannot be read."""
    src = cfg.source.strip()
    if src.lower().startswith("webcal://"):
        src = "https://" + src[9:]
    if src.lower().startswith(("http://", "https://")):
        raw = await http.get_bytes(src, max_bytes=2 * 1024 * 1024, allow_http=cfg.allow_http)
        text = raw.decode("utf-8", "replace")
    else:
        p = Path(src).expanduser()
        if p.stat().st_size > 2 * 1024 * 1024:
            raise OSError("calendar file larger than 2 MB")
        text = p.read_text(encoding="utf-8", errors="replace")
    return parse_ics(text, cfg, tz, now)


def deadline_for(trip: Trip, cfg: CalendarCfg) -> datetime:
    if trip.all_day:
        return trip.start.astimezone(UTC)  # `all_day_ready_by` already is the time to be ready
    return trip.start.astimezone(UTC) - timedelta(minutes=cfg.buffer_minutes)
