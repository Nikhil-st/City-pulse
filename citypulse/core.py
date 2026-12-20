"""The city node: ties the field network, analytics, incidents and field actions into one loop.

Sense (simulator / ingest API) -> Analyse (rules + AI) -> Decide (incidents, playbooks, SLA)
-> Act (dispatch a crew; the fix flows back from the field and closes the incident).
"""

from __future__ import annotations

import os
import random
import threading
import time
from collections import deque

from .analytics import AnalyticsEngine, bin_forecast, holt_forecast
from .db import Database, dumps, loads
from .fleet import DEPOT, REPORT_INTERVAL_S, ZONE_BY_ID, ZONES, seed_devices
from .incidents import CATALOGUE, CITIZEN_CATEGORIES, SEVERITY_RANK, IncidentService
from .routing import plan_route
from .simulator import SCENARIOS, Reading, Simulator, lamps_scheduled_on
from .standards import aqi, aqi_category

FIELD_DELAY_S = float(os.environ.get("CITYPULSE_FIELD_DELAY_S", "20"))
# public demo: close what visitors leave behind so the board stays readable for the next visitor
HOUSEKEEPING = os.environ.get("CITYPULSE_HOUSEKEEPING", "1") == "1"
SEED_HOURS = 12

TRAFFICLENS_TYPES = {
    "wrong_way": ("traffic_wrong_way", "critical"),
    "overspeed": ("traffic_violation", "high"),
    "illegal_parking": ("traffic_violation", "medium"),
    "zone_intrusion": ("traffic_violation", "medium"),
    "congestion_change": ("traffic_congestion", "medium"),
}


