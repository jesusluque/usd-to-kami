"""The compatibility layer of a twin (`twin:compat`, compat_api 1): an OmniGibson / AI2-THOR view of its state.

A DERIVED view, never new state. A twin may declare, in fab/objects/<id>/twin_compat.json, the standard predicates
that apply to it, each an expression over its OWN states, controls and joint positions (the port expression language:
numbers, names, + - * / ** %, comparisons, and or not, a if c else b, min max abs sqrt log10 clamp lerp), and the
generic actions it supports, each mapped onto its real controls. funcmeta (every build) and twin_mcp --write-manifest
embed it, canonical and compact, as the string attribute `twin:compat` on /<Obj>/Function. fab/SCHEMA.md, "Compatibility
layer", documents the format; tools/twin_compat.py (Python) and tools/twin_compat.mjs (JS) evaluate it.

A twin to which no predicate applies says so explicitly: {"predicates": [], "none_apply": true, "notes": "why"}
(checked, embedded like any other declaration, and passed by the gate as "none apply").

This module has no USD / numpy dependency at import: vocabulary, structural validation, embedding, reading.
"""
import json
import os
import re

COMPAT_API = 1
ATTR = "twin:compat"
OBJECTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "objects")

# predicate -> (type, AI2-THOR name, OmniGibson name, meaning)
PREDICATES = {
    "toggled_on":    ("bool",   "isToggled",          "ToggledOn",            "the object's main switch is on"),
    "open":          ("bool",   "isOpen",             "Open",                 "a lid, door or drawer is open"),
    "openness":      ("float",  "openness",           "Open (joint fraction)", "how far it is open, 0 closed .. 1 fully open"),
    "temperature_c": ("float",  "temperature (Hot/Cold/RoomTemp)", "Temperature", "temperature in degrees Celsius"),
    "cooked":        ("bool",   "isCooked",           "Cooked",               "its contents are cooked"),
    "burnt":         ("bool",   "-",                  "Burnt",                "its contents are burnt"),
    "filled":        ("bool",   "isFilledWithLiquid", "Filled",               "it holds a liquid"),
    "fill_liquid":   ("string", "fillLiquid",         "Filled (system name)", "which liquid it holds ('none' when empty)"),
    "broken":        ("bool",   "isBroken",           "-",                    "it is broken"),
    "dirty":         ("bool",   "isDirty",            "Covered (dust / stain)", "it is dirty"),
    "used_up":       ("bool",   "isUsedUp",           "-",                    "its consumable is used up"),
    "on_fire":       ("bool",   "-",                  "OnFire",               "it is on fire"),
}
# action -> (AI2-THOR, OmniGibson, argument)
ACTIONS = {
    "toggle_on":  ("ToggleObjectOn",  "ToggledOn.set_value(True)",  None),
    "toggle_off": ("ToggleObjectOff", "ToggledOn.set_value(False)", None),
    "open":       ("OpenObject(openness)", "Open.set_value(True)", "openness"),
    "close":      ("CloseObject",     "Open.set_value(False)",      None),
    "fill":       ("FillObjectWithLiquid(fillLiquid)", "Filled.set_value(system, True)", "liquid"),
    "empty":      ("EmptyLiquidFromObject", "Filled.set_value(system, False)", None),
}
WITHIN_DEFAULT = {"toggle_on": 0.3, "toggle_off": 0.3}      # the gate's window (s); others 2 s unless declared
EXPR_RX = re.compile(r"\{([^{}]+)\}")                       # {expression} placeholders inside a `do` script


class CompatError(ValueError):
    pass


def _expr(e, where):
    if isinstance(e, bool) or not isinstance(e, (str, int, float)):
        raise CompatError(f"{where}: an expression (string or number) is required")
    e = str(e)
    if not e.strip() or "__" in e or len(e) > 2000:
        raise CompatError(f"{where}: expression {e!r} refused")
    return e


