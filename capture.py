"""
Garden sense AI capture code
it goes like this:
  RGB       Pi Camera v3 (CSI)           -> rpicam-still          -> plant_RGB.png
  NIR       Alvium 1800 U-501 (USB3)     -> Allied Vision VmbPy   -> plant_NIR.png      (NIR filter)
  Red edge  same Alvium, other filter    -> Allied Vision VmbPy   -> plant_rededge.png  (red edge filter)
  Thermal   PureThermal 3 (USB UVC)      -> OpenCV, 16-bit raw    -> plant_thermal.png
"""
import json
import os
import shutil
import subprocess
import time

import db
from vimba_settings import load_settings_robust, read_exposure_gain

# Camera settings, overridable from config "cameras". The defaults are what the team's working
# all_cameras.py uses on this Pi: Picamera2 on CSI port 0 at 2304x1296, PureThermal at /dev/video0
# delivering 160x120 BGR3 (colorized 8-bit). thermal_mode "Y16" asks for raw 16-bit instead;
# "auto" tries Y16 first and falls back to BGR3.
CAMERAS_CFG = {"rgb_port": 0, "rgb_size": [2304, 1296],
               "thermal_device": "auto", "thermal_mode": "BGR3"}
SKIP = set()               # config "skip": ["rgb", "thermal"] leaves those cameras out of every capture
CALIB = {"enabled": True, "dir": None}   # config "calibrate" (true/false) and "calibrated_dir"
ZONE = {"id": "z1"}        # from config "zone_id"; same ids the ESP32 stakes use (z1, z2, ...)
LAST_NIR = {}              # exposure/gain the NIR camera actually used for its last picture
EXTRA = {}                 # per-camera extra metadata set by a grab function (e.g. thermal format)
GRAB_TIMEOUT_S = 30
FILTER_SETTLE_S = 1.0      # extra wait after the wheel reports it arrived
WHEEL_MOVE_TIMEOUT_S = 20  # max wait for the wheel controller to answer a move
WHEEL_HOME_TIMEOUT_S = 45  # max wait for a re-home (it drives into the physical stopper)

# Filter wheel controller: XIAO ESP32-S3 + stepper, talked to over USB serial.
# Settings come from config "filter_wheel" (see configure_wheel). Commands (needs the small
# firmware addition: a/b/z/h replying with one "OK ..." line each, see wheel_firmware_patch.txt):
#   a -> move to the 740 nm filter and hold      reply "OK 740"
#   b -> move to the 810 nm filter and hold      reply "OK 810"
#   z -> move to COVER (camera covered, dark)    reply "OK COVER"
#   h -> fast physical re-home against stopper   reply "FAST HOME complete."
WHEEL = {"port": None, "baud": 115200, "rehome_each_capture": True, "enabled": True}
WHEEL_MOVES = {"red_edge": (b"a", "OK 740"),    # 740 nm filter
               "nir": (b"b", "OK 810"),          # 810 nm filter
               "cover": (b"z", "OK COVER")}
_wheel_serial = None

# LED sections, from config "leds". Each section shares one control pin from the Pi to its drivers:
#   "leds": {"red_edge": {"pin": 17, "active_high": true, "pwm": false, "level": 1.0},
#            "nir":      {"pin": 27, "active_high": true}}
# A section that is not in the config is simply not switched. Pins are BCM GPIO numbers.
LEDS_CFG = {}
LEDS_DISABLED = set()      # sections that stay off during captures (config "leds_off" / "leds_enabled": false)
_led_devices = {}
LED_SETTLE_S = 0.5          # let the light come up before the exposure


def _hold_leds_low():
    """The LED boards pull their inputs up: after this program lets go of the pins, drive them low."""
    import subprocess
    pins = sorted({str(int(sp["pin"])) for sp in LEDS_CFG.values() if "pin" in sp})
    if not pins:
        return
    try:
        for dev in list(_led_devices.values()):
            try:
                dev.off()
                dev.close()
            except Exception:
                pass
        _led_devices.clear()
        subprocess.run(["pinctrl", "set", ",".join(pins), "op", "dl"], check=False, timeout=5)
    except Exception:
        pass


