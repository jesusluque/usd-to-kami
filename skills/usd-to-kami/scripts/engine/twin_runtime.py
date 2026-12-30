#!/usr/bin/env python3
# Copyright (c) 2026 Lucab Ltd.
"""Twin runtime: runs the function a digital twin carries INSIDE its USD, for new input.

A twin is a USD stage whose /<Obj>/Function prim holds its controls, states and effects and,
as string attributes, the source of its function in two languages with one contract
(`twin:script:python`, `twin:script:js`, twin:api 1):

    init() -> state        step(state, controls, t, dt) -> state        effects(state, controls, t) -> values

This runtime reads everything from the USD (no spec, no side files), checks the embedded Python
against an AST whitelist (no import, no attribute access, no dunder names, empty builtins; only
the twin API below), runs it for an input script of user actions -- or hands the embedded JS to
twin_runtime.mjs under Node, same timeline -- and writes the result back as USD:

    twin_anim.usda          a layer over the twin: time samples for controls, states and every effect
                            (visibility, emissive, material params, screen textures, lights, fill
                            scale, body transforms by forward kinematics over the USD joints)
    twin_anim_yup.usda      the same turned Y up
    frames/twin_frame_<n>.usda, twin_final_yup.usda   one frozen frame each (defaults, Y up)
    state.csv, state.json   controls and states over time

    twin_runtime.py TWIN.usda --list
    twin_runtime.py TWIN.usda --out DIR --script "0.5 press ON; +0.2 type 12+3=" [--runtime js]
    twin_runtime.py TWIN.usda --out DIR --live      (actions on stdin, twin_live.usda rewritten after each)

Input script: one action per line (or ';' between them): [<seconds> | +<seconds after the last action>]
then  press <control> [seconds] | hold <control> <seconds> | set <control> <value> [over <seconds>] |
toggle <control> | release <control> | type <keys> [gap] | wait <seconds> | key <control> <value>.
A control is its id or the label printed on it; with no time an action follows the last one by 0.15 s.

Twin API v1 (both languages): min max abs pow exp log sqrt sin cos tanh asin acos atan floor clamp
lerp smoothstep hstep num, constants pi nan inf (hstep(x): 1 when x > 0).
"""
import argparse
import ast
import csv
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


# ------------------------------------------------------------------ the twin API (v1), Python side
def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return v if math.isfinite(v) else 0.0


def _pow(a, b):
    try:
        r = math.pow(float(a), float(b))
    except (ValueError, OverflowError, ZeroDivisionError, TypeError):
        return math.nan
    return r if math.isfinite(r) else math.nan


def _smoothstep(a, b, x):
    if b == a:
        return 1.0 if x >= a else 0.0
    u = min(max((x - a) / (b - a), 0.0), 1.0)
    return u * u * (3 - 2 * u)


API = {
    "min": min, "max": max, "abs": abs, "pow": _pow,
    "exp": lambda x: math.exp(min(x, 700)), "log": lambda x: math.log(max(x, 1e-300)),
    "sqrt": lambda x: math.sqrt(max(x, 0.0)), "sin": math.sin, "cos": math.cos, "tanh": math.tanh,
    "asin": lambda x: math.asin(min(max(x, -1.0), 1.0)), "acos": lambda x: math.acos(min(max(x, -1.0), 1.0)),
    "atan": math.atan, "floor": lambda x: float(math.floor(x)),
    "clamp": lambda x, a, b: min(max(x, a), b), "lerp": lambda a, b, u: a + (b - a) * u,
    "smoothstep": _smoothstep, "hstep": lambda x: 1.0 if x > 0 else 0.0, "num": _num,
    "pi": math.pi, "nan": math.nan, "inf": math.inf,
}

PY_ALLOWED = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Assign, ast.AugAssign, ast.If, ast.For,
    ast.While, ast.Break, ast.Continue, ast.Pass, ast.Expr, ast.Name, ast.Load, ast.Store, ast.Constant,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call, ast.Dict, ast.List, ast.Tuple,
    ast.Subscript, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.FloorDiv, ast.USub, ast.UAdd,
    ast.Not, ast.And, ast.Or, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq, ast.In, ast.NotIn)


class TwinError(Exception):
    pass


def validate_python(src):
    """The embedded Python as a checked, compiled module. Raises TwinError on anything off the whitelist."""
    try:
        tree = ast.parse(src, "<twin:script:python>", "exec")
    except SyntaxError as e:
        raise TwinError(f"twin script (python): syntax error line {e.lineno}: {e.msg}")
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    for node in ast.walk(tree):
        where = f"line {getattr(node, 'lineno', '?')}"
        if not isinstance(node, PY_ALLOWED):
            raise TwinError(f"twin script (python): {type(node).__name__} is not allowed ({where})")
        if isinstance(node, ast.FunctionDef) and (node.decorator_list or node.args.defaults or node.args.kw_defaults
                                                  or node.args.vararg or node.args.kwarg or node.args.kwonlyargs):
            raise TwinError(f"twin script (python): decorators, defaults and star arguments are not allowed ({where})")
        name = node.id if isinstance(node, ast.Name) else node.name if isinstance(node, ast.FunctionDef) else \
            node.arg if isinstance(node, ast.arg) else None
        if name is not None and "__" in name:
            raise TwinError(f"twin script (python): name {name!r} is not allowed ({where})")
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float, str, bool, type(None))):
                raise TwinError(f"twin script (python): constant {node.value!r} is not allowed ({where})")
            if isinstance(node.value, str) and "__" in node.value:
                raise TwinError(f"twin script (python): string {node.value!r} is not allowed ({where})")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise TwinError(f"twin script (python): only plain calls of named functions are allowed ({where})")
            if node.func.id not in API and node.func.id not in defined:
                raise TwinError(f"twin script (python): unknown function {node.func.id!r} ({where})")
    for n in tree.body:
        if not isinstance(n, (ast.FunctionDef, ast.Assign, ast.Expr)):
            raise TwinError(f"twin script (python): {type(n).__name__} at module level is not allowed")
    missing = {"init", "step", "effects"} - defined
    if missing:
        raise TwinError(f"twin script (python): missing function(s) {sorted(missing)}")
    return compile(tree, "<twin:script:python>", "exec")


def load_python(src):
    env = {"__builtins__": {}}
    env.update(API)
    exec(validate_python(src), env)           # checked AST only, empty builtins
    return env["init"], env["step"], env["effects"]


# ------------------------------------------------------------------ reading the twin from USD
def _get(prim, name, default=None):
    a = prim.GetAttribute(name)
    if a and a.HasAuthoredValue():
        v = a.Get()
        if v is not None:
            return v
    return default


def _rel(prim, name):
    r = prim.GetRelationship(name)
    t = r.GetTargets() if r else []
    return t[0] if t else None


