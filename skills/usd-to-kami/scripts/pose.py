#!/usr/bin/env python3
"""Where does each moving body end up? A way to see the motion without a viewer.

    python pose.py DIR/<id> --script "hold pedal 2" [--duration 1.5] [--keep RUN_DIR]

Runs the object's own function for the script and prints, per body, the box of its points (metres, Z up) at rest and at the end,
how its centre went, and the point that travelled farthest (where it was, how far it went): that
point is the free end of a lever or the rim of a wheel, and says which way the part really moved. A lid that opens upwards has its top going up; a door that
opens outwards has its free edge going towards -Y (the front). --keep leaves the posed USD (twin_final.usda) and
state.csv in RUN_DIR to open or render.
"""
import argparse
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("package")
    ap.add_argument("--script", required=True)
    ap.add_argument("--duration", type=float, default=0.0)
    ap.add_argument("--keep")
    a = ap.parse_args()
    C.need_pxr()
    from pxr import Gf, Usd
    sys.path[:0] = [C.ENGINE]
    import twin_runtime as tr
    pkg = os.path.abspath(a.package.rstrip("/"))
    tid = os.path.basename(pkg)
    usd = os.path.join(pkg, f"{tid}.usda")
    run = os.path.abspath(a.keep) if a.keep else tempfile.mkdtemp(prefix="u2k_pose_")
    try:
        tr.evaluate(usd, run, a.script, "", "python", a.duration, 0, 0, "last")
    except tr.TwinError as e:
        sys.exit(f"pose: {e}")
    rest, end = Usd.Stage.Open(usd), Usd.Stage.Open(os.path.join(run, "twin_final.usda"))
    I = Gf.Matrix4d(1)
    out = {"script": a.script, "bodies": {}}
    try:
        import csv
        rows = list(csv.DictReader(open(os.path.join(run, "state.csv"))))
        out["end_values"] = {k: round(float(v), 5) for k, v in rows[-1].items()}
    except (OSError, ValueError, IndexError):
        pass
    bodies = rest.GetDefaultPrim().GetChild("Bodies")
    for b in (bodies.GetChildren() if bodies else []):
        b0, b1 = C.tight_box(b, I), C.tight_box(end.GetPrimAtPath(b.GetPath()), I)
        if not b0 or not b1:
            continue
        c0 = [(b0[0][i] + b0[1][i]) / 2 for i in range(3)]
        c1 = [(b1[0][i] + b1[1][i]) / 2 for i in range(3)]
        far = None
        p0, p1 = C.world_points(b, I), C.world_points(end.GetPrimAtPath(b.GetPath()), I)
        if p0 is not None and p1 is not None and len(p0) == len(p1):
            d = p1 - p0
            k = int((d * d).sum(1).argmax())
            far = {"from": [round(float(x), 5) for x in p0[k]], "moved": [round(float(x), 5) for x in d[k]]}
        out["bodies"][b.GetName()] = {"farthest_point": far,
                                      "rest_box": b0, "end_box": b1, "centre_moved": [round(c1[i] - c0[i], 5) for i in range(3)],
                                      "box_change": [[round(b1[k][i] - b0[k][i], 5) for i in range(3)] for k in range(2)],
                                      "moved": bool(far and any(abs(x) > 1e-6 for x in far["moved"])) or any(abs(x - y) > 1e-6 for p, q in zip(b0, b1) for x, y in zip(p, q))}
    if a.keep:
        out["kept"] = run
    else:
        shutil.rmtree(run, ignore_errors=True)
    bs = out.pop("bodies")
    print(json.dumps(out))
    for k, v in bs.items():
        print(f"{k}: " + json.dumps(v))
    if not bs:
        print("(no moving bodies)")


if __name__ == "__main__":
    main()
