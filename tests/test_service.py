import os
os.environ.setdefault("DEMO", "1")
import asyncio
import importlib
import time

import pytest

from oasis import claude
from oasis.device import DeviceError, Reading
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


def test_login(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    for k, v in {"APP_PASSWORD": "correct horse battery", "VESYNC_EMAIL": "a@example.com", "VESYNC_PASSWORD": "x",
                 "DB_PATH": str(tmp_path / "a.db"), "DEMO": "0", "MCP_TOKEN": "", "ANTHROPIC_API_KEY": ""}.items():
        monkeypatch.setenv(k, v)
    import oasis.app as m
    m = importlib.reload(m)
    c = TestClient(m.app, base_url="https://testserver")  # no lifespan: nothing contacts VeSync
    assert c.get("/healthz").status_code == 200
    for method, path in (("GET", "/api/state"), ("POST", "/api/do/boost"), ("PUT", "/api/rules"), ("POST", "/api/chat")):
        assert c.request(method, path, json={}).status_code == 401
    c.cookies.set("session", f"{int(time.time()) + 999}.{'0' * 64}")
    assert c.get("/api/state").status_code == 401
    c.cookies.clear()
    assert c.post("/api/login", json={"password": "wrong"}).status_code == 401
    assert c.post("/api/login", json={"password": "correct horse battery"}).status_code == 200
    assert c.get("/api/state").status_code == 200
    for _ in range(10):
        c.post("/api/login", json={"password": "wrong"})
    assert c.post("/api/login", json={"password": "correct horse battery"}).status_code == 429
