#!/usr/bin/env python3
"""Any USD + a plan -> a kami object. The shape is not improved: meshes, UVs, materials and textures are carried as
they are. What is added is the function: bodies that move, joints, controls, states, laws, effects, documentation, MCP.

    python convert.py FILE.usd[a|c|z] --plan plan.json --out DIR [--root /Prim] [--max-texture 2048] [--no-usdz]

Writes DIR/<id>/:
    <id>.usda          /<id>/Function: the whole contract (twin:*), over
    <id>_scene.usdc    the source flattened into the kami frame (metres, Z up): /<id>/Asset (the source's prims),
                       /<id>/Bodies/<body> (the prims that move, re-homed), /<id>/Joints
    textures/          the textures the source used, copied (only shrunk if --max-texture asks)
    <id>.usdz  spec.json  mcp.json  README_EN.txt  data/convert_report.json

The plan (references/plan.md) names the bodies, the joints the asset lacks, and the function. Run check.py afterwards.
"""
import argparse
import datetime
import json
import math
import os
import shutil
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

VERSION = "1.0"
FPS, SUBSTEPS = 30, 20
IMG = (".png", ".jpg", ".jpeg", ".tga", ".bmp", ".exr", ".hdr", ".tif", ".tiff", ".webp", ".ktx2", ".dds")
TMP = "/__u2k__"


def now():
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M")


def die(msg):
    sys.exit("convert: " + msg)


# ------------------------------------------------------------------ Sdf helpers
def walk_specs(ps):
    yield ps
    for c in ps.nameChildren:
        yield from walk_specs(c)
    for vs in ps.variantSets.values():
        for v in vs.variants.values():
            yield from walk_specs(v.primSpec)


def remap_paths(layer, fn):
    """Every relationship target and attribute connection of the layer through fn(Sdf.Path) -> Sdf.Path | None."""
    n = 0
    for r in layer.rootPrims:
        for ps in walk_specs(r):
            for rel in ps.relationships:
                L = rel.targetPathList
                for name in ("explicitItems", "prependedItems", "appendedItems", "addedItems"):
                    items = list(getattr(L, name))
                    new = [fn(x) or x for x in items]
                    if new != items:
                        setattr(L, name, new)
                        n += 1
            for at in ps.attributes:
                L = at.connectionPathList
                for name in ("explicitItems", "prependedItems", "appendedItems", "addedItems"):
                    items = list(getattr(L, name))
                    new = [fn(x) or x for x in items]
                    if new != items:
                        setattr(L, name, new)
                        n += 1
    return n


def prefix_map(mapping):
    """fn for remap_paths: the longest source prefix wins."""
    from pxr import Sdf
    keys = sorted(mapping, key=len, reverse=True)

    def fn(p):
        s = str(p)
        for k in keys:
            if s == k or s.startswith(k + "/") or s.startswith(k + "."):
                return Sdf.Path(mapping[k] + s[len(k):])
        return None
    return fn


def set_matrix(ps, M):
    from pxr import Sdf
    a = ps.attributes.get("xformOp:transform") or Sdf.AttributeSpec(ps, "xformOp:transform", Sdf.ValueTypeNames.Matrix4d)
    a.default = M
    o = ps.attributes.get("xformOpOrder") or Sdf.AttributeSpec(ps, "xformOpOrder", Sdf.ValueTypeNames.TokenArray, Sdf.VariabilityUniform)
    o.default = ["xformOp:transform"]


def new_xform(layer, path, M=None):
    from pxr import Gf, Sdf
    ps = Sdf.CreatePrimInLayer(layer, path)
    ps.specifier = Sdf.SpecifierDef
    ps.typeName = "Xform"
    set_matrix(ps, M if M is not None else Gf.Matrix4d(1))
    return ps


# ------------------------------------------------------------------ 1. the source, flattened into the kami frame
def flatten_source(a, plan):
    from pxr import Gf, Sdf, Usd, UsdGeom
    st = C.open_stage(a.file)
    root = C.object_root(st, a.root)
    N, mpu, up = C.norm_matrix(st, root)
    box0 = C.bbox_of(root, N)
    xc = UsdGeom.XformCache(Usd.TimeCode.Default())
    rp = str(root.GetPath())
    info = {"root": rp, "meters_per_unit": mpu, "up_axis": up, "box": box0, "changes": []}
    info["joints"] = C.read_joints(st, None, N, mpu)
    # parents' rest transforms of every prim that may be re-homed (kami frame)
    want = {p for b in plan.get("bodies", []) for p in b["prims"]} | {j["body1"] for j in info["joints"] if j.get("body1")}
    info["parent_rest"] = {}
    for p in want:
        q = st.GetPrimAtPath(p)
        if not q:
            die(f"the plan names {p}, which is not in the file")
        info["parent_rest"][p] = xc.GetLocalToWorldTransform(q.GetParent()) * N
    anim = 0
    for p in st.Traverse():                               # TRS ops -> one matrix (kami web reads xformOp:transform)
        if not p.IsA(UsdGeom.Xformable):
            continue
        xf = UsdGeom.Xformable(p)
        ops = xf.GetOrderedXformOps()
        if not ops or (len(ops) == 1 and ops[0].GetOpType() == UsdGeom.XformOp.TypeTransform and not ops[0].GetNumTimeSamples()):
            continue
        anim += any(o.GetNumTimeSamples() > 0 for o in ops)
        M = xf.GetLocalTransformation(Usd.TimeCode.Default())
        reset = xf.GetResetXformStack()
        xf.ClearXformOpOrder()
        xf.SetResetXformStack(reset)
        xf.MakeMatrixXform().Set(Gf.Matrix4d(M))
    if anim:
        info["changes"].append(f"animation dropped on {anim} prims (the default pose is kept)")
    keep = set()                                          # outside the object's own branch: only what it uses
    if rp.count("/") > 1:
        from pxr import UsdLux
        anc = {str(q.GetPath()) for q in [root] + list(_ancestors(root))}
        for q in st.Traverse():
            s = str(q.GetPath())
            if s in anc or s.startswith(rp + "/"):
                continue
            if q.IsA(UsdGeom.Gprim) or q.IsA(UsdGeom.Camera) or q.HasAPI(UsdLux.LightAPI):
                keep.add(s)
    flat = st.Flatten()
    del st
    stray = drop_stray_ops(flat)
    if stray:
        info["changes"].append(f"{stray} leftover transform attributes removed (not in xformOpOrder, so USD ignored them; some readers do not)")
    for s in sorted(keep, key=len, reverse=True):
        ps = flat.GetPrimAtPath(s)
        if ps is not None:
            del ps.nameParent.nameChildren[ps.name]
    if keep:
        info["changes"].append(f"{len(keep)} prims outside {rp} left out (other objects, cameras, lights of the scene)")
    info["N"] = N
    return flat, info


