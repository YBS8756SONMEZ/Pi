"""
Saves the NIR camera's current settings to an XML file that capture.py can load later.
"""
import os
import sys


def main(args):
    if not args:
        print(__doc__)
        return False
    path = os.path.abspath(os.path.expanduser(args[0]))
    if not path.lower().endswith(".xml"):
        print("The file name should end in .xml")
        return False
    try:
        from vmbpy import PersistType, VmbSystem
    except ImportError:
        print("vmbpy is not installed in this environment (turn on the venv).")
        return False

    try:
        with VmbSystem.get_instance() as vmb:
            cams = vmb.get_all_cameras()
            if not cams:
                print("No Alvium camera found. Close Vimba X Viewer and any other program using it.")
                return False
            with cams[0] as cam:
                if len(args) >= 3:
                    exposure, gain = float(args[1]), float(args[2])
                    for feat, value in (("ExposureAuto", "Off"), ("ExposureTime", exposure),
                                        ("GainAuto", "Off"), ("Gain", gain)):
                        try:
                            getattr(cam, feat).set(value)
                        except Exception as e:
                            print(f"[warn] could not set {feat}={value!r}: {e}")
                cam.save_settings(path, PersistType.All)
                print(f"Saved. Camera is using exposure={cam.ExposureTime.get()} us, gain={cam.Gain.get()} dB")
    except Exception as e:
        print(f"Could not save settings: {e}")
        return False
    print(f"Settings file: {path}")
    return True


if __name__ == "__main__":
    raise SystemExit(0 if main(sys.argv[1:]) else 1)
