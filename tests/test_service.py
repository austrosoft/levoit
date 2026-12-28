import os
os.environ.setdefault("DEMO", "1")
import asyncio
import importlib
import json
import time
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from oasis import claude
from oasis.device import ALERT, DeviceError, Reading
from oasis.model import Sample
from oasis.rules import Rules, default_rules
from oasis.service import Service
from oasis.store import Store


class Fake:
    def __init__(self, rh=42):
        self.r, self.calls, self.fail = Reading(rh, True, 3, 0, "manual", False, False), [], False

    async def read(self):
        return self.r

    async def apply(self, mist, warm):
        if self.fail:
            raise DeviceError("no")
        self.calls.append((mist, warm))
        self.r = Reading(self.r.rh, mist > 0, mist, warm, "manual", False, False)

    async def guard(self, c):
        self.calls.append(("guard", c))

    async def hand_back(self, t):
        self.calls.append(("auto", t))


def all_day(path):
    """A store whose rules have no off hours, so tests don't depend on the clock."""
    s = Store(str(path))
    r = s.rules()
    r.hours.enabled = False
    s.add_rules(r, "test", "", "active")
    return s


@pytest.fixture
def svc(tmp_path):
    return Service(all_day(tmp_path / "x.db"), Fake(), "Europe/Zurich")


def go(c):
    return asyncio.run(c)


def test_watching_never_sends_anything(svc):
    async def f():
        for _ in range(4):
            await svc.tick()
        with pytest.raises(DeviceError):
            await svc.manual(5, 0, 30)
        with pytest.raises(DeviceError):
            await svc.boost(30)
    go(f())
    assert svc.device.calls == [] and svc.status()["humidity"] == 42


def test_takes_control_and_sets_guard(svc):
    go(svc.take_control())
    assert ("guard", 55) in svc.device.calls and len(svc.device.calls) == 2


def test_respects_changes_made_elsewhere(svc):
    async def f():
        await svc.take_control()
        real = svc.device.apply

        async def insists(m, w):  # someone keeps their own setting
            pass
        svc.device.r = Reading(42, True, 1, 1, "manual", False, False)
        svc.device.apply = insists
        for _ in range(3):
            await svc.tick()
        svc.device.apply = real
    go(f())
    assert svc.override and (svc.override["mist"], svc.override["warm"]) == (1, 1)


def test_failed_command_is_retried_not_mistaken_for_a_person(svc):
    async def f():
        svc.device.fail = True
        await svc.take_control()
        for _ in range(5):
            await svc.tick()
        assert not svc.override
        svc.device.fail = False
        await svc.tick()
    go(f())
    assert svc.device.r.setting == (svc.mem.mist, svc.mem.warm)


def test_ceiling_beats_manual(svc):
    async def f():
        await svc.take_control()
        await svc.manual(9, 3, 60)
        svc.device.r = Reading(58, True, 9, 3, "manual", False, False)
        svc.store.db.execute("delete from samples")
        await svc.tick()
    go(f())
    assert svc.device.r.setting == (0, 0)


def test_empty_tank_sends_nothing(svc):
    async def f():
        await svc.take_control()
        n = len(svc.device.calls)
        svc.device.r = Reading(42, False, 0, 0, "manual", True, False)
        for _ in range(4):
            await svc.tick()
        assert len(svc.device.calls) == n
    go(f())
    assert svc.override is None


def test_claude_proposes_but_cannot_touch_limits(svc):
    r = go(claude.call(svc, "change_rules", {"patch": {"periods": {"Night": {"max_mist": 3}}}, "why": "quiet"}))
    assert "approval" in r["result"]
    night = lambda: next(p for p in svc.store.rules().periods if p.name == "Night")  # noqa: E731
    assert night().max_mist == 7
    for bad in ({"limits": {"claude_can_apply": True}}, {"periods": {"Night": {"target": 90}}}, {"nope": 1}):
        assert "error" in go(claude.call(svc, "change_rules", {"patch": bad, "why": "x"}))
    t = go(claude.call(svc, "try_rules", {"patch": {}}))
    assert t["by_period"]


PW = "correct horse battery"
FORM = {"email": "a@example.com", "vesync_password": "x", "country": "ch", "password": PW}