def drop_stray_ops(layer):
    """Removes every xformOp:* that its prim's xformOpOrder does not name: USD ignores them, but a reader that takes
    the attributes as they come would apply them. Returns how many carried something the object did not show."""
    n = 0
    for r in layer.rootPrims:
        for ps in walk_specs(r):
            names = [a.name for a in ps.attributes if a.name.startswith("xformOp:")]
            if not names:
                continue
            o = ps.attributes.get("xformOpOrder")
            order = {str(x).replace("!invert!", "") for x in (o.default or [])} if o is not None else set()
            for nm in names:
                if nm not in order:
                    n += "xformOp:transform" not in order
                    del ps.properties[nm]
    return n


def _ancestors(p):
    p = p.GetParent()
    while p and str(p.GetPath()) != "/":
        yield p
        p = p.GetParent()


def build_scene(flat, info, tid):
    """A new layer: /<id>/Asset holds every root prim of the source, under the matrix that brings it to the kami frame."""
    from pxr import Sdf
    tmp = Sdf.Layer.CreateAnonymous(".usda")
    if flat.GetPrimAtPath(TMP):
        die(f"the file has a prim {TMP}")
    Sdf.CreatePrimInLayer(tmp, TMP).specifier = Sdf.SpecifierDef
    roots = [r.name for r in flat.rootPrims]
    for r in roots:
        Sdf.CopySpec(flat, f"/{r}", tmp, f"{TMP}/{r}")
    remap_paths(tmp, prefix_map({f"/{r}": f"{TMP}/{r}" for r in roots}))     # what pointed from one root prim into another
    out = Sdf.Layer.CreateAnonymous(".usda")
    root = f"/{tid}"
    ps = Sdf.CreatePrimInLayer(out, root)
    ps.specifier = Sdf.SpecifierDef
    ps.typeName = "Xform"
    ps.kind = "component"
    Sdf.CopySpec(tmp, TMP, out, f"{root}/Asset")
    a = out.GetPrimAtPath(f"{root}/Asset")
    a.typeName = "Xform"
    set_matrix(a, info["N"])
    out.defaultPrim = tid
    out.pseudoRoot.SetInfo("metersPerUnit", 1.0)
    out.pseudoRoot.SetInfo("upAxis", "Z")
    info["src2out"] = lambda p: f"{root}/Asset{p}"
    if info["meters_per_unit"] != 1.0 or info["up_axis"] != "Z":
        info["changes"].append(f"brought to metres and Z up (the source is in units of {info['meters_per_unit']:g} m, {info['up_axis']} up) "
                               "by one matrix on /Asset; no point of any mesh is changed")
    return out


