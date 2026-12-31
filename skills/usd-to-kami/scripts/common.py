"""What inspect_usd.py and convert.py share: opening any USD and reading it in the kami frame (metres, Z up)."""
import math
import os
import re
import sys

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "engine")


def need_pxr():
    try:
        import pxr  # noqa: F401
    except ImportError:
        sys.exit("This needs OpenUSD's Python: pip install usd-core numpy pillow  (Python 3.9 or later)")


def ident(s):
    s = re.sub(r"[^A-Za-z0-9_]", "_", str(s))
    return s if s and not s[0].isdigit() else "_" + s


def open_stage(path):
    """The stage, with instancing switched off in the session layer (kami reads plain prims)."""
    from pxr import Usd
    if not os.path.isfile(path):
        sys.exit(f"no such file: {path}")
    try:
        st = Usd.Stage.Open(path)
    except Exception as e:  # noqa: BLE001  -- pxr raises Tf.ErrorException with the parser's message
        sys.exit(f"cannot open {path}: not a USD file OpenUSD can read\n{str(e).strip().splitlines()[-1][:400]}")
    if not st:
        sys.exit(f"cannot open {path}")
    st.SetEditTarget(st.GetSessionLayer())
    for _ in range(8):                                  # nested instances appear once their parent is plain
        inst = [p for p in st.Traverse() if p.IsInstance()]
        if not inst:
            break
        for p in inst:
            p.SetInstanceable(False)
    return st


def object_root(st, root=None):
    """The prim that is the object: --root, else the default prim, else the only root prim. A default prim that only
    holds one Xform with everything in it (/World/Thing) is not unwrapped: say --root /World/Thing for that."""
    if root:
        p = st.GetPrimAtPath(root)
        if not p:
            sys.exit(f"no prim {root}")
        return p
    p = st.GetDefaultPrim()
    if p:
        return p
    tops = [c for c in st.GetPseudoRoot().GetChildren() if c.IsActive() and not c.IsAbstract()]
    if len(tops) != 1:
        sys.exit("the file has no default prim and several root prims: give --root " + " | ".join(str(c.GetPath()) for c in tops))
    return tops[0]


def norm_matrix(st, rootprim):
    """Source world (its units, its up axis) -> kami frame (metres, Z up, the root prim's origin at the origin).
    Row-vector convention, as USD: p_kami = p_world * N."""
    from pxr import Gf, Usd, UsdGeom
    mpu = UsdGeom.GetStageMetersPerUnit(st) or 1.0
    up = str(UsdGeom.GetStageUpAxis(st))
    W = UsdGeom.XformCache(Usd.TimeCode.Default()).GetLocalToWorldTransform(rootprim)
    # only the root's position is dropped: its rotation and scale are how the object stands and how big it is
    # (a Z-up file whose model was authored Y-up carries the fix on its root; ignoring it lays the object on its side)
    N = Gf.Matrix4d().SetTranslate(-W.ExtractTranslation()) * Gf.Matrix4d().SetScale(mpu)
    if up == "Y":
        N = N * Gf.Matrix4d().SetRotate(Gf.Rotation(Gf.Vec3d(1, 0, 0), 90))
    return N, mpu, up


def bbox_of(prim, N, cache=None):
    """[min, max] in the kami frame (metres), or None when the prim draws nothing."""
    from pxr import Gf, Usd, UsdGeom
    cache = cache or UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render], useExtentsHint=False)
    b = cache.ComputeWorldBound(prim)
    r = b.GetRange()
    if r.IsEmpty():
        return None
    M = b.GetMatrix() * N
    pts = [M.Transform(Gf.Vec3d(*(r.GetMax()[i] if (k >> i) & 1 else r.GetMin()[i] for i in range(3)))) for k in range(8)]
    return [[round(min(p[i] for p in pts), 5) for i in range(3)], [round(max(p[i] for p in pts), 5) for i in range(3)]]


