
from flask import Flask, request, jsonify, render_template_string
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
import sqlite3
import json
import time
import csv
import io

app = Flask(__name__)

# ---------------- CONFIGURATION ----------------

DB = "motor_monitor.db"
BASELINE_FILE = Path("motor_baseline.json")

CALIBRATION_SECONDS = 30 * 60
MIN_CALIBRATION_SAMPLES = 30

STARTUP_IGNORE_SECONDS = 10
MOTOR_RUNNING_RPM = 30
MOTOR_RUNNING_CURRENT_A = 0.30  
SENSOR_DATA_TIMEOUT_SECONDS = 10

WARNING_DEVIATION_PERCENT = 20
FAULT_DEVIATION_PERCENT = 40
FAULT_PERSIST_SECONDS = 30
FAULT_HEALTH_SCORE = 60

PARAMETERS = [
    "voltage",
    "current",
    "vibration",
    "temperature",
    "rpm"
]

UNITS = {
    "voltage": "V",
    "current": "A",
    "vibration": "m/s²",
    "temperature": "°C",
    "rpm": "RPM"
}

lock = RLock()

calibrating = False
calibration_start = None
calibration_end = None
calibration_id = None
calibration_samples = []
calibration_remaining_seconds = CALIBRATION_SECONDS
calibration_last_update = None
calibration_motor_active = False

baseline = {}

motor_was_running = False
startup_until = 0

abnormal_since = None
fault_alert_active = False


# ---------------- DATABASE ----------------

def get_db():
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def current_time():
    return datetime.now().isoformat(timespec="seconds")


def init_database():

    with get_db() as con:

        con.execute("""
        CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            voltage REAL,
            current REAL,
            vibration REAL,
            temperature REAL,
            rpm REAL,
            fault INTEGER DEFAULT 0,
            health REAL
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS calibration_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            calibration_id INTEGER,
            timestamp TEXT,
            voltage REAL,
            current REAL,
            vibration REAL,
            temperature REAL,
            rpm REAL
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS calibrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started TEXT,
            finished TEXT,
            samples INTEGER,
            status TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            level TEXT,
            title TEXT,
            message TEXT
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS maintenance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            title TEXT,
            detail TEXT,
            status TEXT DEFAULT 'Open'
        )
        """)


init_database()


# ---------------- BASELINE STORAGE ----------------

def load_baseline():

    global baseline

    if BASELINE_FILE.exists():

        try:
            data = json.loads(
                BASELINE_FILE.read_text(encoding="utf-8")
            )

            baseline = data.get("baseline", {})

        except Exception as e:
            print("Baseline loading error:", e)


load_baseline()


def save_baseline():

    BASELINE_FILE.write_text(
        json.dumps({
            "baseline": baseline,
            "calibrated_at": current_time(),
            "samples": len(calibration_samples)
        }, indent=4),
        encoding="utf-8"
    )


# ---------------- ALERT STORAGE ----------------

def add_alert(level, title, message):

    with get_db() as con:

        con.execute("""
        INSERT INTO alerts(timestamp, level, title, message)
        VALUES (?, ?, ?, ?)
        """, (
            current_time(),
            level,
            title,
            message
        ))


# ---------------- SENSOR DATA VALIDATION ----------------

def parse_sensor_data(data):

    if not isinstance(data, dict):
        raise ValueError("JSON object expected")

    values = {}

    for key in PARAMETERS:

        value = float(data[key])

        if value < 0 or value != value or value == float("inf"):
            raise ValueError("Invalid sensor value: " + key)

        values[key] = value

    return values


# ---------------- STARTUP PROTECTION ----------------

def is_motor_running(values):
    """Require both meaningful motor current and RPM to reject stopped-state sensor noise."""
    return (
        float(values.get("current", 0)) >= MOTOR_RUNNING_CURRENT_A
        and float(values.get("rpm", 0)) >= MOTOR_RUNNING_RPM
    )


def check_startup(values):

    global motor_was_running
    global startup_until

    motor_running = is_motor_running(values)

    # Detect stopped -> running transition
    if motor_running and not motor_was_running:

        startup_until = (
            time.time() + STARTUP_IGNORE_SECONDS
        )

    motor_was_running = motor_running

    if motor_running and time.time() < startup_until:
        return True

    return False


# ---------------- DEVIATION CALCULATION ----------------

def calculate_deviation(values):

    deviations = {}

    for key in PARAMETERS:

        base = baseline.get(key)

        if base is None or abs(float(base)) < 0.000001:

            deviations[key] = None

        else:

            percentage = (
                abs(values[key] - float(base))
                / abs(float(base))
            ) * 100

            deviations[key] = round(percentage, 2)

    return deviations


# ---------------- MACHINE HEALTH ----------------

def calculate_health(deviations):

    valid = [
        value
        for value in deviations.values()
        if value is not None
    ]

    if not valid:
        return None

    maximum_deviation = max(valid)

    health = 100 - maximum_deviation

    return round(max(0, health), 1)


# ---------------- CALIBRATION ----------------

def finish_calibration():

    global calibrating
    global baseline
    global calibration_motor_active

    calibrating = False
    calibration_motor_active = False

    if len(calibration_samples) < MIN_CALIBRATION_SAMPLES:

        with get_db() as con:

            con.execute("""
            UPDATE calibrations
            SET finished=?, samples=?, status=?
            WHERE id=?
            """, (
                current_time(),
                len(calibration_samples),
                "FAILED - Insufficient samples",
                calibration_id
            ))

        add_alert(
            "WARNING",
            "Calibration failed",
            "Not enough valid sensor readings."
        )

        return

    # Calculate average baseline
    baseline = {}

    for key in PARAMETERS:

        average = sum(
            row[key] for row in calibration_samples
        ) / len(calibration_samples)

        baseline[key] = round(average, 4)

    save_baseline()

    with get_db() as con:

        con.execute("""
        UPDATE calibrations
        SET finished=?, samples=?, status=?
        WHERE id=?
        """, (
            current_time(),
            len(calibration_samples),
            "COMPLETED",
            calibration_id
        ))

    add_alert(
        "INFO",
        "Calibration completed",
        "30-minute motor baseline saved successfully."
    )


