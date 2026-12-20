"""Incident management: catalogue, de-duplication, SLA, workflow and the audit trail.

Every alert becomes at most one open incident per (type, asset): repeats bump `occurrences` instead of
flooding the operator. Each type carries the team that owns it, an SLA and a standard operating
procedure (playbook), which is what turns a dashboard into a command centre.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .db import Database, dumps, loads

SLA_MIN = {"critical": 30, "high": 120, "medium": 480, "low": 1440}
SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


@dataclass(frozen=True)
class IncidentType:
    category: str
    team: str
    severity: str
    title: str
    playbook: tuple[str, ...]


CATALOGUE: dict[str, IncidentType] = {
    "feeder_outage": IncidentType(
        "Streetlights",
        "Electrical maintenance",
        "critical",
        "Streetlight feeder outage",
        (
            "Confirm supply loss with the feeder panel reading",
            "Inform DISCOM control room of the outage",
            "Dispatch the electrical crew with the feeder location",
            "Arrange temporary lighting if outage exceeds 1 hour",
            "Verify all lamps on the feeder report power before closing",
        ),
    ),
    "lamp_failure": IncidentType(
        "Streetlights",
        "Electrical maintenance",
        "medium",
        "Streetlight not working",
        (
            "Check the controller's last readings for a lamp or driver fault",
            "Create a work order for the pole",
            "Replace lamp or driver",
            "Confirm the lamp reports power on the next night cycle",
        ),
    ),
    "day_burning": IncidentType(
        "Streetlights",
        "Electrical maintenance",
        "low",
        "Streetlight burning in daytime",
        (
            "Check the controller schedule and photocell",
            "Switch the lamp off remotely",
            "Schedule a controller inspection if it recurs",
        ),
    ),
    "bin_overflow": IncidentType(
        "Solid waste",
        "Sanitation",
        "high",
        "Bin overflowing",
        (
            "Add the bin to the next collection run",
            "Dispatch the nearest vehicle if no run is due within 2 hours",
            "Clean the surroundings after pickup",
            "Review the bin's collection frequency",
        ),
    ),
    "bin_overflow_predicted": IncidentType(
        "Solid waste",
        "Sanitation",
        "medium",
        "Bin predicted to overflow soon",
        ("Include the bin in the next optimised route", "Confirm pickup before the predicted time"),
    ),
    "bin_fire_risk": IncidentType(
        "Solid waste",
        "Fire & sanitation",
        "critical",
        "High temperature inside bin (fire risk)",
        (
            "Alert the fire station nearest to the bin",
            "Send the sanitation team with an extinguisher",
            "Empty the bin and inspect for burning waste",
        ),
    ),
    "water_quality": IncidentType(
        "Water supply",
        "Water works",
        "critical",
        "Drinking water outside IS 10500 limits",
        (
            "Collect a grab sample for lab confirmation",
            "Increase chlorine dosing at the feeding reservoir",
            "Isolate the affected network segment if turbidity stays above 5 NTU",
            "Issue a boil-water advisory to the affected area if confirmed",
            "Flush the line and re-test before closing",
        ),
    ),
    "air_quality": IncidentType(
        "Environment",
        "Pollution control",
        "high",
        "Air quality very poor",
        (
            "Check for local sources (waste burning, construction dust)",
            "Dispatch the enforcement team to the location",
            "Deploy water sprinklers / anti-smog guns",
            "Publish a health advisory if the AQI stays above 300",
        ),
    ),
    "device_offline": IncidentType(
        "Field network",
        "IoT operations",
        "medium",
        "Devices not reporting",
        (
            "Check the gateway's power and SIM / backhaul",
            "Remote-reboot the gateway",
            "Send a technician if it does not recover in 30 minutes",
        ),
    ),
    "traffic_wrong_way": IncidentType(
        "Mobility",
        "Traffic police",
        "critical",
        "Wrong-way vehicle detected",
        (
            "Review the camera snapshot",
            "Alert the nearest traffic patrol",
            "Issue an e-challan if the plate is readable",
        ),
    ),
    "traffic_violation": IncidentType(
        "Mobility",
        "Traffic police",
        "medium",
        "Traffic violation detected",
        ("Review the camera snapshot", "Issue an e-challan or dispatch a patrol"),
    ),
    "traffic_congestion": IncidentType(
        "Mobility",
        "Traffic control room",
        "medium",
        "Congestion at junction",
        ("Check the junction camera", "Adjust signal timing for the approach", "Inform traffic radio / VMS boards"),
    ),
    "anomaly": IncidentType(
        "AI insights",
        "Control room",
        "low",
        "Unusual sensor pattern",
        ("Review the device chart around the anomaly", "Decide whether to raise a field check"),
    ),
    "citizen_complaint": IncidentType(
        "Citizen helpdesk",
        "Helpdesk",
        "medium",
        "Citizen complaint",
        (
            "Call the citizen back to confirm details",
            "Route to the owning department",
            "Update the citizen when resolved",
        ),
    ),
}

CITIZEN_CATEGORIES = {
    "streetlight": ("Streetlight not working", "Electrical maintenance"),
    "garbage": ("Garbage not collected", "Sanitation"),
    "water": ("Dirty or no water supply", "Water works"),
    "pothole": ("Pothole / damaged road", "Public works"),
    "traffic": ("Traffic signal or jam", "Traffic police"),
    "other": ("Other civic issue", "Helpdesk"),
}

_CATEGORY_OF_TYPE = {"water": "Water supply", "air": "Environment", "camera": "Mobility", "bin": "Solid waste"}

TRANSITIONS = {
    "open": {"acknowledged", "dispatched", "resolved"},
    "acknowledged": {"dispatched", "resolved"},
    "dispatched": {"resolved"},
    "resolved": set(),
}


class IncidentService:
    def __init__(self, db: Database, on_change=None):
        self.db = db
        self.on_change = on_change or (lambda incident: None)

    # ------------------------------------------------------------------ creation
    def raise_incident(
        self,
        type_: str,
        *,
        source: str,
        description: str = "",
        device: dict | None = None,
        zone: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        dedup_key: str | None = None,
        severity: str | None = None,
        title: str | None = None,
        team: str | None = None,
        details: dict | None = None,
        now: float | None = None,
    ) -> dict:
        """Create an incident, or bump the matching open one (same dedup key)."""
        now = now or time.time()
        spec = CATALOGUE[type_]
        severity = severity or spec.severity
        if dedup_key:
            existing = self.db.one(
                "SELECT * FROM incidents WHERE dedup_key=? AND status!='resolved' ORDER BY id DESC LIMIT 1",
                (dedup_key,),
            )
            if existing:
                escalate = SEVERITY_RANK[severity] > SEVERITY_RANK[existing["severity"]]
                self.db.execute(
                    "UPDATE incidents SET occurrences=occurrences+1, last_seen_at=?, details=?"
                    + (", severity=?, due_at=?" if escalate else "")
                    + " WHERE id=?",
                    (
                        now,
                        dumps({**loads(existing["details"]), **(details or {})}),
                        *((severity, existing["opened_at"] + SLA_MIN[severity] * 60) if escalate else ()),
                        existing["id"],
                    ),
                )
                if escalate:
                    self._log(
                        existing["id"], "system", "escalated", f"severity {existing['severity']} -> {severity}", now
                    )
                inc = self.get(existing["id"])
                if escalate:
                    self.on_change(inc)
                return inc
        if device is not None:
            zone, lat, lon = (
                zone or device["zone"],
                lat if lat is not None else device["lat"],
                lon if lon is not None else device["lon"],
            )
        with self.db.transaction() as db:
            cur = db.conn.execute(
                "INSERT INTO incidents (type, category, severity, status, source, title, description, device_id, zone, "
                "lat, lon, team, dedup_key, opened_at, due_at, last_seen_at, details) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    type_,
                    spec.category,
                    severity,
                    "open",
                    source,
                    title or spec.title,
                    description,
                    device["id"] if device else None,
                    zone,
                    lat,
                    lon,
                    team or spec.team,
                    dedup_key,
                    now,
                    now + SLA_MIN[severity] * 60,
                    now,
                    dumps(details or {}),
                ),
            )
            iid = cur.lastrowid
            db.conn.execute("UPDATE incidents SET ref=? WHERE id=?", (f"INC-{iid:06d}", iid))
            db.conn.execute(
                "INSERT INTO incident_log (incident_id, ts, actor, action, note) VALUES (?,?,?,?,?)",
                (iid, now, "system" if source != "citizen" else "citizen", "opened", description[:500]),
            )
        if source != "ai" and zone:
            for row in self.db.all(
                "SELECT id FROM incidents WHERE status!='resolved' AND source='ai' AND zone=? AND "
                "id!=? AND (device_id=? OR type='anomaly')",
                (zone, iid, device["id"] if device else ""),
            ):
                ai = self.db.one(
                    "SELECT i.zone, d.type FROM incidents i LEFT JOIN devices d ON d.id=i.device_id WHERE i.id=?",
                    (row["id"],),
                )
                if ai and _CATEGORY_OF_TYPE.get(ai["type"]) == spec.category:
                    early = self.db.one("SELECT ref, opened_at FROM incidents WHERE id=?", (row["id"],))
                    self.transition(
                        row["id"], "resolved", "system", f"confirmed by rule, merged into INC-{iid:06d}", now
                    )
                    self._log(
                        iid,
                        "system",
                        "ai_early_warning",
                        f"{early['ref']} flagged this {round(now - early['opened_at'])} s before the rule fired",
                        now,
                    )
        inc = self.get(iid)
        self.on_change(inc)
        return inc

    # ------------------------------------------------------------------ workflow
    def transition(self, incident_id: int, to: str, actor: str, note: str = "", now: float | None = None) -> dict:
        now = now or time.time()
        inc = self.db.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
        if inc is None:
            raise KeyError(incident_id)
        if to not in TRANSITIONS[inc["status"]]:
            raise ValueError(f"cannot go from {inc['status']} to {to}")
        col = {"acknowledged": "acknowledged_at", "dispatched": "dispatched_at", "resolved": "resolved_at"}[to]
        sets = [f"status='{to}'", f"{col}=?"]
        params: list = [now]
        if to in ("dispatched", "resolved") and inc["acknowledged_at"] is None:
            sets.append("acknowledged_at=?")
            params.append(now)
        self.db.execute(f"UPDATE incidents SET {', '.join(sets)} WHERE id=?", (*params, incident_id))
        self._log(incident_id, actor, to, note, now)
        out = self.get(incident_id)
        self.on_change(out)
        return out

    def auto_resolve(self, dedup_key: str, reason: str, now: float | None = None) -> dict | None:
        """Condition cleared by itself: close it if nobody has picked it up yet, otherwise just note it."""
        inc = self.db.one(
            "SELECT * FROM incidents WHERE dedup_key=? AND status!='resolved' ORDER BY id DESC LIMIT 1", (dedup_key,)
        )
        if inc is None:
            return None
        details = loads(inc["details"])
        if details.get("cleared"):
            return None
        # low/medium alerts that clear on their own are closed; high/critical always need an operator to sign off
        if inc["status"] == "open" and SEVERITY_RANK[inc["severity"]] <= SEVERITY_RANK["medium"]:
            return self.transition(inc["id"], "resolved", "system", f"auto-resolved: {reason}", now)
        details["cleared"] = True
        self.db.execute("UPDATE incidents SET details=? WHERE id=?", (dumps(details), inc["id"]))
        self._log(inc["id"], "system", "condition_cleared", reason, now or time.time())
        return self.get(inc["id"])

    def comment(self, incident_id: int, actor: str, note: str) -> dict:
        if not self.db.one("SELECT id FROM incidents WHERE id=?", (incident_id,)):
            raise KeyError(incident_id)
        self._log(incident_id, actor, "comment", note, time.time())
        return self.get(incident_id)

    def _log(self, incident_id: int, actor: str, action: str, note: str, ts: float) -> None:
        self.db.execute(
            "INSERT INTO incident_log (incident_id, ts, actor, action, note) VALUES (?,?,?,?,?)",
            (incident_id, ts, actor, action, note[:1000]),
        )

    # ------------------------------------------------------------------ reads
    def get(self, incident_id: int, with_log: bool = False, now: float | None = None) -> dict:
        row = self.db.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
        if row is None:
            raise KeyError(incident_id)
        return self._present(row, with_log, now)

    def by_ref(self, ref: str) -> dict | None:
        row = self.db.one("SELECT * FROM incidents WHERE ref=?", (ref,))
        return self._present(row, True) if row else None

    def list(
        self, status: str | None = None, active: bool = False, category: str | None = None, limit: int = 200
    ) -> list[dict]:
        q, p = "SELECT * FROM incidents WHERE 1=1", []
        if active:
            q += " AND status!='resolved'"
        if status:
            q += " AND status=?"
            p.append(status)
        if category:
            q += " AND category=?"
            p.append(category)
        q += (
            " ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,"
            " opened_at DESC LIMIT ?"
        )
        p.append(limit)
        return [self._present(r) for r in self.db.all(q, tuple(p))]

    def _present(self, row: dict, with_log: bool = False, now: float | None = None) -> dict:
        now = now or time.time()
        spec = CATALOGUE.get(row["type"])
        end = row["resolved_at"] or now
        out = {
            **row,
            "details": loads(row["details"]),
            "playbook": list(spec.playbook) if spec else [],
            "sla_minutes": SLA_MIN[row["severity"]],
            "sla_breached": end > row["due_at"],
            "minutes_left": None if row["resolved_at"] else round((row["due_at"] - now) / 60, 1),
        }
        if with_log:
            out["log"] = self.db.all(
                "SELECT ts, actor, action, note FROM incident_log WHERE incident_id=? ORDER BY id", (row["id"],)
            )
        return out