def configure_leds(leds_cfg):
    LEDS_CFG.clear()
    LEDS_CFG.update(leds_cfg or {})
    if LEDS_CFG:
        import atexit
        import signal
        import sys
        atexit.register(_hold_leds_low)
        try:
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # systemd stop also runs the exit hook
        except Exception:
            pass
    # Drive every LED pin low at start and keep driving it: the LED boards pull their inputs up,
    # so a pin left floating would switch that LED group on between pictures.
    leds_all_off()


def _led_device(name):
    if name in _led_devices:
        return _led_devices[name]
    spec = LEDS_CFG[name]
    active_high = spec.get("active_high", True)
    if spec.get("pwm"):
        from gpiozero import PWMOutputDevice
        dev = PWMOutputDevice(spec["pin"], active_high=active_high, initial_value=0)
    else:
        from gpiozero import OutputDevice
        dev = OutputDevice(spec["pin"], active_high=active_high, initial_value=False)
    _led_devices[name] = dev
    return dev


def led_set(name, on):
    """Switch one LED section. Returns (ok, error); (True, None) if the section is not configured."""
    if name not in LEDS_CFG:
        return True, None
    if on and name in LEDS_DISABLED:
        return True, None                    # disabled: the pin stays driven low, the light never comes on
    try:
        dev = _led_device(name)
        if on:
            if LEDS_CFG[name].get("pwm"):
                dev.value = float(LEDS_CFG[name].get("level", 1.0))
            else:
                dev.on()
        else:
            dev.off()
        return True, None
    except ImportError:
        return False, "gpiozero not installed (pip install gpiozero lgpio)"
    except Exception as e:
        return False, f"LED {name}: {e}"


def leds_all_off():
    for name in list(LEDS_CFG):
        led_set(name, False)


def finalize_capture(captures_dir, tmp_folder, capture_id):
    """Atomically move a finished temp folder into place and mark it READY."""
    final = os.path.join(captures_dir, capture_id)
    os.rename(tmp_folder, final)
    with open(os.path.join(final, "READY"), "w") as f:
        f.write("1")
    return final


def configure_wheel(wheel_cfg):
    WHEEL.update(wheel_cfg or {})


def _wheel_port():
    """Open (once) and return the serial port to the wheel controller."""
    global _wheel_serial
    if _wheel_serial is not None and _wheel_serial.is_open:
        return _wheel_serial
    import serial  # pyserial
    if not WHEEL.get("port"):
        raise RuntimeError("filter_wheel.port not set in config")
    ser = serial.Serial()
    ser.port = WHEEL["port"]
    ser.baudrate = WHEEL.get("baud", 115200)
    ser.timeout = 0.5
    ser.dtr = False      # do not pulse DTR/RTS on open: that can reset the board and re-home it
    ser.rts = False
    ser.open()
    _wheel_serial = ser
    return ser


def _wheel_send(cmd, expect, timeout_s):
    """Send one command byte, wait for a reply line containing `expect`. Returns (ok, error)."""
    try:
        ser = _wheel_port()
        ser.reset_input_buffer()
        ser.write(cmd)
        deadline = time.time() + timeout_s
        seen = []
        while time.time() < deadline:
            line = ser.readline().decode("utf-8", "replace").strip()
            if not line:
                continue
            seen.append(line)
            if expect in line:
                return True, None
            if line.upper().startswith("ERROR"):
                return False, line
        return False, f"no '{expect}' reply from wheel (last: {seen[-1] if seen else 'nothing'})"
    except ImportError:
        return False, "pyserial not installed (pip install pyserial)"
    except Exception as e:
        return False, f"wheel serial error: {e}"


