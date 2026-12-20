from fastapi.testclient import TestClient

from citypulse.api import Settings, create_app
from tests.conftest import run


def test_pages_and_ops(client):
    r = client.get("/")
    assert r.status_code == 200 and "CityPulse" in r.text and r.headers["x-content-type-options"] == "nosniff"
    assert client.get("/track").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/vendor/leaflet/leaflet.js").status_code == 200
    assert client.get("/health").json()["devices"] == 108
    assert "citypulse_devices" in client.get("/metrics").text
    assert client.get("/openapi.json").status_code == 200


def test_read_endpoints(client):
    s = client.get("/api/v1/summary").json()
    assert s["devices"]["total"] == 108 and len(s["zones"]) == 6
    cat = client.get("/api/v1/catalogue").json()
    assert "water_contamination" in cat["scenarios"] and cat["incident_types"]["water_quality"]["playbook"]
    assert len(client.get("/api/v1/devices?type=bin").json()) == 36
    d = client.get("/api/v1/devices/BIN-Z18-01").json()
    assert "forecast" in d and d["series"]["fill_pct"]
    assert client.get("/api/v1/devices/NOPE").status_code == 404
    assert client.get("/api/v1/incidents/999999").status_code == 404


def test_scenario_to_resolution_over_api(client, city):
    r = client.post("/api/v1/scenarios", json={"name": "water_contamination", "zone": "Z62"})
    assert r.status_code == 200
    assert client.post("/api/v1/scenarios", json={"name": "meteor", "zone": "Z62"}).status_code == 422
    t = run(city, 20, city.started_at)
    inc = next(i for i in client.get("/api/v1/incidents?active=true").json() if i["type"] == "water_quality")
    a = client.post(f"/api/v1/incidents/{inc['id']}/actions", json={"action": "acknowledge", "note": "on it"})
    assert a.status_code == 200 and a.json()["status"] == "acknowledged"
    assert client.post(f"/api/v1/incidents/{inc['id']}/actions", json={"action": "explode"}).status_code == 422
    client.post(f"/api/v1/incidents/{inc['id']}/actions", json={"action": "resolve"})
    again = client.post(f"/api/v1/incidents/{inc['id']}/actions", json={"action": "dispatch"})
    assert again.status_code == 409
    full = client.get(f"/api/v1/incidents/{inc['id']}").json()
    assert [e["action"] for e in full["log"]] == ["opened", "acknowledged", "resolved"]
    assert client.get("/api/v1/audit?limit=5").json()[0]["ref"] == inc["ref"]
    run(city, 5, t)


def test_complaint_and_public_tracking_hides_internal_notes(client):
    r = client.post(
        "/api/v1/complaints",
        json={"category": "streetlight", "text": "Light off near park gate", "lat": 28.57, "lon": 77.33},
    )
    assert r.status_code == 201
    ref = r.json()["ref"]
    t = client.get(f"/api/v1/complaints/{ref.lower()}").json()
    assert t["status"] == "open" and t["timeline"][0]["status"] == "opened"
    assert "description" not in t and "log" not in t
    assert client.get("/api/v1/complaints/INC-000001").status_code == 404  # not a citizen record
    assert client.post("/api/v1/complaints", json={"category": "streetlight", "text": "x"}).status_code == 422
    assert client.post("/api/v1/complaints", json={"category": "aliens", "text": "hello there"}).status_code == 422
    assert (
        client.post(
            "/api/v1/complaints", json={"category": "water", "text": "outside city", "lat": 19.0, "lon": 72.8}
        ).status_code
        == 422
    )


def test_complaint_rate_limit(client):
    codes = [
        client.post("/api/v1/complaints", json={"category": "other", "text": f"issue number {i}"}).status_code
        for i in range(7)
    ]
    assert codes[:5] == [201] * 5 and codes[5] == 429


def test_waste_endpoints(client):
    p = client.get("/api/v1/waste/plan?threshold=40").json()
    assert p["stops"] and p["saved_km"] >= 0
    d = client.post("/api/v1/waste/dispatch").json()
    assert d["dispatched"]
    assert client.get("/api/v1/work-orders").json()[0]["kind"] == "waste_route"


def test_trafficlens_webhook_and_telemetry_ingest(client, city):
    r = client.post(
        "/api/v1/integrations/trafficlens",
        json={"type": "wrong_way", "camera_id": "cam-z18", "track_id": 3, "object_class": "motorcycle"},
    )
    assert r.json()["accepted"]
    r = client.post(
        "/api/v1/telemetry",
        json=[
            {"device_id": "WAT-Z15-01", "metrics": {"turbidity_ntu": 0.5}},
            {"device_id": "ghost", "metrics": {"x": 1}},
        ],
    )
    assert r.json()["accepted"] == 1


def test_tokens_enforced_when_configured(city):
    s = Settings()
    s.run_loop, s.operator_token, s.ingest_key = False, "op-secret", "ing-secret"
    with TestClient(create_app(s, city)) as c:
        body = {"name": "feeder_failure", "zone": "Z18"}
        assert c.post("/api/v1/scenarios", json=body).status_code == 401
        assert c.post("/api/v1/scenarios", json=body, headers={"Authorization": "Bearer op-secret"}).status_code == 200
        ev = {"type": "wrong_way", "camera_id": "cam-z18"}
        assert c.post("/api/v1/integrations/trafficlens", json=ev).status_code == 401
        assert c.post("/api/v1/integrations/trafficlens", json=ev, headers={"X-Api-Key": "ing-secret"}).json()[
            "accepted"
        ]
        assert c.get("/api/v1/summary").status_code == 200  # reading stays open


def test_websocket_sends_snapshot(client):
    with client.websocket_connect("/ws") as ws:
        msg = ws.receive_json()
        assert msg["kind"] == "update" and len(msg["devices"]) == 108 and "summary" in msg