def read_twin(path):
    """(stage, block): everything the runtime needs, read from the USD alone."""
    from pxr import Usd, UsdGeom
    stage = Usd.Stage.Open(path)
    if not stage:
        raise TwinError(f"cannot open {path}")
    root = stage.GetDefaultPrim()
    if not root:
        raise TwinError(f"{path}: no default prim")
    fn = root.GetChild("Function")
    if not fn:
        raise TwinError(f"{path}: no {root.GetPath()}/Function prim: not a functional twin")
    py, js = _get(fn, "twin:script:python"), _get(fn, "twin:script:js")
    if not py and not js:
        raise TwinError(f"{path}: /Function carries no twin:script:* (upgrade it: fab/fablib/funcmeta.py <package dir>)")
    B = {"path": os.path.abspath(path), "root": str(root.GetPath()), "name": root.GetName(),
         "api": int(_get(fn, "twin:api", 1)), "fps": int(_get(fn, "twin:fps", 30)),
         "substeps": int(_get(fn, "twin:substeps", 20)), "python": py or "", "js": js or "",
         "sha256": _get(fn, "twin:script:sha256", ""), "generated": bool(_get(fn, "twin:script:generated", True)),
         "upAxis": str(UsdGeom.GetStageUpAxis(stage)), "metersPerUnit": UsdGeom.GetStageMetersPerUnit(stage),
         "rootOps": [str(x) for x in (_get(root, "xformOpOrder") or [])],
         "controls": [], "states": [], "effects": [], "joints": [], "bodies": []}
    if B["sha256"] and hashlib.sha256((B["python"] + "\n" + B["js"]).encode()).hexdigest() != B["sha256"]:
        raise TwinError(f"{path}: twin:script:sha256 does not match the embedded scripts")
    sid = {}
    for p in fn.GetChild("State").GetChildren():
        i = str(_get(p, "twin:id", p.GetName()))
        sid[p.GetPath()] = i
        B["states"].append({"id": i, "prim": str(p.GetPath()), "unit": str(_get(p, "fab:unit", "")),
                            "init": _get(p, "twin:init"), "min": _get(p, "twin:min"), "max": _get(p, "twin:max"),
                            "desc": str(_get(p, "fab:desc", ""))})
    for p in fn.GetChild("Controls").GetChildren():
        rg = _get(p, "fab:range", (0.0, 1.0))
        j = _rel(p, "fab:joint")
        d = _get(p, "twin:default")
        if d is None:
            a = p.GetAttribute("fab:value")
            d = a.Get() if a else 0.0
        B["controls"].append({"id": str(_get(p, "twin:id", p.GetName())), "prim": str(p.GetPath()),
                              "kind": str(_get(p, "fab:kind", "slider")), "label": str(_get(p, "fab:label", "")),
                              "desc": str(_get(p, "fab:desc", "")), "default": float(d or 0.0),
                              "range": [float(rg[0]), float(rg[1])], "joint": j.name if j else None})
    for p in fn.GetChild("Effects").GetChildren():
        tgt, st = _rel(p, "fab:target"), _rel(p, "fab:state")
        col = _get(p, "twin:color")
        hs, ss = _rel(p, "twin:hueState"), _rel(p, "twin:saturationState")
        B["effects"].append({"name": p.GetName(), "kind": str(_get(p, "fab:kind", "")), "target": str(tgt) if tgt else None,
                             "state": sid.get(st), "color": [float(x) for x in col] if col is not None else None,
                             "nits": _get(p, "twin:nits"), "param": _get(p, "fab:param"),
                             "hue": sid.get(hs), "sat": sid.get(ss), "scaleBase": _get(p, "twin:scaleBase"),
                             "follow": [str(x) for x in (p.GetRelationship("fab:follow").GetTargets()
                                                         if p.GetRelationship("fab:follow") else [])]})
        if B["effects"][-1]["kind"] == "cable":                   # a cable: its nodes live in the state under `key`
            cm = _get(p, "twin:cable:mesh")
            B["effects"][-1]["cable"] = {"key": str(_get(p, "twin:cable:key", "")), "mesh": json.loads(cm) if cm else None}
        if B["effects"][-1]["kind"] == "polyline":                # a drawn line: its polyline lives in the state under `key`
            pm = _get(p, "twin:polyline:mesh")
            B["effects"][-1]["polyline"] = {"key": str(_get(p, "twin:polyline:key", "")), "mesh": json.loads(pm) if pm else None}
    joints = root.GetChild("Joints")
    for p in (joints.GetChildren() if joints else []):
        typ = _get(p, "fab:type")
        b0, b1 = _rel(p, "physics:body0"), _rel(p, "physics:body1")
        if not typ or typ == "fixed" or not b0 or not b1:
            continue
        q = _get(p, "physics:localRot0")
        w, (x, y, z) = (q.GetReal(), q.GetImaginary()) if q is not None else (1.0, (0.0, 0.0, 0.0))
        ax = [1 - 2 * (y * y + z * z), 2 * (x * y + w * z), 2 * (x * z - w * y)]     # the rotated +X
        n = math.sqrt(sum(a * a for a in ax)) or 1.0
        k = 1000.0 if typ == "prismatic" else 1.0                                     # limits in spec units (mm / deg)
        lo, hi = _get(p, "physics:lowerLimit"), _get(p, "physics:upperLimit")
        B["joints"].append({"id": p.GetName(), "type": str(typ), "parent": b0.name, "child": b1.name,
                            "anchor": [float(a) for a in _get(p, "physics:localPos0", (0, 0, 0))],
                            "axis": [a / n for a in ax], "rest": float(_get(p, "fab:rest", 0.0)),
                            "pitch": float(_get(p, "fab:pitch", 0.0)),
                            "range": [lo * k, hi * k] if lo is not None and hi is not None else None})
    bodies = root.GetChild("Bodies")
    for p in (bodies.GetChildren() if bodies else []):
        if p.GetAttribute("xformOp:transform"):
            B["bodies"].append(p.GetName())
    return stage, B


# ------------------------------------------------------------------ the input script -> control keys
ALIASES = {"-": "−-", "*": "×*xX", "/": "÷/", ".": "•·.", "x": "×", "X": "×"}
STEP_KINDS = ("button", "toggle")
PRESS = 0.15
FRAME_EPS = 1e-6            # of a frame: absorbs float noise in seconds * fps (3.3 * 30 = 98.99999999999999)


def frames_for(seconds, fps):
    """THE frame-count convention for running `seconds` simulated seconds, shared by twin_runtime (evaluate),
    twin_doc / twin_ask (run_script, the twin:examples expectations) and twin_mcp (run_script, advance, control
    tools, ask): after frame 0 (t = 0) the run takes floor(seconds * fps) more frames, so it ends on the last
    frame boundary at or before `seconds` (t_end = floor(seconds * fps) / fps). A run from t = 0 therefore has
    frames_for(seconds, fps) + 1 frames in all, frame 0 included."""
    x = float(seconds) * fps
    return int(math.floor(x + FRAME_EPS)) if x > 0 else 0


