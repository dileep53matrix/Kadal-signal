"""Kadal Signal web API.

Run from the app directory:
    python server.py
Then open:
    http://127.0.0.1:8000

Uses Python's standard library plus the optional google-genai SDK
for the /api/assistant endpoint.

Security note:
    POST /api/alert and /api/rescue-contacts endpoints are disabled unless
    KADAL_ADMIN_TOKEN is configured.
    Set a long, random token in the environment before starting the server.
    GROQ_API_KEY must be set in the server environment for AI chat.
"""
import hmac
import json
import math
import os
import pathlib
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import db
import contribute
import lights
import assistant
import sos
from contribute import ApiError


STATIC = pathlib.Path(__file__).resolve().parent.parent / "static"
SITE_ID_RE = re.compile(r"/api/sites/([A-Za-z0-9_-]+)")
SOS_STATUS_RE = re.compile(r"/api/sos/([A-Za-z0-9_-]+)/status")
RESCUE_CONTACT_ACTION_RE = re.compile(
    r"/api/rescue-contacts/([0-9]+)/(verify|update|deactivate)"
)
MAX_BODY_BYTES = 64 * 1024

RESCUE_CONTACT_TYPES = {
    "police_station",
    "coastal_police",
    "rescue_service",
    "emergency_control_room",
}

RESCUE_CONTACT_UPDATABLE_FIELDS = {
    "name",
    "contact_type",
    "district",
    "address",
    "phone",
    "alternate_phone",
    "lat",
    "lon",
    "operating_notes",
    "source_name",
    "source_url",
}


def _rc_text(value, field, maximum, required=False):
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


def _rc_url(value):
    url = _rc_text(value, "source_url", 500, required=False)
    if url is None:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("source_url must start with http:// or https://")
    return url


def _rc_coord(value, field, minimum, maximum):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("Invalid " + field)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("Valid " + field + " is required")
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError("Invalid " + field)
    return number


def _list_rescue_contacts(con):
    sos.create_tables(con)
    rows = con.execute("""
        SELECT id, name, contact_type, district, address, phone,
               alternate_phone, lat, lon, operating_notes,
               source_name, source_url, verification_status,
               verified_at, last_checked_at, is_active,
               created_at, updated_at
        FROM rescue_contacts
        ORDER BY is_active DESC, id DESC
    """).fetchall()
    contacts = [dict(row) for row in rows]
    return {"contacts": contacts, "count": len(contacts)}


def _create_rescue_contact(con, body):
    if not isinstance(body, dict):
        raise ValueError("Request must be a JSON object")

    name = _rc_text(body.get("name"), "name", 160, required=True)
    contact_type = _rc_text(
        body.get("contact_type"), "contact_type", 40, required=True
    )
    if contact_type not in RESCUE_CONTACT_TYPES:
        raise ValueError(
            "Invalid contact_type. Allowed: "
            + ", ".join(sorted(RESCUE_CONTACT_TYPES))
        )

    source_name = _rc_text(
        body.get("source_name"), "source_name", 160, required=True
    )
    district = _rc_text(body.get("district"), "district", 80)
    address = _rc_text(body.get("address"), "address", 300)
    phone = _rc_text(body.get("phone"), "phone", 40)
    alternate_phone = _rc_text(
        body.get("alternate_phone"), "alternate_phone", 40
    )
    operating_notes = _rc_text(
        body.get("operating_notes"), "operating_notes", 500
    )
    source_url = _rc_url(body.get("source_url"))

    lat = _rc_coord(body.get("lat"), "latitude", -90, 90)
    lon = _rc_coord(body.get("lon"), "longitude", -180, 180)
    if (lat is None) != (lon is None):
        raise ValueError("Latitude and longitude must be supplied together")

    now = sos.utc_now()
    sos.create_tables(con)

    with con:
        cursor = con.execute("""
            INSERT INTO rescue_contacts (
                name, contact_type, district, address, phone,
                alternate_phone, lat, lon, operating_notes,
                source_name, source_url, verification_status,
                verified_at, last_checked_at, is_active,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, 1, ?, ?)
        """, (
            name, contact_type, district, address, phone,
            alternate_phone, lat, lon, operating_notes,
            source_name, source_url, now, now
        ))
        contact_id = cursor.lastrowid

    row = con.execute(
        "SELECT * FROM rescue_contacts WHERE id = ?",
        (contact_id,)
    ).fetchone()
    return {"success": True, "contact": dict(row)}


