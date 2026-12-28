from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from oasis.control import Memory, decide, simulate
from oasis.model import RoomModel, Sample, output
from oasis.rules import Hours, Rules
from oasis.rules import default_rules as shipped

TZ = ZoneInfo("Europe/Zurich")
DAY = datetime(2026, 12, 27, 12, 0, tzinfo=TZ)


def default_rules():
    r = shipped()
    r.hours.enabled = False
    return r


def run(model, rh, start, hours, rules=None, world=None, mem=None):
    """Closed loop. `world(now)` gives an extra drift in %/h the model does not know about.
    Readings are rounded to whole percent, like the device's."""
    rules, mem = rules or default_rules(), mem or Memory()
    now, samples, ds = start, [Sample(start.timestamp(), rh, 0, 0)], []
    for _ in range(int(hours * 30)):
        d = decide(now, samples, rules, model, mem)
        ds.append((now, rh, d))
        rh = model.predict(rh, d.mist, d.warm, 1 / 30) + (world(now) / 30 if world else 0)
        now += timedelta(minutes=2)
        samples.append(Sample(now.timestamp(), round(rh), d.mist, d.warm))
    return ds


def test_reaches_and_holds_without_chattering():
    ds = run(RoomModel(b0=-4), 40, DAY, 5)
    assert 46.5 < ds[-1][1] < 50
    changes = sum((a[2].mist, a[2].warm) != (b[2].mist, b[2].warm) for a, b in zip(ds, ds[1:]))
    assert changes <= 15


def test_night_never_heats():
    ds = run(RoomModel(), 40, DAY.replace(hour=23, minute=0), 7.9)
    assert all(d.warm == 0 and (d.mist <= 7 or d.phase == "boost") for _, _, d in ds)


def test_unreachable_target_becomes_best_effort():
    weak = RoomModel(b0=-11.3)
    ds = run(weak, 40, DAY, 5)
    assert ds[-1][2].phase == "best_effort"
    assert any("out of reach" in e for _, _, d in ds for e in d.events)
    top = max(weak.settles_at(9, 2), 0)
    assert ds[-1][1] > top - 2  # still close to the best it can do


def test_unreachable_night_goes_quiet_not_loud():
    ds = run(RoomModel(b0=-7), 41, DAY.replace(hour=23), 7)
    end = ds[-1][2]
    assert end.phase == "quiet_floor" and end.mist <= 7 and end.warm == 0


def test_sudden_drop_triggers_boost():
    ds = run(RoomModel(b0=-4), 48, DAY, 5, world=lambda t: -9 if t.hour == 15 else 0)
    phases = [d.phase for t, _, d in ds if t.hour in (15, 16)]
    assert "boost" in phases
    assert "boost" not in [d.phase for t, _, d in ds if t.hour < 15]


def test_prep_before_night():
    ds = run(RoomModel(b0=-3), 46, DAY.replace(hour=20), 3)
    prep = [d for _, _, d in ds if d.phase == "prep"]
    assert prep and all(d.goal >= 48 for d in prep)


def test_ceiling_and_heat_budget():
    r = default_rules()
    assert run(RoomModel(), 56, DAY, 0.1)[0][2].mist == 0
    r.periods[0].heat_minutes = 30
    ds = run(RoomModel(b0=-9), 38, DAY, 4, rules=r)
    assert 2 * sum(d.warm > 0 for _, _, d in ds) <= 34


def test_hard_heat_limit_beats_everything():
    r = default_rules()
    r.limits.max_warm = 0
    r.periods[0].emergency_warm = 3
    assert not any(d.warm for _, _, d in run(RoomModel(b0=-9), 34, DAY, 3, rules=r))


def test_comfort_is_quieter_at_night():
    r = default_rules()
    r.mode = "comfort"
    s = simulate(r, RoomModel(), 42, DAY)
    assert s["by_period"]["Night"]["average_noise_score"] < s["by_period"]["Day"]["average_noise_score"]
    assert s["highest_humidity"] < 55


def test_model_learns_room_from_rounded_readings():
    true = RoomModel(b0=-5, g=1.8, k=0.3)
    rh, t, out = 42.0, 0.0, []
    for i in range(3000):
        m, w = [(1, 0), (9, 2), (4, 0), (9, 0), (2, 1)][(i // 45) % 5]
        rh = true.predict(rh, m, w, 1 / 30)
        t += 120
        out.append(Sample(t, round(rh), m, w))
    m = RoomModel.fit(out)
    for s in [(3, 0), (9, 0), (9, 2)]:
        assert abs(m.settles_at(*s) - true.settles_at(*s)) < 2.5


def test_period_wraps_midnight_and_validates():
    r = default_rules()
    p, _, n, _ = r.at(DAY.replace(hour=2))
    assert (p.name, n.name) == ("Night", "Day")
    bad = r.model_dump()
    bad["periods"][0]["floor"] = 55
    with pytest.raises(ValueError):
        Rules.model_validate(bad)
    assert output(9, 3) == pytest.approx(550)


def test_off_hours():
    ds = run(RoomModel(b0=-4), 40, DAY.replace(hour=20), 13, rules=shipped())
    for t, _, d in ds:
        on = t.strftime("%H:%M") >= "21:30" or t.strftime("%H:%M") < "07:45"
        assert (d.phase == "off_hours") == (not on)
        assert on or (d.mist, d.warm) == (0, 0)
    first = next(d for t, _, d in ds if t.strftime("%H:%M") == "21:30")
    assert first.phase == "prep" and first.mist  # building up for the night starts right away
    assert ds[-1][2].reason == "off hours until 21:30"
    ds = run(RoomModel(b0=-4), 40, DAY.replace(hour=21, minute=26), .2, rules=shipped())
    assert ds[2][2].mist and not ds[1][2].mist  # no waiting when control was taken just before


def test_boost_by_hand_works_in_off_hours_then_off_again():
    ts = DAY.timestamp()
    mem = Memory(boost_until=ts + 1800, boost_manual=True)
    ds = run(RoomModel(b0=-4), 40, DAY, 1, rules=shipped(), mem=mem)
    assert ds[0][2].phase == "boost"
    assert all(d.phase in ("boost", "off_hours") for _, _, d in ds) and ds[-1][2].phase == "off_hours"


def test_running_hours():
    h = Hours()
    at = lambda s: h.off_until(DAY.replace(hour=int(s[:2]), minute=int(s[3:])))  # noqa: E731
    assert at("21:30") is None and at("03:00") is None and at("07:44") is None
    assert at("07:45") == at("21:29") == DAY.replace(hour=21, minute=30)
    h = Hours(start="06:00", stop="09:00")
    assert at("08:59") is None and at("05:00").day == DAY.day and at("09:00").day == DAY.day + 1
    with pytest.raises(ValueError):
        Hours(start="08:00", stop="08:00")
    assert Hours(enabled=False).off_until(DAY) is None


def test_simulation_leaves_off_hours_out():
    s = simulate(shipped(), RoomModel(b0=-4), 40, DAY)
    assert "Day" in s["by_period"] and any(t["phase"] == "off_hours" for t in s["trace"])
    assert s["average_noise_score"] > simulate(default_rules(), RoomModel(b0=-4), 40, DAY)["average_noise_score"] * .5
    assert "note" in simulate(shipped(), RoomModel(), 40, DAY, 2)