def set_filter(name):
    """Move the filter wheel to `name` ("nir" = 810 nm, "red_edge" = 740 nm) and wait for the
    controller's confirmation line. Returns (True, None) only on that confirmation, otherwise
    (False, reason), so no image is captured through the wrong filter.

    The wheel is a stepper with no position sensor, so "confirmed" means the controller finished
    the move, not that something checked the filter's position. Re-homing against the stopper
    before each capture (rehome_each_capture) keeps the step count trustworthy."""
    if WHEEL.get("mode") == "gpio":
        import wheel_gpio
        return wheel_gpio.goto(name)
    if WHEEL.get("mode") == "tmc":
        import wheel_tmc
        return wheel_tmc.goto(name)
    if name not in WHEEL_MOVES:
        return False, f"unknown filter {name}"
    cmd, expect = WHEEL_MOVES[name]
    return _wheel_send(cmd, expect, WHEEL_MOVE_TIMEOUT_S)


def wheel_home():
    if WHEEL.get("mode") in ("gpio", "tmc"):
        return True, None                       # these wheels have no home command
    return _wheel_send(b"h", "FAST HOME complete", WHEEL_HOME_TIMEOUT_S)


def wheel_cover():
    if WHEEL.get("mode") in ("gpio", "tmc"):
        return True, None                       # two positions only, no cover position
    cmd, expect = WHEEL_MOVES["cover"]
    return _wheel_send(cmd, expect, WHEEL_MOVE_TIMEOUT_S)


def configure_cameras(cam_cfg):
    CAMERAS_CFG.update(cam_cfg or {})


def grab_rgb_rpicam(out_path):
    cmd = ["rpicam-still", "-n", "--camera", str(CAMERAS_CFG["rgb_port"]), "-t", "1500",
           "-e", "png", "-o", out_path]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=GRAB_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, "rpicam-still timed out"
    except FileNotFoundError:
        return False, "rpicam-still not installed"
    if result.returncode != 0:
        return False, (result.stderr or "rpicam-still failed").strip()[-200:]
    return True, None


def grab_rgb(out_path):
    """Pi Camera v3 through Picamera2 (same settings as the team's all_cameras.py); falls back to
    rpicam-still if Picamera2 is not importable (e.g. a venv made without system site packages)."""
    try:
        from picamera2 import Picamera2
    except ImportError:
        return grab_rgb_rpicam(out_path)
    cam = None
    try:
        cam = Picamera2(int(CAMERAS_CFG["rgb_port"]))
        w, h = CAMERAS_CFG["rgb_size"]
        cam.configure(cam.create_still_configuration(main={"size": (w, h), "format": "RGB888"}))
        cam.start()
        time.sleep(2)                       # let exposure and white balance settle
        cam.capture_file(out_path)
        return True, None
    except Exception as e:
        return False, f"picamera2 failed: {e}"
    finally:
        if cam is not None:
            for fn in (cam.stop, cam.close):
                try:
                    fn()
                except Exception:
                    pass


def set_cam_feature(cam, name, value):
    """Set one camera feature. A failure is printed (not hidden) and the camera keeps its default."""
    try:
        getattr(cam, name).set(value)
        return True
    except Exception as e:
        print(f"[warn] NIR camera: could not set {name}={value!r}: {e}")
        return False


