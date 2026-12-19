"""Filter wheel over USB serial, for the team's TMC2209 / XIAO ESP32-S3 serial sketch.

The Pi sends text commands over the USB cable and the board answers. No Pi GPIO wires are used
(D0/D1/D3 on the board are STEP/DIR/EN to the motor driver).
IMPORTANT: this board RESETS every time a program opens its USB port, and a reset erases its zero.
So this program does not rely on the board's memory. It remembers which filter is in front of the lens
(wheel_tmc_state.json), and before every move it sends ZERO at the current spot, then F or B:
   home filter -> other filter : F        other filter -> home filter : B
If the wheel is ever moved by hand (or powered off mid-move) tell the program where it is:
   python3 wheel_tmc.py zero nir        (or:  zero red_edge)
"""
import glob
import json
import os
import re
import sys
import time

import db

OTHER = {"nir": "red_edge", "red_edge": "nir"}
BIG_STEPS = 155            # what one F or B does (35 degrees, cut off by the sketch's limit)
SMALL_STEPS = 4            # what one R or L does (1 degree = 4.4 steps, rounded by the sketch)
MOVE_TIMEOUT_S = 15
_ser = None


def _cfg():
    c = {"port": "auto", "baud": 115200, "home_filter": "nir", "other_degrees": 90, "other_direction": "F"}
    c.update(db.load_config().get("filter_wheel") or {})
    return c


def _target_steps(name, cfg):
    home = cfg.get("home_filter", "nir")
    return 0 if name == home else int(cfg["other_steps"])


def _open(cfg):
    global _ser
    if _ser is not None and _ser.is_open:
        return _ser
    import serial
    port = cfg.get("port")
    if not port or port == "auto":
        found = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
        if not found:
            raise RuntimeError("no wheel board found on USB (/dev/ttyACM*): check the USB cable (data, not charge-only)")
        port = found[0]
    ser = serial.Serial()
    ser.port, ser.baudrate, ser.timeout = port, int(cfg.get("baud", 115200)), 0.3
    ser.dtr = False                      # opening must not reset the board and lose its position
    ser.rts = False
    ser.open()
    time.sleep(0.2)
    _ser = ser
    return ser


def close():
    global _ser
    if _ser is not None:
        try:
            _ser.close()
        except Exception:
            pass
    _ser = None


def _send(ser, text, expect, timeout_s):
    """Send one command line; return (reply lines, True if a line containing `expect` arrived)."""
    ser.reset_input_buffer()
    ser.write((text + "\n").encode())
    deadline, lines = time.time() + timeout_s, []
    while time.time() < deadline:
        line = ser.readline().decode("utf-8", "replace").strip()
        if not line:
            continue
        lines.append(line)
        if expect and expect in line:
            return lines, True
    return lines, False


STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wheel_tmc_state.json")


def _load_state():
    try:
        with open(STATE_FILE) as f:
            v = json.load(f).get("filter")
        return v if v in OTHER else None
    except (OSError, ValueError):
        return None