def check_calibration_timer():

    """Count calibration time only while the motor is running."""

    global calibration_remaining_seconds
    global calibration_last_update

    if not calibrating:
        return

    now = time.time()

    # Add elapsed time only if the previous sensor state said the
    # motor was running (and outside the 10-second startup protection).
    if calibration_last_update is not None and calibration_motor_active:
        elapsed = now - calibration_last_update

        # If ESP32 data has stopped arriving, do not count the missing
        # time as motor-running calibration time.
        if elapsed <= SENSOR_DATA_TIMEOUT_SECONDS:
            calibration_remaining_seconds = max(
                0, calibration_remaining_seconds - elapsed
            )

    calibration_last_update = now

    if calibration_remaining_seconds <= 0:
        finish_calibration()


# ---------------- FAULT DETECTION ----------------

def detect_fault(deviations):

    global abnormal_since
    global fault_alert_active

    health = calculate_health(deviations)

    valid = [
        x for x in deviations.values()
        if x is not None
    ]

    maximum_deviation = max(valid, default=0)

    abnormal = (
        maximum_deviation >= FAULT_DEVIATION_PERCENT
        or (
            health is not None
            and health <= FAULT_HEALTH_SCORE
        )
    )

    # Normal reading resets the continuous timer
    if not abnormal:

        abnormal_since = None
        fault_alert_active = False

        return False, health

    # First abnormal reading
    if abnormal_since is None:

        abnormal_since = time.time()

    duration = time.time() - abnormal_since

    # Generate fault only after continuous abnormal duration
    if (
        duration >= FAULT_PERSIST_SECONDS
        and not fault_alert_active
    ):

        fault_alert_active = True

        affected = [
            f"{key}: {deviations[key]}%"
            for key in PARAMETERS
            if deviations.get(key) is not None
            and deviations[key] >= FAULT_DEVIATION_PERCENT
        ]

        message = (
            "Abnormal deviation persisted continuously for "
            f"{FAULT_PERSIST_SECONDS} seconds. "
            + ", ".join(affected)
        )

        add_alert(
            "CRITICAL",
            "Motor fault warning",
            message
        )

        with get_db() as con:

            con.execute("""
            INSERT INTO maintenance(timestamp, title, detail)
            VALUES (?, ?, ?)
            """, (
                current_time(),
                "Inspect motor",
                message
            ))

    return fault_alert_active, health


# ---------------- START CALIBRATION API ----------------

@app.route("/api/calibration/start", methods=["POST"])
def start_calibration():

    global calibrating
    global calibration_start
    global calibration_end
    global calibration_id
    global calibration_samples
    global calibration_remaining_seconds
    global calibration_last_update
    global calibration_motor_active
    global abnormal_since
    global fault_alert_active

    with lock:

        if calibrating:

            return jsonify({
                "ok": False,
                "message": "Calibration already running"
            }), 409

        calibration_samples = []

        calibration_start = time.time()
        calibration_end = None  # Active-time countdown is used instead.
        calibration_remaining_seconds = CALIBRATION_SECONDS
        calibration_last_update = calibration_start
        calibration_motor_active = (
            motor_was_running and time.time() >= startup_until
        )

        calibrating = True

        abnormal_since = None
        fault_alert_active = False

        with get_db() as con:

            cursor = con.execute("""
            INSERT INTO calibrations(started, samples, status)
            VALUES (?, ?, ?)
            """, (
                current_time(),
                0,
                "RUNNING"
            ))

            calibration_id = cursor.lastrowid

        add_alert(
            "INFO",
            "Calibration started",
            "Keep the motor healthy and at normal operating load."
        )

    return jsonify({
        "ok": True,
        "message": "30-minute calibration started"
    })


# ---------------- ESP32 SENSOR API ----------------