# ------------------------------------------------------------------ 2. bodies and joints
def rig(out, info, plan, tid):
    from pxr import Gf, Sdf
    root = f"/{tid}"
    bodies = {}                                           # body id -> [source prim paths]
    of_prim = {}
    for b in plan.get("bodies", []):
        bid = C.ident(b["id"])
        bodies[bid] = list(b["prims"])
        for p in b["prims"]:
            of_prim[p] = bid
    joints = []
    asset_j = {j["id"]: j for j in info["joints"]}
    plan_j = {C.ident(j["id"]): j for j in plan.get("joints", [])}
    notes = []
    if plan.get("asset_joints", True):
        for jid, j in asset_j.items():
            if j["type"] not in ("revolute", "prismatic") or jid in plan_j:
                continue
            b1 = j.get("body1")
            if not b1 or b1 == info["root"]:
                notes.append(f"joint {jid}: it moves the root prim itself; not operable")
                continue
            if b1 not in of_prim:
                bid = C.ident(b1.rsplit("/", 1)[-1])
                while bid in bodies:
                    bid += "_b"
                bodies[bid] = [b1]
                of_prim[b1] = bid
            rng = j["range"]
            if rng is None:
                if j["type"] == "prismatic":
                    notes.append(f"joint {jid}: prismatic without limits; not operable (give it a range in the plan)")
                    continue
                rng = [-1e9, 1e9]
            joints.append({"id": jid, "type": j["type"], "parent": of_prim.get(j.get("body0")), "child": of_prim[b1],
                           "anchor": j["anchor"], "axis": j["axis"], "range": rng, "rest": 0.0, "source": j["path"]})
    for jid, j in plan_j.items():
        base = asset_j.get(jid, {})
        child = j.get("child") or of_prim.get(base.get("body1"))
        if child is None and base.get("body1"):
            child = C.ident(base["body1"].rsplit("/", 1)[-1])
            bodies.setdefault(child, [base["body1"]])
            of_prim[base["body1"]] = child
        if C.ident(child or "") not in bodies:
            die(f"joint {jid}: its child {child!r} is not a body of the plan")
        typ = j.get("type") or base.get("type")
        if typ not in ("revolute", "prismatic", "fixed"):
            die(f"joint {jid}: type must be revolute, prismatic or fixed")
        parent = j.get("parent", of_prim.get(base.get("body0")))
        if parent is not None and C.ident(parent) not in bodies:
            die(f"joint {jid}: its parent {parent!r} is not a body of the plan (use null for the part that stands still)")
        rec = {"id": jid, "type": typ, "parent": C.ident(parent) if parent else None, "child": C.ident(child), "rest": float(j.get("rest", 0.0)),
               "source": base.get("path")}
        if typ != "fixed":
            ax = j.get("axis") or base.get("axis")
            an = j.get("anchor") or base.get("anchor")
            rg = j.get("range") or base.get("range")
            if not (ax and an and rg):
                die(f"joint {jid}: needs anchor [x,y,z] (m), axis [x,y,z] and range [lo,hi] (deg or mm)")
            n = math.sqrt(sum(x * x for x in ax)) or 1.0
            rec.update(anchor=[float(x) for x in an], axis=[float(x) / n for x in ax], range=[float(rg[0]), float(rg[1])])
            if j.get("pitch") is not None:
                rec["pitch"] = float(j["pitch"])
        joints.append(rec)
    # one moving joint per body at most (a second one would fight the first)
    seen = {}
    for j in joints:
        if j["type"] != "fixed" and j["child"] in seen:
            die(f"body {j['child']} is the child of two joints ({seen[j['child']]}, {j['id']})")
        seen[j["child"]] = j["id"]
    # re-home: deepest prims first, so that a body inside another one leaves it before its parent moves
    newpath, moved = {}, {}
    asset = info["src2out"]

    def src2out(q):                                       # a source path -> where it is now (the deepest re-homed prim wins)
        for p in sorted(moved, key=len, reverse=True):
            if q == p or q.startswith(p + "/"):
                return moved[p] + q[len(p):]
        return asset(q)
    info["src2out"] = src2out
    if bodies:
        sc = Sdf.CreatePrimInLayer(out, f"{root}/Bodies")
        sc.specifier = Sdf.SpecifierDef
        sc.typeName = "Scope"
    for bid in bodies:
        new_xform(out, f"{root}/Bodies/{bid}")
    order = sorted(((p, b) for b, ps in bodies.items() for p in ps), key=lambda t: -t[0].count("/"))
    for p, bid in order:
        src = info["src2out"](p)
        # a prim re-homed earlier may have been inside this one: it is gone from here already
        ps = out.GetPrimAtPath(src)
        if ps is None:
            die(f"body {bid}: {p} not found in the scene (is it inside a prim outside --root?)")
        name = ps.name
        rest = f"{root}/Bodies/{bid}/rest_{name}"
        k = 0
        while out.GetPrimAtPath(rest) is not None:
            k += 1
            rest = f"{root}/Bodies/{bid}/rest_{name}_{k}"
        new_xform(out, rest, info["parent_rest"][p])
        dst = f"{rest}/{name}"
        Sdf.CopySpec(out, src, out, dst)
        del out.GetPrimAtPath(src).nameParent.nameChildren[name]
        # copying already redirected what pointed inside this prim; if it held one that had left before, those
        # targets now name a place in the copy: send them on to where that one is
        for s0, d0 in list(newpath.items()):
            if s0.startswith(src + "/"):
                newpath[dst + s0[len(src):]] = d0
        newpath[src] = dst
        moved[p] = dst
    if newpath:                                           # one pass over the layer, however many parts move
        remap_paths(out, prefix_map(newpath))
    scope = Sdf.CreatePrimInLayer(out, f"{root}/Joints")
    scope.specifier = Sdf.SpecifierDef
    scope.typeName = "Scope"
    T = Sdf.ValueTypeNames
    for j in joints:
        ps = Sdf.CreatePrimInLayer(out, f"{root}/Joints/{j['id']}")
        ps.specifier = Sdf.SpecifierDef

        def attr(n, t, v):
            a_ = Sdf.AttributeSpec(ps, n, t)
            a_.custom = True
            a_.default = v
        attr("fab:type", T.String, j["type"])
        attr("fab:rest", T.Float, j["rest"])
        attr("fab:desc", T.String, (f"kinematic copy of the source's joint {j['source']}" if j.get("source") else "joint added by the conversion plan")
             + " (anchor and axis in the object's frame: metres, Z up)")
        for n, b in (("physics:body0", j["parent"]), ("physics:body1", j["child"])):
            r = Sdf.RelationshipSpec(ps, n, custom=True)
            r.targetPathList.explicitItems = [Sdf.Path(f"{root}/Bodies/{b}" if b else root)]
        if j["type"] == "fixed":
            continue
        attr("physics:localPos0", T.Point3f, Gf.Vec3f(*j["anchor"]))
        q = Gf.Rotation(Gf.Vec3d(1, 0, 0), Gf.Vec3d(*j["axis"])).GetQuat()
        attr("physics:localRot0", T.Quatf, Gf.Quatf(q.GetReal(), Gf.Vec3f(q.GetImaginary())))
        s = 1.0 if j["type"] == "revolute" else 0.001
        attr("physics:lowerLimit", T.Float, j["range"][0] * s)
        attr("physics:upperLimit", T.Float, j["range"][1] * s)
        if j.get("pitch") is not None:
            attr("fab:pitch", T.Float, j["pitch"])
    if bodies:
        info["changes"].append(f"{len(order)} moving prims re-homed under /Bodies ({', '.join(bodies)}), each at its rest place")
    return bodies, joints, notes


# ------------------------------------------------------------------ 3. materials and textures (no better, no worse)
PREVIEW_IN = {"diffuseColor": ("diffuse_color_constant", "base_color", "diffuseColor", "diffuse_color", "baseColor", "albedo_color", "glass_color", "diffuse_tint"),
              "roughness": ("reflection_roughness_constant", "specular_roughness", "roughness", "roughness_constant"),
              "metallic": ("metallic_constant", "metalness", "metallic", "base_metalness"),
              "opacity": ("opacity_constant", "opacity", "geometry_opacity"),
              "emissiveColor": ("emissive_color", "emission_color", "emissiveColor")}
PREVIEW_TEX = {"diffuseColor": ("diffuse_texture", "base_color_texture", "albedo_texture", "diffuseColor", "base_color"),
               "roughness": ("reflectionroughness_texture", "roughness_texture", "specular_roughness", "roughness"),
               "metallic": ("metallic_texture", "metalness", "metallic"),
               "normal": ("normalmap_texture", "normal_texture", "normal")}


