#!/usr/bin/env python3
# Copyright (c) 2026 Lucab Ltd.
"""The compatibility layer at run time (`twin:compat`, compat_api 1; format in fab/SCHEMA.md, "Compatibility layer").

    names(B, snap)                      the names a compat expression sees: controls, states (shadow a control of the
                                        same id), joint_<joint> (the commanded joint position, deg or mm)
    predicates(decl, names, ev)         {predicate: value}, {predicate: error}
    run_action(sess, decl, action, args, ev, settle)
                                        a generic action (toggle_on, toggle_off, open, close, fill, empty) on a live
                                        twin_mcp.TwinSession, step by step through its existing apply / operate
    js_eval(...)                        the same evaluation by tools/twin_compat.mjs (Node), for the gate
    gate(usd)                           tools/twin_test.py's compat check (each predicate / action flips when it should,
                                        Python = JS)

    twin_compat.py package/<id> [...]   run the gate on packages (exit 1 on failure)

`ev` is the port expression evaluator of tools/twin_mcp.py (expr_eval): the SAME whitelisted language as ports.
"""
import json
import math
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "fab"))
from fablib import twincompat as tc  # noqa: E402

MJS = os.path.join(HERE, "twin_compat.mjs")


def default_ev():
    """twin_mcp.expr_eval: the running server's own module when twin_mcp is __main__, else an import."""
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "expr_eval") and hasattr(main, "expr_check"):
        return main.expr_eval
    import twin_mcp
    return twin_mcp.expr_eval


def names(B, snap):
    """{name: number} for compat expressions. Controls first, then states (a state shadows a control of the same id),
    then joint_<id>: control joints normalised from the control range onto the joint range, then joint effects."""
    nm = {k: float(v) for k, v in snap["C"].items()}
    nm.update({k: float(v) for k, v in snap["S"].items()})
    jmap = {j["id"]: j for j in B["joints"]}
    jv = {}
    for c in B["controls"]:
        j = jmap.get(c.get("joint"))
        if j and j["range"]:
            lo, hi = j["range"]
            r0, r1 = c["range"]
            u = (float(snap["C"][c["id"]]) - r0) / max(r1 - r0, 1e-9)
            jv[j["id"]] = lo + min(max(u, 0.0), 1.0) * (hi - lo)
    for e in B["effects"]:
        if e["kind"] == "joint" and e["target"]:
            jv[e["target"].rsplit("/", 1)[-1]] = float(snap["E"].get(e["name"], 0.0))
    for k, v in jv.items():
        nm[f"joint_{k}"] = float(v)
    return nm


def holds(v):
    """A condition holds when its value is > 0.5 (the ports' `active` rule)."""
    return v > 0.5


def predicates(decl, nm, ev=None):
    ev = ev or default_ev()
    out, err = {}, {}
    for name, p in decl["predicates"].items():
        typ = tc.PREDICATES[name][0]
        try:
            if typ == "string":
                out[name] = p["else"]
                for label, e in p["cases"]:
                    if holds(ev(e, nm)):
                        out[name] = label
                        break
            else:
                v = ev(p["expr"], nm)
                if typ == "bool":
                    out[name] = holds(v)
                elif name == "openness":
                    out[name] = min(max(v, 0.0), 1.0) if v == v else None
                else:
                    out[name] = v if math.isfinite(v) else None
        except Exception as e:  # noqa: BLE001  -- a bad expression reports, never breaks get_state
            out[name] = None
            err[name] = f"{type(e).__name__}: {e}"
    return out, err


def supported(decl):
    """[{action, args?, liquids?, ai2thor, omnigibson}] of the declared actions."""
    out = []
    for a in tc.ACTIONS:
        if a in decl["actions"]:
            d = {"action": a, "ai2thor": tc.ACTIONS[a][0], "omnigibson": tc.ACTIONS[a][1]}
            if a == "open":
                d["args"] = {"openness": "0..1, default 1"}
            if a == "fill":
                d["liquids"] = list(decl["actions"]["fill"]["liquids"])
            out.append(d)
    return out


def describe(decl):
    return {"compat_api": decl["compat_api"],
            "predicates": {k: {"type": tc.PREDICATES[k][0], "ai2thor": tc.PREDICATES[k][1],
                               "omnigibson": tc.PREDICATES[k][2], "meaning": p.get("desc") or tc.PREDICATES[k][3],
                               **({"expr": p["expr"]} if "expr" in p else {"cases": p["cases"], "else": p["else"]})}
                           for k, p in decl["predicates"].items()},
            "actions": supported(decl),
            "unsupported_actions": [a for a in tc.ACTIONS if a not in decl["actions"]],
            **({"none_apply": True, "notes": decl.get("notes", "")} if decl.get("none_apply") else {})}


