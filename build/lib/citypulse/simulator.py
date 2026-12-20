"""Device simulator: stands in for the field network (sensors, controllers, gateways).

Signals follow the shapes seen in real deployments: streetlights follow a dusk-to-dawn schedule,
bins fill faster in the day, PM2.5 peaks with morning and evening traffic, water quality drifts slowly.
Scenarios inject the faults an operator must handle, so the whole sense -> act loop can be shown live.
"""

from __future__ import annotations

import math
import random
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def ist_hour(ts: float) -> float:
    d = datetime.fromtimestamp(ts, IST)
    return d.hour + d.minute / 60


def lamps_scheduled_on(ts: float) -> bool:
    """Dusk-to-dawn schedule (IST)."""
    h = ist_hour(ts)
    return h >= 18.5 or h < 6.0


@dataclass
class Reading:
    device_id: str
    ts: float
    metrics: dict[str, float]


@dataclass
class Scenario:
    name: str
    zone: str
    until: float
    data: dict = field(default_factory=dict)


SCENARIOS = {
    "water_contamination": "Turbidity rises and residual chlorine collapses at a zone's water stations",
    "feeder_failure": "Power supply to one streetlight feeder is lost",
    "bin_overflow": "A cluster of bins in a zone fills up after a market day",
    "air_pollution_spike": "PM2.5 jumps (e.g. waste burning) next to an air monitor",
    "gateway_down": "A field gateway goes offline and its devices stop reporting",
    "wrong_way": "A traffic camera reports a wrong-way vehicle (TrafficLens event)",
}


class Simulator:
    def __init__(self, devices: list[dict], seed: int = 11, start: float | None = None):
        self.rng = random.Random(seed)
        self.devices = {d["id"]: d for d in devices}
        self.state: dict[str, dict] = {}
        self.scenarios: list[Scenario] = []
        self.last_ts = start
        for d in devices:
            s: dict = {}
            if d["type"] == "bin":
                s["fill"] = self.rng.uniform(8, 80)
            if d["type"] == "streetlight":
                s["fault"] = None  # None | "lamp" | "day_burn"
            if d["type"] == "air":
                s["base"] = 95.0 if d["zone"] == "Z63" else self.rng.uniform(60, 85)
            self.state[d["id"]] = s
        # a realistic starting point: a few things are already wrong when the operator logs in
        lamps = [d["id"] for d in devices if d["type"] == "streetlight"]
        for lid in self.rng.sample(lamps, 2):
            self.state[lid]["fault"] = "lamp"
        self.state[self.rng.choice(lamps)]["fault"] = "day_burn"

    # ------------------------------------------------------------------ scenarios
    def start_scenario(self, name: str, zone: str, duration_s: float = 600, now: float | None = None) -> Scenario:
        if name not in SCENARIOS:
            raise ValueError(f"unknown scenario {name}")
        now = now or time.time()
        sc = Scenario(name, zone, now + duration_s)
        if name == "bin_overflow":
            for d in self._of(zone, "bin")[:4]:
                self.state[d["id"]]["fill"] = max(self.state[d["id"]]["fill"], self.rng.uniform(91, 98))
        self.scenarios.append(sc)
        return sc

    def active(self, name: str, zone: str, now: float) -> bool:
        return any(s.name == name and s.zone == zone and s.until > now for s in self.scenarios)

    def _of(self, zone: str, dtype: str) -> list[dict]:
        return [d for d in self.devices.values() if d["zone"] == zone and d["type"] == dtype]

    # ------------------------------------------------------------------ field actions (the "Act" step)
    def repair(self, device_id: str) -> None:
        st = self.state.get(device_id)
        if st is not None and "fault" in st:
            st["fault"] = None

    def empty_bin(self, device_id: str) -> None:
        st = self.state.get(device_id)
        if st is not None and "fill" in st:
            st["fill"] = self.rng.uniform(2, 6)

    def clear_zone(self, zone: str) -> None:
        self.scenarios = [s for s in self.scenarios if s.zone != zone]

    def clear_scenario(self, name: str, zone: str) -> None:
        self.scenarios = [s for s in self.scenarios if not (s.name == name and s.zone == zone)]

    # ------------------------------------------------------------------ one reporting cycle
    def step(self, now: float | None = None) -> list[Reading]:
        now = now or time.time()
        dt = 0.0 if self.last_ts is None else max(0.0, now - self.last_ts)
        self.last_ts = now
        self.scenarios = [s for s in self.scenarios if s.until > now]
        h = ist_hour(now)
        out: list[Reading] = []
        g = self.rng.gauss
        for d in self.devices.values():
            if self.active("gateway_down", d["zone"], now):
                continue  # nothing arrives from this zone
            st, t, zone = self.state[d["id"]], d["type"], d["zone"]
            m: dict[str, float] = {}
            if t == "streetlight":
                if self.rng.random() < 1e-5:
                    st["fault"] = "lamp"
                supply = not self.active("feeder_failure", zone, now) or d["meta"]["feeder"] != f"{zone}-F1"
                on = lamps_scheduled_on(now)
                if st["fault"] == "day_burn":
                    on = True
                rated = d["meta"]["rated_w"]
                m["voltage_v"] = round(g(231, 2.5), 1) if supply else round(abs(g(0, 1.5)), 1)
                lamp_ok = st["fault"] != "lamp"
                m["power_w"] = (
                    round(rated * g(0.95, 0.02), 1) if (on and supply and lamp_ok) else round(abs(g(0.4, 0.2)), 1)
                )
                m["lamp_on"] = 1.0 if on else 0.0
            elif t == "bin":
                day = 1.35 if 8 <= h < 22 else 0.35
                st["fill"] = min(100.0, st["fill"] + d["meta"]["fill_rate"] * day * dt / 3600)
                m["fill_pct"] = round(st["fill"] + g(0, 0.6), 1)
                m["temp_c"] = round(g(29 if 10 <= h < 18 else 22, 1.2), 1)
            elif t == "water":
                drift = math.sin(now / 5400 + zlib.crc32(d["id"].encode()) % 7)
                if self.active("water_contamination", zone, now):
                    m["turbidity_ntu"] = round(g(9.5, 0.8), 2)
                    m["chlorine_mgl"] = round(max(0.0, g(0.07, 0.02)), 3)
                    m["ph"] = round(g(7.9, 0.1), 2)
                else:
                    m["turbidity_ntu"] = round(max(0.05, g(0.55 + 0.1 * drift, 0.08)), 2)
                    m["chlorine_mgl"] = round(max(0.0, g(0.55 + 0.05 * drift, 0.03)), 3)
                    m["ph"] = round(g(7.25, 0.06), 2)
            elif t == "air":
                rush = 1 + 0.35 * math.exp(-((h - 9) ** 2) / 3) + 0.45 * math.exp(-((h - 21.5) ** 2) / 4)
                pm25 = st["base"] * rush + g(0, 5)
                if self.active("air_pollution_spike", zone, now):
                    pm25 = g(330, 15)
                m["pm25"] = round(max(5.0, pm25), 1)
                m["pm10"] = round(m["pm25"] * g(1.7, 0.05), 1)
            elif t == "camera":
                peak = 0.4 + 0.6 * (math.exp(-((h - 9.5) ** 2) / 2.5) + math.exp(-((h - 18.5) ** 2) / 3))
                flow = max(2.0, 55 * peak + g(0, 3))
                m["vehicles_per_min"] = round(flow, 1)
                m["avg_speed_kmh"] = round(max(4.0, 42 - 0.35 * flow + g(0, 2)), 1)
            out.append(Reading(d["id"], now, m))
        return out