def ensure_previews(layer, info):
    """A material without a UsdPreviewSurface gets a plain one from its own shader's inputs; MDL shaders (their modules
    do not travel) are removed. A material that has a preview network keeps it untouched."""
    from pxr import Sdf, Usd, UsdShade
    st = Usd.Stage.Open(layer)
    made, dead = 0, []
    for p in st.Traverse():
        if not p.IsA(UsdShade.Material):
            continue
        shaders = [UsdShade.Shader(q) for q in Usd.PrimRange(p) if q.IsA(UsdShade.Shader)]
        has = any((s.GetIdAttr().Get() or "") == "UsdPreviewSurface" for s in shaders)
        mdl = [s for s in shaders if s.GetPrim().GetAttribute("info:mdl:sourceAsset").IsValid()
               or s.GetPrim().GetAttribute("info:implementationSource").Get() == "sourceAsset"]
        dead += [s.GetPath() for s in mdl]
        if has or not shaders:
            continue
        mat = UsdShade.Material(p)
        src = None
        for o in mat.GetOutputs():                        # the surface shader, whatever the render context
            if o.GetBaseName().split(":")[-1] == "surface" and o.HasConnectedSource():
                src = UsdShade.Shader(o.GetConnectedSources()[0][0].source.GetPrim())
                break
        src = src or shaders[0]

        def value(names, tex=False):
            for n in names:
                i = src.GetInput(n)
                if not i:
                    continue
                if i.HasConnectedSource():
                    up = i.GetConnectedSources()[0][0].source.GetPrim()
                    f = up.GetAttribute("inputs:file").Get() if up else None
                    if tex and isinstance(f, Sdf.AssetPath) and f.path:
                        return f
                    continue
                v = i.Get()
                if tex and isinstance(v, Sdf.AssetPath) and v.path:
                    return v
                if not tex and v is not None and not isinstance(v, (Sdf.AssetPath, str, bool)):
                    return v
            return None
        pv = UsdShade.Shader.Define(st, p.GetPath().AppendChild("kami_preview"))
        pv.CreateIdAttr("UsdPreviewSurface")
        T = Sdf.ValueTypeNames
        uv = None
        for k, names in PREVIEW_IN.items():
            v = value(names)
            if v is None:
                continue
            if k in ("diffuseColor", "emissiveColor"):
                try:
                    pv.CreateInput(k, T.Color3f).Set(tuple(float(x) for x in list(v)[:3]))
                except TypeError:
                    pass
            else:
                try:
                    pv.CreateInput(k, T.Float).Set(float(v))
                except (TypeError, ValueError):
                    pass
        for k, names in PREVIEW_TEX.items():
            f = value(names, tex=True)
            if f is None:
                continue
            if uv is None:
                uv = UsdShade.Shader.Define(st, p.GetPath().AppendChild("kami_uv"))
                uv.CreateIdAttr("UsdPrimvarReader_float2")
                uv.CreateInput("varname", T.Token).Set("st")
                uv.CreateOutput("result", T.Float2)
            tx = UsdShade.Shader.Define(st, p.GetPath().AppendChild(f"kami_tex_{k}"))
            tx.CreateIdAttr("UsdUVTexture")
            tx.CreateInput("file", T.Asset).Set(f)
            tx.CreateInput("st", T.Float2).ConnectToSource(uv.ConnectableAPI(), "result")
            tx.CreateInput("sourceColorSpace", T.Token).Set("sRGB" if k == "diffuseColor" else "raw")
            if k == "normal":
                tx.CreateInput("scale", T.Float4).Set((2, 2, 2, 1))
                tx.CreateInput("bias", T.Float4).Set((-1, -1, -1, 0))
            out = "rgb" if k in ("diffuseColor", "normal") else "r"
            tx.CreateOutput(out, T.Float3 if out == "rgb" else T.Float)
            pv.CreateInput(k, T.Color3f if k == "diffuseColor" else T.Normal3f if k == "normal" else T.Float).ConnectToSource(tx.ConnectableAPI(), out)
        mat.CreateSurfaceOutput().ConnectToSource(pv.ConnectableAPI(), "surface")
        made += 1
    del st
    deadset = set(dead)
    for d in dead:
        ps = layer.GetPrimAtPath(d)
        if ps is not None:
            del ps.nameParent.nameChildren[ps.name]
    if deadset:
        for r in layer.rootPrims:
            for ps in walk_specs(r):
                for n in [n for n in ps.attributes.keys() if n.startswith("outputs:mdl:")]:
                    ps.RemoveProperty(ps.attributes[n])
                for at in ps.attributes:
                    L = at.connectionPathList
                    items = list(L.explicitItems) + list(L.prependedItems) + list(L.appendedItems)
                    if any(x.GetPrimPath() in deadset for x in items):
                        keep = [x for x in items if x.GetPrimPath() not in deadset]
                        L.ClearEdits()
                        if keep:
                            L.explicitItems = keep
    if made:
        info["changes"].append(f"{made} materials had no UsdPreviewSurface: a plain one made from their own inputs (colour, roughness, metallic, opacity, textures)")
    if deadset:
        info["changes"].append(f"{len(deadset)} MDL shaders removed (their modules are not part of the file kami reads)")


def carry_textures(layer, pkg, src_file, max_px, info):
    from pxr import Sdf
    tdir = os.path.join(pkg, "textures")
    seen, names, missing, shrunk = {}, set(), [], 0
    base = os.path.dirname(os.path.abspath(src_file))

    def take(ap):
        nonlocal shrunk
        path = ap.resolvedPath or ap.path
        if not path or "://" in path:
            return ap
        if not path.lower().split("]")[0].endswith(IMG) and not path.lower().endswith(IMG):
            return Sdf.AssetPath("")                      # .mdl, .mtlx and the like: not carried
        if path in seen:
            return Sdf.AssetPath(seen[path])
        data = None
        if "[" in path and path.endswith("]"):            # inside a usdz
            z, inner = path[:-1].split("[", 1)
            try:
                data = zipfile.ZipFile(z).read(inner)
            except (OSError, KeyError):
                pass
            fname = os.path.basename(inner)
        else:
            full = path if os.path.isabs(path) else os.path.join(base, path)
            fname = os.path.basename(full)
            if os.path.isfile(full):
                data = open(full, "rb").read()
        if data is None:
            missing.append(ap.path)
            return ap
        while fname in names:
            fname = "_" + fname
        names.add(fname)
        os.makedirs(tdir, exist_ok=True)
        dst = os.path.join(tdir, fname)
        open(dst, "wb").write(data)
        if max_px:
            try:
                from PIL import Image
                im = Image.open(dst)
                if max(im.size) > max_px:
                    im.thumbnail((max_px, max_px), Image.LANCZOS)
                    im.save(dst)
                    shrunk += 1
            except Exception:  # noqa: BLE001  -- a format Pillow does not read stays as it is
                pass
        seen[path] = f"./textures/{fname}"
        return Sdf.AssetPath(seen[path])

    for r in layer.rootPrims:
        for ps in walk_specs(r):
            for at in ps.attributes:
                v = at.default
                if isinstance(v, Sdf.AssetPath):
                    at.default = take(v)
                elif isinstance(v, Sdf.AssetPathArray):
                    at.default = Sdf.AssetPathArray([take(x) for x in v])
    if shrunk:
        info["changes"].append(f"{shrunk} textures shrunk to {max_px} px (--max-texture)")
    info["textures"] = len(seen)
    info["textures_missing"] = sorted(set(missing))