def check(decl, B, ev=None):
    """Raise ValueError unless every expression of `decl` resolves on this twin (names at their initial values),
    every `control` step names a control and every `do` script parses (twin_runtime grammar)."""
    import twin_runtime as tr
    ev = ev or default_ev()
    snap = {"S": {s["id"]: float(s["init"] or 0.0) for s in B["states"]},
            "C": {c["id"]: float(c["default"]) for c in B["controls"]},
            "E": {e["name"]: 0.0 for e in B["effects"]}}
    nm = names(B, snap)
    _, err = predicates(decl, nm, ev)
    if err:
        raise ValueError(f"twin:compat predicates do not resolve: {err}")
    cids = {c["id"] for c in B["controls"]}
    acts = []
    for a, spec in decl["actions"].items():
        if a == "fill":
            acts += [(f"fill.{k}", v, {}) for k, v in spec["liquids"].items()]
        else:
            acts.append((a, spec, {"openness": 1.0} if a == "open" else {}))
    acts += [(f"checks[{k}]", c, {}) for k, c in enumerate(decl.get("checks", []))]
    for where, spec, params in acts:
        for k, st in enumerate(spec["steps"]):
            w = f"{where}.steps[{k}]"
            env = {**nm, **params}
            try:
                if "if" in st:
                    ev(st["if"], env)
                if "value" in st:
                    ev(st["value"], env)
                if "do" in st:
                    script = tc.EXPR_RX.sub(lambda m: _num(ev(m.group(1), env)), st["do"])
                    tr.parse_actions(B, script)
            except Exception as e:  # noqa: BLE001
                raise ValueError(f"twin:compat {w}: {type(e).__name__}: {e}")
            if "control" in st and st["control"] not in cids:
                raise ValueError(f"twin:compat {w}: no control {st['control']!r}")
    return True


class Unsupported(ValueError):
    pass


def action_spec(decl, action, args):
    """(the action's {steps, within?}, params) or Unsupported with what the twin does support."""
    if action not in tc.ACTIONS:
        raise Unsupported(f"unknown generic action '{action}' ({', '.join(tc.ACTIONS)})")
    have = [a for a in tc.ACTIONS if a in decl["actions"]]
    if action not in decl["actions"]:
        raise Unsupported(f"this twin does not support '{action}' (supported: {', '.join(have) or 'none'})")
    params = {}
    a = decl["actions"][action]
    if action == "open":
        o = float(args.get("openness", 1.0))
        if not (0.0 <= o <= 1.0):
            raise Unsupported(f"openness {o:g} must be within 0..1")
        params["openness"] = o
    if action == "fill":
        liq = args.get("liquid")
        if liq is None and len(a["liquids"]) == 1:
            liq = next(iter(a["liquids"]))
        if liq not in a["liquids"]:
            raise Unsupported(f"this twin can be filled with {', '.join(a['liquids'])}, not {liq!r}")
        params["liquid"] = liq
        a = a["liquids"][liq]
    return a, params


def _num(v):
    return repr(float(v))


def run_steps(sess, steps, params, ev):
    """Each step on the live session: its `if` over the CURRENT state (skipped unless > 0.5), then its `do` script
    (placeholders {expr} filled in) through sess.apply, or its control through sess.operate. Settle per step
    (default one frame: a pressed button is released before the next step). Returns the list of what ran."""
    ran = []
    for k, st in enumerate(steps):
        nm = {**names(sess.B, sess.snap), **{p: v for p, v in params.items() if isinstance(v, (int, float))}}
        if "if" in st and not holds(ev(st["if"], nm)):
            ran.append({"step": k, "skipped": st["if"]})
            continue
        settle = float(st.get("settle", 1.0 / sess.B["fps"]))      # default: one frame, so a press is released
        if "do" in st:
            script = tc.EXPR_RX.sub(lambda m: _num(ev(m.group(1), nm)), st["do"])
            sess.apply(script, settle, what="compat")
            ran.append({"step": k, "script": script})
        else:
            c = sess.cid.get(st["control"])
            if c is None:
                raise Unsupported(f"step {k}: no control '{st['control']}' in {sess.id}")
            lo, hi = c["range"]
            v = ev(st["value"], nm) if "value" in st else hi
            if c["kind"] == "button":
                verb, a = "press", {}
            elif c["kind"] == "toggle":
                verb, a = "toggle", {"on": abs(v - hi) <= abs(v - lo)}
            else:
                verb, a = "set", {"value": v, **({"over": st["over"]} if "over" in st else {})}
            sess.operate(c["id"], verb, a, settle)
            ran.append({"step": k, "control": c["id"], "verb": verb, **a})
    return ran


