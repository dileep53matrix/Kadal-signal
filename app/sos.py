"""Kadal Signal SOS incident management - Karnataka pilot."""

import json
import math
import re
import uuid
from datetime import datetime, timezone


CATEGORIES = {
    "engine_failure",
    "medical",
    "capsizing",
    "person_overboard",
    "dangerous_weather",
    "fire_collision",
    "missing_boat",
    "other",
}

REPORTER_RE = re.compile(r"^[A-Za-z0-9 _.-]{1,40}$")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_tables(con):
    """Create SOS tables without modifying existing project tables."""
    con.executescript("""
        CREATE TABLE IF NOT EXISTS sos_incidents (
            id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            people_affected INTEGER NOT NULL,
            boat_name TEXT,
            callback_contact TEXT,
            description TEXT,
            lat REAL,
            lon REAL,
            accuracy_m REAL,
            location_source TEXT NOT NULL,
            location_captured_at TEXT,
            status TEXT NOT NULL DEFAULT 'received',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sos_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            details TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (incident_id) REFERENCES sos_incidents(id)
        );

        CREATE INDEX IF NOT EXISTS idx_sos_created
        ON sos_incidents(created_at);

        CREATE INDEX IF NOT EXISTS idx_sos_events_incident
        ON sos_events(incident_id);

        CREATE TABLE IF NOT EXISTS rescue_contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            contact_type TEXT NOT NULL CHECK (contact_type IN (
                'police_station', 'coastal_police', 'rescue_service',
                'emergency_control_room'
            )),
            district TEXT,
            address TEXT,
            phone TEXT,
            alternate_phone TEXT,
            lat REAL,
            lon REAL,
            operating_notes TEXT,
            source_name TEXT NOT NULL,
            source_url TEXT,
            verification_status TEXT NOT NULL DEFAULT 'pending'
                CHECK (verification_status IN ('pending', 'verified', 'rejected')),
            verified_at TEXT,
            last_checked_at TEXT,
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_rescue_contacts_type_status
        ON rescue_contacts(contact_type, verification_status, is_active);

        CREATE INDEX IF NOT EXISTS idx_rescue_contacts_district
        ON rescue_contacts(district);
    """)
    con.commit()


def _text(value, field, maximum, required=False):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(field + " must be text")
    value = value.strip()
    if required and not value:
        raise ValueError(field + " is required")
    if len(value) > maximum:
        raise ValueError(field + " is too long")
    return value or None


def _coordinate(value, field, minimum, maximum):
    if isinstance(value, bool):
        raise ValueError("Invalid " + field)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("Valid " + field + " is required")
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError("Invalid " + field)
    return number


def nearby_sites(con, lat, lon, limit=3):
    """Find nearby landing centres, not rescue stations."""
    rows = con.execute(
        "SELECT id, name, name_kn, district, lat, lon FROM sites"
    ).fetchall()

    def distance(row):
        lat1, lon1 = math.radians(lat), math.radians(lon)
        lat2, lon2 = math.radians(row["lat"]), math.radians(row["lon"])
        dlat, dlon = lat2 - lat1, lon2 - lon1
        a = (
            math.sin(dlat / 2) ** 2
            + math.cos(lat1) * math.cos(lat2)
            * math.sin(dlon / 2) ** 2
        )
        return 6371000 * 2 * math.asin(math.sqrt(a))

    results = []
    for row in rows:
        metres = distance(row)
        results.append({
            "site_id": row["id"],
            "name": row["name"],
            "name_kn": row["name_kn"],
            "district": row["district"],
            "distance_m": round(metres),
            "type": "landing_centre_not_rescue_station",
        })

    results.sort(key=lambda item: item["distance_m"])
    return results[:limit]


def nearby_rescue_contacts(con, lat, lon, limit=5, max_distance_m=50000):
    """Return only active, explicitly verified emergency contacts near a location."""
    if lat is None or lon is None:
        return []

    rows = con.execute("""
        SELECT id, name, contact_type, district, address, phone,
               alternate_phone, lat, lon, operating_notes,
               source_name, source_url, verified_at, last_checked_at
        FROM rescue_contacts
        WHERE verification_status = 'verified'
          AND is_active = 1
          AND lat IS NOT NULL
          AND lon IS NOT NULL
    """).fetchall()

    lat1 = math.radians(float(lat))
    lon1 = math.radians(float(lon))
    results = []
    for row in rows:
        lat2 = math.radians(float(row["lat"]))
        lon2 = math.radians(float(row["lon"]))
        dlat = lat2 - lat1
        dlon = lon2 - lon1
        a = (
            math.sin(dlat / 2) ** 2
            + math.cos(lat1) * math.cos(lat2)
            * math.sin(dlon / 2) ** 2
        )
        distance_m = 6371000 * 2 * math.asin(math.sqrt(a))
        if distance_m > max_distance_m:
            continue
        item = dict(row)
        item["distance_m"] = round(distance_m)
        item["verification_status"] = "verified"
        results.append(item)

    results.sort(key=lambda item: item["distance_m"])
    return results[:limit]


