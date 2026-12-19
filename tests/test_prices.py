import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from offpeakev import http
from offpeakev.model import Slot
from offpeakev.prices.awattar import Awattar
from offpeakev.prices.base import PriceError, adjust, extend
from offpeakev.prices.elprisetjustnu import ElprisetJustNu
from offpeakev.prices.entsoe import Entsoe
from offpeakev.prices.static import StaticPrices

from .conftest import at, hourly

ROW = {
    "SEK_per_kWh": 0.759,
    "EUR_per_kWh": 0.06729,
    "EXR": 11.279519,
    "time_start": "2026-12-19T00:00:00+01:00",
    "time_end": "2026-12-19T00:15:00+01:00",
}


def test_elpris_parses_real_row_shape():
    (s,) = ElprisetJustNu.parse([ROW], "SEK")
    assert (s.start, s.minutes, s.price) == (datetime(2026, 12, 18, 23, tzinfo=UTC), 15, 0.759)
    assert ElprisetJustNu.parse([ROW], "EUR")[0].price == 0.06729


@pytest.mark.parametrize("bad", [[{}], [{**ROW, "time_start": "x"}], [{**ROW, "SEK_per_kWh": None}], "oops"])
def test_elpris_bad_format_is_a_price_error(bad):
    with pytest.raises(PriceError):
        ElprisetJustNu.parse(bad, "SEK")


def fake_get(answers):
    async def get(url, *a, **k):
        for part, ans in answers.items():
            if part in url:
                if isinstance(ans, Exception):
                    raise ans
                return ans
        raise AssertionError(url)

    return get


def test_elpris_tomorrow_missing_is_normal(monkeypatch):
    monkeypatch.setattr(http, "get_json", fake_get({"12-19": [ROW], "12-20": http.HttpError("nf", 404)}))
    assert len(asyncio.run(ElprisetJustNu("SE3").fetch(at(2026, 12, 19, 9)))) == 1


def test_elpris_today_missing_is_an_error(monkeypatch):
    monkeypatch.setattr(http, "get_json", fake_get({"12-19": http.HttpError("down", 500), "12-20": [ROW]}))
    with pytest.raises(PriceError):
        asyncio.run(ElprisetJustNu("SE3").fetch(at(2026, 12, 19, 9)))


def test_elpris_rejects_unknown_zone():
    with pytest.raises(ValueError):
        ElprisetJustNu("SE9")


def test_awattar_units():
    t = 1797663600000
    (s,) = Awattar.parse(
        {"data": [{"start_timestamp": t, "end_timestamp": t + 3600000, "marketprice": 109.93, "unit": "Eur/MWh"}]}
    )
    assert s.minutes == 60 and s.price == pytest.approx(0.10993)
    with pytest.raises(PriceError):
        Awattar.parse({"data": [{"start_timestamp": t, "end_timestamp": t + 1, "marketprice": 1, "unit": "Ct/kWh"}]})


def doc(periods):
    body = "".join(
        f"<TimeSeries><curveType>A03</curveType><Period><timeInterval><start>{a}</start><end>{b}</end></timeInterval>"
        f"<resolution>{r}</resolution>"
        + "".join(f"<Point><position>{p}</position><price.amount>{v}</price.amount></Point>" for p, v in pts)
        + "</Period></TimeSeries>"
        for a, b, r, pts in periods
    )
    ns = "urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"
    return f'<?xml version="1.0"?><Publication_MarketDocument xmlns="{ns}">{body}</Publication_MarketDocument>'.encode()


def test_entsoe_repeats_missing_positions():
    slots = Entsoe.parse(doc([("2026-12-18T23:00Z", "2026-12-19T03:00Z", "PT60M", [(1, 50), (4, 80)])]))
    assert [s.price for s in slots] == [0.05, 0.05, 0.05, 0.08]


def test_entsoe_uses_the_finest_resolution():
    a, b = "2026-12-18T23:00Z", "2026-12-19T00:00Z"
    slots = Entsoe.parse(doc([(a, b, "PT60M", [(1, 50)]), (a, b, "PT15M", [(1, 10), (2, 20), (3, 30), (4, 40)])]))
    assert len(slots) == 4 and slots[0].minutes == 15


@pytest.mark.parametrize(
    "xml",
    [
        b"<broken",
        b"<Acknowledgement_MarketDocument><Reason><text>No matching data</text></Reason></Acknowledgement_MarketDocument>",
        b'<!DOCTYPE x [<!ENTITY a "b">]><x/>',
        doc([]),
        doc([("2026-12-18T23:00Z", "2026-12-19T03:00Z", "PT60M", [(2, 50)])]),
        doc([("2026-12-18T23:00Z", "2026-12-19T03:00Z", "P1D", [(1, 50)])]),
    ],
)
def test_entsoe_bad_answers(xml):
    with pytest.raises(PriceError):
        Entsoe.parse(xml)


def test_entsoe_needs_token(monkeypatch):
    monkeypatch.delenv("ENTSOE_TOKEN", raising=False)
    with pytest.raises(PriceError, match="ENTSOE_TOKEN"):
        asyncio.run(Entsoe("SE3").fetch(at(2026, 12, 19)))


def test_adjust_and_extend():
    day = hourly(at(2026, 12, 19), list(range(24)))
    assert adjust(day, 1.25, 0.5)[4].price == 5.5
    ext = extend(day, at(2026, 12, 20, 7))
    assert len(ext) == 31 and ext[24].estimated and ext[24].price == 0 and ext[30].price == 6
    assert extend([], at(2026, 12, 20)) == []
    assert len(extend(day, at(2030, 1, 1))) == 24 + 14 * 24  # bounded


def test_static_file(tmp_path):
    f = tmp_path / "p.json"
    f.write_text('[{"start": "2026-12-19T00:00:00+01:00", "price": 1.5}]')
    assert asyncio.run(StaticPrices(str(f)).fetch(at(2026, 12, 19)))[0].price == 1.5
    f.write_text('[{"start": "2026-12-19T00:00:00", "price": 1.5}]')
    with pytest.raises((PriceError, ValueError)):
        asyncio.run(StaticPrices(str(f)).fetch(at(2026, 12, 19)))


def test_synthetic_covers_dst_days_without_holes():
    for d in (at(2027, 3, 27, 18), at(2027, 10, 30, 18)):
        slots = asyncio.run(StaticPrices(synthetic=True, minutes=15).fetch(d))
        assert all(a.end == b.start for a, b in zip(slots, slots[1:], strict=False))


def test_slot_refuses_naive_time():
    with pytest.raises(ValueError):
        Slot(datetime(2026, 1, 1), 60, 1)
    assert Slot(at(2026, 1, 1), 60, 1).end - Slot(at(2026, 1, 1), 60, 1).start == timedelta(hours=1)
