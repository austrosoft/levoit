"""A small model of the room, learned from its own history.

    d(RH)/dt = b0 + g*u - k*(RH - 45)      RH in %, t in hours, u in 100 mL/h

`g` is how much the mist lifts humidity, `k` how fast the room loses it, `b0` how dry
the surroundings are. It answers: where does each setting end up, and how fast?
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

REF = 45.0
PRIOR = np.array([-6.8, 2.5, 0.4])
PRIOR_SD = np.array([3.0, 1.0, 0.2])
READING_SD = 1.5  # generous: neighbouring readings are not independent


@dataclass(frozen=True)
class Sample:
    ts: float
    rh: float
    mist: int  # 0 = not misting
    warm: int
    ok: bool = True  # False: tank empty or lifted, so the setting had no effect


def output(mist: int, warm: int) -> float:
    """Approximate mL/h. End points are from the manual (300 cool, 550 warm); the rest is interpolated."""
    return 0.0 if mist == 0 else 300 * mist / 9 * (1 + (550 / 300 - 1) * warm / 3)


def noise(mist: int, warm: int) -> float:
    """Relative noise score, 0 (off) to 46. Not decibels. Heating dominates on purpose."""
    return 0.0 if mist == 0 else 2.0 * mist + (0, 12, 20, 28)[warm]


SETTINGS = [(0, 0)] + [(m, w) for w in range(4) for m in range(1, 10)]


def slope(samples: list[Sample]) -> float | None:
    """Least-squares %/h. None if there is too little to go on."""
    if len(samples) < 5 or samples[-1].ts - samples[0].ts < 14 * 60:
        return None
    t = np.array([s.ts for s in samples]) / 3600
    y = np.array([s.rh for s in samples])
    t = t - t.mean()
    return float((t * (y - y.mean())).sum() / (t * t).sum())


def acceleration(samples: list[Sample]) -> float | None:
    """Change of slope over the window, %/h per hour. Negative while rising = levelling off."""
    if len(samples) < 10:
        return None
    mid = (samples[0].ts + samples[-1].ts) / 2
    a = slope([s for s in samples if s.ts <= mid])
    b = slope([s for s in samples if s.ts > mid])
    if a is None or b is None:
        return None
    return (b - a) / ((samples[-1].ts - samples[0].ts) / 2 / 3600)


def runs(samples: list[Sample], length: float = 5 * 3600) -> list[list[Sample]]:
    """Unbroken stretches of usable readings."""
    out, cur = [], []
    for s in samples:
        if cur and (not s.ok or s.ts - cur[-1].ts > 900 or s.ts - cur[0].ts > length):
            out.append(cur)
            cur = []
        if s.ok:
            cur.append(s)
    out.append(cur)
    return [r for r in out if len(r) >= 8 and r[-1].ts - r[0].ts >= 1500]


def responses(run: list[Sample], k: float) -> np.ndarray:
    """Columns: decay of the starting level, effect of b0, effect of g. The room is linear in these,
    so whole trajectories can be fitted at once. That copes with a sensor that only reports whole
    percents, where slopes over half an hour are mostly rounding."""
    rows = [(1.0, 0.0, 0.0)]
    d, a, b = 1.0, 0.0, 0.0
    for prev, s in zip(run, run[1:]):
        e = math.exp(-k * (s.ts - prev.ts) / 3600)
        f = (1 - e) / k
        d, a, b = d * e, a * e + f, b * e + f * output(s.mist, s.warm) / 100
        rows.append((d, a, b))
    return np.array(rows)


@dataclass
class RoomModel:
    b0: float = float(PRIOR[0])
    g: float = float(PRIOR[1])
    k: float = float(PRIOR[2])
    hours: float = 0.0  # of usable history behind the fit
    bias: float = 0.0  # recent deviation: an open window, colder air outside

    @classmethod
    def fit(cls, samples: list[Sample]) -> "RoomModel":
        rs = runs(samples)
        if not rs:
            return cls()
        w = 1 / READING_SD ** 2
        P = np.diag(1 / PRIOR_SD[:2] ** 2)
        best = None
        for k in np.geomspace(0.08, 1.6, 24):
            A, c, yy = P.copy(), P @ PRIOR[:2], ((k - PRIOR[2]) / PRIOR_SD[2]) ** 2 + PRIOR[:2] @ P @ PRIOR[:2]
            for r in rs:
                X = responses(r, k)
                y = np.array([s.rh for s in r]) - REF
                d = X[:, 0]
                Z = X[:, 1:] - np.outer(d, d @ X[:, 1:]) / (d @ d)  # the starting level is free
                v = y - d * (d @ y) / (d @ d)
                A += w * Z.T @ Z
                c += w * Z.T @ v
                yy += w * v @ v
            th = np.linalg.solve(A, c)
            cost = yy - c @ th
            if best is None or cost < best[0]:
                best = (cost, float(k), th)
        _, k, (b0, g) = best
        hours = sum(r[-1].ts - r[0].ts for r in rs) / 3600
        m = cls(float(b0), float(max(g, 0.3)), k, round(hours, 1))
        last = runs([s for s in samples if s.ts > samples[-1].ts - 5400])
        if last:
            X = responses(last[-1], k)
            y = np.array([s.rh for s in last[-1]]) - REF - X[:, 1] * m.b0 - X[:, 2] * m.g
            d, z = X[:, 0], X[:, 1]
            z = z - d * (d @ z) / (d @ d)
            m.bias = float(np.clip(z @ y * w / (z @ z * w + 1 / 2.0 ** 2), -4, 4))
        return m

    def rate(self, rh: float, out: float) -> float:
        return self.b0 + self.bias + self.g * out / 100 - self.k * (rh - REF)

    def settles_at(self, mist: int, warm: int) -> float:
        return REF + (self.b0 + self.bias + self.g * output(mist, warm) / 100) / self.k

    def predict(self, rh: float, mist: int, warm: int, hours: float) -> float:
        eq = self.settles_at(mist, warm)
        return eq + (rh - eq) * math.exp(-self.k * hours)

    @property
    def confidence(self) -> str:
        return "low" if self.hours < 12 else "medium" if self.hours < 72 else "good"
