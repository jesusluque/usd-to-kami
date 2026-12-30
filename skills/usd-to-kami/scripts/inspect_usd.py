#!/usr/bin/env python3
"""What a USD file holds, as far as making it a kami object goes. Everything is given in the kami frame: metres, Z up.

    python inspect_usd.py FILE.usd[a|c|z] [--root /Prim] [--depth 4] [--draft-plan plan.json] [--id my_object]

Prints JSON: units and axis, size, the tree of parts with their boxes, materials, lights, the physics the file already
has (rigid bodies, joints with anchor, axis and limits) and warnings about what kami will not carry. --draft-plan writes
a first plan for convert.py: one control per joint the asset declares, for you to turn into real mechanisms.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


def material_kind(mat):
    from pxr import UsdShade
    kinds = set()
    for sh in mat.GetPrim().GetAllChildren():
        s = UsdShade.Shader(sh)
        if not s:
            continue
        sid = s.GetIdAttr().Get() or ""
        impl = sh.GetAttribute("info:implementationSource").Get()
        if sid == "UsdPreviewSurface":
            kinds.add("preview")
        elif impl == "sourceAsset" or sh.GetAttribute("info:mdl:sourceAsset").IsValid():
            kinds.add("mdl")
        elif sid.startswith("ND_") or sid.startswith("mtlx"):
            kinds.add("materialx")
    return sorted(kinds) or ["none"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--root")
    ap.add_argument("--depth", type=int, default=4)
    ap.add_argument("--draft-plan")
    ap.add_argument("--id")
    a = ap.parse_args()
    C.need_pxr()
    from pxr import Gf, Sdf, Usd, UsdGeom, UsdLux, UsdPhysics, UsdShade, UsdSkel
    st = C.open_stage(a.file)
    root = C.object_root(st, a.root)
    N, mpu, up = C.norm_matrix(st, root)
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    xc = UsdGeom.XformCache(Usd.TimeCode.Default())
    rp = str(root.GetPath())
    warn = []
    box = C.bbox_of(root, N, cache)
    if not box:
        warn.append("nothing to draw under the root prim")
    kids = [c for c in root.GetChildren() if c.IsA(UsdGeom.Imageable)]
    if len(kids) == 1 and not root.IsA(UsdGeom.Gprim) and kids[0].IsA(UsdGeom.Xform) and str(root.GetName()).lower() in ("world", "root", "scene"):
        warn.append(f"the root {rp} only holds {kids[0].GetPath()}: the object is probably that prim (use --root)")

    def binding(p):
        m = UsdShade.MaterialBindingAPI(p).ComputeBoundMaterial()[0]
        return str(m.GetPath()) if m else None

    parts, counts = [], {"meshes": 0, "points": 0, "gprims": 0}

    def walk(p, depth):
        g = [q for q in Usd.PrimRange(p) if q.IsA(UsdGeom.Gprim)]
        if not g:
            return
        rec = {"path": str(p.GetPath()), "type": str(p.GetTypeName()), "gprims": len(g), "box": C.bbox_of(p, N, cache)}
        if p.IsA(UsdGeom.Gprim):
            rec["material"] = binding(p)
        if p.IsA(UsdGeom.Xformable) and depth > 0:        # where the prim's own origin is: modellers often put it on the pivot
            o = (xc.GetLocalToWorldTransform(p) * N).ExtractTranslation()
            rec["origin"] = [round(float(x), 5) for x in o]
        cd = {k: (list(v) if hasattr(v, "__len__") and not isinstance(v, str) else v) for k, v in (p.GetCustomData() or {}).items() if k != "userDocBrief"}
        if cd:
            rec["customData"] = json.loads(json.dumps(cd, default=str))
            if "axis" in cd and hasattr(p.GetCustomData()["axis"], "__len__") and len(p.GetCustomData()["axis"]) == 3:
                rec["customData"]["axis_kami"] = [round(float(x), 5) for x in N.TransformDir(Gf.Vec3d(*p.GetCustomData()["axis"])).GetNormalized()]
        if p.HasAPI(UsdPhysics.RigidBodyAPI):
            rec["rigid_body"] = True
        if p.GetAttribute("visibility").Get() == "invisible":
            rec["invisible"] = True
        parts.append(rec)
        if depth < a.depth:
            for c in p.GetChildren():
                walk(c, depth + 1)
        elif any(True for c in p.GetChildren()):
            rec["children_not_listed"] = len([c for c in p.GetChildren()])

    walk(root, 0)
    for q in Usd.PrimRange(root):
        if q.IsA(UsdGeom.Gprim):
            counts["gprims"] += 1
        if q.IsA(UsdGeom.Mesh):
            counts["meshes"] += 1
            pts = UsdGeom.Mesh(q).GetPointsAttr().Get()
            counts["points"] += len(pts) if pts else 0
    mats, tex = [], {}
    for q in st.Traverse():
        if q.IsA(UsdShade.Material):
            rec = {"path": str(q.GetPath()), "kind": material_kind(UsdShade.Material(q))}
            for sh in Usd.PrimRange(q):
                for at in sh.GetAttributes():
                    v = at.Get() if at.GetTypeName() == Sdf.ValueTypeNames.Asset else None
                    if isinstance(v, Sdf.AssetPath) and v.path and not v.path.lower().endswith((".mdl", ".mtlx")):
                        ok = bool(v.resolvedPath) and (os.path.exists(v.resolvedPath) or "[" in v.resolvedPath)
                        tex[v.path] = ok
                        if "<UDIM>" in v.path:
                            warn.append(f"UDIM texture {v.path}: kami web does not read UDIM tiles")
            mats.append(rec)
    for t, ok in tex.items():
        if not ok:
            warn.append(f"texture not found: {t}")
    bound = {p["material"] for p in parts if p.get("material")}
    for q in Usd.PrimRange(root):                          # only materials something draws with (not physics materials)
        if q.IsA(UsdGeom.Gprim) or q.IsA(UsdGeom.Subset):
            b = binding(q)
            if b:
                bound.add(b)
    plain = [m for m in mats if "preview" not in m["kind"] and m["path"] in bound]
    if plain:
        n = len(plain)
        warn.append(f"{n} material(s) without a UsdPreviewSurface: convert.py derives a plain one from their inputs (colour, "
                    "roughness, metallic, textures); the look in kami web will be simpler than in the source renderer")
    lights = [{"path": str(q.GetPath()), "type": str(q.GetTypeName())} for q in Usd.PrimRange(root)
              if q.HasAPI(UsdLux.LightAPI) or q.IsA(UsdLux.BoundableLightBase) or q.IsA(UsdLux.NonboundableLightBase)]
    joints = C.read_joints(st, None, N, mpu)
    rigid = [str(q.GetPath()) for q in st.Traverse() if q.HasAPI(UsdPhysics.RigidBodyAPI)]
    for q in st.Traverse():
        if q.IsA(UsdSkel.Skeleton):
            warn.append(f"skeleton {q.GetPath()}: skinned deformation is not carried; the rest shape is")
            break
    if any(q.IsA(UsdGeom.PointInstancer) for q in st.Traverse()):
        warn.append("point instancers are kept in the file but kami web does not draw them")
    if st.HasAuthoredTimeCodeRange() and st.GetEndTimeCode() > st.GetStartTimeCode():
        warn.append(f"animation ({st.GetStartTimeCode():g}..{st.GetEndTimeCode():g}): only the default pose is carried; "
                    "what moves must become joints and laws")
    fn = root.GetChild("Function")
    already = bool(fn and fn.GetAttribute("twin:api").IsValid())
    movable = [j for j in joints if j["type"] in ("revolute", "prismatic")]
    nested = [j["id"] for j in movable if j["body1"] and any(o["body1"] and o is not j and j["body1"].startswith(o["body1"] + "/") for o in movable)]
    if nested:
        warn.append("joints whose moving prim lies inside another moving prim: " + ", ".join(nested) + " (fine: convert.py chains them)")
    for j in joints:
        if j.get("warning"):
            warn.append(f"joint {j['id']}: {j['warning']}")
        if j["type"] not in ("revolute", "prismatic", "fixed"):
            warn.append(f"joint {j['id']} ({j['type']}): kept in the file, not operable in kami")
    rep = {"file": os.path.abspath(a.file), "root": rp, "up_axis": up, "meters_per_unit": mpu,
           "frame": "everything below is in the kami frame: metres, Z up, relative to the root prim",
           "box": box, "size_m": [round(box[1][i] - box[0][i], 5) for i in range(3)] if box else None,
           "counts": counts, "already_kami": already, "parts": parts, "materials": mats, "lights": lights,
           "rigid_bodies": rigid, "joints": joints, "warnings": sorted(set(warn))}
    if a.draft_plan:
        tid = C.ident(a.id or os.path.splitext(os.path.basename(a.file))[0]).lower()
        plan = {"id": tid, "name": tid.replace("_", " ").title(),
                "source": {"author": "", "url": "", "license": "", "license_url": "", "attribution": ""},
                "summary": "", "bodies": [], "joints": [], "controls": [], "state": [], "behaviors": [], "effects": [],
                "examples": [], "limits": [], "notes": []}
        for j in movable:
            cid = j["id"].lower()
            lo, hi = j["range"] or ([-180.0, 180.0] if j["type"] == "revolute" else [0.0, 0.0])
            d = min(max(0.0, lo), hi)
            plan["controls"].append({"id": cid, "kind": "slider", "label": cid.replace("_", " ").upper(), "range": [lo, hi],
                                     "default": d, "joint": j["id"], "desc": f"DRAFT: sets joint {j['id']} directly ({j['unit']})"})
            plan["state"].append({"id": f"{cid}_pos", "unit": j["unit"], "init": d, "min": lo, "max": hi, "desc": f"position of {j['id']}"})
            plan["behaviors"].append({"id": f"b_{cid}", "target": f"{cid}_pos", "kind": "set", "expr": cid, "desc": "DRAFT: follows its control"})
            plan["effects"].append({"kind": "joint", "target": j["id"], "state": f"{cid}_pos", "expr": "x"})
        json.dump(plan, open(a.draft_plan, "w"), indent=1)
        rep["draft_plan"] = os.path.abspath(a.draft_plan)
    json.dump(rep, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