def _save_state(name):
    with open(STATE_FILE, "w") as f:
        json.dump({"filter": name, "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}, f)


NOT_ZEROED = "not zeroed"


def read_position(ser):
    """Steps from the board's zero (the sketch's POS command). Returns an int, NOT_ZEROED when the
    board has no zero yet, or None when it did not answer."""
    ser.reset_input_buffer()
    ser.write(b"POS\n")
    deadline = time.time() + 3
    while time.time() < deadline:
        line = ser.readline().decode("utf-8", "replace").strip()
        if "not calibrated" in line:
            return NOT_ZEROED
        m = re.search(r"Position:\s*(-?\d+)", line)
        if m:
            return int(m.group(1))
    return None


def _position_problem(pos):
    if pos == NOT_ZEROED:
        return ("the wheel board has no zero (it was just powered on or sent OFF): put the wheel at the home filter "
                "(810 nm) by hand and run  python3 wheel_tmc.py zero")
    if pos is None:
        return "wheel board did not answer POS (is the right sketch running? is another program, such as the serial monitor, using the port?)"
    return None


def _zero_here(ser):
    lines, ok = _send(ser, "ZERO", "zeroed", 3)
    return ok


def plan_move(degrees, forward):
    """The commands for a move of `degrees`: [(command, steps it moves), ...]. Each command starts from
    a fresh ZERO, so the sketch's +-155 step limit is never reached."""
    total = int(round(float(degrees) * 1600.0 / 360.0))
    big, rest = divmod(total, BIG_STEPS)
    small = int(round(rest / SMALL_STEPS))
    sign = 1 if forward else -1
    plan = [("F" if forward else "B", sign * BIG_STEPS)] * big
    plan += [("R" if forward else "L", sign * SMALL_STEPS)] * small
    return plan


def _home_to_stop(ser, cfg):
    """Drive the wheel into the stop and call that spot zero. Returns (ok, error)."""
    toward_stop = "B" if str(cfg.get("other_direction", "F")).upper() == "F" else "F"
    sweep = float(cfg.get("stop_sweep_degrees", float(cfg.get("other_degrees", 90)) + 60))
    total = int(round(sweep * 1600.0 / 360.0))
    for _ in range(-(-total // BIG_STEPS)):              # ceil: as many big moves as the sweep needs
        if not _zero_here(ser):
            return False, "wheel board did not confirm ZERO while homing"
        lines, ok = _send(ser, toward_stop, "DONE", MOVE_TIMEOUT_S)
        if not ok:
            return False, f"wheel did not finish a homing move (last: {lines[-1] if lines else 'nothing'})"
    if not _zero_here(ser):
        return False, "wheel board did not confirm ZERO at the stop"
    return True, None


def _run_plan(ser, plan):
    last_cmd = None
    for cmd, steps in plan:
        if cmd != last_cmd or cmd in ("F", "B"):
            if not _zero_here(ser):                      # a fresh zero before each piece
                return False, "wheel board did not confirm ZERO (is the right sketch running? is the serial monitor open?)"
        lines, ok = _send(ser, cmd, "DONE", MOVE_TIMEOUT_S)
        if not ok:
            return False, f"wheel did not report the move finished (last: {lines[-1] if lines else 'nothing'})"
        last_cmd = cmd                                   # (small nudges add up from the same zero: no new ZERO)
    return True, None


def goto(name):
    """Make `name` ("nir" or "red_edge") the filter in front of the camera. Returns (ok, error)."""
    cfg = _cfg()
    if name not in OTHER:
        return False, f"unknown filter {name}"
    try:
        mode = str(cfg.get("home_to_stop", "off")).lower()
        current = _load_state()
        home = cfg.get("home_filter", "nir")
        forward_dir = (str(cfg.get("other_direction", "F")).upper() == "F")   # direction home -> other
        degrees = cfg.get("other_degrees", 90)
        homing = mode == "always" or (mode == "unknown" and current is None)
        if current is None and not homing:
            return False, ("the program does not know which filter is in front of the lens: put the wheel at a filter "
                           "by hand and run  python3 wheel_tmc.py zero nir  (or  zero red_edge)")
        if current == name and not homing:
            return True, None
        ser = _open(cfg)
        time.sleep(1.5)                         # the board restarts when the port opens; let it finish its banner
        _save_state_unknown()                   # "position unknown" for the whole move: a power cut halfway leaves it so
        if homing:
            ok, err = _home_to_stop(ser, cfg)
            if not ok:
                return False, err
            current = home                      # the stop is at the home filter
            if name == home:
                _save_state(name)
                return True, None
        # home -> other goes in the "other_direction", other -> home goes the opposite way
        forward = (current == home) == forward_dir
        ok, err = _run_plan(ser, plan_move(degrees, forward))
        if not ok:
            return False, err
        _save_state(name)
        return True, None
    except ImportError:
        return False, "pyserial not installed (pip install pyserial)"
    except Exception as e:
        return False, f"wheel serial error: {e}"


def _save_state_unknown():
    try:
        os.remove(STATE_FILE)                   # a failed move: do not trust the old position
    except OSError:
        pass


def main(args):
    if not args:
        print(__doc__)
        return 0
    cmd = args[0].lower()
    cfg = _cfg()
    try:
        if cmd == "status":
            f = _load_state()
            print(f"Filter in front of the lens: {f or 'unknown (run: python3 wheel_tmc.py zero nir)'}")
            return 0
        if cmd == "zero":
            which = args[1] if len(args) > 1 else cfg.get("home_filter", "nir")
            if which not in OTHER:
                print("Use: python3 wheel_tmc.py zero nir   (or red_edge)")
                return 1
            ser = _open(cfg)
            time.sleep(1.5)
            ok = _zero_here(ser)
            if ok:
                _save_state(which)
            print(f"Done: the wheel is recorded at the {which} filter." if ok else "FAILED: the board did not confirm ZERO")
            return 0 if ok else 1
        if cmd == "raw" and len(args) > 1:
            lines, _ = _send(_open(cfg), args[1], None, 3)
            print("\n".join(lines) or "(no reply)")
            return 0
        if cmd in ("nir", "red_edge"):
            ok, err = goto(cmd)
            print(f"Done. Wheel is at: {cmd}" if ok else f"FAILED: {err}")
            return 0 if ok else 1
        print(__doc__)
        return 1
    except Exception as e:
        print(f"FAILED: {e}")
        return 1
    finally:
        close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