# ------------------------------------------------------------------ 4. the function
BASE = "base"                                             # the part that stands still, as the cable solver names it


def cable_specs(plan, joints):
    """The plan's cables in the engine's form (fablib.cable: millimetres), and the source prims they replace."""
    out, hide = [], []
    bodies = {j["child"] for j in joints}
    for c in plan.get("cables", []):
        for k in ("id", "ends", "path", "wire_d_mm"):
            if k not in c:
                die(f"cable {c.get('id')}: missing {k}")
        if len(c["ends"]) != 2 or len(c["path"]) < 2:
            die(f"cable {c['id']}: needs two ends and a path of at least two points")
        ends = []
        for e, p in zip(c["ends"], (c["path"][0], c["path"][-1])):
            b = C.ident(e["body"]) if e.get("body") else BASE
            if b != BASE and b not in bodies:
                die(f"cable {c['id']}: end body {e['body']!r} is not a body moved by a joint (use null for the part that stands still)")
            d = {"body": b, "pos": [float(x) * 1000 for x in (e.get("pos") or p)], "clamp": bool(e.get("clamp", True))}
            if e.get("dir"):
                d["dir"] = [float(x) for x in e["dir"]]
            ends.append(d)
        path = [[float(x) * 1000 for x in q] for q in c["path"]]
        length = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
        r = {"id": C.ident(c["id"]), "ends": ends, "path": path, "wire_d_mm": float(c["wire_d_mm"]),
             "desc": c.get("desc", ""), "_color": [float(x) for x in c.get("color", [0.05, 0.05, 0.05])],
             "contact": {"floor": bool(c.get("floor", True)), "self": False}}
        if c.get("coil"):
            r["coil"] = {k: c["coil"][k] for k in ("od_mm", "turns", "pitch_mm", "max_length_mm", "k_N_m") if k in c["coil"]}
            if c["coil"].get("ramp_turns") is not None:   # how many turns the spiral takes to open at each end
                r["mesh"] = {"ramp_turns": float(c["coil"]["ramp_turns"])}
            r["length_mm"] = float(c.get("length_mm") or length)
        else:
            r["length_mm"] = float(c.get("length_mm") or length * 1.02)
        for k in ("nodes", "linear_density_g_m", "E_MPa", "damping"):
            if k in c:
                r[k] = c[k]
        r["_settle"] = float(c.get("settle_s", 4.0))
        out.append(r)
        hide += list(c.get("hide", []))
    return out, hide