def find_control(B, word, single=False):
    cs = B["controls"]
    for c in cs:
        if c["id"] == word:
            return c
    for test in (lambda c, w: c["label"] == w, lambda c, w: c["label"].lower() == w.lower(),
                 lambda c, w: c["id"].lower() == w.lower(),
                 lambda c, w: c["id"].lower() in ("k" + w.lower(), "k_" + w.lower(), "btn_" + w.lower(), "key_" + w.lower())):
        for w in [word] + (list(ALIASES.get(word, "")) if len(word) == 1 else []):
            for c in cs:
                if test(c, w):
                    return c
    raise TwinError(f"no control {word!r} in this twin (controls: {', '.join(c['id'] for c in cs)})")


def parse_actions(B, text="", items=None):
    """Input script -> ({control id: [(t, value)]}, end time, resolved actions)."""
    keys, cur, log = {}, {c["id"]: c["default"] for c in B["controls"]}, []
    state = {"cursor": 0.0, "end": 0.0}

    def key(c, t, v):
        keys.setdefault(c["id"], []).append((float(t), float(v)))
        cur[c["id"]] = float(v)
        state["end"] = max(state["end"], float(t))

    def setv(c, t, v, over=None):
        if c["kind"] in STEP_KINDS:
            key(c, t, v)
            return t
        d = 0.1 if over is None else max(float(over), 1e-3)
        key(c, t, cur[c["id"]])
        key(c, t + d, v)
        return t + d

    def press(c, t, d):
        lo, hi = c["range"]
        back = c["default"] if c["kind"] != "toggle" else lo
        if c["kind"] in STEP_KINDS:
            key(c, t, hi)
            key(c, t + d, back)
            return t + d
        t1 = setv(c, t, hi, 0.05)
        key(c, max(t + d, t1), hi)
        return setv(c, max(t + d, t1), back, 0.05)

    def act(t, verb, args):
        verb = verb.lower()
        if verb in ("press", "hold", "tap"):
            c = find_control(B, args[0])
            d = float(args[1]) if len(args) > 1 else PRESS
            end = press(c, t, d)
            log.append({"t": t, "action": "press", "control": c["id"], "duration": d})
        elif verb == "set":
            c = find_control(B, args[0])
            over = float(args[3]) if len(args) > 3 and args[2].lower() == "over" else None
            end = setv(c, t, float(args[1]), over)
            log.append({"t": t, "action": "set", "control": c["id"], "value": float(args[1])})
        elif verb == "key":
            c = find_control(B, args[0])
            key(c, t, float(args[1]))
            end = t
            log.append({"t": t, "action": "key", "control": c["id"], "value": float(args[1])})
        elif verb == "release":
            c = find_control(B, args[0])
            end = setv(c, t, c["default"])
            log.append({"t": t, "action": "release", "control": c["id"]})
        elif verb == "toggle":
            c = find_control(B, args[0])
            lo, hi = c["range"]
            v = lo if cur[c["id"]] > (lo + hi) / 2 else hi
            end = setv(c, t, v)
            log.append({"t": t, "action": "toggle", "control": c["id"], "value": v})
        elif verb == "type":
            gap = PRESS
            word = " ".join(args)
            if len(args) > 1:
                try:
                    gap, word = float(args[-1]), " ".join(args[:-1])
                except ValueError:
                    pass
            end = t
            for ch in word.strip("\"'"):
                if ch.isspace():
                    continue
                c = find_control(B, ch)
                end = press(c, end, PRESS) + gap
                log.append({"t": round(end - gap - PRESS, 6), "action": "press", "control": c["id"], "duration": PRESS})
        elif verb == "wait":
            end = t + (float(args[0]) if args else 0.0)
        else:
            raise TwinError(f"unknown action {verb!r} (press, hold, set, toggle, release, type, wait, key)")
        state["cursor"] = end
        state["end"] = max(state["end"], end)

    for raw in text.replace(";", "\n").splitlines():
        line = raw.split("#")[0].strip() if not raw.strip().startswith("type") and " type " not in raw else raw.strip()
        if not line:
            continue
        w = line.split()
        t = state["cursor"] + (PRESS if log else 0.0)      # no time given: a key's gap after the last action
        try:
            if w[0].startswith("+"):
                t, w = state["cursor"] + float(w[0][1:]), w[1:]
            else:
                t, w = float(w[0]), w[1:]
        except ValueError:
            pass
        if not w:
            raise TwinError(f"no action in line {raw!r}")
        try:
            act(t, w[0], w[1:])
        except (IndexError, ValueError) as e:
            raise TwinError(f"cannot read line {raw!r}: {e}")
    for it in items or []:
        t = float(it.get("t", state["cursor"]))
        if "action" in it:
            args = [str(it["control"])] if "control" in it else []
            if it["action"] == "type":
                args = [str(it.get("text", ""))]
            elif it["action"] in ("set", "key"):
                args += [str(it.get("value", 1))] + (["over", str(it["over"])] if "over" in it else [])
            elif "duration" in it:
                args.append(str(it["duration"]))
            act(t, it["action"], args)
        else:
            act(t, "key", [str(it["control"]), str(it["value"])])
    for k in keys:
        keys[k].sort(key=lambda kv: kv[0])
    return keys, state["end"], log


def read_script_file(path):
    """(text, items) of a .txt (script lines), .json (list of actions or raw keys) or .csv (t,control,value)."""
    if path.endswith(".json"):
        d = json.load(open(path))
        return "", d.get("actions", d.get("scenario", [])) if isinstance(d, dict) else d
    if path.endswith(".csv"):
        rows = [r for r in csv.reader(open(path)) if r and not r[0].startswith("#")]
        if rows and not rows[0][0].replace(".", "").replace("-", "").isdigit():
            rows = rows[1:]
        return "", [{"t": float(r[0]), "control": r[1].strip(), "value": float(r[2])} for r in rows]
    return open(path).read(), None


def control_at(c, k, t):
    """The control's value at t (func.py's rule: buttons and toggles step, the rest ramp)."""
    if not k:
        return c["default"]
    if t <= k[0][0]:
        return k[0][1] if t >= k[0][0] else c["default"]
    step = c["kind"] in STEP_KINDS
    for i in range(len(k) - 1):
        t0, v0 = k[i]
        t1, v1 = k[i + 1]
        if t0 <= t <= t1:
            if step:
                return v0
            return v0 + (v1 - v0) * (t - t0) / max(t1 - t0, 1e-9)
    return k[-1][1]


# ------------------------------------------------------------------ running
def _arr_key(e):
    """The state key of an effect fed by an array in the state (cable nodes, polyline), else None."""
    a = e.get("cable") or e.get("polyline")
    return a["key"] if a and a.get("key") else None


