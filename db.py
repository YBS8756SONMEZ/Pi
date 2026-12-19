"""Shared SQLite spool helpers. Data stays here until the dashboard acknowledges it."""
import json
import os
import sqlite3
import time


def load_config(path=None):
    path = path or os.environ.get(
        "GARDEN_CONFIG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    )
    with open(path) as f:
        return json.load(f)


# Optical filters on the NIR camera's filter wheel. The centers (810 nm NIR, 740 nm red edge) come from the
# wheel firmware; widths are unknown (None) and exposures are PLACEHOLDERS: replace them (in config "filters") with the real filter specs.
DEFAULT_FILTERS = {
    "nir":      {"center_nm": 810, "width_nm": None, "exposure_us": 20000, "gain_db": 0.0},
    "red_edge": {"center_nm": 740, "width_nm": None, "exposure_us": 60000, "gain_db": 0.0},
}


def get_filters(cfg):
    """Filter specs from config, falling back to the placeholders above."""
    return cfg.get("filters", DEFAULT_FILTERS)


def connect(db_path):
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS queue (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               kind TEXT NOT NULL,
               key TEXT NOT NULL UNIQUE,
               payload TEXT NOT NULL,
               created REAL NOT NULL,
               sent INTEGER NOT NULL DEFAULT 0,
               attempts INTEGER NOT NULL DEFAULT 0
           )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS stake_seen (
               stake_id TEXT PRIMARY KEY,
               zone_id TEXT,
               last_seen REAL,
               last_seq INTEGER,
               rssi INTEGER
           )"""
    )
    conn.commit()
    return conn


def enqueue(conn, kind, key, payload):
    """Insert an item. Returns True if new, False if it was a duplicate."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO queue(kind, key, payload, created) VALUES (?,?,?,?)",
        (kind, key, json.dumps(payload), time.time()),
    )
    conn.commit()
    return cur.rowcount == 1


def pending(conn, limit=50):
    rows = conn.execute(
        "SELECT key, kind, payload FROM queue WHERE sent=0 ORDER BY id LIMIT ?", (limit,)
    ).fetchall()
    return [{"key": k, "kind": kind, "data": json.loads(p)} for k, kind, p in rows]


def bump_attempts(conn, keys):
    conn.executemany("UPDATE queue SET attempts=attempts+1 WHERE key=?", [(k,) for k in keys])
    conn.commit()


def mark_sent(conn, keys):
    conn.executemany("UPDATE queue SET sent=1 WHERE key=?", [(k,) for k in keys])
    conn.commit()


def mark_dead(conn, keys):
    """Readings the dashboard refuses for good (invalid data): stop resending them so they cannot block the queue."""
    conn.executemany("UPDATE queue SET sent=2 WHERE key=?", [(k,) for k in keys])
    conn.commit()


def touch_stake(conn, stake_id, zone_id, seq, rssi):
    conn.execute(
        """INSERT INTO stake_seen(stake_id, zone_id, last_seen, last_seq, rssi)
           VALUES (?,?,?,?,?)
           ON CONFLICT(stake_id) DO UPDATE SET
               zone_id=excluded.zone_id, last_seen=excluded.last_seen,
               last_seq=excluded.last_seq, rssi=excluded.rssi""",
        (stake_id, zone_id, time.time(), seq, rssi),
    )
    conn.commit()