def grab_nir_camera(out_path, settings):
    """Grab one Mono8 frame from the Alvium. If `settings` has a "settings_file" (an XML saved from
    Vimba X Viewer), that file is loaded into the camera first; otherwise the exposure/gain in
    `settings` are applied (or the camera's own, with nir_camera_defaults)."""
    try:
        from vmbpy import PersistType, PixelFormat, VmbSystem
        from PIL import Image
    except ImportError as e:
        return False, f"missing library: {e.name}"
    settings_file = os.path.expanduser(settings.get("settings_file") or "")
    if settings_file and not os.path.isfile(settings_file):
        return False, f"settings_file not found: {settings_file}"      # never shoot with the wrong settings
    try:
        with VmbSystem.get_instance() as vmb:
            cams = vmb.get_all_cameras()
            if not cams:
                return False, "no Alvium camera found"
            with cams[0] as cam:
                if settings_file:
                    try:
                        how = load_settings_robust(cam, settings_file, PersistType)
                        print(f"[info] NIR camera: loaded settings from {settings_file} ({how})")
                    except Exception as e:
                        return False, f"could not load settings_file {settings_file}: {e}"
                elif not CAMERAS_CFG.get("nir_camera_defaults"):
                    for feat, value in (("ExposureAuto", "Off"),
                                        ("ExposureTime", settings["exposure_us"]),
                                        ("GainAuto", "Off"),
                                        ("Gain", settings["gain_db"])):
                        set_cam_feature(cam, feat, value)
                try:   # show what the camera is really using, so a silently ignored setting is visible
                    LAST_NIR.clear()
                    exposure_us, gain_db = read_exposure_gain(cam)
                    LAST_NIR.update(exposure_us=exposure_us, gain_db=gain_db)
                    print(f"[info] NIR camera using exposure={exposure_us} us, "
                          f"gain={gain_db} dB"
                          + ("  (the camera's own settings)" if settings_file or CAMERAS_CFG.get("nir_camera_defaults") else ""))
                except Exception as e:
                    print(f"[warn] NIR camera: could not read back exposure/gain: {e}")
                depth = 12 if int(CAMERAS_CFG.get("nir_bit_depth", 12)) == 12 else 8
                try:
                    cam.set_pixel_format(PixelFormat.Mono12 if depth == 12 else PixelFormat.Mono8)
                except Exception as e:
                    if depth == 12:
                        print(f"[warn] NIR camera: Mono12 not available ({e}); using 8-bit")
                        depth = 8
                        cam.set_pixel_format(PixelFormat.Mono8)
                    else:
                        raise
                cam.get_frame(timeout_ms=5000)                  # discard: may predate new settings
                frame = cam.get_frame(timeout_ms=5000)
                arr = frame.as_numpy_ndarray().squeeze()
                LAST_NIR.update(pixel_format="Mono12" if depth == 12 else "Mono8", bit_depth=depth,
                                full_scale=4095 if depth == 12 else 255)
        if depth == 12:
            import cv2                                          # the uint16 array goes straight to a 16-bit PNG, values 0..4095, nothing rescaled
            if not cv2.imwrite(out_path, arr.astype("uint16")):
                return False, "cv2.imwrite could not write the 16-bit PNG"
        else:
            Image.fromarray(arr).save(out_path)
    except Exception as e:
        return False, f"NIR camera capture failed: {e}"
    return True, None


def make_filtered_grab(filter_name, settings):
    def grab(out_path):
        if WHEEL.get("enabled", True):
            ok, err = set_filter(filter_name)
            if not ok:
                return False, f"filter wheel: {err}"
            time.sleep(FILTER_SETTLE_S)
        # else: bench-test mode, the wheel is not moved and the image is NOT through a confirmed filter
        if filter_name in LEDS_CFG:
            ok, err = led_set(filter_name, True)
            if not ok:
                return False, err
            time.sleep(LED_SETTLE_S)
        try:
            return grab_nir_camera(out_path, settings)
        finally:
            led_set(filter_name, False)             # always switch the section off again
    return grab


def make_led_grab(section, grab):
    """Wrap a grab function so an LED section (e.g. "white" for the RGB camera) is on during the picture.
    If the section is not in the config, the picture is taken without it."""
    def wrapped(out_path):
        if section in LEDS_CFG:
            ok, err = led_set(section, True)
            if not ok:
                return False, err
            time.sleep(LED_SETTLE_S)
        try:
            return grab(out_path)
        finally:
            led_set(section, False)             # always switch it off again
    return wrapped