def create_incident(con, body):
    """Validate and store one SOS report."""
    if not isinstance(body, dict):
        raise ValueError("Request must be a JSON object")

    category = _text(body.get("category"), "category", 40, True)
    if category not in CATEGORIES:
        raise ValueError("Invalid emergency category")

    people = body.get("people_affected", 1)
    if isinstance(people, bool) or not isinstance(people, int):
        raise ValueError("people_affected must be a whole number")
    if not 1 <= people <= 100:
        raise ValueError("people_affected must be between 1 and 100")

    boat_name = _text(body.get("boat_name"), "boat_name", 100)
    contact = _text(body.get("callback_contact"), "callback_contact", 40)
    description = _text(body.get("description"), "description", 1000)

    lat_value = body.get("lat")
    lon_value = body.get("lon")
    accuracy_value = body.get("accuracy_m")

    if (lat_value is None) != (lon_value is None):
        raise ValueError("Latitude and longitude must be supplied together")

    if lat_value is None:
        lat = lon = accuracy = None
        location_source = "unavailable"
    else:
        lat = _coordinate(lat_value, "latitude", -90, 90)
        lon = _coordinate(lon_value, "longitude", -180, 180)
        accuracy = None
        if accuracy_value is not None:
            accuracy = _coordinate(
                accuracy_value, "accuracy_m", 0, 100000
            )
        location_source = "gps" if body.get("location_source") != "manual" else "manual"

    captured_at = _text(
        body.get("location_captured_at"),
        "location_captured_at",
        50,
    )

    incident_id = "SOS-" + uuid.uuid4().hex[:12].upper()
    now = utc_now()

    create_tables(con)

    with con:
        con.execute("""
            INSERT INTO sos_incidents (
                id, category, people_affected, boat_name,
                callback_contact, description, lat, lon, accuracy_m,
                location_source, location_captured_at, status,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'received', ?, ?)
        """, (
            incident_id, category, people, boat_name,
            contact, description, lat, lon, accuracy,
            location_source, captured_at, now, now
        ))

        con.execute("""
            INSERT INTO sos_events
            (incident_id, event_type, details, created_at)
            VALUES (?, 'incident_received', ?, ?)
        """, (
            incident_id,
            json.dumps({"status": "received"}),
            now
        ))

    nearby = nearby_sites(con, lat, lon) if lat is not None else []
    nearby_rescue = nearby_rescue_contacts(con, lat, lon) if lat is not None else []

    return {
        "success": True,
        "incident_id": incident_id,
        "status": "received",
        "received_at": now,
        "location_source": location_source,
        "nearby_landing_centres": nearby,
        "nearby_verified_rescue_contacts": nearby_rescue,
        "message": (
            "SOS report received by Kadal Signal. "
            "This does not mean that emergency services have been notified."
        ),
    }


def ensure_responder_columns(con):
    """Add responder fields safely to existing SOS databases."""
    columns = {
        row["name"]
        for row in con.execute("PRAGMA table_info(sos_incidents)")
    }
    if "assigned_to" not in columns:
        con.execute("ALTER TABLE sos_incidents ADD COLUMN assigned_to TEXT")
    if "resolution_note" not in columns:
        con.execute("ALTER TABLE sos_incidents ADD COLUMN resolution_note TEXT")
    con.commit()


