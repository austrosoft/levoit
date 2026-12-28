"""What the controller may and may not do. Everything here is editable in the app."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Period(Strict):
    name: str = Field(min_length=1, max_length=30)
    start: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")  # runs until the next period starts
    target: int = Field(ge=35, le=60)
    floor: int = Field(ge=30, le=60)  # below this, comfort is considered lost
    max_mist: int = Field(ge=1, le=9)
    max_warm: int = Field(ge=0, le=3)  # 0 = heating never runs
    heat_minutes: int | None = Field(default=None, ge=0, le=1440)  # budget per period, None = unlimited
    emergency_warm: int = Field(default=0, ge=0, le=3)  # heating allowed only while below the floor
    recover_minutes: int = Field(default=60, ge=15, le=360)  # patience: longer = quieter
    boost: Literal["off", "cool", "full"] = "full"
    if_unattainable: Literal["best_effort", "quiet_floor"] = "best_effort"
    quiet_weight: float = Field(default=1.0, ge=0.1, le=10)  # comfort mode: how much noise matters
    display_off: bool = False  # the humidifier's own display goes dark for this period

    @model_validator(mode="before")
    @classmethod
    def _dark_night(cls, d):
        """Rules saved before this setting existed: the night goes dark, the rest stays as it was."""
        if isinstance(d, dict) and "display_off" not in d and str(d.get("name", "")).strip().lower() == "night":
            return {**d, "display_off": True}
        return d

    @model_validator(mode="after")
    def _order(self):
        if self.floor > self.target:
            raise ValueError(f"{self.name}: floor must not be above target")
        return self


class Boost(Strict):
    enabled: bool = True
    drop_per_hour: float = Field(default=3.0, ge=1, le=15)
    minutes: int = Field(default=30, ge=5, le=120)
    cooldown_minutes: int = Field(default=60, ge=0, le=360)
    max_warm: int = Field(default=3, ge=0, le=3)


class Prep(Strict):
    """Fill the room up before a quieter period begins."""
    enabled: bool = True
    minutes: int = Field(default=90, ge=15, le=240)
    extra: int = Field(default=3, ge=0, le=8)


class Limits(Strict):
    """Hard limits. Only editable by the owner in the app, never by Claude."""
    max_humidity: int = Field(default=55, ge=40, le=65)
    max_warm: int = Field(default=3, ge=0, le=3)
    claude_can_apply: bool = False


class Hours(Strict):
    """When the humidifier may run at all. Outside these hours it is switched off."""
    enabled: bool = True
    start: str = Field(default="21:30", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    stop: str = Field(default="07:45", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")

    @model_validator(mode="after")
    def _differ(self):
        if self.enabled and self.start == self.stop:
            raise ValueError("running hours: on and off must be different times")
        return self

    def off_until(self, now: datetime) -> datetime | None:
        """When it may run again, or None if it may run now."""
        t = now.strftime("%H:%M")
        runs = self.start <= t < self.stop if self.start < self.stop else t >= self.start or t < self.stop
        if not self.enabled or runs:
            return None
        h, m = map(int, self.start.split(":"))
        day = (now + timedelta(days=t >= self.start)).date()
        return datetime(day.year, day.month, day.day, h, m, tzinfo=now.tzinfo)


class Rules(Strict):
    mode: Literal["target", "comfort"] = "target"
    periods: list[Period] = Field(min_length=1, max_length=8)
    boost: Boost = Boost()
    prep: Prep = Prep()
    hours: Hours = Hours()
    limits: Limits = Limits()
    # The night light glows red while the tank is empty. "not_dark": but not in periods with display_off.
    tank_light: Literal["off", "not_dark", "always"] = "not_dark"
    retry_minutes: int = Field(default=180, ge=30, le=720)  # after giving up on a target, when to try again

    @model_validator(mode="after")
    def _periods(self):
        self.periods.sort(key=lambda p: p.start)
        starts = [p.start for p in self.periods]
        if len(set(starts)) != len(starts):
            raise ValueError("two periods start at the same time")
        for p in self.periods:
            if p.target >= self.limits.max_humidity:
                raise ValueError(f"{p.name}: target must stay below the {self.limits.max_humidity}% ceiling")
        return self

    def at(self, now: datetime) -> tuple[Period, datetime, Period, datetime]:
        """(current period, its start, next period, its start) in local time."""
        starts = []
        for d in (-1, 0, 1):
            day = (now + timedelta(days=d)).date()
            for p in self.periods:
                h, m = map(int, p.start.split(":"))
                starts.append((datetime(day.year, day.month, day.day, h, m, tzinfo=now.tzinfo), p))
        starts.sort(key=lambda x: x[0])
        i = max(i for i, (t, _) in enumerate(starts) if t <= now)
        return starts[i][1], starts[i][0], starts[i + 1][1], starts[i + 1][0]

    def quiet_ahead(self, now: datetime) -> tuple[Period, datetime] | None:
        """The quietest period and its next start, if it is quieter than now and at most four hours away."""
        loud = lambda p: (p.max_warm, p.max_mist)  # noqa: E731
        q = min(self.periods, key=loud)
        if loud(q) >= loud(self.at(now)[0]):
            return None
        h, m = map(int, q.start.split(":"))
        for d in (0, 1):
            day = (now + timedelta(days=d)).date()
            start = datetime(day.year, day.month, day.day, h, m, tzinfo=now.tzinfo)
            if start > now:
                return (q, start) if start - now <= timedelta(hours=4) else None

    def starting_early(self, name: str, at: str) -> Rules:
        """The same rules with this period starting at `at`. Whatever would have started in between is skipped."""
        r = self.model_copy(deep=True)
        q = next((p for p in r.periods if p.name == name), None)
        if q:
            wait = lambda t: (int(t[:2]) * 60 + int(t[3:]) - int(at[:2]) * 60 - int(at[3:])) % 1440  # noqa: E731
            r.periods = [p for p in r.periods if p is q or wait(p.start) >= wait(q.start)]
            q.start = at
            r.periods.sort(key=lambda p: p.start)
        return r


def default_rules() -> Rules:
    return Rules(periods=[
        Period(name="Day", start="07:00", target=48, floor=40, max_mist=9, max_warm=2,
               recover_minutes=60, boost="full"),
        Period(name="Evening", start="19:00", target=48, floor=42, max_mist=9, max_warm=2,
               recover_minutes=60, boost="full"),
        Period(name="Night", start="23:00", target=45, floor=38, max_mist=7, max_warm=0,
               recover_minutes=180, boost="cool", if_unattainable="quiet_floor", quiet_weight=4),
    ])
