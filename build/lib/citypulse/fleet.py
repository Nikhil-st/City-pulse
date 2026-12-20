"""The simulated city: zones in Noida and the devices deployed in them.

Positions are generated deterministically around real sector centres, so every deployment of the demo
shows the same map. In a real project this registry is loaded from the asset database / GIS layer.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass

from .db import Database, dumps


@dataclass(frozen=True)
class Zone:
    id: str
    name: str
    lat: float
    lon: float

    @property
    def kind(self) -> str:
        return self.name.split("(")[-1].rstrip(")")


ZONES = [
    Zone("Z18", "Sector 18 (market)", 28.5706, 77.3261),
    Zone("Z62", "Sector 62 (institutional)", 28.6271, 77.3649),
    Zone("Z63", "Sector 63 (industrial)", 28.6245, 77.3830),
    Zone("Z15", "Sector 15 (residential)", 28.5838, 77.3114),
    Zone("Z50", "Sector 50 (residential)", 28.5714, 77.3632),
    Zone("Z137", "Sector 137 (expressway)", 28.5098, 77.4057),
]
ZONE_BY_ID = {z.id: z for z in ZONES}

DEPOT = {"name": "Sector 67 transfer station", "lat": 28.6115, "lon": 77.3870}

# per zone: how many of each device type
PER_ZONE = {"streetlight": 8, "bin": 6, "water": 2, "air": 1, "camera": 1}

TYPE_LABELS = {
    "streetlight": "Smart streetlight",
    "bin": "Smart bin",
    "water": "Water quality station",
    "air": "Air quality monitor",
    "camera": "Traffic camera",
}

# how often each device type reports, seconds (used for offline detection)
REPORT_INTERVAL_S = 5  # seconds between reports from each device


def _jitter(rng: random.Random, lat: float, lon: float, radius_m: float) -> tuple[float, float]:
    r = radius_m * math.sqrt(rng.random())
    t = rng.random() * 2 * math.pi
    dlat = (r * math.cos(t)) / 111_320
    dlon = (r * math.sin(t)) / (111_320 * math.cos(math.radians(lat)))
    return round(lat + dlat, 6), round(lon + dlon, 6)


def build_fleet(seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    devices = []
    for z in ZONES:
        for dtype, n in PER_ZONE.items():
            for i in range(1, n + 1):
                lat, lon = _jitter(rng, z.lat, z.lon, 650 if dtype != "camera" else 150)
                meta: dict = {}
                if dtype == "streetlight":
                    meta = {"feeder": f"{z.id}-F{1 + (i - 1) // 4}", "rated_w": rng.choice([60, 90, 120])}
                elif dtype == "bin":
                    meta = {"capacity_l": rng.choice([660, 1100]), "fill_rate": round(rng.uniform(2.5, 7.5), 2)}
                elif dtype == "camera":
                    meta = {
                        "trafficlens_camera_id": f"cam-{z.id.lower()}",
                        "junction": f"{z.name.split(' (')[0]} junction",
                    }
                devices.append(
                    {
                        "id": f"{dtype[:3].upper()}-{z.id}-{i:02d}",
                        "type": dtype,
                        "name": f"{TYPE_LABELS[dtype]} {i} · {z.name.split(' (')[0]}",
                        "zone": z.id,
                        "lat": lat,
                        "lon": lon,
                        "meta": meta,
                    }
                )
    return devices


def seed_devices(db: Database) -> int:
    if db.scalar("SELECT COUNT(*) FROM devices"):
        return 0
    fleet = build_fleet()
    db.executemany(
        "INSERT INTO devices (id, type, name, zone, lat, lon, meta) VALUES (?,?,?,?,?,?,?)",
        [(d["id"], d["type"], d["name"], d["zone"], d["lat"], d["lon"], dumps(d["meta"])) for d in fleet],
    )
    return len(fleet)
