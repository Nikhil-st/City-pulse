# CityPulse

**An integrated command & control centre (ICCC) for city IoT. It runs the full loop: sense → analyse → decide → act.**

**Live demo:** https://citypulse-w30x.onrender.com · **API:** https://citypulse-w30x.onrender.com/docs

![CityPulse operator console](docs/console.jpg)

108 field devices across six Noida sectors report every 5 seconds: streetlight controllers, smart bins, water-quality stations, air monitors and junction cameras. CityPulse checks the readings against Indian standards. An AI layer catches what fixed thresholds miss. Every problem becomes one de-duplicated incident with an owning team, an SLA and a standard operating procedure. When a crew is dispatched, the fix flows back from the field and closes the incident. Every step goes into an append-only audit trail.

> The field network is simulated so the demo runs anywhere. The rules, the analytics, the incident workflow and the APIs are the real thing: real gateways post to `/api/v1/telemetry`, and real cameras post to `/api/v1/integrations/trafficlens`.

---

## What an operator sees

| | |
|---|---|
| **Live map** | All devices, coloured by health (ok / warning / fault / offline), with pulsing pins for open incidents. You can filter by layer. |
| **KPIs** | Devices online, open and critical incidents, SLA breaches, 7-day SLA compliance, mean time to acknowledge and to resolve, city AQI (CPCB), streetlight load or availability, water compliance. |
| **Incident drawer** | Severity, owning team, SLA countdown, the SOP checklist, a progress timeline and the full audit trail. Actions: acknowledge, dispatch crew, resolve, add note. |
| **Waste routes** | Bins above a fill threshold, plus bins forecast to fill within the horizon. They are ordered by nearest-neighbour + 2-opt from the transfer station, with km and diesel saved compared with the fixed beat. One click dispatches the truck. |
| **Citizen desk** | A resident's complaint form (with a map pin) that lands on the board as an incident. There is a public tracking page at `/track`. |
| **Scenarios** | Inject a real fault and watch it travel through the system: water contamination, feeder failure, bin overflow, pollution spike, gateway down, wrong-way vehicle. |

## How the analysis works

| Problem | How it is detected | Why that way |
|---|---|---|
| Drinking water unsafe | IS 10500:2012: pH 6.5–8.5, turbidity > 5 NTU, residual chlorine < 0.2 mg/L. Must hold for 2 readings. | One incident per supply zone that lists every affected station, not one per sensor. |
| Feeder outage | ≥ 60 % of the lamps on one feeder lose supply voltage at the same time. | **Correlation**: it is raised as one supply fault for the electrical team, never as 4–8 separate "lamp failed" tickets. |
| Lamp failure / day burning | Dusk-to-dawn schedule (IST 18:30–06:00) compared with power drawn at a healthy voltage. | Separates a dead lamp from a dead supply. Day burning also reports the kWh wasted. |
| Air quality | CPCB NAQI sub-indices for PM2.5 and PM10. AQI ≥ 301 held for 3 readings; severe (≥ 401) is critical. | Uses the same index the public sees. |
| Bin overflow | ≥ 95 % now (high), or a least-squares fill rate that predicts full within 2 h (medium, raised by the AI). | Collections are planned before overflow happens. Each fit restarts after the last emptying. |
| Devices offline | No data for 30 s, grouped per zone. | Many devices in one area going silent together points to a gateway or backhaul fault. |
| Unusual pattern (AI) | Robust z-score (median / MAD) ≥ 6 against the sensor's own history. | Gives an early warning before a limit is crossed. When a rule later confirms it, the AI alert is merged into the rule incident, and the log records how many seconds earlier the AI saw it. |
| Video events | TrafficLens webhook: wrong-way and overspeed (critical), illegal parking and intrusion (medium), congestion. | Camera analytics reach the same queue as every other sensor. |

Rules that keep the queue usable:
- **Debounce**: a single glitchy reading never raises an alert.
- **De-duplicate**: repeats of an open problem increase its counter, and the severity can only escalate.
- **Auto-resolve**: only low and medium incidents close themselves. High and critical always need an operator to sign off.

## Incident model

```
open ──► acknowledged ──► dispatched ──► resolved
  └──────────────┴──────────────┴──────────────┘ (resolve allowed from any active state)
```

