"""Claude's side: one set of tools, used by the in-app chat, the comfort check-ins and the MCP server."""
from __future__ import annotations

import json
import time

import httpx
from pydantic import ValidationError

from .device import DeviceError
from .rules import Rules
from .service import Service
from .weather import at

GUIDE = """You tune a Levoit OasisMist 4.5L humidifier through its owner's own controller.
The goal: keep humidity comfortable with as little noise as possible. Heating is by far the noisiest part.
Nights matter most for quiet. If a target can't be reached within the limits, say so and suggest the best
realistic level instead of pushing harder.

Look at status, history and reach before suggesting anything. Always try_rules on the current rules and on
your idea, and compare: humidity, minutes below the floor, heating minutes and noise score by period.
Change one or two things at a time. Low model confidence means the simulation is a guess: say so.
Noise scores are relative, not decibels. The sensor sits in the humidifier and reports whole percents, so
don't read meaning into 1%. Outdoor values, if there are any, are modelled for the area. Outdoor moisture (g/m³)
matters more than temperature: dry outside air dries the room. `at_21` is that air's relative humidity once
warmed to 21 °C. The room model doesn't use the weather, so call a link to it a guess unless many days show it.
Outside the running `hours` it is off on purpose: nobody is in the room, so low humidity then is fine, and
simulations leave that time out. The `limits` block belongs to the owner and can't be changed by you.
Be brief and plain. Ask when something depends on the owner's comfort, such as how a night actually felt."""

RULES_SCHEMA = Rules.model_json_schema()


def _obj(props: dict | None = None, req: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props or {}, "required": req or []}


PATCH = {"type": "object", "description":
         "Only the fields to change. Top level: mode, retry_minutes, boost, prep, hours, tank_light, periods. "
         "`periods` maps a period name to its changed fields, e.g. {\"periods\": {\"Night\": {\"max_mist\": 4}}}. "
         "Setting a new name with all fields adds a period; null removes one."}

TOOLS = [
    ("status", "Current humidity, setting, phase, reason, period and any problem.", _obj()),
    ("history", "Humidity, settings and outdoor weather over time, oldest first, plus recent events.",
     _obj({"hours": {"type": "number", "minimum": 1, "maximum": 336}})),
    ("reach", "Where each setting would settle in this room, learned from its history, and how sure that is.", _obj()),
    ("rules", "The active rules, any open proposal, and what each field allows.", _obj()),
    ("try_rules", "Simulate a rule change for the next hours without applying it. Empty patch = current rules.",
     _obj({"patch": PATCH, "hours": {"type": "number", "minimum": 1, "maximum": 48}}, ["patch"])),
    ("change_rules", "Change the rules. Waits for the owner's approval in the app unless they allowed direct changes.",
     _obj({"patch": PATCH, "why": {"type": "string", "description": "One or two plain sentences for the owner"}},
          ["patch", "why"])),
    ("boost", "Raise humidity quickly for a while, within the current period's limits.",
     _obj({"minutes": {"type": "integer", "minimum": 5, "maximum": 120}}, ["minutes"])),
]


def merge(rules: Rules, patch: dict) -> Rules:
    if "limits" in patch:
        raise ValueError("limits can only be changed by the owner in the app")
    d = rules.model_dump()
    for k, v in patch.items():
        if k == "periods":
            if not isinstance(v, dict):
                raise ValueError("periods must map names to changes")
            by = {p["name"]: p for p in d["periods"]}
            for name, ch in v.items():
                if ch is None:
                    by.pop(name, None)
                else:
                    by[name] = {**by.get(name, {"name": name}), **ch}
            d["periods"] = list(by.values())
        elif isinstance(d.get(k), dict) and isinstance(v, dict):
            d[k] = {**d[k], **v}
        else:
            d[k] = v
    return Rules.model_validate(d)


async def call(svc: Service, name: str, a: dict) -> dict:
    try:
        return await _call(svc, name, a or {})
    except ValidationError as e:
        return {"error": "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())}
    except (ValueError, KeyError, TypeError, DeviceError) as e:
        return {"error": str(e)}


async def _call(svc: Service, name: str, a: dict) -> dict:
    rules = svc.store.rules()
    if name == "status":
        return svc.status()
    if name == "history":
        since = time.time() - min(max(float(a.get("hours", 24)), 1), 336) * 3600
        fmt = lambda t: time_label(svc, t)  # noqa: E731
        points = svc.weather.points(since)
        outdoor = lambda t: [w["temp"], w["moisture"]] if (w := at(points, t)) else [None, None]  # noqa: E731
        return {"columns": ["time", "humidity", "mist", "heat", "goal", "outdoor_temp_c", "outdoor_moisture_g_m3"],
                "rows": [[fmt(h["ts"]), h["rh"], h["mist"], h["warm"], h["goal"], *outdoor(h["ts"])]
                         for h in svc.store.history(since, 120)],
                "events": [f"{fmt(e['ts'])} {e['text']}" for e in svc.store.events(40) if e["ts"] >= since]}
    if name == "reach":
        return svc.reach()
    if name == "rules":
        return {"active": rules.model_dump(), "schema": RULES_SCHEMA,
                "open_proposal": next((v for v in svc.store.versions() if v["status"] == "proposed"), None)}
    if name == "try_rules":
        return svc.try_rules(merge(rules, a["patch"]), min(max(float(a.get("hours", 24)), 1), 48))
    if name == "change_rules":
        new = merge(rules, a["patch"])
        if rules.limits.claude_can_apply:
            await svc.activate(new, "Claude", str(a["why"]))
            return {"result": "applied"}
        svc.store.add_rules(new, "Claude", str(a["why"]), "proposed")
        svc.store.event("rules", f"Claude suggests: {a['why']}")
        return {"result": "waiting for the owner's approval in the app"}
    if name == "boost":
        await svc.boost(min(max(int(a["minutes"]), 5), 120), "Claude")
        return svc.status()
    raise ValueError(f"unknown tool {name}")


def time_label(svc: Service, ts: float) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(ts, svc.tz).strftime("%d.%m. %H:%M")


async def chat(svc: Service, key: str, model: str, messages: list[dict], rounds: int = 8) -> str:
    """Runs one exchange, including any tool calls, and returns Claude's text."""
    msgs = list(messages)
    tools = [{"name": n, "description": d, "input_schema": s} for n, d, s in TOOLS]
    async with httpx.AsyncClient(timeout=120) as http:
        for _ in range(rounds):
            r = await http.post("https://api.anthropic.com/v1/messages",
                                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                                json={"model": model, "max_tokens": 2000, "system": GUIDE, "tools": tools,
                                      "messages": msgs})
            if r.status_code != 200:
                kind = r.json().get("error", {}).get("type", "") if "json" in r.headers.get("content-type", "") else ""
                raise DeviceError(f"Claude is not available ({r.status_code} {kind})".strip())
            body = r.json()
            msgs.append({"role": "assistant", "content": body["content"]})
            uses = [c for c in body["content"] if c["type"] == "tool_use"]
            if not uses:
                return "\n".join(c["text"] for c in body["content"] if c["type"] == "text").strip()
            msgs.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": u["id"],
                 "content": json.dumps(await call(svc, u["name"], u["input"]))} for u in uses]})
    return "I ran out of steps on that one. Ask me to continue."


CHECK_IN = """Comfort check-in, no one is reading along. Look at how the last 24 hours went. If one small rule change
would clearly make it quieter without losing comfort, or more comfortable at the same noise, test it and submit it.
If not, change nothing. Never submit a change when model confidence is low. Reply in one sentence."""
