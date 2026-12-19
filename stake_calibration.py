"""
Moisture calibration for the stakes, done on the Pi before readings go to the dashboard.
"""
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CAL_FILE = os.path.join(HERE, "stake_calibration.json")
LATEST_FILE = os.path.join(HERE, "stake_latest.json")
KEEP = 30


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def load_calibration():
    return _load(CAL_FILE, {})


def save_calibration(cal):
    _save(CAL_FILE, cal)


def percent(capacitance_pf, entry):
    """Moisture percent from a capacitance, or None if the calibration is unusable."""
    try:
        dry, wet = float(entry["dry_pf"]), float(entry["wet_pf"])
    except (KeyError, TypeError, ValueError):
        return None
    if capacitance_pf is None or abs(wet - dry) < 1e-6:
        return None
    pct = 100.0 * (float(capacitance_pf) - dry) / (wet - dry)
    return round(max(0.0, min(100.0, pct)), 1)


def apply(data):
    """Fill in soil_moisture_pct on a telemetry dict, in place, when the stake has a calibration.
    Returns True if a percentage was added. Does nothing if the stake already sent a percentage."""
    pf = data.get("capacitance_pf")
    if pf is None or data.get("soil_moisture_pct") is not None:
        return False
    cal = load_calibration()
    entry = cal.get(data.get("stake_id")) or cal.get("default")
    pct = percent(pf, entry) if entry else None
    if pct is None:
        return False
    data["soil_moisture_pct"] = pct
    data["moisture_calibrated"] = True
    return True


def remember(data):
    """Keep the last few capacitance readings per stake, for taking calibration points."""
    pf = data.get("capacitance_pf")
    sid = data.get("stake_id")
    if pf is None or not sid:
        return
    latest = _load(LATEST_FILE, {})
    rows = latest.get(sid, [])
    rows.append({"t": time.time(), "pf": float(pf)})
    latest[sid] = rows[-KEEP:]
    _save(LATEST_FILE, latest)


def recent_average(stake_id, seconds=20, minimum=3):
    """Median capacitance of the stake's readings in the last `seconds`. Returns (value, count)."""
    rows = _load(LATEST_FILE, {}).get(stake_id, [])
    now = time.time()
    vals = sorted(r["pf"] for r in rows if now - r["t"] <= seconds)
    if len(vals) < minimum:
        return None, len(vals)
    return vals[len(vals) // 2], len(vals)
