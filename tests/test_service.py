import os
os.environ.setdefault("DEMO", "1")
import asyncio
import importlib
import json
import time

import pytest

from oasis import claude
from oasis.device import DeviceError, Reading
from oasis.model import Sample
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


@pytest.fixture
def svc(tmp_path):
    return Service(Store(str(tmp_path / "x.db")), Fake(), "Europe/Zurich")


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
                auto_stop_target_reached=True, auto_target_humidity=48, connection_status="online")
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
