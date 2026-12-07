import os
import csv
import random
import sqlite3
import time
from flask import Flask, abort, jsonify, request, send_from_directory
from flask_cors import CORS
from werkzeug.security import safe_join
from datetime import datetime, timedelta

app = Flask(__name__)
CORS(app)

DATA_DIR = os.environ.get("AERIS_DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or os.path.dirname(__file__)
os.makedirs(DATA_DIR, exist_ok=True)
DATABASE_URL = os.path.join(DATA_DIR, "readings.db")
CSV_PATH = os.path.join(DATA_DIR, "data.csv")
CSV_PATH_FALLBACK = os.path.join(DATA_DIR, "sensor_data.csv")

def get_csv_path():
    if os.path.exists(CSV_PATH):
        return CSV_PATH
    return CSV_PATH_FALLBACK

# ── Danger thresholds ──────────────────────────────────────────────────────────
THRESHOLDS = {
    "temperature_C": {"warning": 27.0, "danger": 29.0},
    "humidity_%":    {"warning": 60.0, "danger": 65.0},
    "pressure_hPa":  {"warning": 1020.0, "danger": 1023.0},
    "ozone_ratio":   {"warning": 1.5,    "danger": 2.0},     # MQ-131 Rs/R0
    "co2_ppm":       {"warning": 1000.0, "danger": 2000.0},  # MQ-135 CO2-equivalent
}

# Each room gets a deterministic slice of the CSV rows
ROOM_SLICES = {
    "Processing Area C": (0,   72),
    "Storage Area B":    (72,  144),
    "Floor #01":         (144, 216),
}

def read_csv():
    rows = []
    csv_path = get_csv_path()
    if not os.path.exists(csv_path):
        return rows
    with open(csv_path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append({
                "timestamp":     row["timestamp"],
                "temperature_C": float(row["temperature_C"]),
                "humidity_%":    float(row["humidity_%"]),
                "pressure_hPa":  float(row["pressure_hPa"]),
                # gas columns are optional so older 4-column CSVs still load
                "ozone_ratio":   float(row.get("ozone_ratio") or 1.0),
                "co2_ppm":       float(row.get("co2_ppm") or 400.0),
            })
    return rows

def rows_for_room(room_name):
    all_rows = read_csv()
    start, end = ROOM_SLICES.get(room_name, (0, len(all_rows)))
    return all_rows[start:end]

# ── DB helpers ─────────────────────────────────────────────────────────────────
LIVE_RETENTION_MS = 2 * 60 * 60 * 1000   # keep 2 hours of live readings
LIVE_ONLINE_TTL_MS = 15 * 1000           # Pi is considered online if seen within 15s
INGEST_API_KEY = os.environ.get("AERIS_INGEST_KEY", "")


def get_db_connection():
    conn = sqlite3.connect(DATABASE_URL, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db_connection()
    cur  = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL;")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room TEXT, gas TEXT, reading REAL, status TEXT,
            sensor_id TEXT, temperature REAL, humidity REAL,
            pressure REAL, air_quality TEXT,
            screenshot_path TEXT, timestamp TEXT
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trigger_flags (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            status TEXT NOT NULL DEFAULT 'idle',
            requested_at TEXT,
            completed_at TEXT
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS live_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room TEXT NOT NULL,
            ts_ms INTEGER NOT NULL,
            temperature REAL,
            humidity REAL,
            pressure REAL,
            ozone REAL,
            co2 REAL,
            raw_mq131 REAL,
            raw_mq135 REAL
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_live_readings_room_ts
        ON live_readings (room, ts_ms);
    """)
    cur.execute("""
        INSERT OR IGNORE INTO trigger_flags (id, status) VALUES (1, 'idle');
    """)
    conn.commit()
    cur.close()
    conn.close()

init_db()

@app.route("/health")
def health():
    conn = get_db_connection()
    try:
        conn.execute("SELECT status FROM trigger_flags WHERE id=1").fetchone()
    finally:
        conn.close()
    return jsonify({"ok": True})

# ── Chart data API ─────────────────────────────────────────────────────────────
def metric(rows, key, unit, label):
    t = THRESHOLDS[key]
    return {
        "values": [r[key] for r in rows],
        "warning_thresh": t["warning"],
        "danger_thresh": t["danger"],
        "unit": unit,
        "label": label,
    }

def chart_payload(rows):
    return {
        "labels":      [r["timestamp"][-8:-3] for r in rows],
        "temperature": metric(rows, "temperature_C", "°C",   "Temperature"),
        "humidity":    metric(rows, "humidity_%",    "%",    "Humidity"),
        "pressure":    metric(rows, "pressure_hPa",  " hPa", "Pressure"),
        "ozone":       metric(rows, "ozone_ratio",   "",     "Ozone (MQ-131 Rs/R0)"),
        "co2":         metric(rows, "co2_ppm",       " ppm", "CO2-equivalent (MQ-135)"),
    }

@app.route("/api/chart/<room_name>")
def chart_data(room_name):
    return jsonify(chart_payload(rows_for_room(room_name)))

@app.route("/api/chart/all")
def chart_data_all():
    return jsonify(chart_payload(read_csv()))

# ── Generate fake DB data ──────────────────────────────────────────────────────
@app.route("/generate", methods=["POST"])
def generate_fake_data():
    conn = get_db_connection()
    cur  = conn.cursor()
    rooms   = ["Processing Area C", "Storage Area B", "Floor #01"]
    gases   = ["Carbon Monoxide", "Chlorine", "Hydrogen Sulfide"]
    sensors = ["SEN-C12", "SEN-C08", "SEN-804"]
    for _ in range(15):
        room        = random.choice(rooms)
        gas         = random.choice(gases)
        reading     = round(random.uniform(5, 60), 1)
        sensor_id   = random.choice(sensors)
        temperature = random.randint(65, 75)
        humidity    = random.randint(30, 60)
        pressure    = random.randint(1010, 1015)
        air_quality = random.choice(["Normal", "Moderate", "Poor"])
        status      = "danger" if reading > 40 else "warning" if reading > 20 else "normal"
        cur.execute("""
            INSERT INTO readings (room, gas, reading, status, sensor_id, temperature, humidity, pressure, air_quality, screenshot_path, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, (room, gas, reading, status, sensor_id, temperature, humidity, pressure, air_quality, None, datetime.utcnow().isoformat()))
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({"ok": True, "generated": 15})

# ── Refresh / Trigger API ──────────────────────────────────────────────────────
def generate_csv():
    with open(CSV_PATH, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp", "temperature_C", "humidity_%", "pressure_hPa", "ozone_ratio", "co2_ppm"])
        now = datetime.utcnow()
        for i in range(216):
            when = now - timedelta(minutes=5 * (215 - i))
            writer.writerow([
                when.strftime("%Y-%m-%d %H:%M:%S"),
                round(random.uniform(20.0, 30.0), 2),
                round(random.uniform(30.0, 70.0), 2),
                round(random.uniform(990.0, 1025.0), 2),
                round(random.uniform(0.9, 2.2), 3),
                round(random.uniform(420.0, 2200.0), 1),
            ])

@app.route("/api/trigger/request", methods=["POST"])
def trigger_request():
    generate_csv()
    now = datetime.utcnow().isoformat()
    conn = get_db_connection()
    cur  = conn.cursor()
    cur.execute("""
        UPDATE trigger_flags SET status='idle', requested_at=?, completed_at=? WHERE id=1;
    """, (now, now))
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({"ok": True, "status": "idle"})

@app.route("/api/trigger/poll")
def trigger_poll():
    conn = get_db_connection()
    cur  = conn.cursor()
    cur.execute("SELECT status, requested_at FROM trigger_flags WHERE id=1;")
    row = cur.fetchone()
    cur.close()
    conn.close()
    return jsonify({"status": row["status"], "requested_at": row["requested_at"]})

@app.route("/api/trigger/complete", methods=["POST"])
def trigger_complete():
    conn = get_db_connection()
    cur  = conn.cursor()
    cur.execute("""
        UPDATE trigger_flags SET status='idle', completed_at=? WHERE id=1;
    """, (datetime.utcnow().isoformat(),))
    conn.commit()
    cur.close()
    conn.close()
    return jsonify({"ok": True, "status": "idle"})

@app.route("/api/trigger/status")
def trigger_status():
    conn = get_db_connection()
    cur  = conn.cursor()
    cur.execute("SELECT status, requested_at, completed_at FROM trigger_flags WHERE id=1;")
    row = cur.fetchone()
    cur.close()
    conn.close()
    return jsonify(dict(row))


# ── Live Raspberry Pi Sensor API ───────────────────────────────────────────────
def _opt_float(payload, *keys):
    for key in keys:
        if key in payload and payload[key] is not None:
            try:
                return float(payload[key])
            except (TypeError, ValueError):
                return None
    return None


@app.route("/api/live/ingest", methods=["POST"])
def live_ingest():
    if INGEST_API_KEY and request.headers.get("X-API-Key") != INGEST_API_KEY:
        abort(401)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Expected JSON object"}), 400

    room = str(payload.get("room") or "Upper HS Room").strip() or "Upper HS Room"
    now_ms = int(time.time() * 1000)
    try:
        ts_ms = int(payload.get("ts_ms") or now_ms)
    except (TypeError, ValueError):
        ts_ms = now_ms

    temperature = _opt_float(payload, "temperature", "temperature_C")
    humidity = _opt_float(payload, "humidity", "humidity_%")
    pressure = _opt_float(payload, "pressure", "pressure_hPa")
    ozone = _opt_float(payload, "ozone", "ozone_ratio")
    co2 = _opt_float(payload, "co2", "co2_ppm")
    raw_mq131 = _opt_float(payload, "raw_mq131")
    raw_mq135 = _opt_float(payload, "raw_mq135")

    if all(v is None for v in (temperature, humidity, pressure, ozone, co2)):
        return jsonify({"ok": False, "error": "At least one sensor metric is required"}), 400

    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO live_readings (
                room, ts_ms, temperature, humidity, pressure, ozone, co2, raw_mq131, raw_mq135
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (room, ts_ms, temperature, humidity, pressure, ozone, co2, raw_mq131, raw_mq135),
        )
        conn.execute(
            "DELETE FROM live_readings WHERE ts_ms < ?",
            (now_ms - LIVE_RETENTION_MS,),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"ok": True, "room": room, "ts_ms": ts_ms})


@app.route("/api/live/latest")
def live_latest():
    now_ms = int(time.time() * 1000)
    try:
        window_s = int(request.args.get("window", 300))
    except ValueError:
        window_s = 300
    window_s = max(10, min(window_s, 7200))
    cutoff_ms = now_ms - window_s * 1000

    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT room, ts_ms, temperature, humidity, pressure, ozone, co2, raw_mq131, raw_mq135
            FROM live_readings
            WHERE ts_ms >= ?
            ORDER BY ts_ms ASC
            """,
            (cutoff_ms,),
        ).fetchall()
        latest_rows = conn.execute(
            """
            SELECT l.room, l.ts_ms, l.temperature, l.humidity, l.pressure, l.ozone, l.co2, l.raw_mq131, l.raw_mq135
            FROM live_readings l
            INNER JOIN (
                SELECT room, MAX(ts_ms) AS max_ts FROM live_readings GROUP BY room
            ) m ON l.room = m.room AND l.ts_ms = m.max_ts
            """
        ).fetchall()
    finally:
        conn.close()

    def serialize(r):
        return {
            "ts_ms": r["ts_ms"],
            "temperature": r["temperature"],
            "humidity": r["humidity"],
            "pressure": r["pressure"],
            "ozone": r["ozone"],
            "co2": r["co2"],
            "raw_mq131": r["raw_mq131"],
            "raw_mq135": r["raw_mq135"],
        }

    rooms = {}
    last_seen_ms = None
    for r in latest_rows:
        item = serialize(r)
        if last_seen_ms is None or r["ts_ms"] > last_seen_ms:
            last_seen_ms = r["ts_ms"]
        rooms[r["room"]] = {
            "latest": item,
            "online": (now_ms - r["ts_ms"]) <= LIVE_ONLINE_TTL_MS,
            "history": [],
        }

    for r in rows:
        room_entry = rooms.setdefault(
            r["room"],
            {"latest": None, "online": False, "history": []},
        )
        room_entry["history"].append(serialize(r))

    return jsonify({
        "server_time_ms": now_ms,
        "online": last_seen_ms is not None and (now_ms - last_seen_ms) <= LIVE_ONLINE_TTL_MS,
        "last_seen_ms": last_seen_ms,
        "rooms": rooms,
    })


# Serve built frontend if available; fallback to API message
@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve_frontend(path):
    dist_dir = os.path.join(os.path.dirname(__file__), "frontend", "dist")
    if path == "api" or path.startswith("api/"):
        abort(404)
    # serve static asset if it exists
    file_path = safe_join(dist_dir, path)
    if file_path is None:
        abort(404)
    if os.path.isfile(file_path):
        return send_from_directory(dist_dir, path)
    if path.startswith("assets/") or os.path.splitext(path)[1]:
        abort(404)
    # React Router routes must also work when opened directly or refreshed.
    if os.path.isfile(os.path.join(dist_dir, "index.html")):
        return send_from_directory(dist_dir, "index.html")
    # fallback to small API health JSON
    return jsonify({"message": "Aeris API is running", "ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=True)