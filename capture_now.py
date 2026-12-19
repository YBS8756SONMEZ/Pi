"""
Instant capture
"""
import sys
import time

import capture_requests as reqs
import db


def main(args):
    cfg = db.load_config()
    req, merged = reqs.create(cfg, "manual (capture_now.py)")
    print(f"Request {req['id']} queued" + (" (merged with one already waiting)" if merged else ""))
    if "--nowait" in args:
        return 0
    last = None
    deadline = time.time() + 300
    while time.time() < deadline:
        info = reqs.lookup(cfg, req["id"]) or {}
        state = info.get("state", "unknown")
        if state != last:
            print("state:", state)
            last = state
        if state == "done":
            print("capture:", info.get("capture_id"))
            return 0
        if state == "failed":
            print("failed:", info.get("error"))
            return 1
        time.sleep(1)
    print("Timed out waiting. Is  python3 capture.py  running?")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
