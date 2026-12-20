import random

from citypulse.analytics import bin_forecast, holt_forecast, linear_slope_per_hour, robust_z
from citypulse.routing import haversine_km, nearest_neighbour, plan_route, tour_length, two_opt
from citypulse.standards import aqi, aqi_category, water_violations


def test_cpcb_aqi_breakpoints():
    assert aqi(pm25=30) == 50
    assert aqi(pm25=45) == 75
    assert aqi(pm25=95) == 215
    assert aqi(pm25=300) == 420
    assert aqi(pm25=20, pm10=260) == aqi(pm10=260)  # the worse pollutant decides
    assert aqi() is None
    assert aqi_category(75) == "Satisfactory" and aqi_category(420) == "Severe"


def test_is10500_water_limits():
    assert water_violations(7.2, 0.6, 0.5) == []
    v = water_violations(9.0, 7.0, 0.1)
    assert len(v) == 3
    assert any("pH" in x for x in v) and any("turbidity" in x for x in v) and any("chlorine" in x for x in v)


def test_haversine_known_distance():
    # Connaught Place to India Gate is about 2.3 km
    assert 2.0 < haversine_km((28.6315, 77.2167), (28.6129, 77.2295)) < 2.6


def test_two_opt_never_worse_and_removes_crossings():
    rng = random.Random(1)
    pts = [(28.5 + rng.random() * 0.1, 77.3 + rng.random() * 0.1) for _ in range(15)]
    nn = nearest_neighbour(pts)
    opt = two_opt(pts, nn)
    assert sorted(opt) == list(range(15)) and opt[0] == 0
    assert tour_length(pts, opt) <= tour_length(pts, nn) + 1e-9
    square = [(0, 0), (0, 0.01), (0.01, 0.01), (0.01, 0)]
    assert tour_length(square, two_opt(square, [0, 2, 1, 3])) < tour_length(square, [0, 2, 1, 3])


def test_plan_route_empty_and_savings():
    depot = {"lat": 28.61, "lon": 77.38}
    assert plan_route(depot, [])["stops"] == []
    bins = [
        {
            "id": f"B{i}",
            "name": f"b{i}",
            "lat": 28.55 + (i % 3) * 0.03,
            "lon": 77.3 + (i * 7 % 5) * 0.02,
            "zone": f"Z{i % 2}",
            "fill_pct": 90,
        }
        for i in range(8)
    ]
    p = plan_route(depot, bins)
    assert len(p["stops"]) == 8 and p["distance_km"] <= p["baseline_km"]
    assert p["path"][0] == p["path"][-1] == [28.61, 77.38]


def test_robust_z_flags_outlier_but_not_noise():
    rng = random.Random(2)
    base = [0.55 + rng.gauss(0, 0.05) for _ in range(200)]
    assert abs(robust_z(base, 0.6)) < 3
    assert robust_z(base, 9.0) > 6
    assert robust_z([1.0] * 5, 100) == 0.0  # too little history: stay quiet


def test_bin_forecast_and_reset_after_collection():
    now = 10_000.0
    pts = [(now - 3600 + i * 300, 40 + i * 2.5) for i in range(13)]  # 30 %/h
    assert abs(linear_slope_per_hour(pts) - 30) < 0.5
    fc = bin_forecast(pts, now)
    assert fc["hours_to_full"] == round((100 - 70) / 30, 1)
    emptied = [*pts, (now + 300, 4.0), (now + 600, 6.5), (now + 900, 9.0)]
    assert bin_forecast(emptied, now + 900)["fill_pct"] == 9.0
    assert bin_forecast(emptied, now + 900)["rate_pct_per_h"] > 0


def test_holt_damped_forecast_does_not_run_away():
    f = holt_forecast([100, 110, 120, 130, 140, 300], 12)
    assert len(f) == 12 and max(f) < 300 * 2.5