def run_python(B, keys, n, fps, substeps):
    init, step, effects = load_python(B["python"])
    C = B["controls"]
    S = dict(init())
    order = [s["id"] for s in B["states"]]
    dt = 1.0 / (fps * substeps)
    out = {"T": [], "C": {c["id"]: [] for c in C}, "X": {i: [] for i in order}, "E": {e["name"]: [] for e in B["effects"]}}
    cab = [(e["name"], _arr_key(e)) for e in B["effects"] if _arr_key(e)]
    if cab:
        out["K"] = {nm: [] for nm, _ in cab}                 # cable nodes (m, flat xyz) / polylines (mm) per frame
    kc = [(c, keys.get(c["id"])) for c in C]
    t = 0.0
    for i in range(n):
        for _ in range(substeps if i else 1):
            S = step(S, {c["id"]: control_at(c, k, t) for c, k in kc}, t, dt)
            if i:
                t += dt
        t = i / fps
        cv = {c["id"]: control_at(c, k, t) for c, k in kc}
        out["T"].append(t)
        for k, v in cv.items():
            out["C"][k].append(v)
        for k in order:
            out["X"][k].append(float(S[k]))
        ev = effects(S, cv, t)
        for e in B["effects"]:
            out["E"][e["name"]].append(float(ev.get(e["name"], 0.0)))
        for nm, key in cab:
            out["K"][nm].append([float(v) for v in (S.get(key) or [])])
    return out


def run_js(B, keys, n, fps, substeps, node="node"):
    exe = shutil.which(node)
    if not exe:
        raise TwinError(f"no '{node}' on PATH: the JS runtime needs Node (or run the core of twin_runtime.mjs in QuickJS)")
    if not B["js"]:
        raise TwinError("this twin carries no twin:script:js")
    req = {"js": B["js"], "controls": [{"id": c["id"], "kind": c["kind"], "default": c["default"]} for c in B["controls"]],
           "states": [s["id"] for s in B["states"]], "effects": [e["name"] for e in B["effects"]],
           "keys": {k: [list(x) for x in v] for k, v in keys.items()}, "frames": n, "fps": fps, "substeps": substeps}
    cab = [{"name": e["name"], "key": _arr_key(e)} for e in B["effects"] if _arr_key(e)]
    if cab:
        req["cables"] = cab
    r = subprocess.run([exe, os.path.join(HERE, "twin_runtime.mjs")], input=json.dumps(req).encode(), capture_output=True)
    if r.returncode != 0:
        raise TwinError("twin script (js): " + r.stderr.decode(errors="replace").strip()[-800:])
    R = json.loads(r.stdout)
    for grp in ("C", "X", "E"):
        R[grp] = {k: [float(x) for x in v] for k, v in R[grp].items()}
    R["T"] = [float(x) for x in R["T"]]
    if "K" in R:
        R["K"] = {k: [[float(x) for x in f] for f in v] for k, v in R["K"].items()}
    return R


# ------------------------------------------------------------------ cables: centreline nodes -> deforming tube mesh
# Same arithmetic as cableMesh() in twin_runtime.mjs (fixed topology: rings x sides + 2 cap centres). M = the
# effect's twin:cable:mesh JSON: n (nodes), turns (0 = straight), spt (rings per turn, or per segment if straight),
# rho (coil mean radius m), rw (tube radius m), sides, L0 / Lmax (centreline length retracted / at full extension, m),
# shrink (coil radius loss at full extension, fraction), ramp (turns over which the coil radius grows from the ends).
def cable_rings(M):
    return int(M["turns"] * M["spt"]) + 1 if M.get("turns") else int((M["n"] - 1) * M["spt"]) + 1


def cable_topology(M):
    """(faceVertexCounts, faceVertexIndices) of the cable mesh: quads ring to ring, triangle fans at both ends."""
    R, S = cable_rings(M), int(M["sides"])
    counts, idx = [], []
    for k in range(R - 1):
        for j in range(S):
            a, b = k * S + j, k * S + (j + 1) % S
            counts.append(4)
            idx += [a, b, b + S, a + S]
    c0, c1, last = R * S, R * S + 1, (R - 1) * S
    for j in range(S):
        counts += [3, 3]
        idx += [c0, (j + 1) % S, j, c1, last + j, last + (j + 1) % S]
    return counts, idx


def _unit3(x, y, z):
    n = math.sqrt(x * x + y * y + z * z)
    return (x / n, y / n, z / n) if n > 1e-15 else (0.0, 0.0, 0.0)


def _transport(P):
    """Tangents and parallel-transported normals along a polyline [(x, y, z)] (no twist: minimal rotation)."""
    m = len(P)
    T, N = [], []
    for k in range(m):
        a, b = P[max(k - 1, 0)], P[min(k + 1, m - 1)]
        T.append(_unit3(b[0] - a[0], b[1] - a[1], b[2] - a[2]))
    t = T[0]
    r = (0.0, 0.0, 1.0) if abs(t[2]) < 0.9 else (1.0, 0.0, 0.0)
    d = r[0] * t[0] + r[1] * t[1] + r[2] * t[2]
    n = _unit3(r[0] - d * t[0], r[1] - d * t[1], r[2] - d * t[2])
    for k in range(m):
        t = T[k]
        d = n[0] * t[0] + n[1] * t[1] + n[2] * t[2]
        q = _unit3(n[0] - d * t[0], n[1] - d * t[1], n[2] - d * t[2])
        if q != (0.0, 0.0, 0.0):
            n = q
        N.append(n)
    return T, N


def cable_mesh(M, xs):
    """Mesh points [(x, y, z)] (m) of a cable for its centreline nodes xs (flat [x0, y0, z0, x1, ...], m).
    The centreline is a Catmull-Rom curve through the nodes, sampled at equal arc length (a coil keeps its number of
    turns, so its turns open up when stretched); the coil and the tube around it use parallel-transport frames."""
    n = int(M["n"])
    P = [(xs[3 * i], xs[3 * i + 1], xs[3 * i + 2]) for i in range(n)]
    S = [0.0]
    for i in range(1, n):
        a, b = P[i - 1], P[i]
        dx, dy, dz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        S.append(S[-1] + math.sqrt(dx * dx + dy * dy + dz * dz))
    L = S[-1]
    R = cable_rings(M)
    C = []
    i = 0
    for k in range(R):
        s = L * k / (R - 1)
        while i < n - 2 and S[i + 1] < s:
            i += 1
        u = (s - S[i]) / max(S[i + 1] - S[i], 1e-15)
        u = min(max(u, 0.0), 1.0)
        p0, p1, p2, p3 = P[max(i - 1, 0)], P[i], P[i + 1], P[min(i + 2, n - 1)]
        u2, u3 = u * u, u * u * u
        C.append(tuple(0.5 * (2 * p1[j] + (p2[j] - p0[j]) * u + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * u2
                              + (3 * p1[j] - p0[j] - 3 * p2[j] + p3[j]) * u3) for j in range(3)))
    turns = float(M.get("turns") or 0.0)
    if turns > 0:
        T, N = _transport(C)
        span = max(float(M["Lmax"]) - float(M["L0"]), 1e-9)
        ext = min(max((L - float(M["L0"])) / span, 0.0), 1.0)
        rho = float(M["rho"]) * (1.0 - float(M.get("shrink", 0.0)) * ext)
        spt = float(M["spt"])
        ramp = max(float(M.get("ramp", 1.0)) * spt, 1.0)
        H = []
        for k in range(R):
            t, nn = T[k], N[k]
            b = (t[1] * nn[2] - t[2] * nn[1], t[2] * nn[0] - t[0] * nn[2], t[0] * nn[1] - t[1] * nn[0])
            f = rho * min(1.0, k / ramp, (R - 1 - k) / ramp)
            ph = 2.0 * math.pi * k / spt
            c, sn = math.cos(ph), math.sin(ph)
            H.append(tuple(C[k][j] + f * (c * nn[j] + sn * b[j]) for j in range(3)))
    else:
        H = C
    T, N = _transport(H)
    sides, rw = int(M["sides"]), float(M["rw"])
    out = []
    for k in range(R):
        t, nn = T[k], N[k]
        b = (t[1] * nn[2] - t[2] * nn[1], t[2] * nn[0] - t[0] * nn[2], t[0] * nn[1] - t[1] * nn[0])
        for j in range(sides):
            a = 2.0 * math.pi * j / sides
            c, sn = math.cos(a), math.sin(a)
            out.append(tuple(H[k][q] + rw * (c * nn[q] + sn * b[q]) for q in range(3)))
    out.append(H[0])
    out.append(H[-1])
    return out


