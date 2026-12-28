import os
os.environ.setdefault("DEMO", "1")
import asyncio
import time

import httpx
import pytest

from oasis import claude, weather
from oasis.model import Sample
from oasis.service import Service
from oasis.store import Store
from oasis.weather import WeatherError, at, describe

HOUR = 3600


def go(c):
    return asyncio.run(c)


class Net:
    """Stands in for Open-Meteo, with the shape its documentation describes."""
    def __init__(self):
        self.asked, self.status, self.temp, self.found, self.busy = [], 200, 2.0, True, 0

    def __call__(self, req):
        q = dict(req.url.params)
        self.asked.append((req.url.host, q))
        if self.busy:
            self.busy -= 1
            return httpx.Response(429, json={"error": True, "reason": "x"})
        if self.status != 200:
            return httpx.Response(self.status, json={"error": True, "reason": "x"})
        if "geocoding" in req.url.host:
            place = {"name": "Bern", "latitude": 46.94809, "longitude": 7.44744, "country_code": "CH", "admin1": "Bern"}
            return httpx.Response(200, json={"results": [place]} if self.found else {})
        today = int(time.time() // 86400 * 86400)
        ts = list(range(today - int(q["past_days"]) * 86400, today + 86400, HOUR))
        temp = [self.temp] * len(ts)
        temp[3] = None
        return httpx.Response(200, json={"hourly": {"time": ts, "temperature_2m": temp, "dew_point_2m": [0.0] * len(ts)}})


@pytest.fixture
def net(monkeypatch):
    n, real = Net(), httpx.AsyncClient
    monkeypatch.setattr(weather, "PAUSES", (0, 0))
    monkeypatch.setattr(weather.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(n), **k))
    return n


@pytest.fixture
def svc(tmp_path):
    s = Service(Store(str(tmp_path / "w.db")), None, "Europe/Zurich")
    for h in range(60, -1, -1):
        s.store.add_sample(Sample(time.time() - h * HOUR, 45, 1, 0), None)
    return s


def test_moisture():
    # Saturated air holds 4.85 g/m³ at 0 °C and 17.3 at 20 °C.
    assert describe(0, 0)["moisture"] == pytest.approx(4.85, abs=.06)
    assert describe(20, 20)["moisture"] == pytest.approx(17.3, abs=.15)
    assert describe(21, 21)["at_21"] == 100 and describe(0, 0)["at_21"] == 25


def test_between_hours_and_gaps():
    p = [(0, 0, 0), (HOUR, 4, 0), (9 * HOUR, 8, 0)]
    assert at(p, HOUR / 2)["temp"] == 2 and at(p, 2 * HOUR)["temp"] == 4
    assert at(p, -1) is None and at(p, 6 * HOUR) is None and at(p, 13 * HOUR) is None and at([], 5) is None


def test_place_fills_in_the_past_and_reaches_claude(svc, net):
    go(svc.weather.set_place("Bern"))
    assert net.asked[1][1]["latitude"] == "46.95" and net.asked[1][1]["longitude"] == "7.45"  # only roughly
    assert set(net.asked[1][1]) == {"latitude", "longitude", "hourly", "past_days", "forecast_days", "timeformat",
                                    "timezone"}
    assert net.asked[1][1]["past_days"] == "3"
    assert svc.store.last_weather() <= time.time()  # no forecasts among the records
    h = go(claude.call(svc, "history", {"hours": 48}))
    assert h["columns"][-2:] == ["outdoor_temp_c", "outdoor_moisture_g_m3"]
    assert all(r[-2:] == [2.0, 4.8] for r in h["rows"])
    assert go(claude.call(svc, "status", {}))["outdoor"] == {"temp": 2.0, "moisture": 4.8, "at_21": 25}
    assert "Bern" not in str(h) + str(svc.status()) + str(svc.store.events())


def test_only_the_missing_part_is_fetched_after_a_restart(svc, net):
    go(svc.weather.set_place("46.95, 7.45"))
    assert len(net.asked) == 1  # coordinates need no search
    net.temp = 9
    again = Service(svc.store, None, "Europe/Zurich")
    go(again.weather.update())
    assert net.asked[-1][1]["past_days"] == "1"
    temps = [t for _, t, _ in svc.store.weather(0)]
    assert temps[0] == 2 and temps[-1] == 9


def test_no_place_no_requests(svc, net):
    go(svc.weather.update())
    assert net.asked == [] and svc.status()["outdoor"] is None
    assert go(claude.call(svc, "history", {}))["rows"][0][-2:] == [None, None]


def test_problems_keep_what_is_there(svc, net):
    go(svc.weather.set_place("Bern"))
    before = svc.store.weather(0)
    net.found = False
    with pytest.raises(WeatherError, match="not found"):
        go(svc.weather.set_place("Nowhere"))
    net.status = 500
    with pytest.raises(WeatherError):
        go(svc.weather.update())
    assert svc.weather.error and svc.error is None  # not an alarm about the humidifier
    assert svc.store.weather(0) == before and svc.weather.place["name"] == "Bern, CH"
    net.status = 200
    go(svc.weather.update())
    assert svc.weather.error is None
    go(svc.weather.set_place(""))
    assert svc.store.weather(0) == [] and svc.weather.place is None and svc.store.get("weather_place") is None


def test_a_busy_service_is_asked_again(svc, net):
    net.busy = 2
    go(svc.weather.set_place("46.95, 7.45"))
    assert svc.weather.error is None and svc.weather.now()
    net.busy = 3  # still busy after the last try: the place is kept, the weather follows later
    go(svc.weather.set_place("47.05, 8.31"))
    assert svc.weather.place["lat"] == 47.05 and "busy" in svc.weather.error and svc.weather.now() is None
    assert svc.weather.due < time.time() + weather.EVERY / 2
    go(svc.weather.update())
    assert svc.weather.error is None and len(svc.store.weather(0)) > 60