def _grab_thermal_mode(cv2, device, mode, out_path):
    cap = cv2.VideoCapture(device, cv2.CAP_V4L2)
    if not cap.isOpened():
        return False, f"cannot open {device}"
    try:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 160)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 120)
        if mode == "Y16":
            cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)                       # keep raw 16-bit data
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*("Y16 " if mode == "Y16" else "BGR3")))
        fcc = int(cap.get(cv2.CAP_PROP_FOURCC))
        driver_format = "".join(chr((fcc >> (8 * i)) & 255) for i in range(4)).strip()
        time.sleep(2)
        frame = None
        misses = 0
        for _ in range(20):                                            # keep the last good frame
            ok, f = cap.read()
            if ok and f is not None and f.size > 0:
                frame = f
            elif frame is None:
                misses += 1
                if misses >= 2:                                        # each failed read waits ~10 s: give up early
                    break
        if frame is None:
            return False, "no thermal frame received"
        if mode == "Y16" and frame.dtype.itemsize != 2:
            return False, f"asked for Y16 but got {frame.dtype} frames"
        if not cv2.imwrite(out_path, frame):
            return False, "could not save thermal image"
        EXTRA["thermal"] = {"pixel_format": mode, "driver_format": driver_format,
                            "bit_depth": 8 * frame.dtype.itemsize,
                            "channels": 1 if frame.ndim == 2 else frame.shape[2],
                            "colorized": mode != "Y16"}
        return True, None
    finally:
        cap.release()


def find_thermal_device():
    """Find the PureThermal /dev/videoN by its name, since the number changes."""
    import glob
    for name_file in sorted(glob.glob("/sys/class/video4linux/video*/name"),
                            key=lambda p: int(p.split("video")[-1].split("/")[0])):
        try:
            name = open(name_file).read().strip().lower()
        except OSError:
            continue
        if "purethermal" in name or "groupgets" in name:
            return "/dev/" + name_file.split("/")[-2]
    return None


def grab_thermal(out_path):
    try:
        import cv2
    except ImportError:
        return False, "opencv not installed"
    device = CAMERAS_CFG.get("thermal_device", "auto")
    if device == "auto":
        device = find_thermal_device()
        if device is None:
            return False, "no PureThermal camera found (check USB cable and port)"
        print(f"[info] thermal camera found at {device}")
    mode = CAMERAS_CFG.get("thermal_mode", "BGR3")
    modes = ["Y16", "BGR3"] if mode == "auto" else [mode]
    errors = []
    for m in modes:
        ok, err = _grab_thermal_mode(cv2, device, m, out_path)
        if ok:
            return True, None
        errors.append(f"{m}: {err}")
    return False, "; ".join(errors)


def make_thermal_grab(mode):
    """One thermal picture in the given PureThermal format: "Y16" (raw 16-bit data) or "BGR3" (colorized)."""
    def grab(out_path):
        try:
            import cv2
        except ImportError:
            return False, "opencv not installed"
        device = CAMERAS_CFG.get("thermal_device", "auto")
        if device == "auto":
            device = find_thermal_device()
            if device is None:
                return False, "no PureThermal camera found (check USB cable and port)"
        ok, err = _grab_thermal_mode(cv2, device, mode, out_path)
        if not ok and "no thermal frame" in str(err):
            time.sleep(3)                                              # the PureThermal sometimes needs a moment after the last close
            ok, err = _grab_thermal_mode(cv2, device, mode, out_path)
        return ok, err
    return grab


def build_plan(filters):
    """(filename, camera, filter name or None, grab function), in capture order."""
    plan = [
        ("plant_RGB.png", "rgb", None, make_led_grab("white", grab_rgb)),
        ("plant_NIR.png", "nir", "nir", make_filtered_grab("nir", filters["nir"])),
        ("plant_rededge.png", "nir", "red_edge", make_filtered_grab("red_edge", filters["red_edge"])),
        ("plant_thermal.png", "thermal", None, make_thermal_grab("Y16")),               # raw 16-bit data
        ("plant_thermalColored.png", "thermal", None, make_thermal_grab("BGR3")),       # colorized, easy to look at
    ]
    return [p for p in plan if p[1] not in SKIP]