- SLA by severity: critical 30 min, high 2 h, medium 8 h, low 24 h.
- Each type carries its owning team and its SOP (playbook). See `citypulse/incidents.py`.
- `incident_log` is **append-only**: SQLite triggers abort any `UPDATE` or `DELETE`.
- Dispatching a crew creates a work order. When the crew finishes, the field fix is applied, the telemetry recovers, and the incident is resolved by the team.

## API

Interactive docs are at `/docs`. The main endpoints:

| Method | Path | |
|---|---|---|
| GET | `/api/v1/summary` | KPIs, zone status, active scenarios |
| GET | `/api/v1/devices`, `/api/v1/devices/{id}` | Registry, live values, 12 h series, forecasts |
| GET | `/api/v1/incidents`, `/api/v1/incidents/{id}` | Queue (sorted by severity) and detail with SOP and audit log |
| POST | `/api/v1/incidents/{id}/actions` | `acknowledge` · `dispatch` · `resolve` · `comment` |
| GET / POST | `/api/v1/waste/plan`, `/api/v1/waste/dispatch` | Route planning and dispatch |
| POST / GET | `/api/v1/complaints`, `/api/v1/complaints/{ref}` | Citizen complaint and public tracking (no internal notes) |
| POST | `/api/v1/integrations/trafficlens` | Point TrafficLens `--webhook` here |
| POST | `/api/v1/telemetry` | `[{device_id, ts?, metrics:{...}}]` from real gateways |
| GET | `/api/v1/audit`, `/api/v1/work-orders` | Audit trail and field work orders |
| WS | `/ws` | Live push every tick: summary, device health, incident changes |
| GET | `/health`, `/metrics` | Liveness and Prometheus metrics |

Connecting TrafficLens:

```bash
trafficlens run --config configs/junction.yaml --source cam.mp4 \
  --webhook "https://<citypulse-host>/api/v1/integrations/trafficlens?device_id=CAM-Z18-01"
```

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
citypulse                      # http://localhost:8000
pytest -q && ruff check .      # 30 tests
```

With Docker:

```bash
docker build -t citypulse . && docker run -p 8000:8000 citypulse
```

| Variable | Default | |
|---|---|---|
| `PORT` | 8000 | HTTP port |
| `CITYPULSE_DB` | `:memory:` | SQLite path. Set a file path to keep incidents across restarts |
| `CITYPULSE_TICK_S` | 5 | Reporting interval |
| `CITYPULSE_FIELD_DELAY_S` | 20 | How long a dispatched crew takes in the demo |
| `OPERATOR_TOKEN` | unset | If set, actions, scenarios and dispatch need `Authorization: Bearer <token>` |
| `INGEST_KEY` | unset | If set, telemetry and webhooks need `X-Api-Key` |
| `CITYPULSE_HOUSEKEEPING` | 1 | Public demo: closes incidents left behind after their condition cleared |

## Design notes

- **One process, one SQLite file (WAL).** This is enough for a city node of a few thousand devices at 5 s. Telemetry kept for charts is downsampled to 1 point per device per minute and kept for 24 h. The analytics keep a 2 h in-memory window.
- **Scaling path.** Gateways publish over MQTT to a broker; a stateless ingest tier writes to TimescaleDB; the rule engine is partitioned by zone; incidents move to Postgres. The rule and incident code does not change, because the engine only sees `Reading` objects.
- **On-premise ready.** No cloud services are needed. Fonts, map library and assets are self-hosted; only the base-map tiles are fetched, and they can point to a local tile server for air-gapped sites.
- **Security.** Operator and ingest tokens are compared in constant time. Per-IP rate limits apply to complaints, scenarios, actions and dispatch. Every request is validated with Pydantic, coordinates are bounded to the city, the public tracking page shows no internal notes, security headers are set, and the container runs as a non-root user.

## Project layout

```
citypulse/
  standards.py   IS 10500 water limits, CPCB NAQI
  fleet.py       zones, device registry
  simulator.py   field network + fault scenarios
  analytics.py   rules, correlation, robust z-score, forecasts
  incidents.py   catalogue (team, SLA, SOP), workflow, dedup, audit
  routing.py     haversine, nearest neighbour + 2-opt
  core.py        the loop: sense → analyse → decide → act
  api.py         REST + WebSocket
  web/           operator console, citizen tracking page
tests/           30 tests: standards, routing, every scenario end to end, API, auth, rate limits
```

Map data and tiles © OpenStreetMap contributors (for production traffic, point the tile URL at your own tile server). Leaflet (BSD-2) and Inter / JetBrains Mono (OFL) are bundled.