def author_function(usd, tid, plan, info, joints, prov):
    from pxr import Gf, Sdf, Usd, UsdGeom
    sys.path[:0] = [C.ENGINE]
    from fablib import funcmeta, twincode
    stage = Usd.Stage.Open(usd)
    root = f"/{tid}"
    f = f"{root}/Function"
    T = Sdf.ValueTypeNames
    ident = twincode.ident
    UsdGeom.Scope.Define(stage, f)
    for sub in ("Controls", "State", "Behaviors", "Effects"):
        UsdGeom.Scope.Define(stage, f"{f}/{sub}")
    jids = {j["id"] for j in joints if j["type"] != "fixed"}
    cables, hide = cable_specs(plan, joints)
    if cables:                                            # their output states and their effect join the plan's
        from fablib import cable as cablelib
        tmp = {"state": plan["state"], "effects": plan["effects"], "cables": cables}
        cablelib.expand(tmp)
    sids = {s["id"] for s in plan["state"]}
    cids = {c["id"] for c in plan["controls"]}
    for c in plan["controls"]:
        for k in ("id", "kind", "label", "range", "default", "desc"):
            if k not in c:
                die(f"control {c.get('id')}: missing {k}")
        if c["kind"] not in ("button", "toggle", "slider"):
            die(f"control {c['id']}: kind must be button, toggle or slider")
        p = stage.DefinePrim(f"{f}/Controls/{ident(c['id'])}", "Scope")
        for k in ("kind", "label", "desc"):
            p.CreateAttribute(f"fab:{k}", T.String).Set(str(c[k]))
        p.CreateAttribute("fab:range", T.Float2).Set(Gf.Vec2f(float(c["range"][0]), float(c["range"][1])))
        p.CreateAttribute("fab:value", T.Float).Set(float(c["default"]))
        if c.get("joint"):
            if ident(c["joint"]) not in jids:
                die(f"control {c['id']}: joint {c['joint']} does not exist (joints: {sorted(jids)})")
            p.CreateRelationship("fab:joint").SetTargets([Sdf.Path(f"{root}/Joints/{ident(c['joint'])}")])
    for s in plan["state"]:
        p = stage.DefinePrim(f"{f}/State/{ident(s['id'])}", "Scope")
        p.CreateAttribute("fab:unit", T.String).Set(str(s.get("unit", "")))
        p.CreateAttribute("fab:desc", T.String).Set(str(s.get("desc", "")))
        p.CreateAttribute("fab:value", T.Float)
    for b in plan["behaviors"]:
        if b.get("target") not in sids:
            die(f"behavior {b.get('id')}: target {b.get('target')!r} is not a state")
        p = stage.DefinePrim(f"{f}/Behaviors/{ident(b['id'])}", "Scope")
        for k in ("kind", "expr", "desc", "src"):
            if b.get(k) is not None:
                p.CreateAttribute(f"fab:{k}", T.String).Set(str(b[k]))
        for k in ("tau", "tau_off"):
            if b.get(k) is not None:
                p.CreateAttribute(f"fab:{k}", T.Float).Set(float(b[k]))
        p.CreateRelationship("fab:target").SetTargets([Sdf.Path(f"{f}/State/{ident(b['target'])}")])
    effects = []
    for e in plan["effects"]:
        if e.get("state") not in sids:
            die(f"effect on {e.get('target')}: state {e.get('state')!r} does not exist")
        e = dict(e)
        if e.get("kind") == "cable" and any(c["id"] == e.get("target") for c in cables):
            e["_path"] = f"{root}/Cables/{e['target']}"
            effects.append(e)
            continue
        if e.get("kind") not in ("joint", "emissive", "color", "visibility", "light", "scale", "material_param", "emissive_texture"):
            die(f"effect on {e.get('target')}: unknown kind {e.get('kind')!r}")
        if e["kind"] == "joint":
            if ident(e["target"]) not in jids:
                die(f"effect: joint {e['target']} does not exist (joints: {sorted(jids)})")
            e["_path"] = f"{root}/Joints/{ident(e['target'])}"
        else:
            if not str(e["target"]).startswith("/"):
                die(f"effect {e['kind']}: target must be a prim path of the source file (a material, a light or a part), got {e['target']!r}")
            e["_path"] = info["src2out"](e["target"])
            if not stage.GetPrimAtPath(e["_path"]):
                die(f"effect {e['kind']}: {e['target']} is not in the file")
            e["target"] = e["target"].rsplit("/", 1)[-1]
        effects.append(e)
    spec_fn = {"id": tid, "name": plan["name"], "controls": plan["controls"], "state": plan["state"],
               "behaviors": plan["behaviors"], "effects": effects}
    if cables:                                            # the solver needs the rig, in the engine's units (mm)
        spec_fn["bodies"] = [{"id": BASE}] + [{"id": b} for b in sorted({j["child"] for j in joints})]
        spec_fn["joints"] = [{"id": j["id"], "type": j["type"], "parent": j["parent"] or BASE, "child": j["child"], "rest": j.get("rest", 0.0),
                              **({"axis": j["axis"], "anchor": [x * 1000 for x in j["anchor"]], "range": j["range"]} if j["type"] != "fixed" else {}),
                              **({"pitch": j["pitch"]} if j.get("pitch") is not None else {})} for j in joints]
        spec_fn["cables"] = cables
        err = cablelib.validate(spec_fn)
        if err:
            die("; ".join(err))
        secs = max(c["_settle"] for c in cables)
        if secs > 0:                                      # it starts hanging as it would, not falling into place
            cablelib.settle(spec_fn, seconds=secs)
    for nm, e in zip(twincode.effect_names(spec_fn), effects):
        p = stage.DefinePrim(f"{f}/Effects/{nm}", "Scope")
        p.CreateAttribute("fab:kind", T.String).Set(e["kind"])
        p.CreateAttribute("fab:expr", T.String).Set(str(e.get("expr", "x")))
        if e.get("param"):
            p.CreateAttribute("fab:param", T.String).Set(str(e["param"]))
        p.CreateRelationship("fab:state").SetTargets([Sdf.Path(f"{f}/State/{ident(e['state'])}")])
        p.CreateRelationship("fab:target").SetTargets([Sdf.Path(e["_path"])])
    if cables:
        from pxr import UsdShade
        looks = {}
        UsdGeom.Scope.Define(stage, f"{root}/Cables")
        for c in cables:
            m = UsdShade.Material.Define(stage, f"{root}/Cables/{c['id']}_look")
            sh = UsdShade.Shader.Define(stage, f"{root}/Cables/{c['id']}_look/preview")
            sh.CreateIdAttr("UsdPreviewSurface")
            sh.CreateInput("diffuseColor", T.Color3f).Set(Gf.Vec3f(*c["_color"]))
            sh.CreateInput("roughness", T.Float).Set(0.6)
            m.CreateSurfaceOutput().ConnectToSource(sh.ConnectableAPI(), "surface")
            looks[c["id"]] = m
            c["material"] = c["id"]
        cablelib.write_usd(stage, root, spec_fn, looks, twincode.effect_names(spec_fn), {}, 0)
        for q in hide:                                    # the source's own drawing of the cable, which cannot follow
            p = stage.GetPrimAtPath(info["src2out"](q))
            if not p:
                die(f"cable: hide {q}: not in the file")
            UsdGeom.Imageable(p).MakeInvisible()
    fp = stage.GetPrimAtPath(f)
    for k, v in prov.items():
        if v:
            fp.CreateAttribute(f"twin:source:{k}" if k in ("url", "author", "file") else f"twin:{k}", T.String).Set(str(v))
    if plan.get("view"):
        fp.CreateAttribute("twin:doc:view", T.String).Set(json.dumps(plan["view"]))
    rep = funcmeta.write_function_meta(stage, root, spec_fn, fps=FPS, substeps=SUBSTEPS, handmade_dir=None)
    stage.SetStartTimeCode(0)
    stage.SetEndTimeCode(0)
    stage.SetTimeCodesPerSecond(FPS)
    stage.SetFramesPerSecond(FPS)
    stage.GetRootLayer().Save()
    del stage
    return rep, [{k: v for k, v in e.items() if not k.startswith("_")} for e in effects]


def scenario(controls):
    out, t = [], 0.2
    slot = min(2.5, 18.0 / max(1, len(controls)))
    for c in controls:
        lo, hi = c["range"]
        d = c["default"]
        far = hi if abs(hi - d) >= abs(d - lo) else lo
        if c["kind"] in ("button", "toggle"):
            out += [{"t": round(t, 4), "control": c["id"], "value": far}, {"t": round(t + 0.7 * slot, 4), "control": c["id"], "value": d}]
        else:
            out += [{"t": round(t, 4), "control": c["id"], "value": d}, {"t": round(t + 0.4 * slot, 4), "control": c["id"], "value": far},
                    {"t": round(t + 0.8 * slot, 4), "control": c["id"], "value": d}]
        t += slot
    return out