def _step(s, where):
    if not isinstance(s, dict):
        raise CompatError(f"{where}: a step is an object {{if?, do}} or {{if?, control, value?, over?}}")
    bad = set(s) - {"if", "do", "control", "value", "over", "settle", "desc"}
    if bad:
        raise CompatError(f"{where}: unknown key(s) {sorted(bad)}")
    if ("do" in s) == ("control" in s):
        raise CompatError(f"{where}: exactly one of 'do' (a runtime script) or 'control' is required")
    out = {}
    if "if" in s:
        out["if"] = _expr(s["if"], where + ".if")
    if "do" in s:
        if not isinstance(s["do"], str) or not s["do"].strip() or "__" in s["do"]:
            raise CompatError(f"{where}.do: a runtime script (press / hold / set / toggle / release / type / wait)")
        for m in EXPR_RX.finditer(s["do"]):
            _expr(m.group(1), where + ".do{...}")
        out["do"] = s["do"]
    else:
        out["control"] = str(s["control"])
        if "value" in s:
            out["value"] = _expr(s["value"], where + ".value")
        if "over" in s:
            out["over"] = float(s["over"])
    if "settle" in s:
        out["settle"] = float(s["settle"])
    if s.get("desc"):
        out["desc"] = str(s["desc"])
    return out


def _expect(e, where):
    if not isinstance(e, dict) or not e:
        raise CompatError(f"{where}.expect: {{predicate: value}} (bool, string, or number +-0.05)")
    for k, v in e.items():
        if k not in PREDICATES or not isinstance(v, (bool, str, int, float)):
            raise CompatError(f"{where}.expect: {k!r}: {v!r}")
    return dict(e)


def _action(a, where):
    if not isinstance(a, dict) or not isinstance(a.get("steps"), list) or not a["steps"]:
        raise CompatError(f"{where}: {{steps: [...], within?, desc?}} with at least one step")
    bad = set(a) - {"steps", "within", "desc", "expect"}
    if bad:
        raise CompatError(f"{where}: unknown key(s) {sorted(bad)}")
    out = {"steps": [_step(s, f"{where}.steps[{k}]") for k, s in enumerate(a["steps"])]}
    if "within" in a:
        out["within"] = float(a["within"])
    if "expect" in a:
        out["expect"] = _expect(a["expect"], where)
    if a.get("desc"):
        out["desc"] = str(a["desc"])
    return out


