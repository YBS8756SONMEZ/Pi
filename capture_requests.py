"""
Hand-off between the receiver (HTTP) and the capture loop (owns the cameras).

"""
import json
import os
import time
import uuid

BASE = os.path.dirname(os.path.abspath(__file__))
KEEP_HISTORY = 30


def request_dir(cfg):
    d = os.path.expanduser(cfg.get("request_dir") or os.path.join(BASE, "requests"))
    os.makedirs(d, exist_ok=True)
    return d


def status_path(cfg):
    return os.path.expanduser(cfg.get("status_file") or os.path.join(BASE, "capture_status.json"))


def _atomic_write(path, obj):
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def pending(cfg):
    """Request dicts waiting for the capture loop, oldest first."""
    d = request_dir(cfg)
    out = []
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name)) as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: r.get("requested_at_ts", 0))


def create(cfg, note=None):
    """Called by the receiver. Several requests made before the loop gets to them are merged
    into one capture: the caller gets the id of the one already waiting."""
    waiting = pending(cfg)
    if waiting:
        return waiting[0], True
    req = {"id": uuid.uuid4().hex[:12], "requested_at_ts": time.time(),
           "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "note": (str(note)[:200] if note else None)}
    _atomic_write(os.path.join(request_dir(cfg), req["id"] + ".json"), req)
    return req, False


def claim(cfg):
    """Called by the capture loop when a capture starts. Removes the waiting request files (this
    capture satisfies them) and returns their ids. Requests that arrive during the capture stay."""
    d = request_dir(cfg)
    ids = []
    for r in pending(cfg):
        try:
            os.remove(os.path.join(d, r["id"] + ".json"))
            ids.append(r["id"])
        except OSError:
            pass
    return ids


def read_status(cfg):
    try:
        with open(status_path(cfg)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_status(cfg, **changes):
    st = read_status(cfg)
    reqs = st.pop("requests", {})
    reqs.update(changes.pop("requests", {}))
    st.update(changes)
    # keep only the newest results
    newest = sorted(reqs.items(), key=lambda kv: kv[1].get("updated_ts", 0))[-KEEP_HISTORY:]
    st["requests"] = dict(newest)
    st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _atomic_write(status_path(cfg), st)


def set_request_state(cfg, ids, state, **info):
    st = read_status(cfg)
    reqs = st.get("requests", {})
    for i in ids:
        reqs[i] = {"state": state, "updated_ts": time.time(), **info}
    write_status(cfg, requests=reqs)


def lookup(cfg, request_id):
    """State of one request: queued, running, done, failed, or unknown."""
    for r in pending(cfg):
        if r["id"] == request_id:
            return {"state": "queued"}
    info = read_status(cfg).get("requests", {}).get(request_id)
    if info:
        return {k: v for k, v in info.items() if k != "updated_ts"}
    return {"state": "unknown"}
