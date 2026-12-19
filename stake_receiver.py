"""
Receives telemetry POSTs from the ESP32 stakes and queues them in SQLite.
"""
import time

from flask import Flask, jsonify, request

import capture_requests
import db
import stake_calibration

cfg = db.load_config()
app = Flask(__name__)

REQUIRED = ("schema", "stake_id", "boot", "seq", "soil_moisture_raw")


def authorized():
    return request.headers.get("X-API-Key") == cfg["api_key"]


@app.post("/stake/telemetry")
def telemetry():
    if not authorized():
        return jsonify(ok=False, error="bad api key"), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="body must be JSON object"), 400
    missing = [k for k in REQUIRED if k not in data]
    if missing:
        return jsonify(ok=False, error=f"missing fields: {missing}"), 400
    if data["schema"] != 1:
        return jsonify(ok=False, error="unsupported schema"), 400

    data["pi_rx_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        stake_calibration.remember(data)            # recent readings, for taking calibration points
        stake_calibration.apply(data)               # fills soil_moisture_pct from capacitance_pf if calibrated
    except Exception as e:
        print(f"[warn] stake calibration skipped: {e}")
    key = f"{data['stake_id']}:{data['boot']}:{data['seq']}"

    conn = db.connect(cfg["db_path"])
    try:
        is_new = db.enqueue(conn, "telemetry", key, data)
        db.touch_stake(conn, data["stake_id"], data.get("zone_id"), data["seq"], data.get("rssi"))
    finally:
        conn.close()
    return jsonify(ok=True, duplicate=not is_new)


@app.get("/stake/status")
def status():
    """Last-seen per stake. A stake is 'offline' if last_seen is older than ~3 sample intervals."""
    conn = db.connect(cfg["db_path"])
    try:
        rows = conn.execute("SELECT stake_id, zone_id, last_seen, last_seq, rssi FROM stake_seen").fetchall()
    finally:
        conn.close()
    now = time.time()
    offline_after = cfg.get("stake_offline_after_s", 120)
    out = [
        {
            "stake_id": s, "zone_id": z, "last_seq": seq, "rssi": rssi,
            "seconds_since_seen": round(now - seen, 1),
            "online": (now - seen) < offline_after,
        }
        for s, z, seen, seq, rssi in rows
    ]
    return jsonify(stakes=out)


@app.post("/capture/request")
def capture_request():
    """Ask the capture loop for a picture now. The dashboard calls this; the capture loop picks it up
    within about a second (or right after the capture that is running), and the pictures go out through
    the normal uploader. Requests made while one is already waiting are merged into it."""
    if not authorized():
        return jsonify(ok=False, error="bad api key"), 401
    data = request.get_json(silent=True)
    note = data.get("note") if isinstance(data, dict) else None
    req, merged = capture_requests.create(cfg, note)
    return jsonify(ok=True, request_id=req["id"], merged=merged), 202


@app.get("/capture/status")
def capture_status():
    """Loop state, and (with ?request_id=...) the state of one request:
    queued, running, done (with capture_id), failed (with error) or unknown."""
    if not authorized():
        return jsonify(ok=False, error="bad api key"), 401
    st = capture_requests.read_status(cfg)
    out = {"ok": True, "loop_state": st.get("state", "unknown"), "updated_at": st.get("updated_at"),
           "next_scheduled_at": st.get("next_scheduled_at"), "last_capture_id": st.get("last_capture_id"),
           "last_error": st.get("last_error")}
    rid = request.args.get("request_id")
    if rid:
        out["request"] = capture_requests.lookup(cfg, rid)
    return jsonify(out)


@app.get("/health")
def health():
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=cfg.get("receiver_port", 8000), threaded=True)
