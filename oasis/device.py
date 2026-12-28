"""The humidifier: the real one through VeSync's cloud, or a simulated one for demos."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass

from .model import RoomModel

log = logging.getLogger("oasis")


ALERT = {"on": True, "brightness": 40, "rgb": [255, 0, 0], "color_mode": "color"}  # 40 is as dim as it goes


class DeviceError(Exception):
    pass


@dataclass(frozen=True)
class Reading:
    rh: float | None
    on: bool
    mist: int
    warm: int
    mode: str
    tank_empty: bool
    tank_lifted: bool
    paused: bool = False  # on, but its own auto mode has stopped the mist
    display: bool | None = None  # None: not reported
    light: dict | None = None  # the night light, in the form set_light takes
    raw: dict | None = None  # what the device reported, kept so old readings can be reinterpreted

    @property
    def setting(self) -> tuple[int, int]:
        """What is really coming out, not what is dialled in."""
        return (self.mist, self.warm) if self.on and self.mist and not self.paused else (0, 0)


class VeSyncHumidifier:
    """All calls go through the cloud. There is no local API."""

    def __init__(self, login: tuple[str, str, str] | None = None, name: str | None = None):
        self._args, self._want = login, name  # login: email, password, country
        self._mgr = self._dev = None
        self._lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return self._args is not None

    async def sign_in(self, email: str, password: str, country: str):
        """Switch to this login if it works, otherwise keep the old one."""
        async with self._lock:
            old, self._args = self._args, (email, password, country)
            try:
                await self._guarded(self._connect)
            except BaseException:
                self._args, self._dev = old, None
                raise

    async def _connect(self):
        from pyvesync import VeSync

        if self._args is None:
            raise DeviceError("Not signed in to VeSync yet")
        await self.close()
        email, password, country = self._args
        mgr = VeSync(email, password, country_code=country)
        await mgr.__aenter__()
        self._mgr = mgr
        await mgr.login()
        await mgr.get_devices()
        found = [d for d in mgr.devices.humidifiers if self._want in (None, d.device_name)]
        warm = [d for d in found if getattr(d, "supports_warm_mist", False)]
        if not found:
            raise DeviceError("No matching humidifier in this VeSync account")
        self._dev = (warm or found)[0]
        log.info("Connected to a %s", self._dev.device_type)

    async def _call(self, fn):
        async def go():
            if self._dev is None:
                await self._connect()
            return await fn(self._dev)
        async with self._lock:
            return await self._guarded(go)

    async def _guarded(self, fn):
        from pyvesync.utils.errors import VeSyncLoginError

        try:
            async with asyncio.timeout(45):
                return await fn()
        except DeviceError:
            raise
        except Exception as e:  # the library raises many kinds; reconnect next time
            self._dev = None
            if isinstance(e, VeSyncLoginError):
                raise DeviceError("VeSync refused the sign-in. Check the email, password and country") from e
            # Only the type: messages could carry account details into the log.
            raise DeviceError(f"VeSync: {type(e).__name__}") from e

    async def read(self) -> Reading:
        async def go(d):
            d.state.connection_status = "unknown"
            await d.get_details()
            s = d.state
            if str(s.connection_status) not in ("online", "ConnectionStatus.ONLINE"):
                raise DeviceError("The humidifier is offline or did not answer")
            on, mode = str(s.device_status) == "on", str(s.mode or "")
            # In auto mode the device stops misting at its own target but keeps reporting the level it
            # would use. With automatic stop switched off it carries on at low mist instead.
            paused = on and mode == "auto" and bool(s.automatic_stop_config) and bool(s.auto_stop_target_reached)
            raw = {"on": on, "mode": mode, "mist_virtual_level": s.mist_virtual_level, "mist_level": s.mist_level,
                   "warm_enabled": s.warm_mist_enabled, "warm_level": s.warm_mist_level,
                   "auto_stop": s.automatic_stop_config, "target_reached": s.auto_stop_target_reached,
                   "auto_target": s.auto_target_humidity,
                   "display": str(s.display_status), "display_setting": str(s.display_set_status)}
            known = {"on", "off"} & {raw["display"], raw["display_setting"]}
            display = "on" in known if known else None
            light = None
            if getattr(d, "supports_rgb_nightlight", False) and s.rgb_nightlight_status is not None:
                light = {"on": s.rgb_nightlight_status == "on", "brightness": s.rgb_nightlight_brightness,
                         "rgb": [s.rgb_nightlight_red, s.rgb_nightlight_green, s.rgb_nightlight_blue],
                         "color_mode": s.rgb_nightlight_color_mode}
            raw["light"] = light
            return Reading(s.humidity, on, s.mist_virtual_level or 0,
                           (s.warm_mist_level or 0) if s.warm_mist_enabled else 0, mode,
                           bool(s.water_lacks), bool(s.water_tank_lifted), paused, display, light, raw)
        return await self._call(go)

    async def apply(self, mist: int, warm: int) -> None:
        async def go(d):
            if mist == 0:
                ok = await d.toggle_switch(False)
            else:
                ok = str(d.state.device_status) == "on" or await d.toggle_switch(True)
                if str(d.state.mode) != "manual":
                    ok = await d.set_mode("manual") and ok
                ok = await d.set_mist_level(mist) and ok
                ok = await d.set_warm_level(warm) and ok
            if not ok:
                raise DeviceError("The humidifier refused the setting")
        await self._call(go)

    async def set_display(self, on: bool) -> None:
        async def go(d):
            if not await d.toggle_display(on):
                raise DeviceError("The humidifier refused the display setting")
        await self._call(go)

    async def set_light(self, light: dict) -> None:
        async def go(d):
            # The library sends the mode it last saw, so put the wanted one there first. When switching off,
            # color and brightness still go along: they are what the light comes back with next time.
            before, d.state.rgb_nightlight_color_mode = d.state.rgb_nightlight_color_mode, light["color_mode"]
            r, g, b = light["rgb"]
            if not await d.set_rgb_nightlight(light["on"], light["brightness"], r, g, b):
                d.state.rgb_nightlight_color_mode = before
                raise DeviceError("The humidifier refused the light setting")
        await self._call(go)

    async def guard(self, ceiling: int) -> None:
        """Ask the device itself to stop at the ceiling, in case this service dies mid-run."""
        async def go(d):
            if not (await d.set_humidity(max(40, min(80, ceiling))) and await d.toggle_automatic_stop(True)):
                raise DeviceError("The humidifier refused the built-in stop")
        await self._call(go)

    async def hand_back(self, target: int) -> None:
        async def go(d):
            ok = str(d.state.device_status) == "on" or await d.toggle_switch(True)
            ok = await d.set_mode("auto") and ok
            ok = await d.set_humidity(max(40, min(80, target))) and ok
            if not ok:
                raise DeviceError("The humidifier refused to go back to auto")
        await self._call(go)

    async def close(self):
        mgr, self._mgr, self._dev = self._mgr, None, None
        if mgr:
            try:
                await mgr.__aexit__(None, None, None)
            except Exception:
                pass


class DemoHumidifier:
    """A made-up room, for trying the app without a device."""

    def __init__(self):
        self.room, self.rh, self.t = RoomModel(b0=-6.2, g=2.1, k=0.42), 41.0, time.time()
        self.s, self.mode = (3, 0), "manual"
        self.display, self.light = True, {**ALERT, "on": False}

    def step(self, now: float):
        self.rh = self.room.predict(self.rh, *self.s, (now - self.t) / 3600) + random.gauss(0, 0.05)
        self.t = now

    async def read(self) -> Reading:
        self.step(time.time())
        return Reading(round(self.rh), self.s[0] > 0, *self.s, self.mode, False, False,
                       display=self.display, light=self.light)

    async def apply(self, mist, warm):
        self.step(time.time())
        self.s, self.mode = (mist, warm if mist else 0), "manual"

    async def set_display(self, on):
        self.display = on

    async def set_light(self, light):
        self.light = light

    async def guard(self, ceiling):
        pass

    async def hand_back(self, target):
        self.s, self.mode = (5, 0), "auto"

    async def close(self):
        pass