# ------------------------------------------------------------------ polylines: a drawn line -> ribbon mesh
# Same arithmetic as polylineMesh() in twin_runtime.mjs (fixed topology: 4 points and one quad per segment). M = the
# effect's twin:polyline:mesh JSON: segments (capacity), width (mm), head (array entries before the segments: the pen
# position u, v), stride (entries per segment: au, av, bu, bv, alive), origin (m, in the target mesh's frame), u / v
# (unit axes of the drawing plane in that frame), unit (m per drawing unit, 0.001 for mm).
def polyline_topology(M):
    """(faceVertexCounts, faceVertexIndices): one quad per segment, points 4k .. 4k+3."""
    n = int(M["segments"])
    return [4] * n, [4 * k + j for k in range(n) for j in range(4)]


def polyline_mesh(M, xs):
    """Mesh points [(x, y, z)] (m) of the ribbon for the polyline array xs = [pu, pv, (au, av, bu, bv, alive) x segments].
    A live segment is a quad `width` wide with square caps (half a width past both ends: corners join); an unused or
    erased one (alive <= 0.5, or past the end of xs) collapses its 4 points onto the pen (pu, pv)."""
    n, h = int(M["segments"]), float(M["width"]) / 2.0
    hd, st = int(M.get("head", 2)), int(M.get("stride", 5))
    o, U, V, k_ = M["origin"], M["u"], M["v"], float(M.get("unit", 0.001))

    def P(a, b):
        return (o[0] + (U[0] * a + V[0] * b) * k_, o[1] + (U[1] * a + V[1] * b) * k_, o[2] + (U[2] * a + V[2] * b) * k_)

    pen = P(xs[0], xs[1]) if len(xs) >= 2 else P(0.0, 0.0)
    out = []
    for k in range(n):
        b = hd + st * k
        if b + 4 >= len(xs) or not xs[b + 4] > 0.5:
            out += [pen, pen, pen, pen]
            continue
        au, av, bu, bv = xs[b], xs[b + 1], xs[b + 2], xs[b + 3]
        du, dv = bu - au, bv - av
        ln = math.sqrt(du * du + dv * dv)
        du, dv = (du / ln, dv / ln) if ln > 1e-12 else (1.0, 0.0)
        nu, nv = -dv, du
        out += [P(au - (du + nu) * h, av - (dv + nv) * h), P(bu + (du - nu) * h, bv + (dv - nv) * h),
                P(bu + (du + nu) * h, bv + (dv + nv) * h), P(au - (du - nu) * h, av - (dv - nv) * h)]
    return out


def polyline_points(M, xs):
    """polyline_mesh() rounded to 0.1 micrometre: the samples a polyline mesh stores (build and runtime alike)."""
    return [(round(p[0], 7), round(p[1], 7), round(p[2], 7)) for p in polyline_mesh(M, xs)]