def run_action(sess, decl, action, args, ev=None, settle=0.5):
    """A generic action on a live TwinSession. Returns an operating-tool result + compat {before, after}."""
    ev = ev or default_ev()
    a, params = action_spec(decl, action, args)
    with sess.lock:
        before = sess.snap
        pre, _ = predicates(decl, names(sess.B, before), ev)
        ran = run_steps(sess, a["steps"], params, ev)
        if settle > 0:
            sess.advance(settle)
        post, err = predicates(decl, names(sess.B, sess.snap), ev)
        what = action + (f"({params['liquid']})" if "liquid" in params else
                         f"({params['openness']:g})" if "openness" in params else "")
        r = sess.result(what, before, {"seconds": round(sess.snap["t"] - before["t"], 6), "steps": ran})
        r["compat"] = {"before": pre, "after": post, **({"errors": err} if err else {})}
        if not any("skipped" not in s for s in ran):
            r["note"] = f"nothing to do: the twin is already in the state '{action}' leads to"
        return r


# ------------------------------------------------------------------ the JS side (tools/twin_compat.mjs) for the gate
def js_eval(decl, B, snaps=(), name_sets=(), node="node"):
    """[{values, errors}] from the JS evaluator: for each snapshot (names built in JS from B) and each name set."""
    twin = {"controls": [{"id": c["id"], "range": c["range"], "joint": c.get("joint")} for c in B["controls"]],
            "joints": [{"id": j["id"], "range": j["range"]} for j in B["joints"]],
            "effects": [{"name": e["name"], "kind": e["kind"], "target": e["target"]} for e in B["effects"]]}
    req = {"decl": decl, "twin": twin, "snaps": [{"S": s["S"], "C": s["C"], "E": s["E"]} for s in snaps],
           "names": list(name_sets)}
    def fin(v):              # non-finite numbers travel as "nan" / "inf" / "-inf" (twin_compat.mjs revives them)
        if isinstance(v, float) and not math.isfinite(v):
            return "nan" if v != v else ("inf" if v > 0 else "-inf")
        if isinstance(v, dict):
            return {k: fin(x) for k, x in v.items()}
        if isinstance(v, list):
            return [fin(x) for x in v]
        return v
    p = subprocess.run([node, MJS], input=json.dumps(fin(req)), capture_output=True, text=True, timeout=300)
    if p.returncode:
        raise RuntimeError(f"twin_compat.mjs: {p.stderr.strip()[-600:]}")
    return json.loads(p.stdout)


def same(a, b):
    if isinstance(a, bool) or isinstance(b, bool) or isinstance(a, str) or isinstance(b, str) or a is None or b is None:
        return a == b
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


# ------------------------------------------------------------------ the gate (tools/twin_test.py)
def _sequence(decl):
    """The gate's sequence: (label, action, args, {predicate: expected}, within). Every action is run in both
    directions so each predicate it drives must actually flip."""
    A, P = decl["actions"], decl["predicates"]
    seq = []

    def add(action, args, expect):
        a, _ = action_spec(decl, action, args)
        within = a.get("within", tc.WITHIN_DEFAULT.get(action, 2.0))
        exp = {k: v for k, v in (a.get("expect") or expect).items() if k in P}
        lab = action + (f"({args['liquid']})" if "liquid" in args else f"({args['openness']:g})" if "openness" in args else "")
        seq.append((lab, action, args, exp, within))

    if "toggle_off" in A or "toggle_on" in A:
        for act in ("toggle_on", "toggle_off", "toggle_on"):
            if act in A:
                add(act, {}, {"toggled_on": act == "toggle_on"})
    if "open" in A or "close" in A:
        if "close" in A:
            add("close", {}, {"open": False, "openness": ("<=", 0.05)})
        if "open" in A:
            add("open", {"openness": 1.0}, {"open": True, "openness": (">=", 0.9)})
            add("open", {"openness": 0.5}, {"open": True, "openness": ("~", 0.5, 0.1)})
        if "close" in A:
            add("close", {}, {"open": False, "openness": ("<=", 0.05)})
    if "fill" in A or "empty" in A:
        liquids = list(A["fill"]["liquids"]) if "fill" in A else []
        if "empty" in A:
            add("empty", {}, {"filled": False})
        for liq in liquids:
            add("fill", {"liquid": liq}, {"filled": True, "fill_liquid": liq})
            if "empty" in A:
                add("empty", {}, {"filled": False})
    return seq


def _ok(v, want):
    if v is None:
        return False
    if isinstance(want, bool) or isinstance(want, str):
        return v == want
    if isinstance(want, (int, float)):
        return abs(v - want) <= 0.05 * max(1.0, abs(want))
    if isinstance(want, tuple):
        if want[0] == "<=":
            return v <= want[1]
        if want[0] == ">=":
            return v >= want[1]
        return abs(v - want[1]) <= want[2]
    return v == want


