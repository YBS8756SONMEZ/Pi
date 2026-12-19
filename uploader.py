"""Forwards queued stake telemetry and finished capture folders to the dashboard.
   Everything retries with exponential backoff, and nothing is deleted locally.
"""
import hashlib
import json
import logging
import os
import time

import requests

import db

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("uploader")

cfg = db.load_config()
HEADERS = {"X-API-Key": cfg["api_key"]}
BASE = cfg["dashboard_url"].rstrip("/")
TIMEOUT = cfg.get("http_timeout_s", 30)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def upload_telemetry(conn):
    """Returns True if the queue is drained or empty, False on a failure."""
    while True:
        items = db.pending(conn, limit=cfg.get("telemetry_batch", 50))
        if not items:
            return True
        keys = [i["key"] for i in items]
        try:
            r = requests.post(f"{BASE}/api/telemetry", json={"schema": 1, "items": items},
                              headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            body = r.json()
            accepted = set(body.get("accepted", []))
            rejected = body.get("rejected") or []
        except Exception as e:
            log.warning("telemetry upload failed: %s", e)
            db.bump_attempts(conn, keys)
            return False
        dead = [x["key"] for x in rejected if isinstance(x, dict) and x.get("key") in keys]
        if dead:                                   # invalid for good (e.g. no moisture percentage yet): do not retry forever
            reasons = sorted({str(x.get("reason")) for x in rejected if isinstance(x, dict)})
            log.warning("dashboard rejected %d reading(s), dropping them: %s", len(dead), "; ".join(reasons))
            db.mark_dead(conn, dead)
        if not accepted and dead:
            continue                               # the rest of the queue can go now
        if not accepted:
            log.warning("dashboard accepted none of %d items", len(keys))
            db.bump_attempts(conn, keys)
            return False
        db.mark_sent(conn, list(accepted))
        log.info("telemetry: %d/%d accepted", len(accepted), len(keys))
        if len(accepted) + len(dead) < len(keys):
            return False


def find_ready_captures():
    root = cfg["captures_dir"]
    if not os.path.isdir(root):
        return []
    out = []
    for name in sorted(os.listdir(root)):
        folder = os.path.join(root, name)
        if (os.path.isdir(folder)
                and os.path.exists(os.path.join(folder, "READY"))
                and not os.path.exists(os.path.join(folder, "UPLOADED"))):
            out.append(folder)
    return out


def capture_zone_id(folder):
    """zone_id recorded in the capture's metadata.json, else the one in config.json."""
    try:
        with open(os.path.join(folder, "metadata.json")) as f:
            zone = json.load(f).get("zone_id")
        if zone:
            return zone
    except Exception:
        pass
    return cfg.get("zone_id", "z1")


def upload_capture(folder):
    capture_id = os.path.basename(folder)
    names = sorted(n for n in os.listdir(folder) if n not in ("READY", "UPLOADED"))
    manifest = {n: sha256_file(os.path.join(folder, n)) for n in names}
    handles = []
    try:
        files = []
        for n in names:
            fh = open(os.path.join(folder, n), "rb")
            handles.append(fh)
            files.append(("files", (n, fh, "application/octet-stream")))
        r = requests.post(
            f"{BASE}/api/captures",
            data={"capture_id": capture_id, "zone_id": capture_zone_id(folder),
                  "manifest": json.dumps(manifest)},
            files=files, headers=HEADERS, timeout=max(TIMEOUT, 120),
        )
        r.raise_for_status()
        echoed = r.json().get("sha256", {})
    except Exception as e:
        log.warning("capture %s upload failed: %s", capture_id, e)
        return False
    finally:
        for fh in handles:
            fh.close()

    if echoed != manifest:
        log.error("capture %s checksum mismatch, will retry", capture_id)
        return False
    with open(os.path.join(folder, "UPLOADED"), "w") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    log.info("capture %s uploaded (%d files)", capture_id, len(names))
    return True


def main():
    conn = db.connect(cfg["db_path"])
    delay = cfg.get("poll_interval_s", 5)
    backoff = delay
    while True:
        ok = upload_telemetry(conn)
        for folder in find_ready_captures():
            if not upload_capture(folder):
                ok = False
                break
        if ok:
            backoff = delay
        else:
            backoff = min(backoff * 2, 60)
        time.sleep(backoff)


if __name__ == "__main__":
    main()
