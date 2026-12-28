"""Decides one setting at a time. Pure: no clock, no network, so it can be simulated."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from .model import SETTINGS, RoomModel, Sample, acceleration, noise, output, slope
from .rules import Rules

DWELL = 600  # seconds between ordinary changes


@dataclass
class Memory:
    """What the controller must remember between ticks. Survives restarts."""
    mist: int | None = None
    warm: int = 0
    changed_at: float = 0
    top_since: float = 0  # running at the most the limits allow since
    period_start: float = 0
    boost_until: float = 0
    boost_ended: float = 0
    boost_manual: bool = False
    gave_up_at: float = 0  # 0 = still going for the target
    gave_up_goal: float = 0


@dataclass
class Decision:
    mist: int
    warm: int
    phase: str  # hold | recover | prep | boost | best_effort | quiet_floor | comfort | ceiling | off_hours
    goal: float
    reason: str
    period: str
    rh: float
    trend: float | None = None
    accel: float | None = None
    reachable: float = 0  # best level the current limits allow in the long run
    heat_used: float = 0
    events: list[str] = field(default_factory=list)

    def dict(self):
        return asdict(self)


def label(m: int, w: int) -> str:
    if m == 0:
        return "off"
    return f"mist {m}" + (f" + heat {w}" if w else "")


def heat_minutes(samples: list[Sample], since: float) -> float:
    t = 0.0
    for a, b in zip(samples, samples[1:]):
        if a.ts >= since and a.warm and a.mist and b.ts - a.ts < 900:
            t += b.ts - a.ts
    return t / 60


def decide(now: datetime, samples: list[Sample], rules: Rules, model: RoomModel, mem: Memory) -> Decision:
    ts = now.timestamp()
    p, p_start, nxt, nxt_start = rules.at(now)
    recent = [s for s in samples if s.ts > ts - 600] or samples[-1:]
    rh = sum(s.rh for s in recent) / len(recent)
    hour = [s for s in samples if s.ts > ts - 3600]
    trend, accel = slope([s for s in hour if s.ts > ts - 1800]), acceleration(hour)
    cap = rules.limits.max_humidity
    events: list[str] = []

    if mem.period_start != p_start.timestamp():
        mem.period_start = p_start.timestamp()
        mem.gave_up_at = 0
    new_period = ts - p_start.timestamp() < 300

    # --- off hours: nothing runs, except a boost the owner asked for
    resume = rules.hours.off_until(now)

    def off() -> Decision:
        mem.mist, mem.warm, mem.changed_at = 0, 0, 0  # 0: free to start the moment the hours begin
        mem.boost_until, mem.boost_manual, mem.gave_up_at, mem.top_since = 0, False, 0, 0
        return Decision(0, 0, "off_hours", float(p.target), f"off hours until {rules.hours.start}", p.name,
                        round(rh, 1), trend, accel, events=events)

    if resume and not (mem.boost_manual and mem.boost_until > ts):
        return off()

    # --- limits for this moment
    max_mist, max_warm = p.max_mist, min(p.max_warm, rules.limits.max_warm)
    used = heat_minutes(samples, p_start.timestamp())
    budget_gone = p.heat_minutes is not None and used >= p.heat_minutes
    if budget_gone:
        max_warm = 0
    emergency = rh < p.floor and min(p.emergency_warm, rules.limits.max_warm) > max_warm
    if emergency:
        max_warm = min(p.emergency_warm, rules.limits.max_warm)

    goal, phase, horizon = float(p.target), "hold", p.recover_minutes / 60

    # --- fill up before a quieter period
    to_next = (nxt_start - now).total_seconds() / 60
    quieter = (nxt.max_warm, nxt.max_mist) < (p.max_warm, p.max_mist)
    if rules.prep.enabled and quieter and to_next <= rules.prep.minutes:
        goal = max(goal, min(nxt.target + rules.prep.extra, cap - 1))
        phase, horizon = "prep", max(to_next / 60, 0.4)

    def allowed(mm, mw):
        return [(m, w) for m, w in SETTINGS if m <= mm and w <= mw]

    options = allowed(max_mist, max_warm)
    reachable = max(model.settles_at(*o) for o in options)

    here = (mem.mist, mem.warm) if mem.mist is not None else None

    # --- is the target realistic? (levelled off below it at full allowed power, or the model rules it out)
    if mem.gave_up_at and (ts - mem.gave_up_at > rules.retry_minutes * 60 or rh >= goal):
        mem.gave_up_at = 0
        events.append("Trying for the full target again")
    if not mem.gave_up_at and rules.mode == "target" and ts > mem.boost_until and rh < goal - 1:
        at_top = here is not None and model.settles_at(*here) >= reachable - 1.5
        held = (ts - mem.top_since) / 60 if at_top and mem.top_since else 0
        mem.top_since = (mem.top_since or ts) if at_top else 0
        flat = trend is not None and trend < 0.7 and (accel is None or accel < 1.5)
        ruled_out = model.hours >= 12 and reachable < goal - 1.5
        short = reachable < goal - 1 or model.hours < 12
        if at_top and ((flat and held >= (45 if short else 120)) or (held >= 15 and ruled_out)):
            level = max(rh, reachable) if reachable < goal - 1 else rh
            mem.gave_up_at = ts
            mem.gave_up_goal = level if p.if_unattainable == "best_effort" else p.floor
            events.append(f"{goal:.0f}% is out of reach within the {p.name} limits: it levels off around "
                          f"{level:.0f}%")
    if mem.gave_up_at:
        goal, phase = min(goal, mem.gave_up_goal), p.if_unattainable

    # --- boost on a sudden drop, not on an ordinary drift down after we turned the mist down
    b = rules.boost
    if mem.boost_until and (ts >= mem.boost_until or rh >= goal + (1 if mem.boost_manual else 0.5)):
        mem.boost_until, mem.boost_ended, mem.boost_manual = 0, ts, False
        events.append("Boost finished")
        if resume:
            return off()
    half = [s for s in hour if s.ts > ts - 1800]
    expected = sum(model.rate(s.rh, output(s.mist, s.warm)) - model.bias for s in half) / max(len(half), 1)
    surprise = trend is not None and trend - expected <= -b.drop_per_hour / 2
    if (b.enabled and p.boost != "off" and not mem.boost_until and surprise
            and trend <= -b.drop_per_hour and rh < goal + 0.5 and ts - mem.boost_ended > b.cooldown_minutes * 60):
        mem.boost_until = ts + b.minutes * 60
        events.append(f"Dropping {-trend:.1f}% per hour, boosting")
    boosting = mem.boost_until > ts
    heat_ok = p.boost == "full" or mem.boost_manual

    # --- choose
    if rh >= cap:
        pick, phase, why = (0, 0), "ceiling", f"at the {cap}% ceiling, so off"
    elif boosting:
        w = min(b.max_warm, rules.limits.max_warm) if heat_ok and not budget_gone else max_warm
        pick, phase, why = (9, w), "boost", "getting humidity back up quickly"
    elif rules.mode == "comfort":
        pick, goal, why = _comfort(rh, p, options, model, cap, here)
        phase = "comfort"
    else:
        safe = [o for o in options if model.predict(rh, *o, horizon) < cap]
        ok = [o for o in safe if model.predict(rh, *o, horizon) >= goal - 0.2]
        if ok:
            pick = min(ok, key=lambda o: (noise(*o), output(*o)))
            if here in ok and noise(*here) <= noise(*pick) + 2.5:
                pick = here
            why = f"quietest setting that should reach {goal:.0f}% " + (
                "before " + nxt.name if phase == "prep" else f"in {p.recover_minutes} min")
            if phase == "hold" and rh < goal - 1:
                phase = "recover"
            elif phase == "hold":
                why = f"quietest setting that should hold {goal:.0f}%"
        else:
            # Best effort, but don't pay in noise for the last half percent.
            pool = safe or [(0, 0)]
            top = max(model.predict(rh, *o, max(horizon, 1)) for o in pool)
            pick = min((o for o in pool if model.predict(rh, *o, max(horizon, 1)) >= top - 0.4),
                       key=lambda o: noise(*o))
            phase = "recover" if phase == "hold" else phase
            why = f"most the {p.name} limits allow"
        if phase == "best_effort":
            why = f"{p.target}% isn't realistic now, holding about {goal:.0f}% as quietly as possible"
        elif phase == "quiet_floor":
            why = f"{p.target}% isn't realistic now, so staying quiet and keeping it above {p.floor}%"
    if emergency and pick[1]:
        why += f" (below the {p.floor}% floor, so heating is unlocked)"
    if budget_gone and p.max_warm:
        why += " (heating budget used up)"

    urgent = (here is None or new_period or bool(events) or phase in ("ceiling", "boost")
              or here not in options)
    if not urgent and pick != here and ts - mem.changed_at < DWELL:
        pick = here
    if pick != here:
        mem.mist, mem.warm, mem.changed_at = pick[0], pick[1], ts
    return Decision(pick[0], pick[1], phase, round(goal, 1), why, p.name, round(rh, 1), trend, accel,
                    round(reachable, 1), round(used, 1), events)


def _comfort(rh, p, options, model, cap, here):
    """No fixed target: trade dry air against noise, with noise weighted by the time of day."""
    hours = max(p.recover_minutes / 60, 1.0)

    def cost(o):
        r = model.predict(rh, *o, hours)
        if r >= cap:
            return 1e6
        dry = max(0.0, p.target - r)
        very = max(0.0, p.floor - r)
        return dry ** 2 + 6 * very ** 2 + 0.25 * p.quiet_weight * noise(*o) + (0 if o == here else 0.5)

    pick = min(options, key=cost)
    goal = max(p.floor, min(p.target, model.predict(rh, *pick, hours)))
    return pick, goal, f"best balance of humidity and noise for {p.name}, heading for about {goal:.0f}%"


def simulate(rules: Rules, model: RoomModel, start_rh: float, start: datetime, hours: float = 24,
             step: int = 300) -> dict:
    """Dry-run a rule set against the learned room."""
    mem, now, rh = Memory(), start, start_rh
    samples = [Sample(start.timestamp(), rh, 0, 0)]
    below = heat = loud = 0
    rhs, noises, trace, per = [], [], [], {}
    for i in range(int(hours * 3600 / step)):
        d = decide(now, samples, rules, model, mem)
        rh = model.predict(rh, d.mist, d.warm, step / 3600)
        now += timedelta(seconds=step)
        samples.append(Sample(now.timestamp(), rh, d.mist, d.warm))
        if len(samples) > 200:
            samples = samples[-200:]
        if i % max(1, 1800 // step) == 0:
            trace.append({"time": now.strftime("%H:%M"), "rh": round(rh, 1), "setting": label(d.mist, d.warm),
                          "phase": d.phase})
        if d.phase == "off_hours":  # nobody is there: only the running hours count
            continue
        n = noise(d.mist, d.warm)
        floor = rules.at(now)[0].floor
        below += rh < floor - 0.5
        heat += d.warm > 0
        rhs.append(rh)
        noises.append(n)
        q = per.setdefault(d.period, {"rh": [], "noise": [], "heat": 0})
        q["rh"].append(rh), q["noise"].append(n)
        q["heat"] += d.warm > 0
    m = step / 60
    if not rhs:
        return {"note": "Off hours for all of this time", "model_confidence": model.confidence, "trace": trace}
    return {
        "average_humidity": round(sum(rhs) / len(rhs), 1), "lowest_humidity": round(min(rhs), 1),
        "highest_humidity": round(max(rhs), 1), "minutes_below_floor": round(below * m),
        "heating_minutes": round(heat * m), "average_noise_score": round(sum(noises) / len(noises), 1),
        "by_period": {k: {"average_humidity": round(sum(v["rh"]) / len(v["rh"]), 1),
                          "average_noise_score": round(sum(v["noise"]) / len(v["noise"]), 1),
                          "heating_minutes": round(v["heat"] * m)} for k, v in per.items()},
        "model_confidence": model.confidence, "trace": trace,
    }
