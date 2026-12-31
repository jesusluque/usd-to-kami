#!/usr/bin/env python3
"""Does the converted package work, and is its shape still the source's?

    python check.py DIR/<id> [--source FILE.usd --root /Prim] [--json]

Checks (FAIL = it is broken; WARN = look at it):
  structure   the files, metres and Z up, /<id>/Function with scripts, documentation, examples and MCP manifest
  rig         every joint has its two bodies, an axis and limits; every body the viewer must move has its transform
  targets     every effect points at a prim that exists
  runtimes    every example gives the same figures in Python and in JavaScript, and the figures it promises
  controls    operating each control changes at least one effect, alone or after another control (an interlock)
  limits      no joint leaves its range while every control is taken to both ends
  shape       the rest box equals the source's (from the conversion report, or recomputed with --source);
              the number of meshes and points is the source's
  textures    every texture the materials name is in the package
Exit code 0 when nothing fails.
"""
import argparse
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


def counts(st, prim):
    from pxr import Usd, UsdGeom
    m = p = g = 0
    for q in Usd.PrimRange(prim):
        if q.IsA(UsdGeom.Gprim):
            g += 1
        if q.IsA(UsdGeom.Mesh):
            m += 1
            pts = UsdGeom.Mesh(q).GetPointsAttr().Get()
            p += len(pts) if pts else 0
    return {"gprims": g, "meshes": m, "points": p}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("package")
    ap.add_argument("--source")
    ap.add_argument("--root")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    C.need_pxr()
    from pxr import Gf, Sdf, Usd, UsdGeom
    sys.path[:0] = [C.ENGINE]
    import twin_doc as td
    import twin_runtime as tr
    pkg = os.path.abspath(a.package.rstrip("/"))
    tid = os.path.basename(pkg)
    fails, warns, oks = [], [], []

    def done():
        rep = {"id": tid, "ok": not fails, "fail": fails, "warn": warns, "passed": oks}
        if a.json:
            print(json.dumps(rep, indent=1))
        else:
            for x in oks:
                print("ok    " + x)
            for x in warns:
                print("WARN  " + x)
            for x in fails:
                print("FAIL  " + x)
            print(f"\n{tid}: " + ("OK" if not fails else f"{len(fails)} FAILED") + (f", {len(warns)} warnings" if warns else ""))
        sys.exit(1 if fails else 0)

    # ---- structure
    usd = os.path.join(pkg, f"{tid}.usda")
    need = [f"{tid}.usda", f"{tid}_scene.usdc", "spec.json", "README_EN.txt", "mcp.json"]
    miss = [f for f in need if not os.path.isfile(os.path.join(pkg, f))]
    if miss:
        fails.append("structure: missing " + ", ".join(miss))
        done()
    if not os.path.isfile(os.path.join(pkg, f"{tid}.usdz")):
        warns.append(f"structure: no {tid}.usdz (converted with --no-usdz?)")
    try:
        st, B = tr.read_twin(usd)
    except tr.TwinError as e:
        fails.append(f"structure: {e}")
        done()
    root = st.GetDefaultPrim()
    if root.GetName() != tid:
        fails.append(f"structure: the default prim is {root.GetName()}, not {tid}")
    if abs(UsdGeom.GetStageMetersPerUnit(st) - 1.0) > 1e-9 or str(UsdGeom.GetStageUpAxis(st)) != "Z":
        fails.append("structure: the stage is not in metres with Z up")
    fn = root.GetChild("Function")
    for at in ("twin:api", "twin:script:python", "twin:script:js", "twin:doc:summary:en", "twin:examples", "twin:mcp:manifest", "twin:version"):
        if not fn.GetAttribute(at).IsValid() or fn.GetAttribute(at).Get() in (None, ""):
            fails.append(f"structure: /Function lacks {at}")
    for k in ("twin:license", "twin:attribution"):
        if not (fn.GetAttribute(k).IsValid() and fn.GetAttribute(k).Get()):
            warns.append(f"structure: no {k} (say whose the source is and under what licence in the plan's 'source')")
    if not fails:
        oks.append(f"structure: {len(B['controls'])} controls, {len(B['states'])} states, {len(B['effects'])} effects, {len(B['joints'])} joints")

    # ---- rig and targets
    n0 = len(fails)
    for j in B["joints"]:
        jp = root.GetChild("Joints").GetChild(j["id"])
        for rel in ("physics:body0", "physics:body1"):
            t = jp.GetRelationship(rel).GetTargets()
            if not t or not st.GetPrimAtPath(t[0]):
                fails.append(f"rig: joint {j['id']}: {rel} points at nothing")
        b1 = jp.GetRelationship("physics:body1").GetTargets()
        if b1 and not st.GetPrimAtPath(b1[0]).GetAttribute("xformOp:transform").IsValid():
            fails.append(f"rig: body {b1[0].name} has no xformOp:transform: the viewer cannot move it")
        if not j["range"] or not all(math.isfinite(x) for x in j["range"]) or j["range"][0] > j["range"][1]:
            fails.append(f"rig: joint {j['id']}: bad limits {j['range']}")
        elif j["range"][0] == j["range"][1]:
            warns.append(f"rig: joint {j['id']}: its range is zero")
        if not any(e["kind"] == "joint" and e["target"] and e["target"].endswith("/" + j["id"]) for e in B["effects"]):
            warns.append(f"rig: joint {j['id']} is driven by no effect: it will never move")
        if b1 and not [q for q in Usd.PrimRange(st.GetPrimAtPath(b1[0])) if q.IsA(UsdGeom.Gprim)]:
            fails.append(f"rig: body {b1[0].name} holds no geometry")
    for e in B["effects"]:
        if not e["target"] or not st.GetPrimAtPath(e["target"]):
            fails.append(f"targets: effect {e['name']} points at {e['target']}, which does not exist")
        if not e["state"]:
            fails.append(f"targets: effect {e['name']} reads no state")
    if len(fails) == n0:
        oks.append("rig and targets: every joint has its bodies and limits; every effect has its prim")

    # ---- runtimes
    try:
        ex = json.loads(fn.GetAttribute("twin:examples").Get() or "[]")
    except ValueError:
        ex = []
    if len(ex) < 3:
        fails.append(f"runtimes: {len(ex)} examples (3 at least)")
    rep = td.verify_examples(B, ex)
    bad = [r for r in rep if not r["ok"]]
    for r in bad:
        fails.append(f"runtimes: example {r['n']} ({r['question_en']}): " + "; ".join(r["fail"]))
    if ex and not bad:
        oks.append(f"runtimes: {len(ex)} examples, Python = JavaScript = expected")

    # ---- controls and limits
    def run(script, rt="python"):
        keys, end, _ = tr.parse_actions(B, script)
        n = tr.frames_for(end + 1.5, B["fps"]) + 1
        return (tr.run_js if rt == "js" else tr.run_python)(B, keys, n, B["fps"], B["substeps"])

    try:
        base = run("wait 3")
    except tr.TwinError as e:
        fails.append(f"controls: the function does not run: {e}")
        done()
    for k, v in base["X"].items():
        if any(x != x or abs(x) == float("inf") for x in v):
            fails.append(f"runtimes: state {k} is not a number at rest")
    jeff = {e["name"]: next(j for j in B["joints"] if e["target"].endswith("/" + j["id"])) for e in B["effects"]
            if e["kind"] == "joint" and e["target"] and any(e["target"].endswith("/" + j["id"]) for j in B["joints"])}
    dead, out_of, differ, notes = [], set(), [], []
    for c in B["controls"]:
        lo, hi = c["range"]
        moved = False
        scripts = [f"hold {c['id']} 1.5; wait 1.5"] if c["kind"] == "button" else \
                  [f"set {c['id']} {td.fmt(hi)} over 0.5; wait 2.5", f"set {c['id']} {td.fmt(lo)} over 0.5; wait 2.5"]
        for s in scripts:
            try:
                R = run(s)
            except tr.TwinError as e:
                fails.append(f"controls: {c['id']}: {e}")
                continue
            for nm, v in R["E"].items():
                b = base["E"][nm]
                if any(abs(x - b[min(i, len(b) - 1)]) > 1e-6 for i, x in enumerate(v)):
                    moved = True
                j = jeff.get(nm)
                if j and j["range"]:
                    tol = 1e-6 + 1e-4 * (j["range"][1] - j["range"][0])
                    if min(v) < j["range"][0] - tol or max(v) > j["range"][1] + tol:
                        out_of.add(f"{j['id']} reaches {min(v):.4g}..{max(v):.4g}, range {j['range'][0]:.4g}..{j['range'][1]:.4g} (control {c['id']})")
            if not moved and any(any(abs(x - base["X"][k][min(i, len(base["X"][k]) - 1)]) > 1e-9 for i, x in enumerate(v)) for k, v in R["X"].items()):
                moved = "state"
            if s is scripts[0]:
                try:
                    J = run(s, "js")
                    for k, v in R["X"].items():
                        d = max((abs(x - y) for x, y in zip(v, J["X"][k])), default=0.0)
                        if d > 1e-6 * max(1.0, max(abs(x) for x in v)):
                            differ.append(f"{c['id']}: state {k} differs by {d:.3g} between Python and JavaScript")
                except tr.TwinError as e:
                    fails.append(f"runtimes: JavaScript: {c['id']}: {e}")
        if moved is False:                               # an interlock? try it again after operating each other control
            for o in B["controls"]:
                if o is c or moved:
                    continue
                pre = f"press {o['id']}; wait 0.3; " if o["kind"] == "button" else f"set {o['id']} {td.fmt(o['range'][1])}; wait 0.5; "
                try:
                    ref = run(pre + "wait 3")
                    for s in scripts:
                        R = run(pre + s)
                        if any(abs(x - ref["E"][nm][min(i, len(ref["E"][nm]) - 1)]) > 1e-6 for nm, v in R["E"].items() for i, x in enumerate(v)):
                            moved = True
                            notes.append(f"{c['id']} only acts after {o['id']}")
                            break
                except tr.TwinError:
                    pass
        if moved is False:                               # needs more than one step first: does one of its own examples prove it?
            for q, r in zip(ex, rep):
                steps = [x.strip() for x in q.get("script", "").split(";") if x.strip()]
                rest = [x for x in steps if c["id"] not in x.split()]
                if not r["ok"] or len(rest) == len(steps):
                    continue
                try:                                       # the same length of time, without that control
                    end = max(tr.parse_actions(B, q["script"])[1], float(q.get("duration") or 0))
                    short = tr.parse_actions(B, "; ".join(rest))[1] if rest else 0.0
                except tr.TwinError:
                    continue
                if not q.get("duration"):
                    rest = rest + [f"wait {td.fmt(max(end - short, 0.0))}"]
                without = {**q, "script": "; ".join(rest) or "wait 1"}
                try:
                    if not td.verify_examples(B, [without])[0]["ok"]:
                        moved = True
                        notes.append(f"{c['id']} acts in the example '{q['question_en']}' and not without it")
                        break
                except tr.TwinError:
                    pass
        if moved is False:
            dead.append(c["id"])
        elif moved == "state":
            warns.append(f"controls: {c['id']} changes states but nothing you can see (no effect follows them)")
    for d in dead:
        fails.append(f"controls: {d} changes nothing")
    for o in sorted(out_of):
        fails.append(f"limits: {o}")
    for d in differ:
        fails.append(f"runtimes: {d}")
    if B["controls"] and not dead and not out_of and not differ:
        oks.append(f"controls: each of the {len(B['controls'])} changes something; joints stay in range; Python = JavaScript over the whole run"
                   + (" (" + "; ".join(notes) + ")" if notes else ""))
    joint_of = {j["id"]: j for j in B["joints"]}
    direct = {c["id"]: joint_of.get(c.get("joint")) for c in B["controls"]}
    for c in B["controls"]:
        j = direct.get(c["id"])
        if c["kind"] == "slider" and j and j["type"] == "prismatic" and j["range"] and j["range"][1] - j["range"][0] <= 8.0:
            warns.append(f"controls: {c['id']} is a slider on a part that travels {j['range'][1] - j['range'][0]:.3g} mm: is it not a button with a spring?")
    if len(B["controls"]) > 1 and all(c["kind"] == "slider" and direct.get(c["id"]) for c in B["controls"]):
        warns.append("controls: every one is a slider that places a part by hand (a puppet). Is there no button, catch, motor or part that drives another?")
    if not B["controls"]:
        warns.append("controls: none. The object only reports its size: is there really nothing to operate?")

    # ---- shape
    # cables the plan added are new geometry, and the source's drawing of them is hidden: compare without both
    cab = st.GetPrimAtPath(f"{root.GetPath()}/Cables")
    sroot, st_shape, ncab = root, st, 0
    if cab:
        st_shape = Usd.Stage.Open(usd)
        st_shape.SetEditTarget(st_shape.GetSessionLayer())
        ncab = len([c for c in cab.GetChildren() if c.IsA(UsdGeom.Mesh)])
        st_shape.GetPrimAtPath(cab.GetPath()).SetActive(False)
        for q in list(st_shape.Traverse()):
            if q.IsA(UsdGeom.Imageable) and UsdGeom.Imageable(q).GetVisibilityAttr().Get() == "invisible":
                UsdGeom.Imageable(q).GetVisibilityAttr().Set("inherited")
        sroot = st_shape.GetPrimAtPath(root.GetPath())
        oks.append(f"cables: {ncab} added by the plan (left out of the comparison with the source)")
    box = C.bbox_of(sroot, Gf.Matrix4d(1))
    cnt = counts(st_shape, sroot)
    ref_box = ref_cnt = None
    rp = os.path.join(pkg, "data", "convert_report.json")
    if a.source:
        s0 = C.open_stage(a.source)
        r0 = C.object_root(s0, a.root)
        N, _, _ = C.norm_matrix(s0, r0)
        ref_box, ref_cnt = C.bbox_of(r0, N), counts(s0, r0)
    elif os.path.isfile(rp):
        ref_box = json.load(open(rp)).get("box_m")
    if ref_box and box:
        size = max(ref_box[1][i] - ref_box[0][i] for i in range(3))
        dev = max(abs(x - y) for p, q in zip(ref_box, box) for x, y in zip(p, q))
        if dev > 1e-4 * max(size, 1e-3) + 2e-5:
            fails.append(f"shape: the rest box is {box}, the source's {ref_box} (off by {dev:.5f} m)")
        else:
            oks.append(f"shape: rest box equals the source's ({[round(box[1][i] - box[0][i], 4) for i in range(3)]} m)")
    else:
        warns.append("shape: nothing to compare the rest box with (give --source)")
    if ref_cnt:
        if ref_cnt != cnt:
            fails.append(f"shape: the source has {ref_cnt}, the package {cnt}")
        else:
            oks.append(f"shape: same geometry count as the source ({cnt})")

    # ---- nothing about this machine or about how the object was made
    import re
    LOCAL = re.compile(r"(/Users/[^/\s\"']+|/home/[^/\s\"']+|[A-Za-z]:\\\\?Users\\\\?[^\\\s\"']+|/private/tmp/|/var/folders/|/Volumes/[^/\s\"']+)")
    MADE = re.compile(r"(?i)\b(tokens?_(in|out|used|total)|input_tokens|output_tokens|cost_usd|usd_cost|prompt_tokens|agent_notes?|llm_model|model_used|generation_time|elapsed_s)\b")
    found = {}

    def look(where, text):
        for rx, what in ((LOCAL, "a folder of the machine it was made on"), (MADE, "data about how it was made")):
            m = rx.search(text)
            if m:
                found.setdefault(what, []).append(f"{where}: {m.group(0)[:60]}")
    for dp, _, fs in os.walk(pkg):
        for fn in fs:
            if fn.lower().endswith((".json", ".txt", ".md", ".usda", ".mtlx", ".csv", ".yaml", ".yml")):
                try:
                    look(os.path.relpath(os.path.join(dp, fn), pkg), open(os.path.join(dp, fn), encoding="utf-8", errors="replace").read())
                except OSError:
                    pass
    for layer in st.GetUsedLayers():
        if layer.anonymous:
            continue
        nm = os.path.basename(layer.realPath or layer.identifier)
        look(nm + " (layer)", " ".join(str(x) for x in (layer.documentation, layer.comment, dict(layer.customLayerData))))
        if nm.endswith(".usda"):
            continue                                       # read as text above
        stack = list(layer.rootPrims)
        while stack:
            ps = stack.pop()
            stack += list(ps.nameChildren)
            look(f"{nm}{ps.path}", " ".join([str(dict(ps.customData)), str(ps.documentation), str(ps.comment)]
                                           + [str(at.default) for at in ps.attributes if isinstance(at.default, (str, Sdf.AssetPath))]))
    if found:
        for what, L in found.items():
            warns.append(f"private: the package carries {what} ({len(L)}): " + "; ".join(L[:4]) + (" ..." if len(L) > 4 else "")
                         + ". Remove it before giving the object to anyone")
    else:
        oks.append("private: no folder of this machine and no data about how it was made, in the files or inside the USD")

    # ---- textures
    missing, n = [], 0
    for layer in st.GetUsedLayers():
        for r in layer.rootPrims:
            stack = [r]
            while stack:
                ps = stack.pop()
                stack += list(ps.nameChildren)
                for at in ps.attributes:
                    v = at.default
                    for x in ([v] if isinstance(v, Sdf.AssetPath) else list(v) if isinstance(v, Sdf.AssetPathArray) else []):
                        if x.path and "://" not in x.path:
                            n += 1
                            if not os.path.isfile(os.path.join(os.path.dirname(layer.realPath or usd), x.path)):
                                missing.append(x.path)
    if missing:
        fails.append("textures: not in the package: " + ", ".join(sorted(set(missing))[:8]))
    elif n:
        oks.append(f"textures: all {n} references resolve inside the package")
    done()


if __name__ == "__main__":
    main()