def normalize(d):
    """The canonical declaration (raises CompatError). Only the vocabulary above; every expression a string."""
    if not isinstance(d, dict):
        raise CompatError("twin_compat: a JSON object is required")
    bad = set(d) - {"compat_api", "predicates", "actions", "checks", "notes", "none_apply"}
    if bad:
        raise CompatError(f"twin_compat: unknown key(s) {sorted(bad)}")
    if int(d.get("compat_api", COMPAT_API)) != COMPAT_API:
        raise CompatError(f"twin_compat: compat_api {d.get('compat_api')} (this reader knows {COMPAT_API})")
    out = {"compat_api": COMPAT_API, "predicates": {}, "actions": {}}
    if "none_apply" in d:                     # an explicit "nothing applies": checked, then nothing else may be declared
        if d["none_apply"] is not True:
            raise CompatError("twin_compat: none_apply must be true (or left out)")
        if d.get("predicates") or d.get("actions") or d.get("checks"):
            raise CompatError("twin_compat: none_apply declares no predicate, action or check")
        if not isinstance(d.get("notes"), str) or not d["notes"].strip():
            raise CompatError("twin_compat: none_apply needs notes saying why no predicate applies")
        out.update(none_apply=True, notes=d["notes"].strip())
        return out
    for name, p in (d.get("predicates") or {}).items():
        if name not in PREDICATES:
            raise CompatError(f"predicate {name!r} is not in the vocabulary ({', '.join(PREDICATES)})")
        typ = PREDICATES[name][0]
        if not isinstance(p, dict):
            raise CompatError(f"predicate {name}: an object {{expr}} (or {{cases, else}} for fill_liquid)")
        q = {}
        if typ == "string":
            cases = p.get("cases")
            if not isinstance(cases, list) or not cases or not all(
                    isinstance(c, list) and len(c) == 2 and isinstance(c[0], str) for c in cases):
                raise CompatError(f"predicate {name}: cases [[label, expression], ...] required")
            q["cases"] = [[c[0], _expr(c[1], f"predicate {name} case {c[0]}")] for c in cases]
            q["else"] = str(p.get("else", "none"))
        else:
            q["expr"] = _expr(p.get("expr"), f"predicate {name}")
        if p.get("desc"):
            q["desc"] = str(p["desc"])
        bad = set(p) - {"expr", "cases", "else", "desc"}
        if bad:
            raise CompatError(f"predicate {name}: unknown key(s) {sorted(bad)}")
        out["predicates"][name] = q
    for name, a in (d.get("actions") or {}).items():
        if name not in ACTIONS:
            raise CompatError(f"action {name!r} is not in the vocabulary ({', '.join(ACTIONS)})")
        if name == "fill":
            liq = (a or {}).get("liquids") if isinstance(a, dict) else None
            if not isinstance(liq, dict) or not liq or set(a) - {"liquids", "desc"}:
                raise CompatError("action fill: {liquids: {<liquid>: {steps, within?}}}")
            out["actions"]["fill"] = {"liquids": {str(k): _action(v, f"action fill.{k}") for k, v in liq.items()}}
            if a.get("desc"):
                out["actions"]["fill"]["desc"] = str(a["desc"])
        else:
            out["actions"][name] = _action(a, f"action {name}")
    if d.get("checks"):
        out["checks"] = []
        for k, c in enumerate(d["checks"]):
            if not isinstance(c, dict) or "expect" not in c:
                raise CompatError(f"checks[{k}]: {{steps, expect: {{predicate: value}}, within?, desc?}}")
            q = _action(c, f"checks[{k}]")
            q.setdefault("within", 2.0)
            out["checks"].append(q)
    if d.get("notes"):
        out["notes"] = str(d["notes"])
    if not out["predicates"]:
        raise CompatError("twin_compat: no predicate declared (when none applies, declare "
                          "{\"predicates\": [], \"none_apply\": true, \"notes\": \"why\"})")
    for where, a in [(n, x) for n, x in out["actions"].items() if n != "fill"] + \
            [(f"fill.{n}", x) for n, x in out["actions"].get("fill", {}).get("liquids", {}).items()] + \
            [(f"checks[{k}]", x) for k, x in enumerate(out.get("checks", []))]:
        for p in a.get("expect", {}):
            if p not in out["predicates"]:
                raise CompatError(f"{where}: expects {p!r}, which is not declared")
    return out


def side_file(pid):
    return os.path.join(OBJECTS, str(pid), "twin_compat.json")


def load_side(pid):
    """The canonical declaration from fab/objects/<id>/twin_compat.json, or None when the object has none."""
    f = side_file(pid)
    if not os.path.exists(f):
        return None
    with open(f) as fh:
        return normalize(json.load(fh))


def dumps(decl):
    return json.dumps(decl, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def embed(stage, root, pid):
    """Writes twin:compat on <root>/Function from the object's twin_compat.json. Returns the declaration or None
    (nothing written: the object declares no compat layer, so the stage is left exactly as it was)."""
    decl = load_side(pid)
    if decl is None:
        return None
    from pxr import Sdf
    fn = stage.GetPrimAtPath(f"{root}/Function")
    if not fn:
        return None
    fn.CreateAttribute(ATTR, Sdf.ValueTypeNames.String).Set(dumps(decl))
    return decl


def read(stage, pid=None):
    """(declaration or None, source): the embedded twin:compat, else (not embedded yet) the side file."""
    fn = stage.GetDefaultPrim().GetChild("Function")
    a = fn.GetAttribute(ATTR) if fn else None
    if a and a.HasAuthoredValue() and a.Get():
        return normalize(json.loads(a.Get())), "usd"
    if pid:
        d = load_side(pid)
        if d is not None:
            return d, f"fab/objects/{pid}/twin_compat.json"
    return None, None