def _verify_rescue_contact(con, contact_id):
    sos.create_tables(con)
    row = con.execute(
        "SELECT * FROM rescue_contacts WHERE id = ?",
        (contact_id,)
    ).fetchone()
    if row is None:
        return None

    if row["is_active"] != 1:
        raise ValueError("Cannot verify a deactivated rescue contact")

    if row["verification_status"] == "rejected":
        raise ValueError("Cannot verify a rejected rescue contact")

    if not (row["source_name"] or "").strip():
        raise ValueError("A source reference is required before verification")

    now = sos.utc_now()
    with con:
        con.execute("""
            UPDATE rescue_contacts
            SET verification_status = 'verified',
                verified_at = ?,
                last_checked_at = ?,
                updated_at = ?
            WHERE id = ?
        """, (now, now, now, contact_id))

    updated = con.execute(
        "SELECT * FROM rescue_contacts WHERE id = ?",
        (contact_id,)
    ).fetchone()
    return {"success": True, "contact": dict(updated)}


def _update_rescue_contact(con, contact_id, body):
    if not isinstance(body, dict):
        raise ValueError("Request must be a JSON object")

    sos.create_tables(con)
    current = con.execute(
        "SELECT * FROM rescue_contacts WHERE id = ?",
        (contact_id,)
    ).fetchone()
    if current is None:
        return None

    provided = {
        key: body[key]
        for key in body
        if key in RESCUE_CONTACT_UPDATABLE_FIELDS
    }
    if not provided:
        raise ValueError("Provide at least one updatable field")

    updates = {}
    if "name" in provided:
        updates["name"] = _rc_text(provided["name"], "name", 160, required=True)
    if "contact_type" in provided:
        contact_type = _rc_text(
            provided["contact_type"], "contact_type", 40, required=True
        )
        if contact_type not in RESCUE_CONTACT_TYPES:
            raise ValueError(
                "Invalid contact_type. Allowed: "
                + ", ".join(sorted(RESCUE_CONTACT_TYPES))
            )
        updates["contact_type"] = contact_type
    if "source_name" in provided:
        updates["source_name"] = _rc_text(
            provided["source_name"], "source_name", 160, required=True
        )
    if "district" in provided:
        updates["district"] = _rc_text(provided["district"], "district", 80)
    if "address" in provided:
        updates["address"] = _rc_text(provided["address"], "address", 300)
    if "phone" in provided:
        updates["phone"] = _rc_text(provided["phone"], "phone", 40)
    if "alternate_phone" in provided:
        updates["alternate_phone"] = _rc_text(
            provided["alternate_phone"], "alternate_phone", 40
        )
    if "operating_notes" in provided:
        updates["operating_notes"] = _rc_text(
            provided["operating_notes"], "operating_notes", 500
        )
    if "source_url" in provided:
        updates["source_url"] = _rc_url(provided["source_url"])
    if "lat" in provided:
        updates["lat"] = _rc_coord(provided["lat"], "latitude", -90, 90)
    if "lon" in provided:
        updates["lon"] = _rc_coord(provided["lon"], "longitude", -180, 180)

    final_lat = updates["lat"] if "lat" in updates else current["lat"]
    final_lon = updates["lon"] if "lon" in updates else current["lon"]
    if (final_lat is None) != (final_lon is None):
        raise ValueError("Latitude and longitude must be supplied together")

    now = sos.utc_now()
    was_verified = current["verification_status"] == "verified"
    if was_verified:
        updates["verification_status"] = "pending"
        updates["verified_at"] = None
    updates["updated_at"] = now

    assignments = ", ".join(f"{col} = ?" for col in updates)
    values = list(updates.values()) + [contact_id]

    with con:
        con.execute(
            f"UPDATE rescue_contacts SET {assignments} WHERE id = ?",
            values
        )

    updated = con.execute(
        "SELECT * FROM rescue_contacts WHERE id = ?",
        (contact_id,)
    ).fetchone()
    return {
        "success": True,
        "reverification_required": was_verified,
        "contact": dict(updated),
    }


def _deactivate_rescue_contact(con, contact_id):
    sos.create_tables(con)
    row = con.execute(
        "SELECT * FROM rescue_contacts WHERE id = ?",
        (contact_id,)
    ).fetchone()
    if row is None:
        return None

    now = sos.utc_now()
    with con:
        con.execute("""
            UPDATE rescue_contacts
            SET is_active = 0,
                updated_at = ?
            WHERE id = ?
        """, (now, contact_id))

    updated = con.execute(
        "SELECT * FROM rescue_contacts WHERE id = ?",
        (contact_id,)
    ).fetchone()
    return {"success": True, "contact": dict(updated)}