@app.route("/api/readings", methods=["POST"])
def receive_readings():

    global abnormal_since

    try:

        values = parse_sensor_data(
            request.get_json(silent=True)
        )

    except Exception as e:

        return jsonify({
            "error": str(e)
        }), 400

    with lock:

        timestamp = current_time()

        motor_running = is_motor_running(values)
        startup_ignored = check_startup(values)

        # Advance the active-time clock, then update whether the motor
        # is currently eligible to contribute calibration time.
        check_calibration_timer()
        global calibration_motor_active
        calibration_motor_active = (
            calibrating
            and motor_running
            and not startup_ignored
        )

        # Never save stopped-motor noise or the 10-second startup period.
        # This keeps History/CSV limited to valid live motor-running readings.
        if not motor_running:
            abnormal_since = None
            return jsonify({
                "ok": True,
                "motor_running": False,
                "message": "Motor is OFF - reading not saved"
            })

        if startup_ignored:
            abnormal_since = None
            return jsonify({
                "ok": True,
                "startup_ignored": True,
                "message": "Startup ignore period - reading not saved"
            })

        with get_db() as con:
            cursor = con.execute("""
            INSERT INTO readings(
                timestamp, voltage, current,
                vibration, temperature, rpm
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """, (
                timestamp, values["voltage"], values["current"],
                values["vibration"], values["temperature"], values["rpm"]
            ))
            reading_id = cursor.lastrowid

        # Do not collect baseline while motor is stopped
        if calibrating:

            if not motor_running:

                return jsonify({
                    "ok": True,
                    "message": "Motor stopped - calibration sample skipped"
                })

            calibration_samples.append(values.copy())

            with get_db() as con:

                con.execute("""
                INSERT INTO calibration_readings(
                    calibration_id, timestamp,
                    voltage, current, vibration,
                    temperature, rpm
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    calibration_id,
                    timestamp,
                    values["voltage"],
                    values["current"],
                    values["vibration"],
                    values["temperature"],
                    values["rpm"]
                ))

            return jsonify({
                "ok": True,
                "calibration_sample": True
            })

        # Fault evaluation only after baseline exists
        if baseline:

            dev = calculate_deviation(values)

            fault, health = detect_fault(dev)

            with get_db() as con:

                con.execute("""
                UPDATE readings
                SET fault=?, health=?
                WHERE id=?
                """, (
                    int(fault),
                    health,
                    reading_id
                ))

    return jsonify({
        "ok": True,
        "message": "Sensor readings received"
    })


# ---------------- DASHBOARD STATUS API ----------------

@app.route("/api/status")
def get_status():

    with lock:

        with get_db() as con:

            latest = con.execute("""
            SELECT * FROM readings
            ORDER BY id DESC LIMIT 1
            """).fetchone()

            alerts = [
                dict(x) for x in con.execute("""
                SELECT * FROM alerts
                ORDER BY id DESC LIMIT 30
                """)
            ]

            maintenance = [
                dict(x) for x in con.execute("""
                SELECT * FROM maintenance
                ORDER BY id DESC LIMIT 30
                """)
            ]

            calibration_table = [
                dict(x) for x in con.execute("""
                SELECT * FROM calibration_readings
                WHERE calibration_id=?
                ORDER BY id DESC LIMIT 100
                """, (calibration_id or -1,))
            ]

        connected = bool(
            latest and
            (datetime.now() - datetime.fromisoformat(latest["timestamp"])).total_seconds() < SENSOR_DATA_TIMEOUT_SECONDS
        )

        raw_readings = (
            {key: latest[key] for key in PARAMETERS}
            if latest else {}
        )

        motor_running = bool(
            connected and raw_readings and is_motor_running(raw_readings)
        )

        # Do not show RPM/vibration/current/temperature noise while the motor is OFF.
        # Keep the dashboard blank until both current and RPM indicate a running motor.
        readings = raw_readings if motor_running else {}
        deviations = calculate_deviation(readings) if readings and baseline else {}
        health = calculate_health(deviations) if deviations else None

        maximum = max(
            [x for x in deviations.values() if x is not None],
            default=0
        )

        if not connected:
            state = "ESP32 DISCONNECTED"
            recommendation = "No recent ESP32 data received."
        elif not motor_running:
            state = "MOTOR OFF"
            recommendation = "Motor is OFF. Sensor readings will appear when the motor starts."
        elif not baseline:
            state = "NOT CALIBRATED"
            recommendation = "Complete the 30-minute calibration while the motor is running."
        elif calibrating:
            state = "CALIBRATING"
            recommendation = "Collecting normal motor readings."
        elif fault_alert_active:
            state = "FAULT ALERT"
            recommendation = "Sustained deviation detected. Inspect motor."
        elif maximum >= WARNING_DEVIATION_PERCENT:
            state = "WARNING"
            recommendation = "Deviation is high. Continue monitoring."
        else:
            state = "HEALTHY"
            recommendation = "Motor readings are within configured range."

        remaining = max(0, int(calibration_remaining_seconds))
        elapsed = CALIBRATION_SECONDS - remaining

        return jsonify({
            "connected": connected,
            "motor_running": motor_running,
            "readings": readings,
            "baseline": baseline if motor_running else {},
            "deviations": deviations,
            "health": health,
            "status": state,
            "recommendation": recommendation,
            "calibrating": calibrating,
            "calibration_progress": round(elapsed / CALIBRATION_SECONDS * 100, 1),
            "calibration_remaining": remaining,
            "calibration_samples": len(calibration_samples),
            "calibration_motor_running": calibration_motor_active and connected and motor_running,
            "calibration_table": list(reversed(calibration_table)),
            "alerts": alerts,
            "maintenance": maintenance,
            "fault_active": fault_alert_active
        })


# ---------------- HISTORY API ----------------

@app.route("/api/history")
def history():
    """Show today's live readings only while the motor is currently running."""
    with get_db() as con:
        latest = con.execute("SELECT * FROM readings ORDER BY id DESC LIMIT 1").fetchone()
        motor_running_now = bool(
            latest
            and (datetime.now() - datetime.fromisoformat(latest["timestamp"])).total_seconds() < SENSOR_DATA_TIMEOUT_SECONDS
            and is_motor_running({key: latest[key] for key in PARAMETERS})
        )
        if not motor_running_now:
            return jsonify([])
        today = datetime.now().date().isoformat()
        rows = [dict(x) for x in con.execute("""
            SELECT * FROM readings
            WHERE substr(timestamp, 1, 10)=?
            ORDER BY id ASC
        """, (today,))]
    return jsonify(rows)


@app.route("/api/history/download", methods=["GET"])
def download_history_csv():
    """Download only today's readings, and only while the motor is running."""
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "Timestamp", "Voltage (V)", "Current (A)",
        "Vibration (m/s2)", "Temperature (C)", "RPM",
        "Fault", "Health Score (%)"
    ])

    with get_db() as con:
        latest = con.execute("SELECT * FROM readings ORDER BY id DESC LIMIT 1").fetchone()
        motor_running_now = bool(
            latest
            and (datetime.now() - datetime.fromisoformat(latest["timestamp"])).total_seconds() < SENSOR_DATA_TIMEOUT_SECONDS
            and is_motor_running({key: latest[key] for key in PARAMETERS})
        )
        if motor_running_now:
            today = datetime.now().date().isoformat()
            rows = con.execute("""
                SELECT timestamp, voltage, current, vibration,
                       temperature, rpm, fault, health
                FROM readings
                WHERE substr(timestamp, 1, 10)=?
                ORDER BY id ASC
            """, (today,)).fetchall()
            for row in rows:
                writer.writerow([
                    row["timestamp"], row["voltage"], row["current"],
                    row["vibration"], row["temperature"], row["rpm"],
                    row["fault"], row["health"]
                ])

    csv_data = output.getvalue()
    output.close()
    return app.response_class(
        csv_data,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=motor_live_readings_today.csv"}
    )