@pytest.fixture
def web(tmp_path, monkeypatch):
    """Starts the real app without a lifespan, and with VeSync faked."""
    from fastapi.testclient import TestClient

    from oasis.device import VeSyncHumidifier

    async def connect(self):
        if self._args[1] == "bad":
            raise DeviceError("VeSync refused the sign-in")
        self._dev = object()

    async def read(self):
        return Reading(42, True, 3, 0, "manual", False, False)
    monkeypatch.setattr(VeSyncHumidifier, "_connect", connect)
    monkeypatch.setattr(VeSyncHumidifier, "read", read)

    def start(**env):
        for k, v in {"DB_PATH": str(tmp_path / "a.db"), "DEMO": "0", "MCP_TOKEN": "", "ANTHROPIC_API_KEY": "",
                     "RESET_LOGIN": "", "STORAGE_KEY": "k" * 32, **env}.items():
            monkeypatch.setenv(k, v)
        import oasis.app as m
        m = importlib.reload(m)
        return m, TestClient(m.app, base_url="https://testserver")
    return start


def test_setup_needs_the_code_from_the_log(web):
    m, c = web()
    assert c.get("/healthz").status_code == 200 and c.get("/api/hello").json()["setup"] is True
    assert not m.device.ready and c.get("/api/state").status_code == 401
    assert c.post("/api/login", json={"password": ""}).status_code == 409
    for code in ("", "aaaa-aaaa-aaaa", "é"):
        assert c.post("/api/setup", json={**FORM, "code": code}).status_code == 403
    ok = {**FORM, "code": m.account.code}
    assert c.post("/api/setup", json={**ok, "password": "short"}).status_code == 422
    assert c.post("/api/setup", json={**ok, "vesync_password": "bad"}).status_code == 503
    assert m.account.data is None and not m.device.ready
    assert c.post("/api/setup", json={**ok, "code": ok["code"].upper().replace("-", " ")}).status_code == 200
    assert c.get("/api/state").json()["status"]["humidity"] == 42
    c.cookies.clear()
    assert c.post("/api/setup", json=ok).status_code == 409  # cannot be claimed twice
    assert c.get("/api/state").status_code == 401


def test_setup_survives_a_restart_and_can_be_reset(web, tmp_path):
    m, c = web()
    assert c.post("/api/setup", json={**FORM, "code": m.account.code}).status_code == 200
    cookie = c.cookies["session"]
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("a.db*"))
    assert PW.encode() not in raw and b"a@example.com" not in raw
    assert (tmp_path / "a.db").stat().st_mode & 0o077 == 0
    m, c = web()
    c.cookies.set("session", cookie)
    assert m.device.ready and m.account.vesync == ("a@example.com", "x", "CH") and m.account.code is None
    assert c.get("/api/state").status_code == 200
    m, c = web(RESET_LOGIN="1")
    c.cookies.set("session", cookie)
    assert c.get("/api/hello").json()["setup"] is True and c.get("/api/state").status_code == 401
    assert c.post("/api/setup", json={**FORM, "code": m.account.code}).status_code == 200
    m, c = web(RESET_LOGIN="1")  # the same value does not reset again
    assert c.get("/api/hello").json()["setup"] is False


def test_login(web):
    m, c = web()
    assert c.post("/api/setup", json={**FORM, "code": m.account.code}).status_code == 200
    c.cookies.clear()
    for method, path in (("GET", "/api/state"), ("POST", "/api/do/boost"), ("PUT", "/api/rules"),
                         ("POST", "/api/chat"), ("POST", "/api/vesync")):
        assert c.request(method, path, json={}).status_code == 401
    c.cookies.set("session", f"{int(time.time()) + 999}.{'0' * 64}")
    assert c.get("/api/state").status_code == 401
    c.cookies.clear()
    assert c.post("/api/login", json={"password": "wrong"}).status_code == 401
    assert c.post("/api/login", json={"password": PW}).status_code == 200
    assert c.get("/api/state").status_code == 200
    new = {"email": "b@example.com", "vesync_password": "bad", "country": "DE"}
    assert c.post("/api/vesync", json=new).status_code == 503
    assert m.device._args == m.account.vesync == ("a@example.com", "x", "CH")
    assert c.post("/api/vesync", json={**new, "vesync_password": "y"}).status_code == 200
    assert m.device._args == m.account.vesync == ("b@example.com", "y", "DE")
    for _ in range(10):
        c.post("/api/login", json={"password": "wrong"})
    assert c.post("/api/login", json={"password": PW}).status_code == 429