class City:
    def __init__(self, db_path: str = ":memory:", seed_history: bool = True, now: float | None = None):
        now = now or time.time()
        self.db = Database(db_path)
        self.lock = threading.RLock()
        self.events: deque = deque(maxlen=500)  # changes waiting to be pushed to browsers
        self.events_lock = threading.Lock()
        fresh = seed_devices(self.db) > 0
        self.incidents = IncidentService(self.db, on_change=self._push_incident)
        self.engine = AnalyticsEngine(self.db, self.incidents)
        devices = list(self.engine.devices.values())
        self.sim = Simulator(devices, start=now - SEED_HOURS * 3600 if seed_history else now)
        self.pending_fixes: list[dict] = []
        self.started_at = now
        if seed_history and fresh:
            self._seed_history(now)
            self._seed_past_incidents(now)

    # ------------------------------------------------------------------ live push
    def _push(self, kind: str, data: dict) -> None:
        with self.events_lock:
            self.events.append({"kind": kind, "data": data})

    def _push_incident(self, inc: dict) -> None:
        self._push(
            "incident",
            {
                k: inc[k]
                for k in ("id", "ref", "type", "severity", "status", "title", "zone", "category", "opened_at", "source")
            },
        )

    def drain_events(self) -> list[dict]:
        with self.events_lock:
            out = list(self.events)
            self.events.clear()
        return out

    # ------------------------------------------------------------------ the loop
    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        with self.lock:
            self._run_fixes(now)
            readings = self.sim.step(now)
            self.engine.ingest(readings, now=now)
            if int(now) % 600 < REPORT_INTERVAL_S:
                self.engine.prune(now)
            if HOUSEKEEPING and int(now) % 60 < REPORT_INTERVAL_S:
                self._housekeeping(now)
        self._push("tick", {"ts": now})

    def _housekeeping(self, now: float) -> None:
        for row in self.db.all(
            "SELECT id, type, details, last_seen_at, opened_at FROM incidents WHERE status!='resolved'"
        ):
            details = loads(row["details"])
            stale_cleared = details.get("cleared") and now - row["last_seen_at"] > 1800
            stale_other = (
                row["type"] in ("citizen_complaint", "traffic_wrong_way", "traffic_violation")
                and now - row["opened_at"] > 6 * 3600
            )
            if stale_cleared or stale_other:
                self.incidents.transition(
                    row["id"], "resolved", "system", "demo housekeeping: closed after the condition cleared", now
                )

    def _seed_history(self, now: float) -> None:
        """12 hours of history so charts, baselines and forecasts work from the first minute."""
        rng = random.Random(3)
        t = now - SEED_HOURS * 3600
        while t < now - REPORT_INTERVAL_S:
            readings = self.sim.step(t)
            self.engine.ingest(readings, evaluate=False, now=t, persist_all=True)
            for did, st in self.sim.state.items():  # the morning / evening collection runs of the past
                if "fill" in st and st["fill"] > 85 and rng.random() < 0.5:
                    self.sim.empty_bin(did)
            t += 300
        # rows written during seeding were one per 5 min: let live data persist straight away
        self.engine.last_persist.clear()

    def _seed_past_incidents(self, now: float) -> None:
        """A week of closed incidents so SLA and response-time KPIs mean something on day one."""
        rng = random.Random(5)
        devs = list(self.engine.devices.values())
        kinds = [
            ("lamp_failure", "streetlight", 40),
            ("bin_overflow", "bin", 30),
            ("bin_overflow_predicted", "bin", 25),
            ("water_quality", "water", 4),
            ("air_quality", "air", 8),
            ("traffic_congestion", "camera", 14),
            ("device_offline", None, 5),
            ("day_burning", "streetlight", 10),
        ]
        teams = {}
        for type_, dtype, n in kinds:
            for _ in range(n):
                opened = now - rng.uniform(3600 * 3, 7 * 86400)
                dev = rng.choice([d for d in devs if d["type"] == dtype]) if dtype else None
                zone = dev["zone"] if dev else rng.choice(ZONES).id
                z = ZONE_BY_ID[zone]
                inc = self.incidents.raise_incident(
                    type_,
                    source="rule",
                    device=dev,
                    zone=zone,
                    lat=None if dev else z.lat,
                    lon=None if dev else z.lon,
                    description="Historical record.",
                    now=opened,
                )
                sla = inc["sla_minutes"] * 60
                ack = opened + rng.uniform(0.02, 0.12) * sla
                fix = opened + rng.uniform(0.25, 1.12) * sla
                self.incidents.transition(inc["id"], "acknowledged", "operator", "", ack)
                self.incidents.transition(inc["id"], "dispatched", "operator", f"assigned to {inc['team']}", ack + 60)
                self.incidents.transition(inc["id"], "resolved", inc["team"], "work completed", max(fix, ack + 120))
                teams[inc["team"]] = teams.get(inc["team"], 0) + 1
        for _ in range(9):
            cat = rng.choice(list(CITIZEN_CATEGORIES))
            z = rng.choice(ZONES)
            opened = now - rng.uniform(3600 * 5, 6 * 86400)
            inc = self._raise_complaint(cat, "Reported through the citizen portal.", z.lat, z.lon, z.id, opened)
            self.incidents.transition(
                inc["id"], "resolved", inc["team"], "resolved and citizen informed", opened + rng.uniform(3, 20) * 3600
            )
        self.events.clear()

    # ------------------------------------------------------------------ scenarios (demo controls)
    def start_scenario(self, name: str, zone: str, now: float | None = None) -> dict:
        if name not in SCENARIOS:
            raise ValueError(f"unknown scenario '{name}'")
        if zone not in ZONE_BY_ID:
            raise ValueError(f"unknown zone '{zone}'")
        now = now or time.time()
        with self.lock:
            if name == "wrong_way":
                cam = next(d for d in self.engine.devices.values() if d["type"] == "camera" and d["zone"] == zone)
                return self.trafficlens_event(
                    {
                        "type": "wrong_way",
                        "camera_id": cam["meta"]["trafficlens_camera_id"],
                        "severity": "critical",
                        "track_id": random.randint(10, 400),
                        "object_class": random.choice(["car", "motorcycle", "truck"]),
                        "where": "wrong-way-zone",
                        "details": {"zone": "Carriageway (one-way)"},
                        "snapshot": None,
                    },
                    now=now,
                )
            sc = self.sim.start_scenario(name, zone, duration_s=900, now=now)
        self._push("scenario", {"name": name, "zone": zone})
        return {"started": name, "zone": zone, "until": sc.until, "description": SCENARIOS[name]}

    # ------------------------------------------------------------------ incident actions
    def act(
        self, incident_id: int, action: str, actor: str = "operator", note: str = "", now: float | None = None
    ) -> dict:
        now = now or time.time()
        with self.lock:
            inc = self.incidents.get(incident_id)
            if action == "acknowledge":
                return self.incidents.transition(incident_id, "acknowledged", actor, note, now)
            if action == "dispatch":
                out = self.incidents.transition(
                    incident_id, "dispatched", actor, note or f"assigned to {inc['team']}", now
                )
                self.pending_fixes.append({"due": now + FIELD_DELAY_S, "incident_id": incident_id})
                self._work_order(
                    "dispatch",
                    {
                        "incident": inc["ref"],
                        "team": inc["team"],
                        "device": inc["device_id"],
                        "zone": inc["zone"],
                        "lat": inc["lat"],
                        "lon": inc["lon"],
                    },
                    now,
                )
                return out
            if action == "resolve":
                self._fix_in_field(inc)
                return self.incidents.transition(incident_id, "resolved", actor, note or "closed by operator", now)
            if action == "comment":
                return self.incidents.comment(incident_id, actor, note or "-")
        raise ValueError(f"unknown action '{action}'")

    def _run_fixes(self, now: float) -> None:
        due = [f for f in self.pending_fixes if f["due"] <= now]
        self.pending_fixes = [f for f in self.pending_fixes if f["due"] > now]
        for f in due:
            inc = self.incidents.get(f["incident_id"])
            if inc["status"] == "resolved":
                continue
            self._fix_in_field(inc)
            self.incidents.transition(inc["id"], "resolved", inc["team"], "field crew: work completed", now)

    def _fix_in_field(self, inc: dict) -> None:
        """What the crew actually does, so the telemetry recovers and the loop closes."""
        t, zone, dev = inc["type"], inc["zone"], inc["device_id"]
        if t in ("lamp_failure", "day_burning"):
            self.sim.repair(dev)
        elif t in ("bin_overflow", "bin_overflow_predicted", "bin_fire_risk"):
            self.sim.empty_bin(dev)
        elif t == "feeder_outage":
            self.sim.clear_scenario("feeder_failure", zone)
        elif t == "water_quality":
            self.sim.clear_scenario("water_contamination", zone)
        elif t == "air_quality":
            self.sim.clear_scenario("air_pollution_spike", zone)
        elif t == "device_offline":
            self.sim.clear_scenario("gateway_down", zone)
        # a crew fixing the cause also settles the AI early-warnings raised on the same asset
        if dev:
            for other in self.db.all(
                "SELECT id FROM incidents WHERE device_id=? AND status!='resolved' AND id!=? AND source='ai'",
                (dev, inc["id"]),
            ):
                self.incidents.transition(other["id"], "resolved", "system", f"cause fixed under {inc['ref']}")

    def _work_order(self, kind: str, payload: dict, now: float) -> int:
        cur = self.db.execute(
            "INSERT INTO work_orders (kind, created_at, payload) VALUES (?,?,?)", (kind, now, dumps(payload))
        )
        return cur.lastrowid

    # ------------------------------------------------------------------ waste routing
    def waste_plan(self, threshold: float = 70, horizon_h: float = 4) -> dict:
        bins = []
        for d in self.engine.devices.values():
            if d["type"] != "bin":
                continue
            fc = bin_forecast(self.engine.series(d["id"], "fill_pct"), time.time())
            fill = self.engine.last_values.get(d["id"], {}).get("fill_pct", fc["fill_pct"])
            soon = fc["hours_to_full"] is not None and fill + fc["rate_pct_per_h"] * horizon_h >= 95
            if fill >= threshold or soon:
                bins.append(
                    {
                        "id": d["id"],
                        "name": d["name"],
                        "lat": d["lat"],
                        "lon": d["lon"],
                        "zone": d["zone"],
                        "fill_pct": round(fill, 1),
                        "hours_to_full": fc["hours_to_full"],
                        "reason": "above threshold" if fill >= threshold else "forecast to fill",
                    }
                )
        plan = plan_route(DEPOT, bins)
        plan.update(
            {
                "depot": DEPOT,
                "threshold": threshold,
                "horizon_h": horizon_h,
                "bins_total": sum(1 for d in self.engine.devices.values() if d["type"] == "bin"),
            }
        )
        return plan

    def dispatch_route(self, now: float | None = None) -> dict:
        now = now or time.time()
        with self.lock:
            plan = self.waste_plan()
            if not plan["stops"]:
                return {"dispatched": False, "message": "No bins need collection right now.", **plan}
            wo = self._work_order(
                "waste_route",
                {k: plan[k] for k in ("distance_km", "saved_km", "duration_min")}
                | {"stops": [s["id"] for s in plan["stops"]]},
                now,
            )
            for s in plan["stops"]:
                self.sim.empty_bin(s["id"])
                for row in self.db.all("SELECT id FROM incidents WHERE device_id=? AND status!='resolved'", (s["id"],)):
                    self.incidents.transition(row["id"], "resolved", "Sanitation", f"collected on route WO-{wo}", now)
        self._push("route", {"work_order": wo})
        return {"dispatched": True, "work_order": f"WO-{wo:05d}", **plan}

    # ------------------------------------------------------------------ citizens & video
    def _raise_complaint(
        self, category: str, text: str, lat: float, lon: float, zone: str | None, now: float | None = None
    ) -> dict:
        title, team = CITIZEN_CATEGORIES[category]
        return self.incidents.raise_incident(
            "citizen_complaint",
            source="citizen",
            title=title,
            team=team,
            description=text,
            zone=zone,
            lat=lat,
            lon=lon,
            details={"category": category},
            now=now,
        )

    def complaint(self, category: str, text: str, lat: float | None, lon: float | None) -> dict:
        if category not in CITIZEN_CATEGORIES:
            raise ValueError("unknown category")
        if lat is None or lon is None:
            z = ZONES[0]
            lat, lon = z.lat, z.lon
        zone = min(ZONES, key=lambda z: (z.lat - lat) ** 2 + (z.lon - lon) ** 2).id
        with self.lock:
            return self._raise_complaint(category, text, lat, lon, zone)

    def trafficlens_event(self, ev: dict, now: float | None = None, device_id: str | None = None) -> dict:
        """Accepts the JSON TrafficLens POSTs from its webhook sink. `device_id` maps a camera that is not
        registered yet (e.g. a TrafficLens run on a test clip) to a camera on the map."""
        mapped = TRAFFICLENS_TYPES.get(ev.get("type", ""))
        if not mapped:
            return {"accepted": False, "reason": f"event type '{ev.get('type')}' is informational"}
        cam = next(
            (
                d
                for d in self.engine.devices.values()
                if d["type"] == "camera"
                and (d["id"] == device_id or d["meta"]["trafficlens_camera_id"] == ev.get("camera_id"))
            ),
            None,
        )
        if cam is None:
            return {"accepted": False, "reason": f"camera '{ev.get('camera_id')}' is not registered"}
        type_, sev = mapped
        obj = ev.get("object_class") or "vehicle"
        label = ev["type"].replace("_", " ")
        with self.lock:
            inc = self.incidents.raise_incident(
                type_,
                source="video",
                device=cam,
                severity=sev,
                now=now,
                title=f"{label.capitalize()}: {obj} at {cam['meta']['junction']}",
                description=f"TrafficLens on {ev.get('camera_id')} reported {label} (track #{ev.get('track_id')}, "
                f"{obj}).",
                details={"trafficlens": ev},
                dedup_key=f"video:{cam['id']}:{ev['type']}:{ev.get('track_id')}",
            )
        return {"accepted": True, "incident": inc["ref"], "id": inc["id"]}

    def ingest_external(self, items: list[dict]) -> int:
        """Telemetry from real gateways: [{device_id, ts?, metrics: {...}}]."""
        now = time.time()
        readings = [
            Reading(i["device_id"], float(i.get("ts") or now), {k: float(v) for k, v in i["metrics"].items()})
            for i in items
            if i.get("device_id") in self.engine.devices
        ]
        with self.lock:
            self.engine.ingest(readings, now=now)
        return len(readings)

    # ------------------------------------------------------------------ read models
    def device_health(self, now: float | None = None) -> dict[str, str]:
        now = now or time.time()
        health = {}
        for did in self.engine.devices:
            seen = self.engine.last_seen.get(did)
            health[did] = "offline" if seen is None or seen < now - 6 * REPORT_INTERVAL_S else "ok"
        for row in self.db.all("SELECT device_id, severity, type, details FROM incidents WHERE status!='resolved'"):
            ids = [row["device_id"]] if row["device_id"] else loads(row["details"]).get("lamps", [])
            level = "fault" if SEVERITY_RANK[row["severity"]] >= 2 else "warning"
            for did in ids:
                if health.get(did) in ("ok", "warning"):
                    health[did] = level if level == "fault" or health[did] == "ok" else health[did]
        return health

    def devices(self) -> list[dict]:
        health = self.device_health()
        out = []
        for d in self.engine.devices.values():
            out.append(
                {
                    "id": d["id"],
                    "type": d["type"],
                    "name": d["name"],
                    "zone": d["zone"],
                    "lat": d["lat"],
                    "lon": d["lon"],
                    "meta": d["meta"],
                    "health": health[d["id"]],
                    "last_seen": self.engine.last_seen.get(d["id"]),
                    "values": self.engine.last_values.get(d["id"], {}),
                }
            )
        return out

    def device_detail(self, device_id: str, hours: float = 12) -> dict | None:
        d = self.engine.devices.get(device_id)
        if d is None:
            return None
        since = time.time() - hours * 3600
        rows = self.db.all(
            "SELECT ts, metric, value FROM telemetry WHERE device_id=? AND ts>=? ORDER BY ts", (device_id, since)
        )
        series: dict[str, list] = {}
        for r in rows:
            series.setdefault(r["metric"], []).append([round(r["ts"]), r["value"]])
        out = {
            **next(x for x in self.devices() if x["id"] == device_id),
            "series": series,
            "incidents": [i for i in self.incidents.list(limit=500) if i["device_id"] == device_id][:20],
        }
        if d["type"] == "bin":
            out["forecast"] = bin_forecast(self.engine.series(device_id, "fill_pct"), time.time())
        if d["type"] == "air":
            pm = [v for _, v in series.get("pm25", [])][-36:]
            out["forecast"] = {"pm25_next_hour": [round(x, 1) for x in holt_forecast(pm, 12)]} if pm else {}
        return out

    def summary(self) -> dict:
        now = time.time()
        devs = self.devices()
        health = [d["health"] for d in devs]
        active = self.incidents.list(active=True, limit=1000)
        week = self.db.all("SELECT * FROM incidents WHERE status='resolved' AND resolved_at>=?", (now - 7 * 86400,))
        acked = [
            i
            for i in self.db.all(
                "SELECT opened_at, acknowledged_at FROM incidents WHERE acknowledged_at IS NOT NULL AND opened_at>=?",
                (now - 7 * 86400,),
            )
        ]
        lamps = [d for d in devs if d["type"] == "streetlight"]
        lamps_on_sched = [d for d in lamps if d["values"]] if lamps_scheduled_on(now) else []
        lit = [d for d in lamps_on_sched if d["values"].get("power_w", 0) > 20]
        air = [d for d in devs if d["type"] == "air" and d["values"]]
        aqis = [aqi(d["values"].get("pm25"), d["values"].get("pm10")) for d in air]
        city_aqi = round(sum(aqis) / len(aqis)) if aqis else None
        water = [d for d in devs if d["type"] == "water" and d["values"]]
        from .standards import water_violations

        water_ok = sum(
            1
            for d in water
            if not water_violations(
                d["values"].get("ph"), d["values"].get("turbidity_ntu"), d["values"].get("chlorine_mgl")
            )
        )
        bins = [d for d in devs if d["type"] == "bin" and d["values"]]
        zones = []
        for z in ZONES:
            zd = [d for d in devs if d["zone"] == z.id]
            za = [i for i in active if i["zone"] == z.id]
            zair = next((d for d in zd if d["type"] == "air" and d["values"]), None)
            zones.append(
                {
                    "id": z.id,
                    "name": z.name,
                    "kind": z.kind,
                    "lat": z.lat,
                    "lon": z.lon,
                    "devices": len(zd),
                    "faults": sum(1 for d in zd if d["health"] in ("fault", "offline")),
                    "open_incidents": len(za),
                    "critical": sum(1 for i in za if i["severity"] == "critical"),
                    "aqi": aqi(zair["values"].get("pm25"), zair["values"].get("pm10")) if zair else None,
                }
            )
        return {
            "ts": now,
            "city": "Noida (demo)",
            "devices": {
                "total": len(devs),
                "online": sum(h != "offline" for h in health),
                "fault": health.count("fault"),
                "warning": health.count("warning"),
                "offline": health.count("offline"),
            },
            "incidents": {
                "open": len(active),
                "critical": sum(i["severity"] == "critical" for i in active),
                "high": sum(i["severity"] == "high" for i in active),
                "sla_breached": sum(i["sla_breached"] for i in active),
                "by_category": _count(active, "category"),
            },
            "kpi": {
                "sla_compliance_pct": round(100 * sum(i["resolved_at"] <= i["due_at"] for i in week) / len(week), 1)
                if week
                else None,
                "mtta_min": round(sum(a["acknowledged_at"] - a["opened_at"] for a in acked) / len(acked) / 60, 1)
                if acked
                else None,
                "mttr_min": round(sum(i["resolved_at"] - i["opened_at"] for i in week) / len(week) / 60, 1)
                if week
                else None,
                "resolved_7d": len(week),
                "streetlights_working_pct": round(100 * len(lit) / len(lamps_on_sched), 1) if lamps_on_sched else None,
                "lamps_scheduled_on": bool(lamps_on_sched),
                "city_aqi": city_aqi,
                "city_aqi_category": aqi_category(city_aqi) if city_aqi else None,
                "water_compliant": f"{water_ok}/{len(water)}",
                "bins_above_80": sum(1 for d in bins if d["values"].get("fill_pct", 0) >= 80),
                "power_kw": round(sum(d["values"].get("power_w", 0) for d in lamps) / 1000, 2),
            },
            "zones": zones,
            "scenarios": [
                {"name": s.name, "zone": s.zone, "until": s.until} for s in self.sim.scenarios if s.until > now
            ],
            "field_crews_en_route": len(self.pending_fixes),
        }

    def catalogue(self) -> dict:
        return {
            "zones": [{"id": z.id, "name": z.name, "kind": z.kind, "lat": z.lat, "lon": z.lon} for z in ZONES],
            "scenarios": SCENARIOS,
            "incident_types": {
                k: {
                    "category": v.category,
                    "team": v.team,
                    "severity": v.severity,
                    "title": v.title,
                    "playbook": list(v.playbook),
                }
                for k, v in CATALOGUE.items()
            },
            "complaint_categories": {k: v[0] for k, v in CITIZEN_CATEGORIES.items()},
            "depot": DEPOT,
            "field_delay_s": FIELD_DELAY_S,
        }


def _count(items: list[dict], key: str) -> dict:
    out: dict[str, int] = {}
    for i in items:
        out[i[key]] = out.get(i[key], 0) + 1
    return out