def read_joints(st, rootprim, N, mpu):
    """The asset's own UsdPhysics joints, anchor and axis in the kami frame; limits in degrees / millimetres."""
    from pxr import Gf, Usd, UsdGeom, UsdPhysics
    xc = UsdGeom.XformCache(Usd.TimeCode.Default())
    out = []
    for p in Usd.PrimRange(rootprim) if rootprim else st.Traverse():
        if not p.IsA(UsdPhysics.Joint):
            continue
        j = UsdPhysics.Joint(p)
        b0, b1 = j.GetBody0Rel().GetTargets(), j.GetBody1Rel().GetTargets()
        typ = ("prismatic" if p.IsA(UsdPhysics.PrismaticJoint) else "revolute" if p.IsA(UsdPhysics.RevoluteJoint)
               else "fixed" if p.IsA(UsdPhysics.FixedJoint) else "spherical" if p.IsA(UsdPhysics.SphericalJoint) else str(p.GetTypeName()))
        rec = {"id": ident(p.GetName()), "path": str(p.GetPath()), "type": typ,
               "body0": str(b0[0]) if b0 else None, "body1": str(b1[0]) if b1 else None}
        if typ in ("prismatic", "revolute"):
            J = UsdPhysics.PrismaticJoint(p) if typ == "prismatic" else UsdPhysics.RevoluteJoint(p)
            axis = str(J.GetAxisAttr().Get() or "X")
            lo, hi = J.GetLowerLimitAttr().Get(), J.GetUpperLimitAttr().Get()
            # anchor from the side that has a body; body1's frame gives the same point at rest
            side = 0 if rec["body0"] else 1
            lp = Gf.Vec3d((j.GetLocalPos0Attr() if side == 0 else j.GetLocalPos1Attr()).Get() or Gf.Vec3f(0, 0, 0))
            lr = (j.GetLocalRot0Attr() if side == 0 else j.GetLocalRot1Attr()).Get() or Gf.Quatf(1, 0, 0, 0)
            av = {"X": Gf.Vec3d(1, 0, 0), "Y": Gf.Vec3d(0, 1, 0), "Z": Gf.Vec3d(0, 0, 1)}[axis]
            av = Gf.Rotation(Gf.Quatd(lr.GetReal(), Gf.Vec3d(lr.GetImaginary()))).TransformDir(av)
            bp = st.GetPrimAtPath(rec["body0"] if side == 0 else rec["body1"]) if (rec["body0"] or rec["body1"]) else None
            M = (xc.GetLocalToWorldTransform(bp) if bp else Gf.Matrix4d(1)) * N
            a = M.Transform(lp)
            d = M.TransformDir(av)
            d = d / (d.GetLength() or 1.0)
            fin = lo is not None and hi is not None and math.isfinite(lo) and math.isfinite(hi)
            k = 1.0 if typ == "revolute" else 1000.0 * mpu
            rec.update(anchor=[round(float(x), 6) for x in a], axis=[round(float(x), 6) for x in d],
                       range=[round(lo * k, 4), round(hi * k, 4)] if fin else None, unit="deg" if typ == "revolute" else "mm")
            if typ == "revolute" and fin and 0 < max(abs(lo), abs(hi)) <= 6.3:
                rec["warning"] = "limits within ±2π: probably radians written in a field that is in degrees"
        out.append(rec)
    return out


def tight_box(prim, N=None):
    """[min, max] of the prim's own points after every transform (metres when N brings to the kami frame). Unlike
    bbox_of, a rotated part does not get the box of its rotated box: this is the one to compare poses with.
    Gprims without points (cubes, cylinders...) fall back to their transformed box corners."""
    from pxr import Gf, Usd, UsdGeom
    N = N or Gf.Matrix4d(1)
    xc = UsdGeom.XformCache(Usd.TimeCode.Default())
    lo, hi = [float("inf")] * 3, [float("-inf")] * 3
    cache = None
    for q in Usd.PrimRange(prim):
        if not q.IsA(UsdGeom.Gprim) or UsdGeom.Imageable(q).ComputeVisibility() == "invisible":
            continue
        M = xc.GetLocalToWorldTransform(q) * N
        pts = UsdGeom.PointBased(q).GetPointsAttr().Get() if q.IsA(UsdGeom.PointBased) else None
        if pts:
            try:
                import numpy as np
                A = np.asarray(pts, dtype=float)
                m = np.array([[M[i][j] for j in range(4)] for i in range(4)])
                with np.errstate(all="ignore"):
                    W = A @ m[:3, :3] + m[3, :3]
                a, b = W.min(0), W.max(0)
            except ImportError:
                ws = [M.Transform(Gf.Vec3d(*p)) for p in pts]
                a, b = [min(w[i] for w in ws) for i in range(3)], [max(w[i] for w in ws) for i in range(3)]
        else:
            cache = cache or UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
            r = cache.ComputeUntransformedBound(q).ComputeAlignedRange()
            if r.IsEmpty():
                continue
            ws = [M.Transform(Gf.Vec3d(*(r.GetMax()[i] if (k >> i) & 1 else r.GetMin()[i] for i in range(3)))) for k in range(8)]
            a, b = [min(w[i] for w in ws) for i in range(3)], [max(w[i] for w in ws) for i in range(3)]
        lo = [min(lo[i], float(a[i])) for i in range(3)]
        hi = [max(hi[i], float(b[i])) for i in range(3)]
    if lo[0] == float("inf"):
        return None
    return [[round(x, 5) for x in lo], [round(x, 5) for x in hi]]


def world_points(prim, N=None):
    """Every mesh point under the prim after all transforms, in a fixed order (numpy array n x 3), or None."""
    from pxr import Gf, Usd, UsdGeom
    import numpy as np
    N = N or Gf.Matrix4d(1)
    xc = UsdGeom.XformCache(Usd.TimeCode.Default())
    out = []
    for q in Usd.PrimRange(prim):
        pts = UsdGeom.PointBased(q).GetPointsAttr().Get() if q.IsA(UsdGeom.PointBased) else None
        if pts:
            M = xc.GetLocalToWorldTransform(q) * N
            m = np.array([[M[i][j] for j in range(4)] for i in range(4)])
            with np.errstate(all="ignore"):                # Accelerate's matmul warns for nothing on macOS
                out.append(np.asarray(pts, dtype=float) @ m[:3, :3] + m[3, :3])
    return np.concatenate(out) if out else None