# ---------------- DASHBOARD UI ----------------

HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Motor Health Monitoring | Predictive Maintenance</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<style>
:root{
 --bg:#041326;--panel:#071d35;--panel2:#092542;--line:#123e66;
 --text:#eaf4ff;--muted:#91b2d1;--cyan:#13c9f5;--blue:#0878ff;
 --green:#00d6a0;--yellow:#ffbd2e;--red:#ff5268;--purple:#9b55ff;
}
*{box-sizing:border-box}
body{margin:0;background:linear-gradient(135deg,#031020,#061a31 55%,#031326);color:var(--text);font-family:Inter,Segoe UI,Arial,sans-serif}
button{font:inherit;cursor:pointer}
.topbar{height:76px;display:flex;align-items:center;justify-content:space-between;padding:10px 22px;background:#041326;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
.brand{display:flex;align-items:center;gap:14px}.brand-icon{font-size:34px;color:var(--cyan)}
.brand h1{font-size:22px;margin:0}.brand p{font-size:12px;color:var(--muted);margin:4px 0 0}
.top-right{display:flex;align-items:center;gap:24px;font-size:12px;color:var(--muted)}
.connection{color:var(--green);font-weight:700}.connection.offline{color:var(--red)}
.shell{display:grid;grid-template-columns:218px minmax(0,1fr);min-height:calc(100vh - 76px)}
.sidebar{background:#061a30;border-right:1px solid var(--line);padding:18px 12px;display:flex;flex-direction:column;gap:7px}
.navbtn{border:1px solid transparent;background:transparent;color:#c6d9ec;text-align:left;padding:13px 14px;border-radius:9px;font-size:13px}
.navbtn span{display:inline-block;width:25px;color:#80bce9}.navbtn:hover,.navbtn.active{background:linear-gradient(90deg,#0755c8,#073b82);border-color:#1269dc;color:white}
.sidebar-foot{margin-top:auto;border:1px solid var(--line);border-radius:10px;padding:12px;font-size:12px;color:var(--muted);line-height:1.7}
.main{padding:18px 20px 28px;min-width:0}
.page{display:none}.page.active{display:block}
.hero-row{display:grid;grid-template-columns:minmax(260px,1fr) 265px 265px;gap:14px;margin-bottom:14px}
.hero,.card{background:linear-gradient(145deg,#092542,#061a31);border:1px solid var(--line);border-radius:11px;box-shadow:0 8px 24px #0002}
.hero{padding:17px;display:flex;align-items:center;gap:15px}.hero-icon{font-size:32px;color:#65caff}.hero h2{font-size:16px;margin:0 0 6px}.hero p{font-size:12px;color:#91c9ef;margin:0}
.health-mini{padding:13px 16px;display:flex;align-items:center;gap:12px}.heart{font-size:35px;color:var(--green)}.health-mini small{color:var(--muted)}.health-mini strong{display:block;font-size:25px;margin:3px 0}
.progress{height:8px;background:#173b5d;border-radius:20px;overflow:hidden}.progress i{display:block;height:100%;width:0;background:linear-gradient(90deg,#00d69d,#14a9e8);border-radius:20px}
.attention{padding:13px 15px;display:flex;gap:12px;align-items:center}.attention .symbol{font-size:24px;color:var(--yellow)}.attention b{color:var(--yellow);font-size:13px}.attention p{font-size:11px;color:var(--muted);margin:5px 0 0;line-height:1.4}
.metric-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:11px;margin-bottom:13px}
.metric{padding:14px;min-height:116px;position:relative}.metric-head{display:flex;align-items:center;gap:9px;font-size:13px;color:#d9eaff}
.metric-icon{width:39px;height:39px;border-radius:50%;display:grid;place-items:center;font-size:20px;background:#0877d9;color:white}
.metric:nth-child(2) .metric-icon{background:#08a982}.metric:nth-child(3) .metric-icon{background:#6b2bd3}.metric:nth-child(4) .metric-icon{background:#e77824}.metric:nth-child(5) .metric-icon{background:#e93659}
.metric-value{font-size:23px;font-weight:700;margin:9px 0 5px}.metric-sub{font-size:11px;color:var(--muted)}
.pill{display:inline-block;border-radius:20px;padding:3px 9px;font-size:10px;font-weight:700;border:1px solid currentColor}
.pill.good{color:var(--green)}.pill.warn{color:var(--yellow)}.pill.bad{color:var(--red)}.pill.info{color:#54baff}
.content-grid{display:grid;grid-template-columns:minmax(0,2.15fr) minmax(250px,.95fr) minmax(280px,1.1fr);gap:12px;margin-bottom:12px}
.card{padding:14px;min-width:0}.card h3{font-size:14px;margin:0 0 12px}.chart-wrap{height:235px;position:relative}
.gauge-wrap{display:flex;align-items:center;justify-content:center;min-height:205px;position:relative}
.gauge{width:160px;height:160px;border-radius:50%;display:grid;place-items:center;background:conic-gradient(var(--green) 0deg,var(--yellow) 0deg,#153653 0deg);position:relative}
.gauge:before{content:"";position:absolute;inset:13px;border-radius:50%;background:#08213b}
.gauge-inner{position:relative;text-align:center}.gauge-inner strong{display:block;font-size:27px}.gauge-inner small{font-size:11px;color:var(--muted)}
.health-label{text-align:center;color:var(--yellow);font-size:12px;margin-top:4px}
.cal-box{border:1px solid var(--line);border-radius:8px;padding:10px;margin:10px 0;font-size:12px;line-height:1.9;color:#b8d4ed}
.cal-box b{float:right;color:#fff}.primary{background:linear-gradient(90deg,#0868ef,#0753c9);border:0;border-radius:7px;color:#fff;padding:10px 13px;font-size:12px;width:100%}.primary:disabled{opacity:.5;cursor:not-allowed}
.status-box{font-size:12px;color:var(--muted);line-height:1.7}.status-box strong{color:var(--green)}
.bottom-grid{display:grid;grid-template-columns:1.1fr 1fr .8fr;gap:12px;margin-bottom:12px}
.table-wrap{overflow:auto;max-height:310px}table{border-collapse:collapse;width:100%;font-size:11px;white-space:nowrap}th,td{padding:9px 8px;border-bottom:1px solid #123656;text-align:left}th{color:#a9cce9;background:#08213b;position:sticky;top:0}td{color:#d5e8f8}
.alert-item,.maintenance-item{padding:10px;margin:8px 0;border-radius:8px;background:#0a2a49;border-left:4px solid var(--yellow);font-size:12px;line-height:1.5}
.alert-item.CRITICAL,.maintenance-item.CRITICAL{border-color:var(--red)}.alert-item.INFO{border-color:var(--green)}.alert-item small,.maintenance-item small{color:var(--muted)}
.schedule-row{display:grid;grid-template-columns:1.2fr 1fr 1.1fr auto;gap:8px;padding:9px 0;border-bottom:1px solid #123656;font-size:11px;color:#c7def1}
.info-note{font-size:11px;color:var(--muted);line-height:1.6}
.page-title{font-size:19px;margin:3px 0 15px}
@media(max-width:1250px){.hero-row{grid-template-columns:1fr 1fr}.hero{grid-column:1/-1}.content-grid{grid-template-columns:1.5fr 1fr}.content-grid .right-panel{grid-column:1/-1}.bottom-grid{grid-template-columns:1fr 1fr}.bottom-grid .last-panel{grid-column:1/-1}}
@media(max-width:850px){.shell{grid-template-columns:1fr}.sidebar{position:static;height:auto;display:flex;flex-direction:row;overflow:auto;padding:8px}.navbtn{white-space:nowrap}.sidebar-foot{display:none}.main{margin:0;padding:12px}.metric-grid{grid-template-columns:repeat(2,1fr)}.content-grid,.bottom-grid,.hero-row{grid-template-columns:1fr}.hero{grid-column:auto}.content-grid .right-panel,.bottom-grid .last-panel{grid-column:auto}.topbar{height:auto;gap:10px;align-items:flex-start}.top-right{gap:8px;flex-direction:column;align-items:flex-end}}
</style>
</head>
<body>
<header class="topbar">
 <div class="brand"><div class="brand-icon">⚙</div><div><h1>Motor Health Monitoring</h1><p>Predictive Maintenance Dashboard</p></div></div>
 <div class="top-right"><div id="connection" class="connection">● Connecting ESP32...</div><div id="clock">--</div><div id="serverState" class="pill info">SERVER ONLINE</div></div>
</header>
<div class="shell">
<aside class="sidebar">
 <button class="navbtn active" data-page="dashboard"><span>⌂</span>Dashboard</button>
 <button class="navbtn" data-page="live"><span>◉</span>Live Monitoring</button>
 <button class="navbtn" data-page="calibration"><span>⚙</span>Calibration</button>
 <button class="navbtn" data-page="history"><span>▣</span>History</button>
 <button class="navbtn" data-page="maintenance"><span>🔧</span>Maintenance</button>
 <button class="navbtn" data-page="faults"><span>⚠</span>Fault Alerts</button>
 <div class="sidebar-foot"><b>ESP32 Device</b><br><span id="sideConnection">Waiting for data</span><br><small id="lastUpdate">Last update: --</small></div>
</aside>
<main class="main">
<section id="dashboard" class="page active">
 <div class="hero-row">
  <div class="hero"><div class="hero-icon">▤</div><div><h2>Motor 1 – Single-Phase Induction Motor</h2><p>Predictive Maintenance &nbsp; | &nbsp; Real-time monitoring &nbsp; | &nbsp; Baseline analysis</p></div></div>
  <div class="card health-mini"><div class="heart">♥</div><div><small>Motor Health</small><strong id="healthTop">--%</strong><div class="progress" style="width:150px"><i id="healthBarTop"></i></div></div></div>
  <div class="card attention"><div class="symbol">⚠</div><div><b id="attentionTitle">Waiting for readings</b><p id="attentionText">ESP32 sensor data will appear here.</p></div></div>
 </div>
 <div class="metric-grid">
  <div class="card metric"><div class="metric-head"><div class="metric-icon">ϟ</div>Voltage <span id="voltageBadge" class="pill info">--</span></div><div class="metric-value" id="voltage">-- V</div><div class="metric-sub" id="voltageD">Baseline: --</div></div>
  <div class="card metric"><div class="metric-head"><div class="metric-icon">A</div>Current <span id="currentBadge" class="pill info">--</span></div><div class="metric-value" id="current">-- A</div><div class="metric-sub" id="currentD">Baseline: --</div></div>
  <div class="card metric"><div class="metric-head"><div class="metric-icon">∿</div>Vibration <span id="vibrationBadge" class="pill info">--</span></div><div class="metric-value" id="vibration">--</div><div class="metric-sub" id="vibrationD">Baseline: --</div></div>
  <div class="card metric"><div class="metric-head"><div class="metric-icon">◉</div>RPM <span id="rpmBadge" class="pill info">--</span></div><div class="metric-value" id="rpm">-- RPM</div><div class="metric-sub" id="rpmD">Baseline: --</div></div>
  <div class="card metric"><div class="metric-head"><div class="metric-icon">♨</div>Temperature <span id="temperatureBadge" class="pill info">--</span></div><div class="metric-value" id="temperature">-- °C</div><div class="metric-sub" id="temperatureD">Baseline: --</div></div>
 </div>
 <div class="content-grid">
  <div class="card"><h3>Sensor Readings – Last 12 Hours</h3><div class="chart-wrap"><canvas id="trendChart"></canvas></div></div>
  <div class="card"><h3>Overall Machine Health</h3><div class="gauge-wrap"><div class="gauge" id="gauge"><div class="gauge-inner"><strong id="healthGauge">--%</strong><small>Health Score</small></div></div></div><div class="health-label" id="healthLabel">Awaiting baseline</div></div>
  <div class="card right-panel"><h3>Calibration</h3><div class="status-box" id="calState">Not calibrated</div><div class="cal-box">Duration <b>30 minutes active motor time</b><br>Remaining <b id="remaining">--</b><br>Valid samples <b id="samples">0</b><br>Motor state <b id="calMotorState">--</b></div><div class="progress"><i id="progress"></i></div><button class="primary" id="calButton" onclick="startCalibration()">Start New Calibration</button><p class="info-note" style="margin-top:8px">Timer counts only while motor is running (RPM threshold) and pauses when motor stops.</p><hr style="border-color:#123e66;margin:13px 0"><h3>Current Status</h3><div class="status-box"><b id="state">WAITING</b><br><span id="recommendation">Waiting for ESP32 readings.</span></div></div>
 </div>
 <div class="bottom-grid">
  <div class="card"><h3>Live Readings vs Baseline</h3><div class="table-wrap"><table><thead><tr><th>Parameter</th><th>Baseline</th><th>Live</th><th>Deviation</th><th>Status</th></tr></thead><tbody id="comparison"></tbody></table></div></div>
  <div class="card"><h3>Calibration Data (Latest Samples)</h3><div class="table-wrap"><table><thead><tr><th>Time</th><th>Voltage</th><th>Current</th><th>Vibration</th><th>Temp</th><th>RPM</th></tr></thead><tbody id="calTable"></tbody></table></div></div>
  <div class="card last-panel"><h3>Fault Alerts</h3><div id="alertPreview">No alerts yet.</div></div>
 </div>
 <div class="bottom-grid">
  <div class="card"><h3>Detection Configuration</h3><p class="info-note">Warning deviation: 20%<br>Fault deviation: 40%<br>Fault persistence: 30 seconds<br>Motor-running threshold: 100 RPM<br>Startup protection: 10 seconds</p></div>
  <div class="card"><h3>Detection Method</h3><p class="info-note"><b>Baseline deviation + persistence logic</b><br>The system compares live sensor values with the automatically collected calibration baseline. Sustained abnormal deviation generates a fault alert. This version does not run an Isolation Forest or other ML model.</p></div>
  <div class="card last-panel"><h3>Maintenance Recommendation</h3><div id="maintenancePreview">No recommendations yet.</div></div>
 </div>
</section>
<section id="live" class="page"><h2 class="page-title">Live Monitoring</h2><div class="card"><h3>Live Sensor Comparison</h3><div class="table-wrap"><table><thead><tr><th>Sensor</th><th>Live Reading</th><th>Baseline</th><th>Deviation</th><th>Status</th></tr></thead><tbody id="liveTable"></tbody></table></div></div></section>
<section id="calibration" class="page"><h2 class="page-title">Calibration</h2><div class="card"><h3>30-Minute Baseline Calibration</h3><p id="calPageState" class="info-note">Not calibrated</p><div class="progress"><i id="progress2"></i></div><p class="info-note">Remaining active motor time: <b id="remaining2">--</b> · Samples: <b id="samples2">0</b></p><button class="primary" id="calButton2" onclick="startCalibration()">Start Calibration</button><p class="info-note" style="margin-top:10px">Keep the motor running at normal operating load. Calibration time pauses while RPM is below 100.</p></div><div class="card"><h3>Collected Calibration Samples</h3><div class="table-wrap"><table><thead><tr><th>Time</th><th>Voltage</th><th>Current</th><th>Vibration</th><th>Temperature</th><th>RPM</th></tr></thead><tbody id="calTable2"></tbody></table></div></div></section>
<section id="history" class="page"><h2 class="page-title">Sensor History</h2><div class="card" style="margin-bottom:12px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap"><div><b>Download today’s live motor readings</b><p class="info-note" style="margin:5px 0 0">CSV includes only today’s valid readings while the motor is running. If the motor is OFF, the CSV contains only the column headings and no data rows.</p></div><a class="primary" href="/api/history/download" style="display:inline-block;width:auto;text-decoration:none;text-align:center">⬇ Download CSV</a></div><div class="card"><div class="table-wrap"><table><thead><tr><th>Timestamp</th><th>Voltage</th><th>Current</th><th>Vibration</th><th>Temperature</th><th>RPM</th><th>Fault</th><th>Health</th></tr></thead><tbody id="historyTable"></tbody></table></div></div></section>
<section id="maintenance" class="page"><h2 class="page-title">Maintenance Recommendations</h2><div class="card"><div id="maintenanceList">No recommendations yet.</div></div></section>
<section id="faults" class="page"><h2 class="page-title">Fault Alerts</h2><div class="card"><div id="alertList">No alerts yet.</div></div></section>
</main></div>
<script>
const keys=["voltage","current","vibration","temperature","rpm"];
const units={voltage:"V",current:"A",vibration:"m/s²",temperature:"°C",rpm:"RPM"};
let chart=null;
const fmt=(v,n=2)=>v===null||v===undefined||!Number.isFinite(Number(v))?"--":Number(v).toFixed(n);
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function badgeFor(dev){if(dev==null)return ["No baseline","info"];if(dev>=40)return ["Critical","bad"];if(dev>=20)return ["High","warn"];return ["Normal","good"];}
function statusRows(d){const r=d.readings||{},b=d.baseline||{},v=d.deviations||{};return keys.map(k=>{const [s,c]=badgeFor(v[k]);return `<tr><td>${k[0].toUpperCase()+k.slice(1)}</td><td>${fmt(b[k])} ${units[k]}</td><td>${fmt(r[k])} ${units[k]}</td><td>${v[k]==null?"--":fmt(v[k])+"%"}</td><td><span class="pill ${c}">${s}</span></td></tr>`}).join("");}
function timeLeft(sec){sec=Math.max(0,Number(sec)||0);return `${Math.floor(sec/60)}m ${Math.floor(sec%60)}s`;}
function render(d){
 const r=d.readings||{},b=d.baseline||{},v=d.deviations||{};
 const connected=!!d.connected;
 const motorOn=!!d.motor_running;
 document.getElementById("connection").textContent=connected?"● ESP32 Connected":"● ESP32 Disconnected";
 document.getElementById("connection").classList.toggle("offline",!connected);
 document.getElementById("sideConnection").textContent=connected?"Connected":"Disconnected";
 document.getElementById("lastUpdate").textContent="Last update: "+new Date().toLocaleTimeString();
 document.getElementById("serverState").textContent="SERVER ONLINE";
 keys.forEach(k=>{
  document.getElementById(k).innerHTML=motorOn?(fmt(r[k])+" <small>"+units[k]+"</small>"):"-- <small>"+units[k]+"</small>";
  const [label,cls]=motorOn?badgeFor(v[k]):["Motor OFF","info"];const badge=document.getElementById(k+"Badge");badge.textContent=label;badge.className="pill "+cls;
  document.getElementById(k+"D").textContent=motorOn?(v[k]==null?"Baseline: not available":`Baseline ${fmt(b[k])} ${units[k]} · ${fmt(v[k])}% deviation`):"Waiting for motor ON";
 });
 const h=d.health;const hv=h==null?0:Math.max(0,Math.min(100,Number(h)));
 ["healthTop","healthGauge"].forEach(id=>document.getElementById(id).textContent=!motorOn?"--%":(h==null?"--%":fmt(h,1)+"%"));
 document.getElementById("healthBarTop").style.width=hv+"%";
 document.getElementById("gauge").style.background=`conic-gradient(${hv>70?"#00d6a0":hv>40?"#ffbd2e":"#ff5268"} ${hv*3.6}deg,#153653 0deg)`;
 document.getElementById("healthLabel").textContent=!motorOn?"Motor OFF":(h==null?"Awaiting baseline":hv>70?"Good":hv>40?"Fair":"Critical");
 document.getElementById("state").textContent=d.status||"WAITING";
 document.getElementById("recommendation").textContent=d.recommendation||"";
 const attention=!connected?"ESP32 disconnected":(!motorOn?"Motor is OFF":(d.fault_active?"Sustained abnormal readings":(d.status==="WARNING"?"Attention required":"System monitoring")));
 document.getElementById("attentionTitle").textContent=attention;
 document.getElementById("attentionText").textContent=d.recommendation||"Continue monitoring sensor values.";
 const rem=timeLeft(d.calibration_remaining||0);
 document.getElementById("remaining").textContent=rem;document.getElementById("remaining2").textContent=rem;
 document.getElementById("samples").textContent=d.calibration_samples??0;document.getElementById("samples2").textContent=d.calibration_samples??0;
 document.getElementById("progress").style.width=(d.calibration_progress||0)+"%";document.getElementById("progress2").style.width=(d.calibration_progress||0)+"%";
 const cs=d.calibrating?"CALIBRATION IN PROGRESS":(Object.keys(b).length?"Calibration completed / baseline loaded":"Not calibrated");
 document.getElementById("calState").textContent=cs;document.getElementById("calPageState").textContent=cs;
 document.getElementById("calMotorState").textContent=d.calibrating?(d.calibration_motor_running?"Running – timer counting":"Stopped/startup – timer paused"):"Not running";
 document.getElementById("calButton").disabled=!!d.calibrating;document.getElementById("calButton2").disabled=!!d.calibrating;
 document.getElementById("comparison").innerHTML=statusRows(d);document.getElementById("liveTable").innerHTML=statusRows(d);
 const cal=(d.calibration_table||[]).slice().reverse().map(x=>`<tr><td>${esc((x.timestamp||"").slice(11,19))}</td><td>${fmt(x.voltage)}</td><td>${fmt(x.current)}</td><td>${fmt(x.vibration)}</td><td>${fmt(x.temperature)}</td><td>${fmt(x.rpm,0)}</td></tr>`).join("");
 document.getElementById("calTable").innerHTML=cal;document.getElementById("calTable2").innerHTML=cal;
 const alerts=d.alerts||[];const alertHtml=alerts.length?alerts.map(a=>`<div class="alert-item ${esc(a.level)}"><b>${esc(a.level)} · ${esc(a.title)}</b><br>${esc(a.message)}<br><small>${esc(a.timestamp)}</small></div>`).join(""):"No alerts yet.";
 document.getElementById("alertList").innerHTML=alertHtml;document.getElementById("alertPreview").innerHTML=alerts.slice(0,3).map(a=>`<div class="alert-item ${esc(a.level)}"><b>${esc(a.title)}</b><br>${esc(a.message)}</div>`).join("")||"No alerts yet.";
 const ms=d.maintenance||[];const mh=ms.length?ms.map(m=>`<div class="maintenance-item"><b>${esc(m.title)}</b><br>${esc(m.detail)}<br><small>${esc(m.timestamp)}</small></div>`).join(""):"No recommendations yet.";
 document.getElementById("maintenanceList").innerHTML=mh;document.getElementById("maintenancePreview").innerHTML=ms.slice(0,2).map(m=>`<div class="maintenance-item"><b>${esc(m.title)}</b><br>${esc(m.detail)}</div>`).join("")||"No recommendations yet.";
}
async function refreshDashboard(){try{const res=await fetch("/api/status",{cache:"no-store"});if(!res.ok)throw Error("Status API "+res.status);render(await res.json());}catch(e){document.getElementById("connection").textContent="● Server disconnected";document.getElementById("connection").classList.add("offline");}}
async function loadHistory(){try{const res=await fetch("/api/history",{cache:"no-store"});const rows=await res.json();document.getElementById("historyTable").innerHTML=rows.map(x=>`<tr><td>${esc(x.timestamp)}</td><td>${fmt(x.voltage)}</td><td>${fmt(x.current)}</td><td>${fmt(x.vibration)}</td><td>${fmt(x.temperature)}</td><td>${fmt(x.rpm,0)}</td><td>${x.fault?"Fault":"Stored"}</td><td>${fmt(x.health,1)}</td></tr>`).join("");}catch(e){document.getElementById("historyTable").innerHTML="<tr><td colspan='8'>Unable to load history.</td></tr>";}}
async function updateChart(){if(!chart)return;try{const statusRes=await fetch("/api/status",{cache:"no-store"});const statusData=await statusRes.json();if(!statusData.motor_running){chart.data.labels=[];chart.data.datasets.forEach(ds=>ds.data=[]);chart.update("none");return;}const res=await fetch("/api/history?hours=12");const rows=await res.json();chart.data.labels=rows.map(x=>(x.timestamp||"").slice(11,16));chart.data.datasets[0].data=rows.map(x=>x.voltage);chart.data.datasets[1].data=rows.map(x=>x.current);chart.data.datasets[2].data=rows.map(x=>x.vibration);chart.data.datasets[3].data=rows.map(x=>x.temperature);chart.data.datasets[4].data=rows.map(x=>x.rpm);chart.update("none");}catch(e){}}
async function startCalibration(){if(!confirm("Start 30-minute calibration? Run the motor at normal operating load."))return;try{const res=await fetch("/api/calibration/start",{method:"POST"});const data=await res.json();if(!res.ok){alert(data.message||"Calibration could not start");return;}alert(data.message||"Calibration started");refreshDashboard();}catch(e){alert("Could not contact Flask server.");}}
document.querySelectorAll(".navbtn").forEach(btn=>btn.addEventListener("click",()=>{document.querySelectorAll(".navbtn").forEach(x=>x.classList.toggle("active",x===btn));document.querySelectorAll(".page").forEach(p=>p.classList.toggle("active",p.id===btn.dataset.page));if(btn.dataset.page==="history")loadHistory();}));
function initChart(){if(typeof Chart==="undefined")return;const canvas=document.getElementById("trendChart");if(!canvas)return;try{chart=new Chart(canvas,{type:"line",data:{labels:[],datasets:[{label:"Voltage (V)",data:[],borderColor:"#168cff",backgroundColor:"#168cff22",tension:.3,pointRadius:0,yAxisID:"y"},{label:"Current (A)",data:[],borderColor:"#00d6a0",tension:.3,pointRadius:0,yAxisID:"y1"},{label:"Vibration (m/s²)",data:[],borderColor:"#a855f7",tension:.3,pointRadius:0,yAxisID:"y1"},{label:"Temperature (°C)",data:[],borderColor:"#ffbd2e",tension:.3,pointRadius:0,yAxisID:"y1"},{label:"RPM",data:[],borderColor:"#ff5268",tension:.3,pointRadius:0,yAxisID:"y2"}]},options:{responsive:true,maintainAspectRatio:false,interaction:{mode:"index",intersect:false},plugins:{legend:{labels:{color:"#c5def4",boxWidth:10,font:{size:10}}}},scales:{x:{ticks:{color:"#91b2d1",maxTicksLimit:10},grid:{color:"#153653"}},y:{position:"left",ticks:{color:"#91b2d1"},grid:{color:"#153653"}},y1:{position:"right",ticks:{color:"#91b2d1"},grid:{drawOnChartArea:false}},y2:{display:false,position:"right",min:0}}}});}catch(e){console.error("Chart init failed",e);}}
document.getElementById("clock").textContent=new Date().toLocaleString();
setInterval(()=>document.getElementById("clock").textContent=new Date().toLocaleString(),1000);
window.addEventListener("load",()=>{initChart();refreshDashboard();updateChart();setInterval(refreshDashboard,2000);setInterval(updateChart,10000);});
</script>
</body>
</html>
"""


@app.route("/")
def home():
    return render_template_string(HTML)


# ---------------- RUN SERVER ----------------

if __name__ == "__main__":

    print("Motor Dashboard Started")
    print("Open: http://127.0.0.1:5000")

    app.run(
        host="0.0.0.0",
        port=5000,
        debug=False
    )
