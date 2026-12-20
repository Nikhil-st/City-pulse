"""The "analyse" layer: rules from Indian standards, AI anomaly detection, forecasts and correlation.

Design rules that keep an operator's queue usable:
- Debounce: a condition must hold for N consecutive readings before it raises anything.
- De-duplicate: one open incident per (problem, asset); repeats only bump a counter.
- Correlate: many lamps losing supply on one feeder is ONE feeder incident, not eight lamp incidents.
- Predict: a bin that will overflow in two hours is raised before it overflows.
"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict, deque
from statistics import median

from .db import Database, dumps
from .fleet import REPORT_INTERVAL_S, ZONE_BY_ID
from .incidents import IncidentService
from .simulator import Reading, lamps_scheduled_on
from .standards import aqi, aqi_category, water_violations

HISTORY_S = 2 * 3600
ANOMALY_METRICS = {"turbidity_ntu", "chlorine_mgl", "vehicles_per_min", "pm25"}
METRIC_LABELS = {
    "turbidity_ntu": "turbidity",
    "chlorine_mgl": "residual chlorine",
    "vehicles_per_min": "traffic volume",
    "pm25": "PM2.5",
}
TYPE_CATEGORY = {"water": "Water supply", "air": "Environment", "camera": "Mobility", "bin": "Solid waste"}
HISTORY_METRICS = ANOMALY_METRICS | {"fill_pct"}
PERSIST_EVERY_S = 60  # telemetry kept for charts is downsampled to one point a minute per device


# ---------------------------------------------------------------------------- statistics
def robust_z(values: list[float], x: float) -> float:
    """Modified z-score (Iglewicz & Hoaglin): median/MAD, unaffected by the outliers it looks for."""
    if len(values) < 20:
        return 0.0
    med = median(values)
    mad = median(abs(v - med) for v in values)
    if mad < 1e-9:
        return 0.0
    return 0.6745 * (x - med) / mad


def linear_slope_per_hour(points: list[tuple[float, float]]) -> float:
    """Least-squares slope of (timestamp, value) points, in value units per hour."""
    if len(points) < 3:
        return 0.0
    t0 = points[0][0]
    xs = [(t - t0) / 3600 for t, _ in points]
    ys = [v for _, v in points]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    return 0.0 if var == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / var


def bin_forecast(points: list[tuple[float, float]], now: float) -> dict:
    """Fill rate over the last 2 h and the time until the bin is full."""
    recent = [(t, v) for t, v in points if now - t <= 7200]
    # a collection resets the bin: only fit the readings since the last big drop
    for i in range(len(recent) - 1, 0, -1):
        if recent[i - 1][1] - recent[i][1] > 20:
            recent = recent[i:]
            break
    rate = linear_slope_per_hour(recent)
    fill = points[-1][1] if points else 0.0
    eta_h = (100 - fill) / rate if rate > 0.05 else None
    return {
        "fill_pct": round(fill, 1),
        "rate_pct_per_h": round(rate, 2),
        "hours_to_full": round(eta_h, 1) if eta_h is not None else None,
    }


def holt_forecast(
    values: list[float], steps: int, alpha: float = 0.5, beta: float = 0.2, phi: float = 0.85
) -> list[float]:
    """Holt's smoothing with a damped trend: a light, explainable short-horizon forecast that does not
    run away when the last few points jump."""
    if len(values) < 2:
        return [values[-1]] * steps if values else []
    level, trend = values[0], values[1] - values[0]
    for v in values[1:]:
        prev = level
        level = alpha * v + (1 - alpha) * (level + phi * trend)
        trend = beta * (level - prev) + (1 - beta) * phi * trend
    out, damp = [], 0.0
    for k in range(steps):
        damp += phi ** (k + 1)
        out.append(max(0.0, level + damp * trend))
    return out


# ---------------------------------------------------------------------------- engine
class AnalyticsEngine:
    def __init__(self, db: Database, incidents: IncidentService):
        self.db = db
        self.incidents = incidents
        self.devices = {d["id"]: d for d in db.all("SELECT id, type, name, zone, lat, lon, meta FROM devices")}
        for d in self.devices.values():
            d["meta"] = json.loads(d["meta"])
        self.history: dict[tuple[str, str], deque] = defaultdict(lambda: deque(maxlen=HISTORY_S // REPORT_INTERVAL_S))
        self.counters: dict[str, int] = defaultdict(int)
        self.last_values: dict[str, dict] = {}
        self.last_seen: dict[str, float] = {}
        self.last_persist: dict[str, float] = {}
        self.water_state: dict[str, dict[str, list[str]]] = defaultdict(dict)

    # ------------------------------------------------------------------ ingestion
    def ingest(
        self, readings: list[Reading], evaluate: bool = True, now: float | None = None, persist_all: bool = False
    ) -> None:
        now = now or (readings[-1].ts if readings else time.time())
        rows, dev_rows = [], []
        for r in readings:
            if r.device_id not in self.devices:
                continue
            keep = persist_all or r.ts - self.last_persist.get(r.device_id, 0) >= PERSIST_EVERY_S
            if keep:
                self.last_persist[r.device_id] = r.ts
            for k, v in r.metrics.items():
                if keep:
                    rows.append((r.device_id, r.ts, k, float(v)))
                if k in HISTORY_METRICS:
                    self.history[(r.device_id, k)].append((r.ts, float(v)))
            self.last_values[r.device_id] = r.metrics
            self.last_seen[r.device_id] = r.ts
            dev_rows.append((r.ts, dumps(r.metrics), r.device_id))
        if rows:
            self.db.executemany("INSERT INTO telemetry (device_id, ts, metric, value) VALUES (?,?,?,?)", rows)
        if dev_rows:
            self.db.executemany("UPDATE devices SET last_seen=?, last_values=? WHERE id=?", dev_rows)
        if evaluate:
            self.evaluate(readings, now)

    def series(self, device_id: str, metric: str) -> list[tuple[float, float]]:
        return list(self.history[(device_id, metric)])

    # ------------------------------------------------------------------ helpers
    def _hold(self, key: str, condition: bool, need: int) -> bool:
        """Debounce: True once `condition` has held for `need` consecutive readings."""
        self.counters[key] = self.counters[key] + 1 if condition else 0
        return self.counters[key] >= need

    def _clear(self, key: str, condition_ok: bool, need: int, reason: str, now: float) -> None:
        ck = f"clear:{key}"
        self.counters[ck] = self.counters[ck] + 1 if condition_ok else 0
        if self.counters[ck] == need:
            self.incidents.auto_resolve(key, reason, now)

    # ------------------------------------------------------------------ rules
    def evaluate(self, readings: list[Reading], now: float) -> None:
        supply_lost: dict[str, list[dict]] = defaultdict(list)
        for r in readings:
            d = self.devices.get(r.device_id)
            if d is None:
                continue
            m = r.metrics
            t = d["type"]
            if t == "streetlight":
                self._streetlight(d, m, now, supply_lost)
            elif t == "bin":
                self._bin(d, m, now)
            elif t == "water":
                self._water(d, m, now)
            elif t == "air":
                self._air(d, m, now)
            elif t == "camera":
                self._camera(d, m, now)
        self._feeders(supply_lost, now)
        self._water_zones(now)
        # AI runs after the rules, so it only speaks up where the rules have nothing to say yet
        for r in readings:
            d = self.devices.get(r.device_id)
            if d is not None:
                self._anomalies(d, r.metrics, now)
        self._offline(now)

    def _streetlight(self, d, m, now, supply_lost):
        did = d["id"]
        if m.get("voltage_v", 230) < 100:
            supply_lost[d["meta"]["feeder"]].append(d)
            return
        scheduled = lamps_scheduled_on(now)
        key = f"lamp:{did}"
        out = scheduled and m.get("power_w", 0) < 5
        if self._hold(key, out, 2) and self.counters[key] == 2:
            self.incidents.raise_incident(
                "lamp_failure",
                source="rule",
                device=d,
                dedup_key=key,
                now=now,
                description=f"Scheduled ON but drawing {m.get('power_w')} W at {m.get('voltage_v')} V supply.",
                details={"power_w": m.get("power_w"), "voltage_v": m.get("voltage_v")},
            )
        if scheduled:
            self._clear(key, m.get("power_w", 0) > 20, 2, "lamp reports power again", now)
        key = f"dayburn:{did}"
        burning = (not scheduled) and m.get("power_w", 0) > 20
        if self._hold(key, burning, 3) and self.counters[key] == 3:
            kwh_day = round(m["power_w"] * 12 / 1000, 2)
            self.incidents.raise_incident(
                "day_burning",
                source="rule",
                device=d,
                dedup_key=key,
                now=now,
                description=f"Lamp drawing {m['power_w']} W in daylight, wasting about {kwh_day} kWh a day.",
                details={"power_w": m["power_w"], "kwh_per_day": kwh_day},
            )
        self._clear(key, not burning, 3, "lamp switched off", now)

    def _feeders(self, supply_lost: dict[str, list[dict]], now: float) -> None:
        feeders: dict[str, list[dict]] = defaultdict(list)
        for d in self.devices.values():
            if d["type"] == "streetlight":
                feeders[d["meta"]["feeder"]].append(d)
        for feeder, lamps in feeders.items():
            lost = supply_lost.get(feeder, [])
            key = f"feeder:{feeder}"
            correlated = len(lost) >= max(2, math.ceil(0.6 * len(lamps)))
            if self._hold(key, correlated, 2) and self.counters[key] == 2:
                z = lamps[0]["zone"]
                lat = sum(x["lat"] for x in lost) / len(lost)
                lon = sum(x["lon"] for x in lost) / len(lost)
                self.incidents.raise_incident(
                    "feeder_outage",
                    source="rule",
                    zone=z,
                    lat=lat,
                    lon=lon,
                    dedup_key=key,
                    now=now,
                    title=f"Feeder {feeder} outage ({len(lost)} of {len(lamps)} lamps without supply)",
                    description=f"{len(lost)} controllers on feeder {feeder} in {ZONE_BY_ID[z].name} report no "
                    "supply voltage at the same time: a supply fault, not lamp faults.",
                    details={"feeder": feeder, "lamps": [x["id"] for x in lost]},
                )
            self._clear(key, not lost, 2, "supply restored on all lamps", now)

    def _bin(self, d, m, now):
        did, fill = d["id"], m.get("fill_pct", 0)
        key = f"bin:{did}:overflow"
        if self._hold(key, fill >= 95, 2) and self.counters[key] == 2:
            self.incidents.raise_incident(
                "bin_overflow",
                source="rule",
                device=d,
                dedup_key=key,
                now=now,
                description=f"Fill level {fill:.0f}%.",
                details={"fill_pct": fill},
            )
        self._clear(key, fill < 50, 1, "bin emptied", now)
        fc = bin_forecast(self.series(did, "fill_pct"), now)
        key_p = f"bin:{did}:predict"
        soon = fc["hours_to_full"] is not None and fc["hours_to_full"] <= 2 and 75 <= fill < 95
        if self._hold(key_p, soon, 3) and self.counters[key_p] == 3:
            self.incidents.raise_incident(
                "bin_overflow_predicted",
                source="ai",
                device=d,
                dedup_key=key_p,
                now=now,
                description=f"At {fc['rate_pct_per_h']}%/h the bin will be full in about {fc['hours_to_full']} h.",
                details=fc,
            )
        self._clear(key_p, fill < 50, 1, "bin emptied", now)
        key_f = f"bin:{did}:fire"
        if self._hold(key_f, m.get("temp_c", 25) >= 60, 2) and self.counters[key_f] == 2:
            self.incidents.raise_incident(
                "bin_fire_risk",
                source="rule",
                device=d,
                dedup_key=key_f,
                now=now,
                description=f"Internal temperature {m['temp_c']} °C.",
            )

    def _water(self, d, m, now):
        self.water_state[d["zone"]][d["id"]] = water_violations(
            m.get("ph"), m.get("turbidity_ntu"), m.get("chlorine_mgl")
        )

    def _water_zones(self, now: float) -> None:
        """One incident per supply zone, listing every station that is out of limits."""
        for zone, stations in self.water_state.items():
            bad = {did: v for did, v in stations.items() if v}
            key = f"water:{zone}"
            if self._hold(key, bool(bad), 2) and self.counters[key] == 2:
                first = self.devices[next(iter(bad))]
                lines = [f"{self.devices[did]['name'].split(' · ')[0]}: {'; '.join(v)}" for did, v in bad.items()]
                self.incidents.raise_incident(
                    "water_quality",
                    source="rule",
                    device=first,
                    dedup_key=key,
                    now=now,
                    title=f"Drinking water outside IS 10500 limits ({len(bad)} of {len(stations)} stations)",
                    description=" | ".join(lines) + ".",
                    details={
                        "stations": {did: {"violations": v, **self.last_values.get(did, {})} for did, v in bad.items()}
                    },
                )
            self._clear(key, not bad, 3, "all stations back within IS 10500", now)

    def _air(self, d, m, now):
        idx = aqi(m.get("pm25"), m.get("pm10"))
        key = f"air:{d['id']}"
        if idx is None:
            return
        if self._hold(key, idx >= 301, 3):
            sev = "critical" if idx >= 401 else "high"
            if self.counters[key] == 3 or sev == "critical":
                self.incidents.raise_incident(
                    "air_quality",
                    source="rule",
                    device=d,
                    dedup_key=key,
                    now=now,
                    severity=sev,
                    title=f"Air quality {aqi_category(idx).lower()} (AQI {idx})",
                    description=f"PM2.5 {m.get('pm25')} µg/m³, PM10 {m.get('pm10')} µg/m³ (CPCB NAQI {idx}).",
                    details={"aqi": idx, "pm25": m.get("pm25"), "pm10": m.get("pm10")},
                )
        self._clear(key, idx < 250, 3, "AQI below 250", now)

    def _camera(self, d, m, now):
        key = f"congestion:{d['id']}"
        jam = m.get("avg_speed_kmh", 40) < 12 and m.get("vehicles_per_min", 0) > 35
        if self._hold(key, jam, 4) and self.counters[key] == 4:
            self.incidents.raise_incident(
                "traffic_congestion",
                source="rule",
                device=d,
                dedup_key=key,
                now=now,
                description=f"Average speed {m['avg_speed_kmh']} km/h at {m['vehicles_per_min']} vehicles/min.",
            )
        self._clear(key, not jam, 4, "traffic moving", now)

    def _anomalies(self, d, m, now):
        for metric, x in m.items():
            if metric not in ANOMALY_METRICS:
                continue
            hist = [v for _, v in list(self.history[(d["id"], metric)])[:-1]]
            z = robust_z(hist, x)
            key = f"anomaly:{d['id']}:{metric}"
            if self._hold(key, abs(z) >= 6, 2) and self.counters[key] == 2:
                # only an *early* warning: skip if a rule incident is already open for this device
                if self.db.scalar(
                    "SELECT COUNT(*) FROM incidents WHERE status!='resolved' AND source!='ai' AND "
                    "(device_id=? OR (zone=? AND category=?))",
                    (d["id"], d["zone"], TYPE_CATEGORY.get(d["type"], "")),
                ):
                    continue
                # one early warning per device is enough
                if self.db.scalar(
                    "SELECT COUNT(*) FROM incidents WHERE status!='resolved' AND source='ai' AND device_id=?",
                    (d["id"],),
                ):
                    continue
                med = round(median(hist), 2)
                self.incidents.raise_incident(
                    "anomaly",
                    source="ai",
                    device=d,
                    dedup_key=key,
                    now=now,
                    title=f"Unusual {METRIC_LABELS[metric]} at {d['name'].replace(' · ', ', ')}",
                    description=f"{METRIC_LABELS[metric].capitalize()} {x} vs a typical {med} for this sensor (robust "
                    f"z-score {z:.1f}). An early warning: the reading has left its normal pattern, "
                    "before any regulatory limit is crossed.",
                    details={"metric": metric, "value": x, "median": med, "z": round(z, 1)},
                )
            self._clear(key, abs(z) < 3, 4, "back to normal range", now)

    def _offline(self, now: float) -> None:
        stale = now - 6 * REPORT_INTERVAL_S
        by_zone: dict[str, list[dict]] = defaultdict(list)
        for did, d in self.devices.items():
            seen = self.last_seen.get(did)
            if seen is not None and seen < stale:
                by_zone[d["zone"]].append(d)
        for zone in ZONE_BY_ID:
            gone = by_zone.get(zone, [])
            key = f"offline:{zone}"
            if gone and not self.db.scalar(
                "SELECT COUNT(*) FROM incidents WHERE dedup_key=? AND status!='resolved'", (key,)
            ):
                z = ZONE_BY_ID[zone]
                self.incidents.raise_incident(
                    "device_offline",
                    source="system",
                    zone=zone,
                    lat=z.lat,
                    lon=z.lon,
                    dedup_key=key,
                    now=now,
                    severity="high" if len(gone) >= 5 else "medium",
                    title=f"{len(gone)} device{'s' if len(gone) > 1 else ''} not reporting in {z.name}",
                    description="No data for over 30 seconds. Several devices in one area at once usually means a "
                    "gateway or backhaul fault.",
                    details={"devices": [x["id"] for x in gone]},
                )
            if not gone:
                self.incidents.auto_resolve(key, "devices reporting again", now)

    # ------------------------------------------------------------------ housekeeping
    def prune(self, now: float, keep_s: float = 24 * 3600) -> None:
        self.db.execute("DELETE FROM telemetry WHERE ts < ?", (now - keep_s,))