def test_vesync_login_needs_its_key(web):
    m, c = web(STORAGE_KEY="")
    assert c.post("/api/setup", json={**FORM, "code": m.account.code}).status_code == 503
    assert m.account.data is None
    m, c = web()
    assert c.post("/api/setup", json={**FORM, "code": m.account.code}).status_code == 200
    for key in ("", "z" * 32):  # lost or changed: the app still opens and says what to do
        m, c = web(STORAGE_KEY=key)
        assert not m.device.ready
        assert c.post("/api/login", json={"password": PW}).status_code == 200
        assert "STORAGE_KEY" in c.get("/api/state").json()["status"]["error"]
    new = {"email": "a@example.com", "vesync_password": "y", "country": "CH"}
    assert c.post("/api/vesync", json=new).status_code == 200
    assert m.account.vesync[1] == "y" and c.get("/api/state").json()["status"]["error"] is None


def vesync(**state):
    """The real device class around a stand-in for the library's device."""
    from types import SimpleNamespace
    from oasis.device import VeSyncHumidifier

    base = dict(humidity=46, device_status="on", mode="auto", mist_virtual_level=1, mist_level=1, warm_mist_enabled=True,
                warm_mist_level=1, water_lacks=False, water_tank_lifted=False, automatic_stop_config=True,
                auto_stop_target_reached=True, auto_target_humidity=48, connection_status="online",
                display_status="on", display_set_status="on")
    s = SimpleNamespace(**{**base, **state})

    async def get_details():
        s.connection_status = "online"
    h = VeSyncHumidifier(("a@example.com", "x", "CH"))
    h._dev = SimpleNamespace(state=s, get_details=get_details)
    return h


@pytest.mark.parametrize("state, setting", [
    ({}, (0, 0)),  # auto mode has reached its target and stopped the mist
    ({"auto_stop_target_reached": False}, (1, 1)),
    ({"automatic_stop_config": False}, (1, 1)),  # then it carries on at low mist
    ({"mode": "manual"}, (1, 1)),
    ({"device_status": "off"}, (0, 0)),
])
def test_paused_humidifier_is_not_counted_as_misting(state, setting):
    assert go(vesync(**state).read()).setting == setting


def test_pause_is_logged_as_no_mist_and_shown(svc):
    svc.device = vesync()
    go(svc.tick())
    s = svc.store.samples(0)[-1]
    assert (s.mist, s.warm, s.ok) == (0, 0, True) and svc.status()["paused"]
    raw = json.loads(svc.store.db.execute("select raw from samples").fetchone()[0])
    assert raw["mist_virtual_level"] == 1 and raw["target_reached"] is True


