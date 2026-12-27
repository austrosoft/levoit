"""Weather outside, to see how it affects the humidity indoors. Watches only: it changes nothing.

Hourly temperature and dew point from Open-Meteo, which can also fill in past hours. The values are modelled
for the area, not measured at the door. Only the place is sent, never anything about the humidifier.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from bisect import bisect_right

import httpx

from .store import Store

log = logging.getLogger("oasis")
SEARCH = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
EVERY, RETRY = 3600, 900
PAUSES = (2, 5)  # seconds before trying again
MAX_AGE = 3 * 3600  # an older value no longer describes "now"
MAX_DAYS = 90  # as long as readings are kept; the service allows 92
COORDINATES = re.compile(r"\s*(-?\d{1,2}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*")


class WeatherError(Exception):
    pass


def vapour(t: float) -> float:
    """Saturation vapour pressure in hPa (Magnus formula)."""
    return 6.112 * math.exp(17.62 * t / (243.12 + t))


def describe(temp: float, dew: float) -> dict:
    """`moisture` is grams of water per cubic metre. `at_21` is the relative humidity this air has once it is
    warmed to 21 °C: roughly what airing alone would bring a room to."""
    return {"temp": round(temp, 1), "moisture": round(216.7 * vapour(dew) / (273.15 + temp), 1),
            "at_21": round(100 * vapour(dew) / vapour(21))}


def at(points: list[tuple], ts: float) -> dict | None:
    """The weather at a moment, from hourly points in order. None where there is a gap."""
    i = bisect_right(points, ts, key=lambda p: p[0])
    if not i or ts - points[i - 1][0] > MAX_AGE:
        return None
    t0, temp, dew = points[i - 1]
    if i < len(points) and points[i][0] - t0 <= MAX_AGE:
        f = (ts - t0) / (points[i][0] - t0)
        temp, dew = temp + f * (points[i][1] - temp), dew + f * (points[i][2] - dew)
    return describe(temp, dew)


class Weather:
    def __init__(self, store: Store):
        self.store = store
        self.place: dict | None = store.get("weather_place")
        self.error: str | None = None
        self.due = 0.0
        self.lock = asyncio.Lock()

    async def run(self):
        while True:
            if self.place and time.time() >= self.due:
                try:
                    await self.update()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # never the message: it can contain the place
                    log.warning("Weather update failed: %s", type(e).__name__)
            await asyncio.sleep(60)

    async def _get(self, url: str, params: dict) -> dict:
        try:
            async with httpx.AsyncClient(timeout=20) as http:
                r = await http.get(url, params=params)
                for pause in PAUSES:
                    # The free limit counts per address, and hosting providers share theirs among customers.
                    if r.status_code != 429 and r.status_code < 500:
                        break
                    await asyncio.sleep(pause)
                    r = await http.get(url, params=params)
            if r.status_code == 429:
                raise WeatherError("The weather service is busy")
            if r.status_code != 200:
                raise WeatherError(f"The weather service refused ({r.status_code})")
            body = r.json()
        except (httpx.HTTPError, ValueError):
            raise WeatherError("The weather service did not answer") from None
        if not isinstance(body, dict):
            raise WeatherError("The weather service sent something unexpected")
        return body

    async def _find(self, text: str, country: str) -> dict:
        m = COORDINATES.fullmatch(text)
        if m:
            lat, lon = float(m[1]), float(m[2])
            if abs(lat) > 90 or abs(lon) > 180:
                raise WeatherError("Those coordinates don't exist")
            name = "Your coordinates"
        else:
            found = (await self._get(SEARCH, {"name": text, "count": 1, "countryCode": country})).get("results")
            if not found:
                raise WeatherError("Place not found. Try the town's name, or coordinates such as 46.95, 7.45")
            p = found[0]
            lat, lon = p["latitude"], p["longitude"]
            name = ", ".join(dict.fromkeys(x for x in (p["name"], p.get("admin1"), p.get("country_code")) if x))
        return {"name": name, "lat": round(lat, 2), "lon": round(lon, 2)}  # about 1 km

    async def set_place(self, text: str, country: str = "CH"):
        """An empty text switches the weather off. A new place replaces the old one's weather, back to the
        first reading. If only the weather itself is missing, the place is kept and `run` tries again."""
        text = text.strip()
        place = await self._find(text, country) if text else None
        async with self.lock:
            rows, error, wait = [], None, EVERY
            try:
                rows = await self._fetch(place, True) if place else []
            except WeatherError as e:
                error, wait = str(e), RETRY
            self.store.set_weather(rows, replace=True)
            self.place, self.error, self.due = place, error, time.time() + wait
            self.store.put("weather_place", place)

    async def update(self):
        async with self.lock:
            if not self.place:
                return
            self.due = time.time() + RETRY
            try:
                self.store.set_weather(await self._fetch(self.place))
            except WeatherError as e:
                self.error = str(e)
                raise
            self.error, self.due = None, time.time() + EVERY

    async def _fetch(self, place: dict, everything: bool = False) -> list[tuple]:
        """From the last known hour (or the first reading) until now, and always yesterday again, because recent
        hours are still being corrected."""
        now = time.time()
        since = (None if everything else self.store.last_weather()) or self.store.first_sample() or now
        days = min(MAX_DAYS, max(1, math.ceil((now - since) / 86400)))
        body = await self._get(FORECAST, {
            "latitude": place["lat"], "longitude": place["lon"], "hourly": "temperature_2m,dew_point_2m",
            "past_days": days, "forecast_days": 1, "timeformat": "unixtime", "timezone": "GMT"})
        try:
            h = body["hourly"]
            rows = [(float(t), float(a), float(b)) for t, a, b in
                    zip(h["time"], h["temperature_2m"], h["dew_point_2m"], strict=True)
                    if t <= now and a is not None and b is not None]
        except (KeyError, TypeError, ValueError):
            rows = []
        if not rows:
            raise WeatherError("The weather service sent no usable data")
        return rows

    # --- views

    def points(self, since: float) -> list[tuple]:
        return self.store.weather(since - MAX_AGE)

    def now(self) -> dict | None:
        ts = time.time()
        return at(self.points(ts), ts)

    def view(self, since: float) -> dict:
        return {"place": self.place and self.place["name"], "error": self.error, "now": self.now(),
                "history": [{"ts": p[0], **describe(*p[1:])} for p in self.store.weather(since)]}