def examples(td, usd, plan):
    """The plan's examples, then what operating each control changes, then the rest state: three at least, each with
    the figures the embedded Python gives (twin_doc then demands the same from the JavaScript)."""
    import twin_runtime as tr
    _, B = tr.read_twin(usd)
    out = [dict(e) for e in plan.get("examples", [])]
    have = {e["script"] for e in out}
    out += [e for e in td.auto_examples(B, limit=max(0, 4 - len(out))) if e["script"] not in have]
    sid = [s["id"] for s in B["states"]]
    if len(out) < 3 and sid:
        if all(s.startswith("extent_") for s in sid):
            for s, w in zip(sid, ("wide (X)", "deep (Y)", "tall (Z)")):
                fin, _, _ = td.run_script(B, "wait 0.5")
                out.append({"question_en": f"How {w} is it?", "script": "wait 0.5", "expect": {s: td.rnd(fin[s])}, "auto": True})
        for c in B["controls"]:
            if len(out) >= 3:
                break
            lo, hi = c["range"]
            mid = td.rnd((lo + hi) / 2, 4) if c["kind"] not in ("button", "toggle") else None
            script = f"set {c['id']} {td.fmt(mid)} over 0.5; wait 1" if mid is not None else f"hold {c['id']} 1"
            if script in have:
                continue
            try:
                fin, _, _ = td.run_script(B, script)
            except tr.TwinError:
                continue
            out.append({"question_en": f"Where does everything stand with {c['label'] or c['id']} half way?" if mid is not None else f"What does it show while {c['label'] or c['id']} is held?",
                        "script": script, "expect": {k: td.rnd(v) for k, v in list(fin.items())[:3] if v == v and abs(v) != float("inf")}, "auto": True})
        k = 0
        while len(out) < 3 and k < 3:
            w = (0.5, 2, 5)[k]
            k += 1
            fin, _, _ = td.run_script(B, f"wait {w}")
            out.append({"question_en": f"What is its state after {w} s untouched?", "script": f"wait {w}",
                        "expect": {s: td.rnd(fin[s]) for s in sid[:3] if fin[s] == fin[s]}, "auto": True})
    return out