def test_old_readings_survive_the_upgrade_but_are_not_learned_from(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("create table samples(ts real primary key, rh real, mist int, warm int, ok int, goal real)")
    db.execute("insert into samples values(1, 46, 1, 1, 1, null)")
    db.commit()
    db.close()
    assert [(s.rh, s.mist, s.ok) for s in Store(path).samples(0)] == [(46, 1, False)]
    st = Store(path)
    st.add_sample(Sample(2, 46, 0, 0), None, {"on": True})
    assert [s.ok for s in Store(path).samples(0)] == [False, True]  # only once, and readings survive a restart


# --- display and night light

BLUE = {"on": True, "brightness": 80, "rgb": [0, 0, 255], "color_mode": "color"}


class Lit(Fake):
    """Remembers its display and night light, like the real one."""
    def __init__(self, display=True, light=BLUE):
        super().__init__()
        self.display, self.light, self.empty, self.sent = display, light, False, []

    async def read(self):
        return replace(self.r, display=self.display, light=self.light, tank_empty=self.empty)

    async def set_display(self, on):
        if self.fail:
            raise DeviceError("no")
        self.display = on
        self.sent.append(on)

    async def set_light(self, light):
        if self.fail:
            raise DeviceError("no")
        self.light = light
        self.sent.append(light)


@pytest.fixture
def lit(tmp_path):
    s = Service(all_day(tmp_path / "lit.db"), Lit(), "Europe/Zurich")
    s.at = lambda hour, day=1: setattr(s, "now", lambda: datetime(2027, 1, day, hour, 0, tzinfo=s.tz))
    s.at(12)
    return s


def test_lights_untouched_while_watching(lit):
    async def f():
        for hour in (12, 23):
            for lit.device.empty in (False, True):
                lit.at(hour)
                await lit.tick()
    go(f())
    assert lit.device.sent == [] and lit.lit["light_before"] is None


def test_display_goes_off_at_night_and_back_on(lit):
    d = lit.device

    async def f():
        await lit.take_control()
        assert d.sent == []
        lit.at(23)
        await lit.tick()
        assert d.sent == [False]
        d.display = True  # switched on by hand during the night: stays
        lit.at(2, 2)
        await lit.tick()
        assert d.sent == [False]
        again = Service(lit.store, d, "Europe/Zurich")  # a restart in between
        again.now = lambda: datetime(2027, 1, 2, 8, 0, tzinfo=lit.tz)
        await again.tick()
        assert d.sent == [False, True]
    go(f())


def test_display_that_was_off_stays_off(lit):
    lit.device.display = False

    async def f():
        await lit.take_control()
        for hour, day in ((23, 1), (8, 2)):
            lit.at(hour, day)
            await lit.tick()
    go(f())
    assert lit.device.sent == []


def test_display_goes_off_when_the_humidifier_starts_during_the_night(lit):
    d = lit.device

    async def f():
        d.r, d.display = Reading(55, False, 0, 0, "manual", False, False), False  # at the ceiling, so off
        lit.at(23)
        await lit.take_control()
        assert d.sent == []
        lit.store.db.execute("delete from samples")
        d.r = replace(d.r, rh=36)
        lit.at(1, 2)
        await lit.tick()
        assert d.r.on and d.sent == []  # just switched on, its display not read yet
        d.display = True
        await lit.tick()
        assert d.sent == [False]
    go(f())


@pytest.mark.parametrize("before", [BLUE, {**BLUE, "on": False}])
def test_empty_tank_glows_and_the_old_light_comes_back(lit, before):
    d = lit.device
    d.light = before

    async def f():
        await lit.take_control()
        d.empty = True
        await lit.tick()
        await lit.tick()
        assert d.sent == [ALERT]
        d.empty = False
        await lit.tick()
        assert d.sent == [ALERT, before]
    go(f())


def test_tank_light_at_night(lit):
    d = lit.device

    async def f():
        await lit.take_control()
        d.empty = True
        await lit.tick()
        lit.at(23)
        await lit.tick()
        assert d.light == BLUE and d.display is False
        r = lit.store.rules()
        r.tank_light = "always"
        await lit.activate(r, "you", "")
        assert d.light == ALERT
        r.tank_light = "off"
        await lit.activate(r, "you", "")
        assert d.light == BLUE
    go(f())


def test_handing_back_restores_both_even_if_it_fails_at_first(lit):
    d = lit.device

    async def f():
        r = lit.store.rules()
        r.tank_light = "always"
        await lit.activate(r, "you", "")
        lit.at(23)
        d.empty = True
        await lit.take_control()
        assert d.display is False and d.light == ALERT
        d.fail = True
        await lit.hand_back()
        await lit.tick()
        assert d.display is False
        d.fail = False
        await lit.tick()
        assert d.display is True and d.light == BLUE
        n = len(d.sent)
        await lit.tick()
        assert len(d.sent) == n
    go(f())
    assert sum("Display could not" in e["text"] for e in lit.store.events()) == 1


def test_rules_from_before_get_a_dark_night():
    old = default_rules().model_dump()
    old.pop("tank_light"), old.pop("hours")
    for p in old["periods"]:
        p.pop("display_off")
    new = Rules.model_validate(old)
    assert {p.name: p.display_off for p in new.periods} == {"Day": False, "Evening": False, "Night": True}
    assert (new.hours.enabled, new.hours.start, new.hours.stop) == (True, "21:30", "07:45")
    for p in new.periods:
        p.display_off = False
    assert not any(p.display_off for p in Rules.model_validate_json(new.model_dump_json()).periods)


def test_commands_of_the_real_library(monkeypatch):
    """The library's own class for this model, with only the network replaced."""
    from types import SimpleNamespace

    from pyvesync.device_map import get_humidifier
    from pyvesync.devices.vesynchumidifier import VeSyncHumid200300S
    from pyvesync.models.vesync_models import ResponseDeviceDetailsModel

    from oasis.device import VeSyncHumidifier

    model = "LUH-O451S-WEU"
    details = ResponseDeviceDetailsModel(deviceRegion="EU", isOwner=True, deviceName="x", cid="x", deviceType=model,
                                         connectionType="wifi", type="wifi-air", configModule="x")
    dev = VeSyncHumid200300S(details, SimpleNamespace(), get_humidifier(model))
    sent = []
    state = {"enabled": True, "mist_virtual_level": 3, "mist_level": 3, "mode": "manual", "display": True,
             "water_lacks": True, "humidity": 44, "warm_enabled": False, "warm_level": 0,
             "configuration": {"auto_target_humidity": 48, "display": True, "automatic_stop": True},
             "rgbNightLight": {"action": "off", "colorMode": "gradient", "brightness": 100, "red": 0, "green": 0,
                               "blue": 255}}

    async def call(self, method, data=None, *a, **k):
        if method != "getHumidifierStatus":
            sent.append((method, data))
        return {"code": 0, "msg": "", "traceId": "1", "result": {"code": 0, "traceId": "1", "result": state}}
    monkeypatch.setattr(VeSyncHumid200300S, "call_bypassv2_api", call)
    h = VeSyncHumidifier(("a@example.com", "x", "CH"))
    h._dev = dev

    async def f():
        r = await h.read()
        assert r.tank_empty and r.display is True
        assert r.light == {"on": False, "brightness": 100, "rgb": [0, 0, 255], "color_mode": "gradient"}
        await h.set_display(False)
        await h.set_light(ALERT)
        await h.set_light(r.light)
        state["display"] = state["configuration"]["display"] = False
        assert (await h.read()).display is False
    go(f())
    assert sent[0] == ("setDisplay", {"state": False})
    alert, back = sent[1][1], sent[2][1]
    assert (alert["action"], alert["brightness"], alert["colorMode"]) == ("on", 40, "color")
    assert alert["red"] > 0 and alert["green"] == alert["blue"] == 0
    assert (back["action"], back["brightness"], back["colorMode"], back["blue"]) == ("off", 100, "gradient", 255)


def test_off_hours_switch_it_off_and_on(tmp_path):
    s = Service(Store(str(tmp_path / "h.db")), Lit(), "Europe/Zurich")
    d = s.device

    def at(day, hour, minute):
        s.now = lambda: datetime(2027, 1, day, hour, minute, tzinfo=s.tz)

    async def f():
        at(1, 12, 0)
        await s.tick()
        assert d.calls == []  # only watching
        await s.take_control()
        assert not d.r.on and s.status()["off_until"]
        with pytest.raises(DeviceError):
            await s.boost(30, "Claude")
        n = len(d.calls)
        at(1, 12, 10)
        await s.tick()
        assert len(d.calls) == n  # said once
        at(1, 21, 30)
        await s.tick()
        assert d.r.on and s.status()["off_until"] is None
        at(2, 7, 45)
        await s.tick()
        assert not d.r.on
    go(f())


def test_going_to_bed_early(lit):
    d = lit.device
    state = lambda: (lit.status()["period"], lit.status()["bed_early"])  # noqa: E731

    def at(day, hour, minute=0):
        lit.now = lambda: datetime(2027, 1, day, hour, minute, tzinfo=lit.tz)

    async def f():
        at(1, 21, 0)
        with pytest.raises(DeviceError):  # only watching
            await lit.bed_early()
        assert lit.status()["bed_early"] is None
        await lit.take_control()
        assert d.r.warm and state() == ("Evening", "offer")
        await lit.boost(30)
        await lit.bed_early()
        assert not d.r.warm and d.r.mist <= 7 and d.display is False and not lit.mem.boost_until
        assert state() == ("Night", "undo") and lit.status()["next_period"] == "Day"
        await lit.undo_early()
        assert state() == ("Evening", "offer") and d.display is True
        at(1, 21, 10)
        await lit.bed_early()
        lit.early = lit.store.get("early")  # as after a restart
        at(1, 23, 30)
        await lit.tick()
        assert state() == ("Night", None)
        at(2, 7)
        await lit.tick()
        assert state() == ("Day", None) and lit.early is None and d.display is True
        at(2, 21, 30)
        await lit.tick()
        assert state() == ("Evening", "offer")  # the next evening is normal again
    go(f())


def test_early_night_skips_what_would_start_in_between():
    r = default_rules()
    at = lambda h, m=0: datetime(2027, 1, 1, h, m, tzinfo=ZoneInfo("Europe/Zurich"))  # noqa: E731
    assert r.quiet_ahead(at(18, 59)) is None and r.quiet_ahead(at(19))[0].name == "Night"
    assert r.quiet_ahead(at(23)) is None
    e = r.starting_early("Night", "18:30")
    assert [p.name for p in e.periods] == ["Day", "Night"] and e.at(at(20))[0].name == "Night"
    assert len(r.periods) == 3 and r.starting_early("Gone", "18:30") == r
