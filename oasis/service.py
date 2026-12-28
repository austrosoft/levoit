"""The loop that ties device, controller and storage together."""
from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import asdict, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from .control import Decision, Memory, decide, label, simulate
from .device import ALERT, DeviceError, Reading
from .model import SETTINGS, RoomModel, Sample, noise
from .rules import Rules
from .store import Store
from .weather import Weather

log = logging.getLogger("oasis")
OVERRIDE_MINUTES = 60


class Service:
    def __init__(self, store: Store, device, tz: str, poll: int = 120):
        self.store, self.device, self.tz, self.poll = store, device, ZoneInfo(tz), poll
        self.weather = Weather(store)
        self.mem = Memory(**store.get("memory", {}))
        self.controlling: bool = store.get("controlling", False)  # starts by only watching
        self.override: dict | None = store.get("override")
        self.model, self.fitted = RoomModel(), 0.0
        self.reading: Reading | None = None
        self.read_at = 0.0
        self.decision: Decision | None = None
        self.error: str | None = None
        self.mismatch = 0
        self.guarded = store.get("guarded")
        # What we changed on the humidifier's display and night light, so it can be put back.
        self.lit = {"dark": False, "display_off": False, "light_before": None, **store.get("lit", {})}
        self.early: dict | None = store.get("early")  # tonight's quiet period, started by hand
        self.lit_problem: str | None = None
        self.lock = asyncio.Lock()

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def rules(self) -> Rules:
        """The rules as they apply now, with an early night if there is one."""
        r, e = self.store.rules(), self.early
        return r.starting_early(e["name"], e["at"]) if e and self.now().timestamp() < e["until"] else r

    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Tick failed")
                self.error = "Internal error, see the log"
            await asyncio.sleep(self.poll)

    def _problem(self, text: str | None):
        if text and text != self.error:
            self.store.event("problem", text)
        elif self.error and not text:
            self.store.event("ok", "Connection is back")
        self.error = text

    async def tick(self):
        if not getattr(self.device, "ready", True):  # nobody has signed in to VeSync yet
            return
        async with self.lock:
            before = self.reading
            await self._tick()
            if self.reading is not before:  # only on a fresh reading
                await self._lights()

    async def _lights(self):
        """Display and night light. Acts once per change, so whatever someone sets by hand in between stays.
        While only watching, all it does is undo its own changes."""
        r, rules, was = self.reading, self.rules(), dict(self.lit)
        if not r:
            return
        dark = rules.at(self.now())[0].display_off
        glow = (self.controlling and r.tank_empty
                and (rules.tank_light == "always" or rules.tank_light == "not_dark" and not dark))
        dark = dark and self.controlling
        problem = None
        try:
            # A switched-off humidifier may report a dark display that lights up later: wait until it runs.
            if dark and not self.lit["dark"] and r.on and r.display is not None:
                if r.display:
                    await self.device.set_display(False)
                self.lit.update(dark=True, display_off=r.display)
            elif not dark and self.lit["dark"]:
                if self.lit["display_off"]:
                    await self.device.set_display(True)
                self.lit.update(dark=False, display_off=False)
        except DeviceError as e:
            problem = f"Display could not be switched ({e})"
        try:
            if glow and not self.lit["light_before"]:
                if r.light:
                    await self.device.set_light(ALERT)
                    self.lit["light_before"] = r.light
                else:
                    problem = problem or "Tank light not possible: the humidifier doesn't report its night light"
            elif not glow and self.lit["light_before"]:
                await self.device.set_light(self.lit["light_before"])
                self.lit["light_before"] = None
        except DeviceError as e:
            problem = problem or f"Night light could not be switched ({e})"
        if problem and problem != self.lit_problem:  # tried again on every reading, but said once
            self.store.event("info", problem)
        self.lit_problem = problem
        if self.lit != was:
            self.store.put("lit", self.lit)

    async def _tick(self):
        now = self.now()
        ts = now.timestamp()
        try:
            r = await self.device.read()
        except DeviceError as e:
            return self._problem(str(e))
        self._problem(None)
        was, self.reading, self.read_at = self.reading, r, ts
        blocked = r.tank_empty or r.tank_lifted
        if blocked and not (was and (was.tank_empty or was.tank_lifted)):
            self.store.event("problem", "Tank is empty" if r.tank_empty else "Tank is lifted")
        if r.rh is None or r.rh <= 0:
            return self._problem("No humidity reading")
        if self.early and ts >= self.early["until"]:
            self._set_early(None)
        rules = self.rules()
        self.store.add_sample(Sample(ts, r.rh, *r.setting, not blocked),
                              self.decision.goal if self.decision and self.controlling
                              and self.decision.phase != "off_hours" else None, r.raw)

        if ts - self.fitted > 1800:
            hist = self.store.samples(ts - 14 * 86400)
            self.model = await asyncio.to_thread(RoomModel.fit, hist)
            self.fitted = ts
            self.store.prune()
        samples = self.store.samples(ts - 86400)

        if self.override and ts >= self.override["until"]:
            self.set_override(None)
            self.store.event("info", "Manual setting ended, back to automatic")

        # Someone used the buttons or the VeSync app: respect it for a while.
        expected = ((self.override["mist"], self.override["warm"]) if self.override
                    else (self.mem.mist, self.mem.warm))
        if self.controlling and not blocked and expected[0] is not None:
            off = r.setting != tuple(expected) or (r.on and r.mode not in ("manual", ""))
            self.mismatch = self.mismatch + 1 if off else 0
            if self.mismatch >= 3:  # the cloud can lag, so not on the first sight
                self.mismatch = 0
                self.set_override({"mist": r.setting[0], "warm": r.setting[1],
                                   "until": ts + OVERRIDE_MINUTES * 60, "by": "device"})
                self.store.event("info", f"Changed outside this app to {label(*r.setting)}, "
                                         f"leaving it for {OVERRIDE_MINUTES} min")
            elif off and self.mismatch == 2 and not (self.override and self.override["by"] == "device"):
                await self._apply(*expected)

        mem = self.mem if self.controlling and not self.override else copy.copy(self.mem)
        if not self.controlling:
            mem.mist, mem.warm = r.setting
        if self.override and not (self.controlling and r.rh >= rules.limits.max_humidity):
            d = decide(now, samples, rules, self.model, copy.copy(mem))
            self.decision = d
            return
        before = (mem.mist, mem.warm)
        d = decide(now, samples, rules, self.model, mem)
        self.decision = d
        if not self.controlling or blocked:
            return
        if self.guarded != rules.limits.max_humidity:
            try:
                await self.device.guard(rules.limits.max_humidity)
                self.guarded = rules.limits.max_humidity
                self.store.put("guarded", self.guarded)
            except DeviceError as e:
                self.store.event("info", f"Built-in stop could not be set ({e})")
                self.guarded = rules.limits.max_humidity  # not stored: tried again after a restart
        for e in d.events:
            self.store.event("auto", e)
        if self.override:  # ceiling reached during a manual setting
            self.set_override(None)
        if (d.mist, d.warm) != before:
            if await self._apply(d.mist, d.warm):
                self.store.event("set", f"{label(d.mist, d.warm).capitalize()}: {d.reason}")
            else:
                mem.mist = None  # decide afresh next time
        self.mem = mem
        self.store.put("memory", asdict(mem))

    async def _apply(self, mist: int, warm: int) -> bool:
        try:
            await self.device.apply(mist, warm)
            self._shown(mist, warm)
            return True
        except DeviceError as e:
            self._problem(str(e))
            return False

    def _shown(self, mist: int, warm: int):
        """Show the new setting right away, before the next reading confirms it."""
        if self.reading:
            r = self.reading
            self.reading = replace(r, on=mist > 0, mist=mist, warm=warm, mode="manual", paused=False,
                                   display=r.display if r.on == (mist > 0) else None)  # may have changed with it

    # --- actions

    def set_override(self, o: dict | None):
        self.override, self.mismatch = o, 0
        self.store.put("override", o)

    async def take_control(self):
        self.controlling = True
        self.store.put("controlling", True)
        self.mem.mist = None
        self.set_override(None)
        self.store.event("info", "Took control")
        await self.tick()

    async def hand_back(self):
        """Back to the humidifier's own auto mode. This app then only watches."""
        async with self.lock:
            await self.device.hand_back(self.rules().at(self.now())[0].target)
            self.controlling = False
            self.store.put("controlling", False)
            self.set_override(None)
            self._set_early(None)
            self.store.event("info", "Handed back to the humidifier's own auto mode")
            await self._lights()

    async def manual(self, mist: int, warm: int, minutes: int, by: str = "you"):
        limits = self.store.rules().limits
        warm = min(warm, limits.max_warm) if mist else 0
        async with self.lock:
            if not self.controlling:
                raise DeviceError("Take control first")
            await self.device.apply(mist, warm)
            self._shown(mist, warm)
            self.set_override({"mist": mist, "warm": warm, "until": time.time() + minutes * 60, "by": by})
            self.store.event("info", f"{label(mist, warm).capitalize()} for {minutes} min, set by {by}")

    async def resume(self):
        self.set_override(None)
        self.mem.mist = None
        await self.tick()

    async def boost(self, minutes: int, by: str = "you"):
        if not self.controlling:
            raise DeviceError("Take control first")
        hours = self.store.rules().hours
        if by != "you" and hours.off_until(self.now()):
            raise DeviceError(f"Off hours until {hours.start}")
        self.set_override(None)
        self.mem.boost_until, self.mem.boost_manual = time.time() + minutes * 60, by == "you"
        self.store.event("info", f"Boost for {minutes} min, started by {by}")
        await self.tick()

    async def stop_boost(self):
        self.mem.boost_until, self.mem.boost_ended, self.mem.boost_manual = 0, time.time(), False
        await self.tick()

    def _set_early(self, e: dict | None):
        self.early = e
        self.store.put("early", e)

    async def bed_early(self):
        """Start the quiet period now, for this once."""
        if not self.controlling:
            raise DeviceError("Take control first")
        now, rules = self.now(), self.rules()
        found = rules.quiet_ahead(now)
        if not found:
            raise DeviceError("There is no quieter period coming up")
        p, start = found
        self._set_early({"name": p.name, "at": now.strftime("%H:%M"), "start": start.timestamp(),
                         "until": rules.at(start)[3].timestamp()})
        self.set_override(None)
        if self.mem.boost_until:
            self.mem.boost_until, self.mem.boost_ended, self.mem.boost_manual = 0, now.timestamp(), False
        self.store.event("info", f"{p.name} started early")
        await self.tick()

    async def undo_early(self):
        self._set_early(None)
        self.store.event("info", "Early night undone")
        await self.tick()

    async def activate(self, rules: Rules, author: str, note: str):
        self.store.add_rules(rules, author, note, "active")
        self.store.event("rules", f"Rules changed by {author}" + (f": {note}" if note else ""))
        self.mem.gave_up_at = 0
        await self.tick()

    # --- views

    def status(self) -> dict:
        r, d, rules = self.reading, self.decision, self.rules()
        p, _, n, ns = rules.at(self.now())
        off = rules.hours.off_until(self.now())
        early = self.early and self.early["until"] > self.now().timestamp()
        bed = ("undo" if self.now().timestamp() < self.early["start"] else None) if early else (
            "offer" if self.controlling and rules.quiet_ahead(self.now()) else None)
        return {
            "controlling": self.controlling, "mode": rules.mode, "error": self.error,
            "humidity": r and r.rh, "setting": r and label(*r.setting), "mist": r and r.setting[0],
            "warm": r and r.setting[1], "paused": bool(r and r.paused), "tank_empty": bool(r and r.tank_empty),
            "tank_lifted": bool(r and r.tank_lifted), "display_on": r and r.display,
            "night_light_on": r and r.light and r.light["on"],
            "read_at": self.read_at,
            "period": p.name, "target": p.target, "floor": p.floor, "next_period": n.name,
            "next_at": ns.timestamp(), "off_until": off.timestamp() if off else None, "bed_early": bed,
            "override": self.override, "boost_until": self.mem.boost_until,
            "decision": d and d.dict(), "local_time": self.now().strftime("%a %H:%M"),
            "outdoor": self.weather.now(),
        }

    def reach(self) -> dict:
        """Where each setting would settle, given how the room behaves right now."""
        m = self.model
        return {"confidence": m.confidence, "hours_learned": m.hours,
                "drift_now": round(m.bias, 2), "half_life_hours": round(0.693 / m.k, 1),
                "settings": [{"setting": label(a, b), "mist": a, "warm": b, "noise_score": noise(a, b),
                              "settles_at": round(m.settles_at(a, b), 1)}
                             for a, b in SETTINGS if a in (0, 1, 3, 5, 7, 9)]}

    def try_rules(self, rules: Rules, hours: float = 24) -> dict:
        rh = self.reading.rh if self.reading and self.reading.rh else 42
        return simulate(rules, self.model, rh, self.now(), hours)