def readme(pkg, tid, plan, spec, info, joints, bodies):
    L = [f"{plan['name']} ({tid})", "=" * (len(plan["name"]) + len(tid) + 3), "", spec["summary"], "",
         "ORIGIN AND LICENCE", "------------------"]
    s = plan.get("source", {})
    L += [f"Source file: {os.path.basename(info['file'])}" + (f", by {s['author']}" if s.get("author") else ""),
          f"URL: {s.get('url') or '-'}", f"Licence: {s.get('license') or 'not stated'} {s.get('license_url') or ''}".rstrip(),
          f"Attribution: {s.get('attribution') or '-'}", "", "CHANGES MADE BY THE CONVERSION", "------------------------------"]
    L += [f"* {c}" for c in spec["modified_list"]] + ["", "The geometry, UVs and textures are the source's: nothing was remodelled or repainted.", ""]
    L += ["BODIES AND JOINTS", "-----------------"]
    L += [f"* body {b}: {', '.join(p)}" for b, p in bodies.items()] or ["(nothing moves)"]
    for j in joints:
        L.append(f"* {j['id']}: {j['type']} {j['parent'] or 'base'} -> {j['child']}" + (
            f", axis {j['axis']}, anchor {j['anchor']} m, range {j['range']} {'deg' if j['type'] == 'revolute' else 'mm'}" if j["type"] != "fixed" else ""))
    L += ["", "CONTROLS", "--------"] + [f"* {c['id']} ({c['kind']}, '{c['label']}'): range {c['range']}, default {c['default']}. {c['desc']}" for c in plan["controls"]]
    L += ["", "STATES", "------"] + [f"* {x['id']} [{x.get('unit', '')}]: {x.get('desc', '')}" for x in plan["state"]]
    L += ["", "LAWS", "----"] + [f"* {b['target']} = {b['expr']}   ({b.get('kind', 'set')})   -- {b.get('desc', '')}" for b in plan["behaviors"]]
    L += ["", "What each control does and the figures behind it are the converter's reading of the object unless a source is cited.", "",
          "FILES", "-----", f"{tid}.usda          the function (open this one)", f"{tid}_scene.usdc    the source, flattened, in metres and Z up",
          "textures/           the source's textures", f"{tid}.usdz          the same, in one file", "spec.json  mcp.json  data/convert_report.json", ""]
    open(os.path.join(pkg, "README_EN.txt"), "w", encoding="utf-8").write("\n".join(L))


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--root")
    ap.add_argument("--max-texture", type=int, default=0)
    ap.add_argument("--no-usdz", action="store_true")
    ap.add_argument("--node", default="node")
    a = ap.parse_args()
    C.need_pxr()
    from pxr import Sdf, Usd, UsdUtils
    plan = json.load(open(a.plan, encoding="utf-8"))
    for k in ("id", "name"):
        if not plan.get(k):
            die(f"the plan needs {k!r}")
    for k in ("controls", "state", "behaviors", "effects"):
        plan.setdefault(k, [])
    tid = plan["id"]
    if C.ident(tid).lower() != tid:
        die("id: lowercase letters, digits and _ only")
    if shutil.which(a.node) is None:
        die("Node.js is needed (the function is checked in Python and in JavaScript): install node 18 or later")
    pkg = os.path.join(os.path.abspath(a.out), tid)
    if os.path.exists(pkg):
        shutil.rmtree(pkg)
    os.makedirs(os.path.join(pkg, "data"))
    # 1-3: the scene
    flat, info = flatten_source(a, plan)
    info["file"] = os.path.abspath(a.file)
    scene = build_scene(flat, info, tid)
    bodies, joints, notes = rig(scene, info, plan, tid)
    ensure_previews(scene, info)
    carry_textures(scene, pkg, a.file, a.max_texture, info)
    scene_path = os.path.join(pkg, f"{tid}_scene.usdc")
    scene.Export(scene_path)
    top = Sdf.Layer.CreateNew(os.path.join(pkg, f"{tid}.usda"))
    top.defaultPrim = tid
    top.pseudoRoot.SetInfo("metersPerUnit", 1.0)
    top.pseudoRoot.SetInfo("upAxis", "Z")
    top.subLayerPaths.append(f"./{tid}_scene.usdc")
    Sdf.CreatePrimInLayer(top, f"/{tid}").specifier = Sdf.SpecifierOver
    s = plan.get("source", {})
    changes = ["made a kami object: the source flattened into one layer, the function added (controls, states, laws, effects, documentation, MCP manifest)"] + info["changes"]
    prov = {"file": os.path.basename(a.file), "url": s.get("url", ""), "author": s.get("author", ""), "license": s.get("license", ""),
            "license_url": s.get("license_url", ""), "attribution": s.get("attribution", ""), "modified": "; ".join(changes)}
    top.documentation = (f"kami object {tid}: '{plan['name']}', converted from {os.path.basename(a.file)}"
                         + (f" by {s['author']}" if s.get("author") else "") + (f", licence {s['license']}" if s.get("license") else "")
                         + f". This layer holds the function over ./{tid}_scene.usdc. Changes: {prov['modified']}.")
    top.Save()
    usd = top.identifier
    del top
    from pxr import Gf
    chk = Usd.Stage.Open(usd)
    box1 = C.bbox_of(chk.GetDefaultPrim(), Gf.Matrix4d(1))
    del chk
    if info["box"] and box1:
        dev = max(abs(x - y) for p, q in zip(info["box"], box1) for x, y in zip(p, q))
        size = max(info["box"][1][i] - info["box"][0][i] for i in range(3))
        if dev > 1e-4 * max(size, 1e-3) + 2e-5:
            die(f"the rest pose moved by {dev:.6f} m in the conversion (box {box1} against {info['box']}): this is a bug, report it")
    # 4: the function
    if not plan["state"] and info["box"]:                 # nothing to compute: it still says how big it is
        for ax, i in zip("xyz", range(3)):
            plan["state"].append({"id": f"extent_{ax}_m", "unit": "m", "init": round(info["box"][1][i] - info["box"][0][i], 5),
                                  "desc": f"size along {ax.upper()} (constant; measured on the source's geometry)"})
    frep, effects = author_function(usd, tid, plan, info, joints, prov)
    summary = (plan.get("summary") or f"{plan['name']}.").rstrip()
    credit = " ".join(x for x in (f"Source: {s['attribution']}." if s.get("attribution") else "", f"Licence: {s['license']}." if s.get("license") else "") if x)
    spec = {"id": tid, "name": plan["name"], "summary": (summary + " " + credit).strip(),
            "overall_mm": [round((info["box"][1][i] - info["box"][0][i]) * 1000, 2) for i in range(3)] if info["box"] else None,
            "source": {"kind": "usd", "file": os.path.basename(a.file), **{k: s.get(k, "") for k in ("url", "author")}},
            "license": s.get("license", ""), "license_url": s.get("license_url", ""), "attribution": s.get("attribution", ""),
            "modified": prov["modified"], "modified_list": changes,
            "sources": plan.get("sources") or [{"id": "S1", "url": s.get("url", ""), "what": s.get("attribution") or f"the source file {os.path.basename(a.file)}"}],
            "controls": plan["controls"], "state": plan["state"], "behaviors": plan["behaviors"], "effects": effects,
            "bodies": [{"id": b, "prims": p} for b, p in bodies.items()],
            "joints": [{**{k: v for k, v in j.items() if k not in ("anchor", "source")}, **({"anchor": [x * 1000 for x in j["anchor"]]} if j.get("anchor") else {}),
                        **({"source_joint": j["source"]} if j.get("source") else {})} for j in joints],
            "scenario": plan.get("scenario") or scenario(plan["controls"]),
            "assumptions": ["What each control does, and every figure without a cited source, is the converter's reading of the object."] + plan.get("notes", []) + notes,
            "version": "1.0.0", "version_history": [{"version": "1.0.0", "date": now(), "kind": "build", "summary": f"Converted from {os.path.basename(a.file)} (usd-to-kami {VERSION})", "content_sha": ""}],
            "importer": {"tool": "usd-to-kami/convert.py", "version": VERSION, "date": now()}}
    json.dump(spec, open(os.path.join(pkg, "spec.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    # 5: documentation (examples run in Python and JS), MCP manifest, version
    import twin_doc as td
    import twin_mcp as tm
    import twin_version as tv
    cur = {"summary_en": spec["summary"], "summary_es": plan.get("summary_es") or spec["summary"],
           "howto_notes": plan.get("notes", []), "law_notes": plan.get("law_notes", []),
           "limits": plan.get("limits", []) + ["Forces, friction and contacts: the joints follow their laws kinematically."] + notes,
           "examples": plan.get("examples", []), "readout": plan.get("readout", []), "aliases": plan.get("aliases", {}), "sources": spec["sources"]}
    cur["examples"] = examples(td, usd, plan)
    td.load_curated = lambda pid, _c=cur: _c if pid == tid else {}
    td.package_usdz = lambda u: False
    dres = td.process(pkg)
    if not dres["written"]:
        bad = [r for r in dres["report"] if not r["ok"]]
        json.dump(dres["report"], open(os.path.join(pkg, "data", "examples_failed.json"), "w"), indent=1, default=str)
        die("examples failed (Python and JavaScript must agree with 'expect'): " + json.dumps(bad[:3], default=str)[:1500]
            + f"\n(at least 3 examples are needed; {len(dres['report'])} ran)")
    date = spec["version_history"][0]["date"]
    tv.version_of = lambda pid: ("1.0.0", date)
    tv._record_sha = lambda pid, ver, sha: None
    mres = tm.write_manifest(pkg)
    spec["version_history"][0]["content_sha"] = tv.content_sha(Sdf.Layer.FindOrOpen(usd))
    json.dump(spec, open(os.path.join(pkg, "spec.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    # nothing of this machine goes into the package (no folders, no user name): mcp.json names the two files only
    json.dump({"mcpServers": {f"twin-{tid}": {"command": "python3", "args": ["twin_mcp.py", f"{tid}.usda"]}}},
              open(os.path.join(pkg, "mcp.json"), "w"), indent=2)
    readme(pkg, tid, plan, spec, info, joints, bodies)
    usdz = False
    if not a.no_usdz:
        usdz = bool(UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(usd), os.path.join(pkg, f"{tid}.usdz")))
    rep = {"id": tid, "package": tid, "source": os.path.basename(info["file"]), "root": info["root"], "meters_per_unit": info["meters_per_unit"], "up_axis": info["up_axis"],
           "box_m": info["box"], "bodies": bodies, "joints": len(joints), "controls": len(plan["controls"]), "states": len(plan["state"]),
           "effects": len(effects), "examples": dres["examples"], "examples_passed": dres["passed"], "mcp_tools": mres.get("tools"),
           "textures": info["textures"], "textures_missing": info["textures_missing"], "usdz": usdz, "changes": changes, "notes": notes,
           "script_sha256": frep["sha256"], "date": now()}
    json.dump(rep, open(os.path.join(pkg, "data", "convert_report.json"), "w"), indent=1)
    # where things are on this machine is said here only, never written into the package
    print(json.dumps({**rep, "package": pkg, "source": info["file"],
                      "mcp_command": [sys.executable, os.path.join(C.ENGINE, "twin_mcp.py"), usd]}, indent=1))


if __name__ == "__main__":
    main()