def gate(usd, node="node"):
    """Each declared predicate and action flips when it should, on both runtimes, and Python = JS.
    Returns a report {ok, checks: [...], flips, py_vs_js, problems}."""
    import twin_mcp as tm
    import twin_runtime as tr
    stage, B = tr.read_twin(usd)
    pid = tm.package_id(usd)
    decl, source = tc.read(stage, pid)
    rep = {"twin": pid, "source": source, "ok": True, "problems": [], "checks": []}
    if decl is None:
        rep["skipped"] = "no twin:compat"
        return rep
    if decl.get("none_apply"):                                 # declared explicitly: no predicate applies
        rep.update(none_apply=True, notes=decl.get("notes", ""))
        return rep
    ev = tm.expr_eval
    seq = _sequence(decl)
    for k, c in enumerate(decl.get("checks", [])):
        seq.append((f"check[{k}]" + (f" {c['desc']}" if c.get("desc") else ""), c, {}, c["expect"], c["within"]))
    runs = {}
    for rt in ("python", "js"):
        sess = tm.TwinSession(usd, runtime=rt, node=node, physics="kinematic")
        fps = sess.B["fps"]
        log = [{"label": "init", "snap": sess.snap, "pred": predicates(decl, names(sess.B, sess.snap), ev)}]
        for lab, action, args, exp, within in seq:
            t0 = sess.snap["t"]
            if isinstance(action, dict):                       # a declared check: its own steps
                run_steps(sess, action["steps"], {}, ev)
            else:
                a, params = action_spec(decl, action, args)
                run_steps(sess, a["steps"], params, ev)
            t1 = sess.snap["t"]
            flip, n = None, 0
            maxn = tr.frames_for(within, fps)
            while True:
                pv, _ = predicates(decl, names(sess.B, sess.snap), ev)
                if all(_ok(pv.get(p), w) for p, w in exp.items()):
                    flip = round(sess.snap["t"] - t1, 6)
                    break
                if n >= maxn:
                    break
                sess.advance(1.0 / fps)
                n += 1
            pv = predicates(decl, names(sess.B, sess.snap), ev)
            log.append({"label": lab, "snap": sess.snap, "pred": pv, "flip_s": flip, "action_s": round(t1 - t0, 6),
                        "within": within, "expect": exp})
        runs[rt] = log
        sess.close()
    # flips: every bool / string predicate takes 2+ values, every float one changes, over the sequence
    seen = {}
    for e in runs["python"]:
        for p, v in e["pred"][0].items():
            seen.setdefault(p, []).append(v)
    for p, vs in seen.items():
        if len(set(map(str, vs))) < 2:
            rep["problems"].append(f"predicate {p} never changes over the gate sequence (values {sorted(set(map(str, vs)))}); "
                                   "add the generic action or a `checks` entry that drives it")
    for e in runs["python"][1:]:
        rep["checks"].append({"label": e["label"], "flip_s": e["flip_s"], "action_s": e["action_s"],
                              "within": e["within"], "pred": e["pred"][0]})
        if e["flip_s"] is None:
            rep["problems"].append(f"{e['label']}: {json.dumps({p: str(w) for p, w in e['expect'].items()})} not reached "
                                   f"within {e['within']:g} s (now {json.dumps(e['pred'][0])})")
    # Python = JS: (a) the full stack (JS runtime + JS names + JS evaluator) against Python's, at every checkpoint;
    # (b) the JS evaluator on Python's names against Python's evaluator
    js = js_eval(decl, B, snaps=[e["snap"] for e in runs["js"]],
                 name_sets=[names(B, e["snap"]) for e in runs["python"]], node=node)
    worst, bad = 0, []
    for k, e in enumerate(runs["python"]):
        for side, other in (("js stack", js["snaps"][k]["values"]), ("js evaluator", js["names"][k]["values"])):
            for p, v in e["pred"][0].items():
                if not same(v, other.get(p)):
                    bad.append(f"{e['label']} {p}: python {v!r} vs {side} {other.get(p)!r}")
                elif isinstance(v, float) and not isinstance(v, bool):
                    worst = max(worst, abs(v - other[p]) / max(1.0, abs(v)))
    rep["py_vs_js"] = {"checkpoints": len(runs["python"]), "max_rel": worst, "mismatches": bad[:20]}
    rep["problems"] += bad[:20]
    rep["ok"] = not rep["problems"]
    return rep


def main():
    ok = True
    for p in sys.argv[1:]:
        p = os.path.abspath(p.rstrip("/"))
        usd = p if p.endswith(".usda") else os.path.join(p, os.path.basename(p) + ".usda")
        r = gate(usd)
        print(json.dumps(r, indent=1, default=str))
        ok &= r["ok"]
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
