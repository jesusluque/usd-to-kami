"""The function of a twin INSIDE its USD: metadata and executable scripts (namespace `twin:`).

build.py writes the Function graph as prims (fab:*) and bakes one demo scenario. This adds, and only
adds, what is needed to run the object from the USD alone (tools/twin_runtime.py / .mjs):

  /<Obj>/Function      twin:api, twin:fps, twin:substeps, twin:script:python, twin:script:js (full source,
                       same contract: init / step / effects), twin:script:sha256, twin:script:generated
  Function/State/<s>   twin:id, twin:init, twin:min, twin:max, twin:type; fab:value gets its default (= init)
  Function/Controls/<c> twin:id, twin:default
  Function/Effects/<e> twin:color (linear), twin:nits, twin:scaleBase (m), rels twin:hueState / twin:saturationState
  /<Obj>/Function      twin:compat (JSON), only when fab/objects/<id>/twin_compat.json exists (fablib/twincompat.py)
  /<Obj>/Function      twin:sound (JSON {sound_api, sources}), only when fab/objects/<id>/twin_sound.json exists
                       (fablib/twinsound.py; docs/SPEC.md 9a)

build() calls write_function_meta() for every new object. For a package that already exists:

    fab/.venv/bin/python fab/fablib/funcmeta.py package/<id> [...]      (in place, from its spec.json; no
                                                                           geometry rebuild; .usdz regenerated)
"""
import json
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from fablib import twincode, cable as _cable
else:
    from . import twincode, cable as _cable

HANDMADE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "handmade")


def _hex_lin(h):
    h = str(h).lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    rgb = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    return [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]


