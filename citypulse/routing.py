"""Waste collection routing: pick the bins worth visiting and order them to cut kilometres driven.

Selection: bins at or above a fill threshold, plus bins forecast to cross it before the next shift.
Ordering: nearest-neighbour construction improved with 2-opt. Distances are great-circle distances
scaled by a road-network factor (urban roads are ~1.3x the straight line), which is enough to compare
routes without a routing engine; swapping in OSRM or GraphHopper distances is a one-function change.
"""

from __future__ import annotations

import math

ROAD_FACTOR = 1.3
EARTH_KM = 6371.0088


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(h))


def road_km(a, b) -> float:
    return haversine_km(a, b) * ROAD_FACTOR


def tour_length(points: list[tuple[float, float]], order: list[int]) -> float:
    """Closed tour starting and ending at points[order[0]] (the depot)."""
    return sum(road_km(points[order[i]], points[order[(i + 1) % len(order)]]) for i in range(len(order)))


def nearest_neighbour(points: list[tuple[float, float]]) -> list[int]:
    order, left = [0], set(range(1, len(points)))
    while left:
        last = points[order[-1]]
        nxt = min(left, key=lambda j: road_km(last, points[j]))
        order.append(nxt)
        left.remove(nxt)
    return order


def two_opt(points: list[tuple[float, float]], order: list[int], max_rounds: int = 50) -> list[int]:
    """Reverse segments while it shortens the closed tour (depot stays first)."""
    best = order[:]
    n = len(best)
    if n < 4:
        return best

    def d(i, j):
        return road_km(points[i], points[j])

    for _ in range(max_rounds):
        improved = False
        for i in range(1, n - 1):
            for k in range(i + 1, n):
                a, b = best[i - 1], best[i]
                c, e = best[k], best[(k + 1) % n]
                if d(a, c) + d(b, e) < d(a, b) + d(c, e) - 1e-9:
                    best[i : k + 1] = reversed(best[i : k + 1])
                    improved = True
        if not improved:
            break
    return best


def plan_route(depot: dict, bins: list[dict]) -> dict:
    """bins: dicts with id, name, lat, lon, zone, fill_pct. Returns ordered stops and the savings."""
    if not bins:
        return {
            "stops": [],
            "distance_km": 0.0,
            "baseline_km": 0.0,
            "saved_km": 0.0,
            "saved_pct": 0.0,
            "path": [],
            "duration_min": 0,
        }
    points = [(depot["lat"], depot["lon"])] + [(b["lat"], b["lon"]) for b in bins]
    optimised = two_opt(points, nearest_neighbour(points))
    # baseline: the fixed beat a crew drives today, zone by zone in register order
    baseline = [0, *sorted(range(1, len(points)), key=lambda i: (bins[i - 1]["zone"], bins[i - 1]["id"]))]
    dist, base = tour_length(points, optimised), tour_length(points, baseline)
    stops = [bins[i - 1] for i in optimised[1:]]
    # ~22 km/h average urban truck speed plus ~4 minutes per pickup
    duration = dist / 22 * 60 + 4 * len(stops)
    return {
        "stops": stops,
        "distance_km": round(dist, 2),
        "baseline_km": round(base, 2),
        "saved_km": round(base - dist, 2),
        "saved_pct": round(100 * (base - dist) / base, 1) if base else 0.0,
        "duration_min": round(duration),
        "fuel_saved_l": round((base - dist) / 3.5, 1),  # compactor trucks do ~3.5 km/l
        "path": [[depot["lat"], depot["lon"]]] + [[s["lat"], s["lon"]] for s in stops] + [[depot["lat"], depot["lon"]]],
    }
