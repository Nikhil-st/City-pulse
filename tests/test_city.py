import sqlite3

import pytest

from citypulse.core import City
from tests.conftest import run


def active(city, type_=None, zone=None):
    return [
        i
        for i in city.incidents.list(active=True)
        if (type_ is None or i["type"] == type_) and (zone is None or i["zone"] == zone)
    ]


def test_boot_seeds_fleet_history_and_kpis(city):
    s = city.summary()
    assert s["devices"]["total"] == 108
    assert s["kpi"]["resolved_7d"] > 100 and 50 < s["kpi"]["sla_compliance_pct"] <= 100
    assert city.db.scalar("SELECT COUNT(*) FROM telemetry") > 10_000
    assert city.device_detail("BIN-Z18-01")["series"]["fill_pct"]


def test_water_contamination_one_zone_incident_and_closed_loop(city):
    t = city.started_at
    city.start_scenario("water_contamination", "Z62", now=t)
    t = run(city, 20, t)
    inc = active(city, "water_quality", "Z62")
    assert len(inc) == 1, "two stations in one zone must be one incident"
    inc = inc[0]
    assert inc["severity"] == "critical" and "2 of 2 stations" in inc["title"]
    assert inc["team"] == "Water works" and inc["playbook"]
    assert not active(city, "anomaly", "Z62"), "AI must not duplicate a rule incident"
    city.act(inc["id"], "dispatch", now=t)
    t = run(city, 30, t)
    done = city.incidents.get(inc["id"], with_log=True)
    assert done["status"] == "resolved"
    assert [e["action"] for e in done["log"]][:3] == ["opened", "dispatched", "resolved"]
    t = run(city, 30, t)
    assert not active(city, "water_quality", "Z62"), "fixed water must not re-raise"


def test_feeder_failure_is_correlated_not_eight_lamp_alerts(city):
    t = city.started_at
    city.start_scenario("feeder_failure", "Z18", now=t)
    t = run(city, 20, t)
    feeders = active(city, "feeder_outage", "Z18")
    assert len(feeders) == 1 and len(feeders[0]["details"]["lamps"]) == 4
    assert not [i for i in active(city, "lamp_failure", "Z18") if i["device_id"] in feeders[0]["details"]["lamps"]]
    health = city.device_health()
    assert all(health[d] == "fault" for d in feeders[0]["details"]["lamps"])


def test_air_spike_ai_warns_first_then_rule_confirms(city):
    t = city.started_at
    city.start_scenario("air_pollution_spike", "Z63", now=t)
    t = run(city, 25, t)
    air = active(city, "air_quality", "Z63")
    assert len(air) == 1 and air[0]["details"]["aqi"] > 400 and air[0]["severity"] == "critical"
    log = city.incidents.get(air[0]["id"], with_log=True)["log"]
    assert any(e["action"] == "ai_early_warning" for e in log)
    assert not active(city, "anomaly", "Z63")


def test_gateway_down_raises_offline_and_recovers(city):
    t = city.started_at
    city.start_scenario("gateway_down", "Z50", now=t)
    t = run(city, 45, t)
    off = active(city, "device_offline", "Z50")
    assert len(off) == 1 and len(off[0]["details"]["devices"]) == 18
    assert city.summary()["devices"]["offline"] == 18
    city.act(off[0]["id"], "resolve", now=t)
    run(city, 15, t)
    assert city.summary()["devices"]["offline"] == 0


def test_dedup_bumps_occurrences_and_escalates(city):
    dev = city.engine.devices["CAM-Z18-01"]
    a = city.incidents.raise_incident("traffic_congestion", source="rule", device=dev, dedup_key="k1")
    b = city.incidents.raise_incident("traffic_congestion", source="rule", device=dev, dedup_key="k1", severity="high")
    assert a["id"] == b["id"] and b["occurrences"] == 2 and b["severity"] == "high"


def test_workflow_rules_and_append_only_audit(city):
    dev = city.engine.devices["BIN-Z15-02"]
    inc = city.incidents.raise_incident("bin_overflow", source="rule", device=dev)
    city.act(inc["id"], "resolve")
    with pytest.raises(ValueError):
        city.act(inc["id"], "dispatch")
    with pytest.raises(sqlite3.DatabaseError):
        city.db.execute("UPDATE incident_log SET note='edited'")
    with pytest.raises(sqlite3.DatabaseError):
        city.db.execute("DELETE FROM incident_log")


def test_waste_route_dispatch_empties_bins_and_closes_incidents(city):
    t = city.started_at
    city.start_scenario("bin_overflow", "Z15", now=t)
    t = run(city, 20, t)
    assert active(city, "bin_overflow", "Z15")
    plan = city.waste_plan()
    assert plan["stops"] and plan["distance_km"] <= plan["baseline_km"]
    r = city.dispatch_route(now=t)
    assert r["dispatched"] and r["work_order"].startswith("WO-")
    run(city, 10, t)
    assert not active(city, "bin_overflow", "Z15")
    fills = [city.engine.last_values[s["id"]]["fill_pct"] for s in r["stops"]]
    assert max(fills) < 15


def test_trafficlens_event_mapping(city):
    out = city.trafficlens_event({"type": "wrong_way", "camera_id": "cam-z137", "track_id": 7, "object_class": "car"})
    assert out["accepted"]
    inc = city.incidents.get(out["id"])
    assert inc["severity"] == "critical" and inc["source"] == "video" and inc["zone"] == "Z137"
    assert not city.trafficlens_event({"type": "line_crossing", "camera_id": "cam-z137"})["accepted"]
    assert not city.trafficlens_event({"type": "wrong_way", "camera_id": "unknown"})["accepted"]
    assert city.trafficlens_event({"type": "overspeed", "camera_id": "general"}, device_id="CAM-Z18-01")["accepted"]


def test_complaint_routes_to_nearest_zone(city):
    inc = city.complaint("garbage", "Garbage not picked for two days", 28.6245, 77.3830)
    assert inc["zone"] == "Z63" and inc["team"] == "Sanitation" and inc["source"] == "citizen"


def test_housekeeping_closes_stale_cleared(city):
    dev = city.engine.devices["AIR-Z63-01"]
    inc = city.incidents.raise_incident("air_quality", source="rule", device=dev, dedup_key="air:x", now=1000)
    city.incidents.transition(inc["id"], "acknowledged", "op", now=1001)
    city.incidents.auto_resolve("air:x", "cleared", now=1002)
    assert city.incidents.get(inc["id"])["status"] == "acknowledged"  # high stays with the operator
    city._housekeeping(1000 + 3600)
    assert city.incidents.get(inc["id"])["status"] == "resolved"


def test_persisted_telemetry_is_downsampled(city):
    before = city.db.scalar("SELECT COUNT(*) FROM telemetry")
    run(city, 60, city.started_at)  # 12 ticks
    added = city.db.scalar("SELECT COUNT(*) FROM telemetry") - before
    assert added < 108 * 3 * 3, "one point a minute per device, not every tick"


def test_restart_on_existing_file_db(tmp_path):
    p = tmp_path / "c.db"
    City(str(p))
    c2 = City(str(p))
    assert len(c2.engine.devices) == 108