def write_function_meta(stage, root, spec, fps=30, substeps=20, handmade_dir=HANDMADE):
    """Adds the twin: attributes to an authored stage. Never changes an existing attribute's value."""
    from pxr import Gf, Sdf, UsdGeom
    T = Sdf.ValueTypeNames
    ident = twincode.ident
    fn = stage.GetPrimAtPath(f"{root}/Function")
    if not fn:
        return None
    eprims = {}
    ep = fn.GetChild("Effects")
    for p in (ep.GetChildren() if ep else []):
        head = p.GetName().split("_")[0]
        if head[:1] == "e" and head[1:].isdigit():
            eprims[int(head[1:])] = p
    names = [eprims[k].GetName() if k in eprims else n for k, n in enumerate(twincode.effect_names(spec))]
    py, js, generated = twincode.scripts(spec, handmade_dir, names)
    fn.CreateAttribute("twin:api", T.Int).Set(twincode.API_VERSION)
    fn.CreateAttribute("twin:fps", T.Int).Set(int(fps))
    fn.CreateAttribute("twin:substeps", T.Int).Set(int(substeps))
    fn.CreateAttribute("twin:script:python", T.String).Set(py)
    fn.CreateAttribute("twin:script:js", T.String).Set(js)
    fn.CreateAttribute("twin:script:sha256", T.String).Set(twincode.sha256(py, js))
    fn.CreateAttribute("twin:script:generated", T.Bool).Set(bool(generated))
    fn.CreateAttribute("twin:contract", T.String).Set(
        "init() -> state; step(state, controls, t, dt) -> state; effects(state, controls, t) -> {effect prim: value}")
    for s in spec.get("state", []):
        p = stage.GetPrimAtPath(f"{root}/Function/State/{ident(s['id'])}")
        if not p:
            continue
        init = float(s.get("init", 0.0) or 0.0)
        p.CreateAttribute("twin:id", T.String).Set(str(s["id"]))
        p.CreateAttribute("twin:init", T.Double).Set(init)
        for k in ("min", "max"):
            if s.get(k) is not None:
                p.CreateAttribute(f"twin:{k}", T.Double).Set(float(s[k]))
        p.CreateAttribute("twin:type", T.Token).Set("bool" if str(s.get("unit", "")) == "bool" else "float")
        va = p.GetAttribute("fab:value")
        if va and va.Get() is None:
            va.Set(init)                               # the default; the baked samples stay
    for c in spec.get("controls", []):
        p = stage.GetPrimAtPath(f"{root}/Function/Controls/{ident(c['id'])}")
        if not p:
            continue
        p.CreateAttribute("twin:id", T.String).Set(str(c["id"]))
        p.CreateAttribute("twin:default", T.Double).Set(float(c.get("default", 0) or 0))
    for k, e in enumerate(spec.get("effects", [])):
        p = eprims.get(k)
        if not p:
            continue
        kind = e["kind"]
        if kind in ("emissive", "color"):
            p.CreateAttribute("twin:color", T.Color3f).Set(Gf.Vec3f(*_hex_lin(e.get("color", "#ffffff"))))
            p.CreateAttribute("twin:nits", T.Double).Set(float(e.get("nits", 100.0)))
        elif kind == "emissive_texture":
            p.CreateAttribute("twin:nits", T.Double).Set(float(e.get("nits", 1.0)))
            for key, rel in (("hue_state", "twin:hueState"), ("saturation_state", "twin:saturationState")):
                if e.get(key):
                    p.CreateRelationship(rel).SetTargets([Sdf.Path(f"{root}/Function/State/{ident(e[key])}")])
        elif kind == "cable":                  # deformable cable (fablib.cable): where its nodes are, how to mesh them
            c = next((c for c in spec.get("cables", []) if c["id"] == e["target"]), None)
            if c:
                _cable.meta(p, spec, c)
        elif kind == "scale":
            t = p.GetRelationship("fab:target").GetTargets()
            m = UsdGeom.Mesh(stage.GetPrimAtPath(t[0])) if t else None
            pts = m.GetPointsAttr().Get() if m else None
            if pts:
                p.CreateAttribute("twin:scaleBase", T.Double).Set(float(min(q[2] for q in pts)))
    rep = {"python": len(py), "js": len(js), "generated": generated, "sha256": twincode.sha256(py, js)}
    try:                                       # the compat layer, when fab/objects/<id>/twin_compat.json declares one
        if __package__ in (None, ""):
            from fablib import twincompat as _tc
        else:
            from . import twincompat as _tc
        decl = _tc.embed(stage, root, spec.get("id", ""))
        if decl is not None:
            rep["compat"] = sorted(decl["predicates"])
    except Exception as e:  # noqa: BLE001  -- never breaks a build; tools/twin_test.py gates the layer
        print(f"funcmeta: twin:compat not embedded: {type(e).__name__}: {e}", file=sys.stderr)
        rep["compat_error"] = f"{type(e).__name__}: {e}"
    try:                                       # the sound, when fab/objects/<id>/twin_sound.json declares one
        if __package__ in (None, ""):
            from fablib import twinsound as _ts
        else:
            from . import twinsound as _ts
        decl = _ts.embed(stage, root, spec.get("id", ""))
        if decl is not None:
            rep["sound"] = [s["id"] for s in decl["sources"]]
    except Exception as e:  # noqa: BLE001  -- never breaks a build; tools/twin_test.py gates the sound
        print(f"funcmeta: twin:sound not embedded: {type(e).__name__}: {e}", file=sys.stderr)
        rep["sound_error"] = f"{type(e).__name__}: {e}"
    return rep


def upgrade_package(pkg):
    """An existing package, in place: twin: attributes from its spec.json, then its .usdz again."""
    from pxr import Sdf, Usd, UsdUtils
    pkg = os.path.abspath(pkg)
    spec = json.load(open(os.path.join(pkg, "spec.json")))
    usd = os.path.join(pkg, f"{spec['id']}.usda")
    stage = Usd.Stage.Open(usd)
    root = str(stage.GetDefaultPrim().GetPath())
    rep = write_function_meta(stage, root, spec, fps=int(round(stage.GetTimeCodesPerSecond() or 30)))
    stage.GetRootLayer().Save()
    del stage
    usdz = os.path.join(pkg, f"{spec['id']}.usdz")
    rep["usdz"] = bool(UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(usd), usdz))
    rep["id"] = spec["id"]
    return rep


if __name__ == "__main__":
    for d in sys.argv[1:]:
        print(json.dumps(upgrade_package(d)), flush=True)
