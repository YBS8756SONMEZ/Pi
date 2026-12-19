"""
  Not used for the final product
"""
import json
import os
import sys
import time

import numpy as np

import db

WHITE_REFLECTANCE = 0.95       # assumed reflectance of the PTFE brick (an assumption, not measured)
TARGET_LOW, TARGET_HIGH = 150, 235   # brick brightness we want, out of 255
FRAMES = 10                    # frames averaged for dark and white
CAL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibration")
OUT_SCALE = 40000              # 16-bit output: reflectance 1.0 is stored as 40000


def cal_path(filter_name, kind):
    return os.path.join(CAL_DIR, f"{filter_name}_{kind}.npy")


def meta_path(filter_name, kind):
    return os.path.join(CAL_DIR, f"{filter_name}_{kind}.json")


def load_meta(filter_name, kind):
    try:
        with open(meta_path(filter_name, kind)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def same_exposure(a, b, tol=0.02):
    return a is not None and b is not None and abs(float(a) - float(b)) <= tol * max(float(a), float(b), 1.0)


def load_picture(path):
    """A NIR picture as a float array on a 0..255 scale. 16-bit PNGs from the capture hold 12-bit values
    (0..4095), so they are divided by 16; 8-bit PNGs are used as they are."""
    from PIL import Image
    im = Image.open(path)
    if im.mode.startswith("I"):                       # 16-bit grayscale ("I;16" or "I")
        return np.asarray(im).astype(np.float64) / 16.0
    return np.asarray(im.convert("L")).astype(np.float64)


def apply_to_file(filter_name, src, dest_dir, exposure_us=None, flat=False):
    """Calibrate one NIR picture. Returns (ok, message, stats).
    Refuses (ok False) if the calibration frames are missing or were taken at a different exposure."""
    from PIL import Image
    for kind in ("dark", "white"):
        if not os.path.exists(cal_path(filter_name, kind)):
            return False, f"no {kind} calibration frame for {filter_name}", None
    cal = load_meta(filter_name, "cal")
    if cal and exposure_us is not None and not same_exposure(cal.get("exposure_us"), exposure_us):
        return False, (f"exposure changed since calibration ({cal.get('exposure_us'):.0f} us then, "
                       f"{float(exposure_us):.0f} us now): recalibrate {filter_name}"), None
    dark, white = np.load(cal_path(filter_name, "dark")), np.load(cal_path(filter_name, "white"))
    img = load_picture(src)
    if img.shape != dark.shape:
        return False, f"picture size {img.shape} does not match the calibration frames {dark.shape}", None
    refl = reflectance(img, dark, white, flat=flat)
    os.makedirs(dest_dir, exist_ok=True)
    base = os.path.join(dest_dir, os.path.splitext(os.path.basename(src))[0] + "_refl")
    np.save(base + ".npy", refl.astype(np.float32))
    Image.fromarray(np.clip(refl * OUT_SCALE, 0, 65535).astype(np.uint16)).save(base + ".png")
    stats = {"mean_reflectance": round(float(refl.mean()), 4), "p99_reflectance": round(float(np.percentile(refl, 99)), 4),
             "calibration_exposure_us": cal.get("exposure_us") if cal else None, "out_scale": OUT_SCALE}
    return True, base + ".png", stats


def grab_frames(settings_file, n=FRAMES):
    """Average n frames from the Alvium, with the filter's saved settings loaded. The frames are taken in
    Mono12 (the same format the captures are saved in) and put on a 0..255 scale (divided by 16), so the
    brick targets below still apply. Returns (average image, exposure_us, gain_db) as the camera really used."""
    from vimba_settings import load_settings_robust, read_exposure_gain
    from vmbpy import PersistType, PixelFormat, VmbSystem
    with VmbSystem.get_instance() as vmb:
        cams = vmb.get_all_cameras()
        if not cams:
            raise RuntimeError("no Alvium camera found (close Vimba X Viewer and any other camera program)")
        with cams[0] as cam:
            if settings_file:
                load_settings_robust(cam, os.path.expanduser(settings_file), PersistType)
            exposure_us, gain_db = read_exposure_gain(cam)
            print(f"[info] camera using exposure={exposure_us:.0f} us, gain={gain_db} dB")
            scale = 1.0 / 16.0
            try:
                cam.set_pixel_format(PixelFormat.Mono12)
            except Exception:
                cam.set_pixel_format(PixelFormat.Mono8)
                scale = 1.0
            cam.get_frame(timeout_ms=8000)                      # discard: may predate the settings
            acc = None
            for _ in range(n):
                f = cam.get_frame(timeout_ms=8000).as_numpy_ndarray().squeeze().astype(np.float64) * scale
                acc = f if acc is None else acc + f
    return acc / n, exposure_us, gain_db


_BRICK_ROI = {"loaded": False, "roi": None}


def _configured_roi():
    """config.json "calibration_roi": [x0, y0, x1, y1] as fractions (0 to 1) of the picture width and
    height, for when the brick covers only part of the picture. Without it, the central 40 % is used."""
    if not _BRICK_ROI["loaded"]:
        _BRICK_ROI["loaded"] = True
        try:
            r = db.load_config().get("calibration_roi")
            if r and len(r) == 4 and 0 <= r[0] < r[2] <= 1 and 0 <= r[1] < r[3] <= 1:
                _BRICK_ROI["roi"] = [float(v) for v in r]
        except Exception:
            pass
    return _BRICK_ROI["roi"]


def center_roi(img, frac=0.4):
    h, w = img.shape
    r = _configured_roi()
    if r:
        return img[int(h * r[1]):int(h * r[3]), int(w * r[0]):int(w * r[2])]
    dh, dw = int(h * frac / 2), int(w * frac / 2)
    return img[h // 2 - dh:h // 2 + dh, w // 2 - dw:w // 2 + dw]


def judge_white(white, dark):
    """(message, ok) about the brick picture. `white` and `dark` are float images."""
    roi = center_roi(white)
    mean = float(roi.mean())
    clipped = 100.0 * float((white >= 250).mean())
    spread = 100.0 * float(roi.std() / max(mean, 1e-6))
    net = mean - float(center_roi(dark).mean())
    lines = [f"brick center brightness: {mean:.1f} / 255   (dark level {float(center_roi(dark).mean()):.1f}, net {net:.1f})",
             f"clipped pixels (>=250): {clipped:.1f}%   brightness variation in the middle: {spread:.1f}%"]
    ok = True
    if mean >= TARGET_HIGH or clipped > 1.0:
        lines.append("TOO BRIGHT: lower the exposure for this filter (save_nir_settings.py <file> <exposure_us> <gain>), "
                     "save it, and take the dark and white frames again.")
        ok = False
    elif mean < TARGET_LOW:
        lines.append("TOO DARK: raise the exposure for this filter or add light, then retake the dark and white frames.")
        ok = False
    if spread > 8:
        lines.append("Uneven brick picture (glare, label or shadow?). Move the brick or the light and retake it.")
        ok = False
    if ok:
        lines.append("Brick picture looks good.")
    return "\n".join(lines), ok


def reflectance(plant, dark, white, flat=False, white_refl=WHITE_REFLECTANCE):
    """Relative reflectance image (float) from a plant picture and the dark/white calibration frames."""
    plant = plant.astype(np.float64)
    if flat:
        denom = np.maximum(white - dark, 1.0)
    else:
        denom = max(float(center_roi(white).mean() - center_roi(dark).mean()), 1.0)
    return np.clip((plant - dark) / denom, 0, None) * white_refl


def main(args):
    if len(args) < 2 or args[0] not in ("nir", "red_edge"):
        print(__doc__)
        return 1
    name, action = args[0], args[1]
    os.makedirs(CAL_DIR, exist_ok=True)
    cfg = db.load_config()
    spec = db.get_filters(cfg)[name]

    if action in ("dark", "white"):
        print(f"Filter: {name} ({spec['center_nm']} nm). Make sure that filter is in front of the camera.")
        frame, exposure_us, gain_db = grab_frames(spec.get("settings_file"))
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        if action == "dark":
            np.save(cal_path(name, "dark"), frame)
            with open(meta_path(name, "dark"), "w") as f:
                json.dump({"exposure_us": exposure_us, "gain_db": gain_db, "taken": stamp}, f)
            print(f"Dark frame saved. Average level {frame.mean():.2f} / 255 (should be a small number).")
            return 0
        if not os.path.exists(cal_path(name, "dark")):
            print(f"No dark frame yet: run  python3 calibrate_nir.py {name} dark  first.")
            return 1
        dark = np.load(cal_path(name, "dark"))
        dmeta = load_meta(name, "dark")
        if dmeta and not same_exposure(dmeta.get("exposure_us"), exposure_us):
            print(f"The dark frame was taken at {dmeta['exposure_us']:.0f} us but the camera now uses {exposure_us:.0f} us. "
                  f"Redo the dark frame:  python3 calibrate_nir.py {name} dark")
            return 1
        msg, ok = judge_white(frame, dark)
        print(msg)
        if ok:
            np.save(cal_path(name, "white"), frame)
            with open(meta_path(name, "cal"), "w") as f:
                json.dump({"exposure_us": exposure_us, "gain_db": gain_db, "taken": stamp,
                           "white_reflectance_assumed": WHITE_REFLECTANCE}, f)
            print("White reference saved.")
        else:
            print("White reference NOT saved.")
        return 0 if ok else 1

    if action == "apply":
        if len(args) < 3:
            print(__doc__)
            return 1
        src = os.path.expanduser(args[2])
        ok, msg, stats = apply_to_file(name, src, os.path.dirname(os.path.abspath(src)), flat="flat" in args[3:])
        if not ok:
            print(msg)
            return 1
        print(f"Saved {msg} (16-bit, reflectance 1.0 = {OUT_SCALE}) and the matching .npy (float).")
        print(f"Plant mean reflectance: {stats['mean_reflectance']:.3f}   brightest 1%: {stats['p99_reflectance']:.3f}")
        return 0

    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