# ------------------------------------------------------------------ effects -> USD attribute tracks
def _mul(A, Bm):
    return [[sum(A[i][k] * Bm[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def _eye():
    return [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]


def _joint_matrix(j, q):
    d = q - j["rest"]
    ax, a = j["axis"], j["anchor"]
    M = _eye()
    if j["type"] in ("revolute", "screw"):
        th = math.radians(d)
        c, s = math.cos(th), math.sin(th)
        x, y, z = ax
        R = [[c + x * x * (1 - c), x * y * (1 - c) - z * s, x * z * (1 - c) + y * s],
             [y * x * (1 - c) + z * s, c + y * y * (1 - c), y * z * (1 - c) - x * s],
             [z * x * (1 - c) - y * s, z * y * (1 - c) + x * s, c + z * z * (1 - c)]]
        for i in range(3):
            M[i][:3] = R[i]
            M[i][3] = a[i] - sum(R[i][k] * a[k] for k in range(3))
        if j["type"] == "screw":
            for i in range(3):
                M[i][3] += ax[i] * d / 360.0 * j["pitch"] * 0.001
    elif j["type"] == "prismatic":
        for i in range(3):
            M[i][3] = ax[i] * d * 0.001
    return M


def body_matrices(B, jv):
    """Forward kinematics over the USD joints: {body: 4x4 (m)} for joint values {joint: deg or mm}."""
    by_child = {j["child"]: j for j in B["joints"]}
    T = {}

    def get(b, depth=0):
        if b in T:
            return T[b]
        j = by_child.get(b)
        if j is None or depth > 64:
            T[b] = _eye()
        else:
            T[b] = _mul(get(j["parent"], depth + 1), _joint_matrix(j, jv.get(j["id"], j["rest"])))
        return T[b]

    for b in B["bodies"]:
        get(b)
    return T


PARAMS = {"roughness": ("roughness", "specular_roughness"), "opacity": ("opacity", "geometry_opacity"),
          "metallic": ("metallic", "base_metalness"), "coat": ("clearcoat", "coat_weight"),
          "transmission": (None, "transmission_weight"), "thin_film": (None, "thin_film_weight")}


def make_tracks(stage, B, R):
    """{attribute path: (type name, custom, [value per frame])} for everything the timeline animates."""
    from pxr import UsdShade
    n = len(R["T"])
    tracks = {}

    def put(path, values, typ=None):
        a = stage.GetAttributeAtPath(path)
        if a:
            tracks[path] = (str(a.GetTypeName()), a.IsCustom(), values)
        elif typ:
            tracks[path] = (typ, False, values)

    def shaders(mat):
        out = {}
        p = stage.GetPrimAtPath(mat)
        for ch in (p.GetChildren() if p else []):
            i = ch.GetAttribute("info:id").Get() if ch.GetAttribute("info:id") else None
            if i:
                out.setdefault(str(i), ch)
        return out

    def free(sh, name):
        i = UsdShade.Shader(sh).GetInput(name)
        return not (i and i.HasConnectedSource())

    for c in B["controls"]:
        put(c["prim"] + ".fab:value", R["C"][c["id"]])
    for s in B["states"]:
        put(s["prim"] + ".fab:value", R["X"][s["id"]])
    jmap = {j["id"]: j for j in B["joints"]}
    jv = {}
    for c in B["controls"]:
        j = jmap.get(c["joint"])
        if j and j["range"]:
            lo, hi = j["range"]
            r0, r1 = c["range"]
            jv[j["id"]] = [lo + min(max((v - r0) / max(r1 - r0, 1e-9), 0.0), 1.0) * (hi - lo) for v in R["C"][c["id"]]]
    for e in B["effects"]:
        vals, kind, tgt = R["E"][e["name"]], e["kind"], e["target"]
        if not tgt:
            continue
        if kind == "visibility":
            vis = ["inherited" if v > 0.5 else "invisible" for v in vals]
            put(tgt + ".visibility", vis, "token")
            for f in e.get("follow") or []:               # the part's labels (fab:follow) hide with it
                put(f + ".visibility", vis, "token")
        elif kind in ("emissive", "color"):
            col = e["color"] or [1.0, 1.0, 1.0]
            nits = float(e["nits"] if e["nits"] is not None else 100.0)
            sh = shaders(tgt)
            pbr, mx = sh.get("UsdPreviewSurface"), sh.get("ND_open_pbr_surface_surfaceshader")
            scaled = [tuple(c * v for c in col) for v in vals]
            if pbr:
                put(f"{pbr.GetPath()}.inputs:{'emissiveColor' if kind == 'emissive' else 'diffuseColor'}", scaled, "color3f")
            if mx and kind == "emissive":
                put(f"{mx.GetPath()}.inputs:emission_color", [tuple(col)] * n, "color3f")
                put(f"{mx.GetPath()}.inputs:emission_luminance", [v * nits for v in vals], "float")
            elif mx and free(mx, "base_color"):
                put(f"{mx.GetPath()}.inputs:base_color", scaled, "color3f")
        elif kind == "material_param":
            pv, mxn = PARAMS.get(e["param"] or "roughness", (e["param"], e["param"]))
            sh = shaders(tgt)
            pbr, mx = sh.get("UsdPreviewSurface"), sh.get("ND_open_pbr_surface_surfaceshader")
            if pbr and pv and pbr.GetAttribute(f"inputs:{pv}") and free(pbr, pv):
                put(f"{pbr.GetPath()}.inputs:{pv}", list(vals))
            if mx and free(mx, mxn):
                put(f"{mx.GetPath()}.inputs:{mxn}", list(vals), "float")
        elif kind == "emissive_texture":
            nits = float(e["nits"] if e["nits"] is not None else 1.0)
            sh = shaders(tgt)
            hue = R["X"].get(e["hue"]) if e["hue"] else None
            sat = R["X"].get(e["sat"]) if e["sat"] else None
            if sh.get("UsdUVTexture"):
                put(f"{sh['UsdUVTexture'].GetPath()}.inputs:scale", [(v, v, v, 1.0) for v in vals], "float4")
            if sh.get("ND_open_pbr_surface_surfaceshader"):
                put(f"{sh['ND_open_pbr_surface_surfaceshader'].GetPath()}.inputs:emission_luminance",
                    [v * nits * 100.0 for v in vals], "float")
            if sh.get("ND_hsvadjust_color3"):
                put(f"{sh['ND_hsvadjust_color3'].GetPath()}.inputs:amount",
                    [(hue[i] if hue else 0.0, sat[i] if sat else 1.0, 1.0) for i in range(n)], "float3")
        elif kind == "light":
            put(tgt + ".inputs:intensity", list(vals), "float")
        elif kind == "scale":
            base = float(e["scaleBase"] or 0.0)
            ms = []
            for v in vals:
                s = max(v, 1e-4)
                ms.append(((1, 0, 0, 0), (0, 1, 0, 0), (0, 0, s, 0), (0, 0, base * (1 - s), 1)))
            put(tgt + ".xformOp:transform:fill", ms, "matrix4d")
        elif kind == "joint":
            jv[tgt.rsplit("/", 1)[-1]] = list(vals)
        elif kind == "cable":
            cab = e.get("cable") or {}
            frames = (R.get("K") or {}).get(e["name"])
            M = cab.get("mesh")
            if M and frames and len(frames) == n and all(frames):
                every = max(int(M.get("sample_every", 1)), 1)
                pts = [None] * n
                for i in range(n):
                    if i % every == 0 or i == n - 1:
                        pts[i] = cable_points(M, frames[i])
                put(tgt + ".points", pts, "point3f[]")
        elif kind == "polyline":
            pl = e.get("polyline") or {}
            frames = (R.get("K") or {}).get(e["name"])
            M = pl.get("mesh")
            if M and frames and len(frames) == n:
                pts, last_key, last = [], None, None
                for i in range(n):
                    k = tuple(frames[i])
                    if k != last_key:
                        last_key, last = k, polyline_points(M, frames[i])
                    pts.append(last)
                put(tgt + ".points", pts, "point3f[]")
    if B["bodies"]:
        mats = {b: [] for b in B["bodies"]}
        last_key, last = None, None
        for i in range(n):
            q = {j: v[i] for j, v in jv.items()}
            k = tuple(q.values())
            if k != last_key:
                last_key, last = k, body_matrices(B, q)
            for b in B["bodies"]:
                M = last[b]
                mats[b].append(tuple(tuple(M[r][c] for r in range(4)) for c in range(4)))   # USD: row vectors
        for b in B["bodies"]:
            put(f"{B['root']}/Bodies/{b}.xformOp:transform", mats[b], "matrix4d")
    R["joints"] = jv
    return tracks


# ------------------------------------------------------------------ writing the layers (usda text)
def cable_points(M, xs):
    """cable_mesh() rounded to 1 micrometre: the samples a cable mesh stores (build and runtime alike)."""
    return [(round(p[0], 6), round(p[1], 6), round(p[2], 6)) for p in cable_mesh(M, xs)]


def _sampled(vals, i):
    """Value of a sparsely sampled track (None = no sample) at frame i, interpolated linearly as USD does."""
    if vals[i] is not None:
        return vals[i]
    a = max(k for k in range(i) if vals[k] is not None)
    b = min(k for k in range(i + 1, len(vals)) if vals[k] is not None)
    u = (i - a) / (b - a)
    return [tuple(p + (q - p) * u for p, q in zip(pa, pb)) for pa, pb in zip(vals[a], vals[b])]


def _fmt(typ, v):
    if typ.endswith("[]"):
        return "[" + ", ".join(_fmt(typ[:-2], x) for x in v) + "]"
    if typ in ("token", "string"):
        return json.dumps(str(v))
    if typ == "bool":
        return "1" if v else "0"
    if isinstance(v, (tuple, list)):
        return "(" + ", ".join(_fmt(typ, x) for x in v) + ")"
    return repr(float(v)) if not float(v).is_integer() else str(int(v))


def _prim_tree(paths):
    tree = {}
    for path in paths:
        prim, _, attr = path.rpartition(".")
        node = tree
        for part in prim.strip("/").split("/"):
            node = node.setdefault(part, {})
        node.setdefault(".attrs", []).append((attr, path))
    return tree


def _write_layer(out, B, sub, body, n=None, fps=None, yup=False, extra=None, note="", pre_subs=None):
    """A usda layer: sublayer `sub` (after `pre_subs`, stronger), the given overs. yup: the root prim turned so that Y is up."""
    L = ["#usda 1.0", "("]
    if note:
        L.append(f"    doc = {json.dumps(note)}")
    L.append(f"    defaultPrim = {json.dumps(B['name'])}")
    if n is not None:
        L += [f"    endTimeCode = {n - 1}", f"    framesPerSecond = {fps}", "    startTimeCode = 0", f"    timeCodesPerSecond = {fps}"]
    L.append(f"    metersPerUnit = {B['metersPerUnit']}")
    L.append("    subLayers = [\n" + "".join("        @" + os.path.relpath(p, os.path.dirname(out)) + "@,\n" for p in (pre_subs or []))
             + "        @" + os.path.relpath(sub, os.path.dirname(out)) + "@\n    ]")
    L.append(f"    upAxis = \"{'Y' if yup else B['upAxis']}\"")
    L.append(")")
    L.append("")
    tree = _prim_tree(body.keys())
    root = tree.setdefault(B["name"], {})

    def emit(name, node, ind):
        pad = "    " * ind
        L.append(f"{pad}over \"{name}\"")
        L.append(pad + "{")
        if ind == 0 and yup and B["upAxis"] == "Z":
            L.append(f"{pad}    float xformOp:rotateX:yup = -90")
            L.append(f"{pad}    uniform token[] xformOpOrder = [" + ", ".join(
                json.dumps(o) for o in ["xformOp:rotateX:yup"] + B["rootOps"]) + "]")
        if ind == 0 and extra:
            L.extend(pad + "    " + x for x in extra)
        for attr, path in node.get(".attrs", []):
            L.append(pad + "    " + body[path].replace("\n", "\n" + pad + "    "))
        for k, v in node.items():
            if k != ".attrs":
                emit(k, v, ind + 1)
        L.append(pad + "}")

    for k, v in tree.items():
        emit(k, v, 0)
    tmp = out + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(L) + "\n")
    os.replace(tmp, out)


def _decl(path, typ, custom):
    return f"{'custom ' if custom else ''}{typ} {path.rpartition('.')[2]}"


def _write_array_samples(out, tracks, n, fps):
    """Sparse array tracks (cable / polyline points) as time samples in a binary layer `out` (usdc); returns whether any."""
    from pxr import Sdf, Vt
    arr = {p: v for p, v in tracks.items() if v[0].endswith("[]")}
    if os.path.exists(out):
        os.remove(out)
    if not arr:
        return False
    lay = Sdf.Layer.CreateNew(out)
    lay.framesPerSecond = fps
    lay.timeCodesPerSecond = fps
    lay.startTimeCode, lay.endTimeCode = 0, n - 1
    for path, (typ, custom, vals) in arr.items():
        prim, _, attr = path.rpartition(".")
        ps = Sdf.CreatePrimInLayer(lay, prim)
        vt = Sdf.ValueTypeNames.Find(typ)
        a = Sdf.AttributeSpec(ps, attr, vt, Sdf.VariabilityVarying, custom)
        for i in range(n):
            if vals[i] is not None:
                lay.SetTimeSample(a.path, i, Vt.Vec3fArray(vals[i]) if typ.startswith("point3f") else vals[i])
    lay.Save()
    return True


def write_anim(out, B, tracks, n, fps, note=""):
    body = {}
    side = os.path.splitext(out)[0] + "_cables.usdc"
    pre = [side] if _write_array_samples(side, tracks, n, fps) else None
    for path, (typ, custom, vals) in tracks.items():
        if typ.endswith("[]"):                       # sparse array tracks (cable points): in the binary side layer
            continue
        keep = [i for i in range(n) if i == 0 or i == n - 1 or vals[i] != vals[i - 1] or vals[i] != vals[i + 1]] \
            if typ != "token" else [i for i in range(n) if i == 0 or vals[i] != vals[i - 1]]
        s = ",\n".join(f"    {i}: {_fmt(typ, vals[i])}" for i in keep)
        body[path] = f"{_decl(path, typ, custom)}.timeSamples = {{\n{s},\n}}"
    _write_layer(out, B, B["path"], body, n, fps, note=note, pre_subs=pre)


def write_frame(out, B, tracks, i, yup=True, extra=None, note=""):
    body = {path: f"{_decl(path, typ, custom)} = {_fmt(typ, _sampled(vals, i) if typ.endswith('[]') else vals[i])}"
            for path, (typ, custom, vals) in tracks.items()}
    _write_layer(out, B, B["path"], body, yup=yup, extra=extra, note=note)


def write_state(out_dir, B, R, actions, meta):
    cols = [("control", c["id"]) for c in B["controls"]] + [("state", s["id"]) for s in B["states"]]
    with open(os.path.join(out_dir, "state.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["frame", "t"] + [i for _, i in cols])
        for i, t in enumerate(R["T"]):
            w.writerow([i, repr(t)] + [repr((R["C"] if k == "control" else R["X"])[c][i]) for k, c in cols])
    final = {s["id"]: R["X"][s["id"]][-1] for s in B["states"]}
    json.dump({**meta, "twin": B["path"], "frames": len(R["T"]), "actions": actions,
               "controls": [{k: c[k] for k in ("id", "kind", "label", "default", "range", "joint")} for c in B["controls"]],
               "states": [{k: s[k] for k in ("id", "unit", "desc")} for s in B["states"]],
               "final": final, "final_effects": {e["name"]: R["E"][e["name"]][-1] for e in B["effects"]},
               "T": R["T"], "C": R["C"], "X": R["X"], "E": R["E"]},
              open(os.path.join(out_dir, "state.json"), "w"))
    return final


def evaluate(twin, out_dir, script="", script_file="", runtime="python", duration=0.0, fps=0, substeps=0,
             frames="all", node="node", progress=None):
    """The whole run. Returns (block, timeline, summary)."""
    t0 = time.time()
    stage, B = read_twin(twin)
    fps = int(fps) or B["fps"]
    substeps = int(substeps) or B["substeps"]
    text, items = script or "", None
    if script_file:
        ftext, items = read_script_file(script_file)
        text = (text + "\n" + ftext) if ftext else text
    keys, end, actions = parse_actions(B, text, items)
    end = float(duration) if duration and float(duration) > 0 else end + 1.0
    n = frames_for(end, fps) + 1
    if progress:
        progress(10, 1, 4)
    t1 = time.time()
    R = run_js(B, keys, n, fps, substeps, node) if runtime == "js" else run_python(B, keys, n, fps, substeps)
    t2 = time.time()
    if progress:
        progress(60, 2, 4)
    os.makedirs(out_dir, exist_ok=True)
    tracks = make_tracks(stage, B, R)
    note = f"Twin Function: {B['name']} evaluated by its embedded {runtime} script ({len(actions)} actions, {n} frames at {fps} fps)"
    anim = os.path.join(out_dir, "twin_anim.usda")
    write_anim(anim, B, tracks, n, fps, note)
    fdir = os.path.join(out_dir, "frames")
    if os.path.isdir(fdir):
        shutil.rmtree(fdir)
    which = range(n) if frames == "all" else [n - 1] if frames == "last" else []
    if which:
        os.makedirs(fdir)
    for i in which:
        write_frame(os.path.join(fdir, f"twin_frame_{i:04d}.usda"), B, tracks, i, note=f"{note}; frame {i}")
    write_frame(os.path.join(out_dir, "twin_final_yup.usda"), B, tracks, n - 1, note=f"{note}; last frame")
    write_frame(os.path.join(out_dir, "twin_final.usda"), B, tracks, n - 1, yup=False, note=f"{note}; last frame")
    _write_layer(os.path.join(out_dir, "twin_anim_yup.usda"), B, anim, {}, n, fps, yup=True, note=note + " (Y up)")
    meta = {"runtime": runtime, "fps": fps, "substeps": substeps, "duration": end, "sha256": B["sha256"],
            "seconds": {"read": round(t1 - t0, 3), "run": round(t2 - t1, 3), "write": round(time.time() - t2, 3)}}
    final = write_state(out_dir, B, R, actions, meta)
    if progress:
        progress(90, 3, 4)
    return B, R, {**meta, "frames": n, "actions": len(actions), "final": final}


# ------------------------------------------------------------------ live: one action at a time
def live(twin, out_dir, settle=0.4):
    """Actions on stdin, one per line ("press 1", "set volume 0.8"); after each, the state runs on
    until the action is over (+settle) and twin_live.usda / twin_live_yup.usda are rewritten."""
    stage, B = read_twin(twin)
    init, step, effects = load_python(B["python"])
    fps, sub = B["fps"], B["substeps"]
    dt = 1.0 / (fps * sub)
    os.makedirs(out_dir, exist_ok=True)
    S, t, keys = dict(init()), 0.0, {}
    hold = {c["id"]: c["default"] for c in B["controls"]}
    print(json.dumps({"twin": B["name"], "controls": [c["id"] for c in B["controls"]]}), flush=True)

    def freeze():
        cv = {c["id"]: control_at(c, keys.get(c["id"]), t) if keys.get(c["id"]) else hold[c["id"]] for c in B["controls"]}
        ev = effects(S, cv, t)
        R = {"T": [t], "C": {k: [v] for k, v in cv.items()}, "X": {s["id"]: [float(S[s["id"]])] for s in B["states"]},
             "E": {e["name"]: [float(ev.get(e["name"], 0.0))] for e in B["effects"]}}
        cab = {e["name"]: [list(S.get(e["cable"]["key"]) or [])] for e in B["effects"] if e.get("cable")}
        if cab:
            R["K"] = cab
        tracks = make_tracks(stage, B, R)
        write_frame(os.path.join(out_dir, "twin_live.usda"), B, tracks, 0, yup=False, note=f"live state at t = {t:.3f} s")
        write_frame(os.path.join(out_dir, "twin_live_yup.usda"), B, tracks, 0, note=f"live state at t = {t:.3f} s")

    freeze()
    for line in sys.stdin:
        line = line.strip()
        if not line or line in ("quit", "exit"):
            break
        try:
            k2, end, _ = parse_actions(B, line)
        except TwinError as e:
            print(json.dumps({"error": str(e)}), flush=True)
            continue
        base = t
        keys = {k: [(base + a, v) for a, v in ks] for k, ks in k2.items()}
        before = dict(S)
        while t < base + end + settle:
            cv = {c["id"]: control_at(c, keys.get(c["id"]), t) if keys.get(c["id"]) else hold[c["id"]] for c in B["controls"]}
            S = step(S, cv, t, dt)
            t += dt
        for k, ks in keys.items():
            hold[k] = ks[-1][1]
        keys = {}
        freeze()
        print(json.dumps({"t": round(t, 4), "changed": {s["id"]: S[s["id"]] for s in B["states"]
                                                         if S[s["id"]] != before.get(s["id"])}}), flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("twin")
    ap.add_argument("--out", default="")
    ap.add_argument("--script", default="", help="actions, one per line or separated by ';'")
    ap.add_argument("--script-file", default="", help=".txt (actions), .json or .csv (t,control,value)")
    ap.add_argument("--runtime", default="python", choices=["python", "js"])
    ap.add_argument("--duration", type=float, default=0.0, help="seconds; 0: the last action + 1 s")
    ap.add_argument("--fps", type=int, default=0, help="0: the twin's twin:fps")
    ap.add_argument("--substeps", type=int, default=0, help="0: the twin's twin:substeps")
    ap.add_argument("--frames", default="all", choices=["all", "last", "none"], help="frozen per-frame layers to write")
    ap.add_argument("--node", default="node", help="the Node executable for --runtime js")
    ap.add_argument("--list", action="store_true", help="print the twin's controls and states")
    ap.add_argument("--block", action="store_true", help="print the Function block read from the USD as JSON")
    ap.add_argument("--live", action="store_true", help="actions on stdin; twin_live.usda rewritten after each")
    a = ap.parse_args()
    try:
        if a.list or a.block:
            _, B = read_twin(a.twin)
            if a.block:
                print(json.dumps(B, indent=1))
                return 0
            print(f"{B['name']}: twin:api {B['api']}, {B['fps']} fps x {B['substeps']} substeps, scripts: "
                  f"python {len(B['python'])} chars, js {len(B['js'])} chars, "
                  f"{'generated' if B['generated'] else 'hand-written'}, sha256 {B['sha256'][:12]}")
            print("controls:")
            for c in B["controls"]:
                print(f"  {c['id']:<16} {c['kind']:<7} label {c['label']!r:<10} default {c['default']:g} range {c['range']}"
                      f"{' joint ' + c['joint'] if c['joint'] else ''}  {c['desc']}")
            print("states:")
            for s in B["states"]:
                print(f"  {s['id']:<16} init {s['init']!r:<8} {s['unit']:<6} {s['desc']}")
            print(f"effects: {len(B['effects'])}")
            return 0
        if not a.out:
            ap.error("--out is required")
        if a.live:
            live(a.twin, a.out)
            return 0
        _, _, summary = evaluate(a.twin, a.out, a.script, a.script_file, a.runtime, a.duration, a.fps, a.substeps,
                                 a.frames, a.node)
        print(json.dumps({k: v for k, v in summary.items() if k != "final"}))
        return 0
    except TwinError as e:
        print(f"twin_runtime: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