def calibrate_images(metadata, tmp, capture_id, filters):
    """Apply the brick calibration to each good NIR picture. The calibrated copies go to
    calibrated_dir/<capture_id>/, OUTSIDE the capture folder, so the uploader (which sends every
    file in a capture folder) is not affected. The result is noted in metadata.json."""
    if not CALIB["enabled"]:
        return
    try:
        import calibrate_nir
    except Exception as e:
        print(f"[warn] calibration skipped: {e}")
        return
    dest = os.path.join(CALIB["dir"], capture_id)
    for filename, entry in metadata["images"].items():
        name = entry.get("filter")
        if not (entry.get("ok") and name):
            continue
        try:
            ok, msg, stats = calibrate_nir.apply_to_file(name, os.path.join(tmp, filename), dest,
                                                         exposure_us=entry.get("exposure_us"))
        except Exception as e:
            ok, msg, stats = False, f"calibration error: {e}", None
        entry["calibrated"] = bool(ok)
        if ok:
            entry["calibration"] = stats
            print(f"[info] {filename}: calibrated (mean reflectance {stats['mean_reflectance']})")
        else:
            entry["calibration_note"] = msg
            print(f"[warn] {filename}: not calibrated: {msg}")


def take_real_capture(captures_dir, filters, trigger="scheduled", request_ids=None):
    os.makedirs(captures_dir, exist_ok=True)
    capture_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    tmp = os.path.join(captures_dir, f".tmp_{capture_id}")
    os.makedirs(tmp, exist_ok=True)

    try:
        plan = build_plan(filters)
        EXTRA.clear()
        if WHEEL.get("enabled", True) and WHEEL.get("port") and WHEEL.get("rehome_each_capture"):
            ok, err = wheel_home()
            if not ok:
                print(f"[warn] wheel re-home: {err}")
        metadata = {"schema": 2, "capture_id": capture_id, "zone_id": ZONE["id"], "images": {},
                    "trigger": trigger, "request_ids": list(request_ids or []),
                    "environment": {"note": f"{len(plan)}-image capture"
                                    + (f", skipped cameras: {', '.join(sorted(SKIP))}" if SKIP else "")}}
        saved = 0
        for filename, camera, filter_name, grab in plan:
            out_path = os.path.join(tmp, filename)
            ok, err = grab(out_path)
            if ok and (not os.path.exists(out_path) or os.path.getsize(out_path) == 0):
                ok, err = False, "no image file produced"
            entry = {"camera": camera, "ok": ok, "error": err,
                     "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            entry.update(EXTRA.pop(camera, {}))
            if camera == "rgb":
                entry["led_section"] = "white" if ("white" in LEDS_CFG and "white" not in LEDS_DISABLED) else None
            if filter_name:
                spec = filters[filter_name]
                entry["filter_confirmed"] = bool(WHEEL.get("enabled", True))
                entry["led_section"] = filter_name if (filter_name in LEDS_CFG and filter_name not in LEDS_DISABLED) else None
                entry.update(filter=filter_name,
                             band={"center_nm": spec["center_nm"], "width_nm": spec["width_nm"]},
                             exposure_us=spec["exposure_us"], gain_db=spec["gain_db"])
            metadata["images"][filename] = entry
            if ok and filter_name and LAST_NIR and (
                    CAMERAS_CFG.get("nir_camera_defaults") or filters[filter_name].get("settings_file")):
                entry.update(LAST_NIR)             # record what the camera really used
                entry["settings_source"] = ("file:" + os.path.basename(filters[filter_name]["settings_file"])
                                            if filters[filter_name].get("settings_file") else "camera")
            if ok and filter_name:                 # which pixel format the picture was really saved in
                entry.update({k: LAST_NIR[k] for k in ("pixel_format", "bit_depth", "full_scale") if k in LAST_NIR})
            if ok:
                saved += 1
            else:
                print(f"[warn] {filename}: {err}")
            time.sleep(1)  # spread out USB power draw

        if WHEEL.get("enabled", True) and WHEEL.get("port"):
            ok, err = wheel_cover()               # leave the camera covered between captures
            if not ok:
                print(f"[warn] wheel cover: {err}")

        leds_all_off()
        calibrate_images(metadata, tmp, capture_id, filters)
        if saved == 0:
            raise RuntimeError("no image was produced, capture discarded")

        with open(os.path.join(tmp, "metadata.json"), "w") as f:
            json.dump(metadata, f, indent=2)
        final = finalize_capture(captures_dir, tmp, capture_id)
        print(f"Capture ready ({saved}/{len(plan)} images): {final}")
        return final
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def run_loop(cfg, filters, max_iterations=None):
    interval = cfg.get("camera_interval_s", 600)
    import capture_requests as reqs
    print(f"Capturing every {interval} s, and on request from the dashboard. Ctrl+C to stop.")
    next_due = time.time()                          # first scheduled capture right away
    last_idle_status = 0.0
    iterations = 0
    while True:
        if max_iterations is not None and iterations >= max_iterations:
            return
        iterations += 1
        now = time.time()
        waiting = reqs.pending(cfg)
        if now >= next_due:
            trigger = "scheduled"
        elif waiting:
            trigger = "dashboard"
        else:
            if now - last_idle_status > 10:         # cheap heartbeat so the dashboard can see the loop is alive
                reqs.write_status(cfg, state="idle", next_scheduled_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(next_due)))
                last_idle_status = now
            time.sleep(1)
            continue
        ids = reqs.claim(cfg)                       # this capture satisfies everything waiting right now
        reqs.set_request_state(cfg, ids, "running")
        reqs.write_status(cfg, state="running", trigger=trigger)
        started = time.time()
        final, error = None, None
        try:
            final = take_real_capture(cfg["captures_dir"], filters, trigger=trigger, request_ids=ids)
        except Exception as e:
            error = str(e)
            print(f"Capture error: {e}")
        took = time.time() - started
        capture_id = os.path.basename(final) if final else None
        if error:
            reqs.set_request_state(cfg, ids, "failed", error=error)
        else:
            reqs.set_request_state(cfg, ids, "done", capture_id=capture_id)
        if trigger == "scheduled":
            next_due = started + interval           # start-to-start interval
            if took > interval:
                print(f"[warn] a capture took {took:.0f} s, longer than camera_interval_s={interval}; starting the next one now")
        else:
            next_due = max(next_due, time.time() + 30)   # on-demand captures do not move the schedule, except to keep a 30 s gap
        reqs.write_status(cfg, state="idle", trigger=trigger, last_capture_id=capture_id or reqs.read_status(cfg).get("last_capture_id"),
                          last_error=error, last_finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                          next_scheduled_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(next_due)))
        last_idle_status = time.time()


if __name__ == "__main__":
    cfg = db.load_config()
    filters = db.get_filters(cfg)
    configure_wheel(cfg.get("filter_wheel"))
    configure_cameras(cfg.get("cameras"))
    configure_leds(cfg.get("leds"))
    if cfg.get("leds_enabled", True) is False:
        LEDS_DISABLED.update(LEDS_CFG)
    LEDS_DISABLED.update(cfg.get("leds_off") or [])
    if LEDS_DISABLED:
        print(f"LEDs disabled for captures: {', '.join(sorted(LEDS_DISABLED))}")
    ZONE["id"] = cfg.get("zone_id", "z1")
    SKIP.update(cfg.get("skip") or [])
    if SKIP:
        print(f"Skipping cameras: {', '.join(sorted(SKIP))}")
    CALIB["enabled"] = bool(cfg.get("calibrate", True))
    CALIB["dir"] = os.path.expanduser(cfg.get("calibrated_dir") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibrated"))
    run_loop(cfg, filters)