def atlas_geojson(con):
    feats = []
    for site in contribute.list_sites(con):
        props = {
            key: site[key]
            for key in (
                "id",
                "cmfri_code",
                "name",
                "name_kn",
                "district",
                "confidence_score",
                "confidence_label",
                "facilities",
                "fishing_range_km",
                "fishing_depth_m",
                "last_verified",
            )
        }
        props["sources"] = [
            key.upper()
            for key, enabled in (
                ("cmfri", site["sources"]["cmfri"]),
                ("osm", site["sources"]["osm"]),
            )
            if enabled
        ]
        feats.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [site["lon"], site["lat"]],
                },
                "properties": props,
            }
        )

    return {
        "type": "FeatureCollection",
        "credits": (
            "Sites: ICAR-CMFRI landing centres map "
            "(licence not stated; credited). "
            "OSM objects: (c) OpenStreetMap contributors, ODbL."
        ),
        "features": feats,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("  %s\n" % (fmt % args))

    def _send(self, code, payload, content_type="application/json; charset=utf-8"):
        body = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "http://127.0.0.1:8000")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b"")

    def _read_json_body(self):
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid Content-Length")

        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError(413, "request body too large")

        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "body must be valid JSON")

    def _require_admin_token(self):
        configured_token = os.environ.get("KADAL_ADMIN_TOKEN", "")
        if not configured_token:
            raise ApiError(503, "admin operations are disabled: admin token is not configured")

        supplied_token = self.headers.get("X-Admin-Token", "")
        if not hmac.compare_digest(supplied_token, configured_token):
            raise ApiError(401, "admin token required or invalid")

    def _route(self, method):
        path = urlparse(self.path).path.rstrip("/") or "/"
        con = db.connect()
        try:
            if method == "GET":
                if path in ("/responder", "/responder.html"):
                    dashboard_file = STATIC / "responder.html"
                    if not dashboard_file.is_file():
                        raise ApiError(404, "Responder dashboard not found")
                    return 200, dashboard_file.read_bytes()
                if path == "/api/sos/incidents":
                    configured = os.environ.get("KADAL_SOS_RESPONDER_TOKEN")
                    provided = self.headers.get("X-SOS-Responder-Token", "")

                    if not configured:
                        raise ApiError(503, "SOS responder access is not configured")

                    if not hmac.compare_digest(provided, configured):
                        raise ApiError(401, "Responder authentication required")

                    return 200, sos.list_incidents(con)

                match = SOS_STATUS_RE.fullmatch(path)
                if match:
                    result = sos.get_incident_status(con, match.group(1))
                    if result is None:
                        raise ApiError(404, "SOS incident not found")
                    return 200, result

                if path == "/api/rescue-contacts":
                    self._require_admin_token()
                    return 200, _list_rescue_contacts(con)
                if path == "/api/sites":
                    return 200, contribute.list_sites(con)

                match = SITE_ID_RE.fullmatch(path)
                if match:
                    return 200, contribute.get_site(con, match.group(1))

                if path == "/api/signals":
                    return 200, {
                        "alert": lights.get_alert(con),
                        "credits": lights.CREDITS,
                        "sites": [
                            {
                                "id": site["id"],
                                "name": site["name"],
                                "name_kn": site["name_kn"],
                                "signal": site["signal"],
                            }
                            for site in contribute.list_sites(con)
                        ],
                    }

                if path == "/api/alert":
                    return 200, lights.get_alert(con)

                if path == "/api/queue":
                    return 200, contribute.queue(con)

                if path == "/api/atlas.geojson":
                    return 200, atlas_geojson(con)

                if path in ("/", "/index.html"):
                    index_file = STATIC / "index.html"
                    if not index_file.is_file():
                        raise ApiError(404, "dashboard file not found")
                    return 200, index_file.read_bytes()

                # Serve safe files from the static directory
                if not path.startswith("/api/"):
                    relative_path = path.lstrip("/")
                    requested_file = (STATIC / relative_path).resolve()

                    if (
                        requested_file.is_relative_to(STATIC.resolve())
                        and requested_file.is_file()
                    ):
                        return 200, requested_file.read_bytes()

                raise ApiError(404, "not found")

            if method == "POST":
                if path == "/api/rescue-contacts":
                    self._require_admin_token()
                    body = self._read_json_body()
                    try:
                        result = _create_rescue_contact(con, body)
                    except (ValueError, TypeError) as exc:
                        raise ApiError(400, str(exc))
                    return 201, result

                match = RESCUE_CONTACT_ACTION_RE.fullmatch(path)
                if match:
                    self._require_admin_token()
                    contact_id = int(match.group(1))
                    action = match.group(2)
                    try:
                        if action == "verify":
                            result = _verify_rescue_contact(con, contact_id)
                        elif action == "update":
                            body = self._read_json_body()
                            result = _update_rescue_contact(
                                con, contact_id, body
                            )
                        else:
                            result = _deactivate_rescue_contact(
                                con, contact_id
                            )
                    except (ValueError, TypeError) as exc:
                        raise ApiError(400, str(exc))

                    if result is None:
                        raise ApiError(404, "rescue contact not found")

                    return 200, result

                match = SOS_STATUS_RE.fullmatch(path)
                if match:
                    configured = os.environ.get("KADAL_SOS_RESPONDER_TOKEN")
                    provided = self.headers.get("X-SOS-Responder-Token", "")

                    if not configured:
                        raise ApiError(503, "SOS responder access is not configured")

                    if not hmac.compare_digest(provided, configured):
                        raise ApiError(401, "Responder authentication required")

                    body = self._read_json_body()
                    try:
                        result = sos.update_incident(
                            con, match.group(1), body
                        )
                    except (ValueError, TypeError) as exc:
                        raise ApiError(400, str(exc))

                    if result is None:
                        raise ApiError(404, "SOS incident not found")

                    return 200, result
                if path == "/api/sos":
                    body = self._read_json_body()
                    try:
                        result = sos.create_incident(con, body)
                    except (ValueError, TypeError) as exc:
                        raise ApiError(400, str(exc))
                    return 201, result
                if path == "/api/assistant":
                    body = self._read_json_body()
                    result = assistant.answer(
                        con,
                        body,
                        client_ip=self.client_address[0],
                    )
                    return 200, result

                if path == "/api/alert":
                    self._require_admin_token()
                    body = self._read_json_body()
                    try:
                        result = lights.set_alert(
                            con,
                            body.get("state"),
                            body.get("hours", 12),
                            body.get("note"),
                        )
                    except (ValueError, TypeError) as exc:
                        raise ApiError(400, str(exc))
                    return 200, result

                match = re.fullmatch(
                    r"/api/sites/([A-Za-z0-9_-]+)/contributions", path
                )
                if match:
                    body = self._read_json_body()
                    return 201, contribute.add_contribution(
                        con,
                        match.group(1),
                        body.get("reporter_id"),
                        body.get("facilities"),
                        body.get("lat"),
                        body.get("lon"),
                        body.get("photo"),
                    )

                raise ApiError(404, "not found")

            raise ApiError(405, "method not allowed")
        finally:
            con.close()

    def _handle(self, method):
        try:
            code, payload = self._route(method)
            content_type = "application/json; charset=utf-8"

            if isinstance(payload, bytes):
                path = urlparse(self.path).path.lower()
                if path.endswith(".js"):
                    content_type = "application/javascript; charset=utf-8"
                elif path.endswith(".css"):
                    content_type = "text/css; charset=utf-8"
                elif path.endswith(".json"):
                    content_type = "application/json; charset=utf-8"
                elif path.endswith(".svg"):
                    content_type = "image/svg+xml"
                elif path.endswith(".png"):
                    content_type = "image/png"
                elif path.endswith((".jpg", ".jpeg")):
                    content_type = "image/jpeg"
                else:
                    content_type = "text/html; charset=utf-8"

            self._send(code, payload, content_type)
        except ApiError as exc:
            self._send(exc.status, {"error": exc.message})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._send(500, {"error": "internal server error"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def make_server(port=8000):
    db.init().close()
    return ThreadingHTTPServer(("0.0.0.0", port), Handler)



if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    server = make_server(port)

    print(
        f"Kadal Signal API running: http://127.0.0.1:{port} "
        "(stop with Ctrl+C)"
    )

    if not os.environ.get("KADAL_ADMIN_TOKEN"):
        print(
            "WARNING: KADAL_ADMIN_TOKEN is not set; "
            "admin endpoints (/api/alert, /api/rescue-contacts) are disabled."
        )

    if not os.environ.get("GROQ_API_KEY"):
        print(
            "WARNING: GROQ_API_KEY is not set; "
            "POST /api/assistant will return 503."
        )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()