def get_incident_status(con, incident_id):
    """Return privacy-safe status and responder updates for one SOS incident."""
    create_tables(con)
    ensure_responder_columns(con)

    row = con.execute("""
        SELECT id, category, status, assigned_to, resolution_note,
               lat, lon, created_at, updated_at
        FROM sos_incidents
        WHERE id = ?
    """, (incident_id,)).fetchone()

    if row is None:
        return None

    events = con.execute("""
        SELECT event_type, details, created_at
        FROM sos_events
        WHERE incident_id = ?
        ORDER BY id DESC
    """, (incident_id,)).fetchall()

    updates = []
    for event in events:
        parsed = {}
        if event["details"]:
            try:
                parsed = json.loads(event["details"])
            except (TypeError, ValueError):
                parsed = {}
        updates.append({
            "event_type": event["event_type"],
            "status": parsed.get("status"),
            "assigned_to": parsed.get("assigned_to"),
            "note": parsed.get("note"),
            "created_at": event["created_at"],
        })

    lat = row["lat"]
    lon = row["lon"]
    nearby = nearby_sites(con, lat, lon) if lat is not None else []
    nearby_rescue = nearby_rescue_contacts(con, lat, lon) if lat is not None else []

    return {
        "incident_id": row["id"],
        "category": row["category"],
        "status": row["status"],
        "assigned_to": row["assigned_to"],
        "resolution_note": row["resolution_note"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "updates": updates,
        "nearby_verified_rescue_contacts": nearby_rescue,
        "nearby_landing_centres": nearby,
        "message": (
            "Status updates below are posted by Kadal Signal responders. "
            "This does not mean that police, Coast Guard, or 112 have been automatically notified."
        ),
    }


def list_incidents(con):
    """Return incident details for authenticated responders."""
    create_tables(con)
    ensure_responder_columns(con)

    rows = con.execute("""
        SELECT * FROM sos_incidents
        ORDER BY
            CASE status
                WHEN 'received' THEN 0
                WHEN 'acknowledged' THEN 1
                WHEN 'assigned' THEN 2
                WHEN 'in_progress' THEN 3
                ELSE 4
            END,
            created_at DESC
    """).fetchall()

    incidents = []
    for row in rows:
        item = dict(row)
        item["events"] = [
            dict(event)
            for event in con.execute("""
                SELECT event_type, details, created_at
                FROM sos_events
                WHERE incident_id = ?
                ORDER BY id
            """, (row["id"],)).fetchall()
        ]
        incidents.append(item)

    return {"incidents": incidents, "count": len(incidents)}


def update_incident(con, incident_id, body):
    """Update an incident using guarded responder status transitions."""
    if not isinstance(body, dict):
        raise ValueError("Request must be a JSON object")

    create_tables(con)
    ensure_responder_columns(con)

    allowed = {
        "received", "acknowledged", "assigned",
        "in_progress", "resolved", "false_alarm"
    }

    transitions = {
        "received": {"acknowledged", "false_alarm"},
        "acknowledged": {"assigned", "in_progress", "false_alarm"},
        "assigned": {"in_progress", "false_alarm"},
        "in_progress": {"resolved", "false_alarm"},
        "resolved": set(),
        "false_alarm": set(),
    }

    status = body.get("status")
    assigned_to = _text(body.get("assigned_to"), "assigned_to", 80)
    note = _text(body.get("note"), "note", 500)

    if status is not None and status not in allowed:
        raise ValueError("Invalid incident status")

    current = con.execute(
        "SELECT * FROM sos_incidents WHERE id = ?",
        (incident_id,)
    ).fetchone()

    if current is None:
        return None

    current_status = current["status"]
    if current_status not in transitions:
        raise ValueError("Incident has an unknown current status")

    if current_status in ("resolved", "false_alarm"):
        raise ValueError(
            "Closed incidents (" + current_status + ") cannot be modified"
        )

    if status is None:
        status = current_status
    elif status != current_status and status not in transitions[current_status]:
        raise ValueError(
            "Invalid status transition: " + current_status + " -> " + status
        )

    if status == current_status and not note and not assigned_to:
        raise ValueError("Provide a status change, assignee, or update note")

    if status == "assigned" and not (assigned_to or current["assigned_to"]):
        raise ValueError("Provide assigned_to before assigning an incident")

    if status == "resolved" and not note:
        raise ValueError("A resolution note is required before resolving an incident")

    now = utc_now()
    final_assignee = (
        assigned_to if assigned_to is not None else current["assigned_to"]
    )
    final_note = (
        note if status == "resolved" else current["resolution_note"]
    )

    with con:
        con.execute("""
            UPDATE sos_incidents
            SET status = ?, assigned_to = ?,
                resolution_note = ?, updated_at = ?
            WHERE id = ?
        """, (
            status, final_assignee, final_note, now, incident_id
        ))

        con.execute("""
            INSERT INTO sos_events
            (incident_id, event_type, details, created_at)
            VALUES (?, 'responder_update', ?, ?)
        """, (
            incident_id,
            json.dumps({
                "previous_status": current_status,
                "status": status,
                "assigned_to": final_assignee,
                "note": note
            }),
            now
        ))

    return {
        "success": True,
        "incident_id": incident_id,
        "previous_status": current_status,
        "status": status,
        "assigned_to": final_assignee,
        "note": note,
        "updated_at": now
    }