"""
Loads a settings XML (saved with save_nir_settings.py or Vimba X Viewer) into the Alvium camera,
"""
import re
import time


def _try_set(cam, feat, value, errors=None):
    """Set one camera feature, clamped to the range the camera allows. True if it worked; the reason
    for a failure is appended to `errors` (when given), so it can be shown instead of guessed."""
    try:
        f = get_feature(cam, feat)
        if f is None:
            raise AttributeError(f"camera has no feature {feat}")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                lo, hi = f.get_range()
                value = min(max(float(value), lo), hi)
            except Exception:
                pass
        f.set(value)
        return True
    except Exception as e:
        if errors is not None:
            errors.append(f"{feat}: {e}")
        return False


def get_feature(cam, name):
    """A camera feature by name, or None. Tries attribute access first, then vmbpy's own lookup, then a
    case-insensitive search of every feature (some cameras / states hide features from attribute access)."""
    try:
        return getattr(cam, name)
    except AttributeError:
        pass
    try:
        return cam.get_feature_by_name(name)
    except Exception:
        pass
    try:
        for f in cam.get_all_features():
            if f.get_name().lower() == name.lower():
                return f
    except Exception:
        pass
    return None


def read_exposure_gain(cam):
    """(exposure_us, gain_db) as the camera really has them. A gain that can not be read is reported as 0.0
    (the files in this project use 0 dB) with a printed note; an exposure that can not be read raises."""
    exp = get_feature(cam, "ExposureTime")
    if exp is None:
        raise RuntimeError("camera has no ExposureTime feature")
    gain_feat = get_feature(cam, "Gain")
    try:
        gain = float(gain_feat.get()) if gain_feat is not None else None
    except Exception:
        gain = None
    if gain is None:
        try:
            names = sorted(f.get_name() for f in cam.get_all_features() if "gain" in f.get_name().lower())
        except Exception:
            names = []
        print(f"[note] could not read the camera's Gain; assuming 0.0 dB. Gain features it offers: {names or 'none'}")
        gain = 0.0
    return float(exp.get()), gain


def read_values_from_xml(path):
    """Best-effort read of ExposureTime and Gain from a settings XML. Returns (exposure_us, gain_db) or None."""
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return None

    def find(name):
        for pat in (rf'Name="{name}"\s+Value="([-+0-9.eE]+)"',              # <Feature Name="Gain" Value="1.0" Type="Float" /> (Vimba X Viewer)
                    rf'Name="{name}"[^>]*>\s*([-+0-9.eE]+)\s*<',          # <Feature Name="Gain">1.0</Feature>
                    rf'<{name}[^>]*>\s*([-+0-9.eE]+)\s*</{name}>',        # <Gain>1.0</Gain>
                    rf'{name}="([-+0-9.eE]+)"'):                           # Gain="1.0"
            m = re.search(pat, text)
            if m:
                try:
                    return float(m.group(1))
                except ValueError:
                    pass
        return None
    exposure, gain = find("ExposureTime"), find("Gain")
    return None if exposure is None else (exposure, gain)


def _apply_values(cam, values, errors):
    """Set exposure (needed) and gain (best effort). True if the exposure was set."""
    exposure, gain = values
    ok = _try_set(cam, "ExposureTime", exposure, errors)
    if gain is not None and not _try_set(cam, "Gain", gain, errors):
        print(f"[warn] could not set gain={gain} from the settings file ({errors[-1]}); the camera keeps its own gain")
    return ok


def load_settings_robust(cam, path, PersistType):
    errors = []

    def relax():
        for feat, value in (("AcquisitionFrameRateEnable", False), ("ExposureAuto", "Off"), ("GainAuto", "Off")):
            _try_set(cam, feat, value)

    def stop_streaming():
        try:
            if cam.is_streaming():
                cam.stop_streaming()
        except Exception:
            pass

    stop_streaming()
    relax()
    # Fast path: viewer-saved files rarely load whole (error -39, with slow retries), so set the
    # two values we actually need straight from the file first.
    values = read_values_from_xml(path)
    if values is not None and _apply_values(cam, values, errors):
        return "values"
    last = None
    for _ in range(3):
        stop_streaming()
        try:
            cam.load_settings(path, PersistType.All)
            return "file"
        except Exception as e:
            last = e
            time.sleep(0.7)
    if values is None:
        raise RuntimeError(f"{last} (could not load the file, and found no ExposureTime in it: {path})")
    stop_streaming()
    relax()
    if not _apply_values(cam, values, errors):
        raise RuntimeError(f"{last} (could not set exposure={values[0]} gain={values[1]} from {path}; "
                           f"camera said: {'; '.join(errors) or 'nothing'})")
    print(f"[warn] the settings file would not load as a whole ({last}); "
          f"applied only exposure={values[0]:.0f} us, gain={values[1]} dB from it")
    return "values"
