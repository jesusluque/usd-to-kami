#!/usr/bin/env python3
# Copyright (c) 2026 Lucab Ltd.
"""The sound of a twin at run time (`twin:sound`, sound_api 0; docs/SPEC.md 9a, fab/SCHEMA.md "Sound").

    frame(decl, states, ev)             {source id: {freq, level_db, on}}, {source.key: error}: one frame, over the
                                        twin's states (the names a sound expression sees)
    frames(decl, R, ev)                 the same for every frame of a twin_runtime timeline R
    js_frames(decl, state_frames)       the same by tools/twin_sound.mjs (Node), for the gate
    check(decl, B, stage)               raise ValueError unless every expression parses (port whitelist) and names
                                        only states, and every `pos` prim exists
    gate(usd, runs=None, out=None)      tools/twin_test.py's sound check: whitelist, Python = JS over the baked demo
                                        and a new-input run, off-means-off (0.3 s), pos prims, no new states

    twin_sound.py package/<id> [...]    run the gate on packages (exit 1 on failure)
    twin_sound.py --frames package/<id> [--seconds 3]   print the evaluated frames of the demo (JSON lines)

`ev` is the port expression evaluator of tools/twin_mcp.py (expr_eval): the SAME whitelisted language as ports.
"""
import ast
import json
import math
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "fab"))
sys.path.insert(0, HERE)
from fablib import twinsound as ts  # noqa: E402

MJS = os.path.join(HERE, "twin_sound.mjs")
NEW_INPUT = {"stretch": 1.1, "shift": 0.25}     # default new input: the demo's key times t -> shift + stretch * t
FUNCS = {"min", "max", "abs", "sqrt", "log10", "clamp", "lerp"}


def default_ev():
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "expr_eval") and hasattr(main, "expr_check"):
        return main.expr_eval
    import twin_mcp
    return twin_mcp.expr_eval


def default_check():
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "expr_check"):
        return main.expr_check
    import twin_mcp
    return twin_mcp.expr_check


def names_used(decl):
    """The state names the declaration's expressions read."""
    out = set()
    for s in decl["sources"]:
        for k in ts.EXPR_KEYS:
            for n in ast.walk(ast.parse(s[k], mode="eval")):
                if isinstance(n, ast.Name) and n.id not in FUNCS and n.id not in ("True", "False"):
                    out.add(n.id)
    return out


def frame(decl, states, ev=None):
    """{id: {freq, level_db, on}}, {id.key: error}. A failing expression gives None and an error, never raises."""
    ev = ev or default_ev()
    src, err = {}, {}
    for s in decl["sources"]:
        r = {}
        for k in ts.EXPR_KEYS:
            try:
                v = ev(s[k], states)
                r[k] = (v > 0.5) if k == "on" else (v if math.isfinite(v) else None)
            except Exception as e:  # noqa: BLE001
                r[k] = None
                err[f"{s['id']}.{k}"] = f"{type(e).__name__}: {e}"
        src[s["id"]] = r
    return src, err


def state_frames(R, used):
    """[{state: value}] per frame of a twin_runtime timeline (only the states the sound reads)."""
    X = R["X"]
    return [{k: float(X[k][i]) for k in used} for i in range(len(R["T"]))]


def frames(decl, R, ev=None, used=None):
    used = used if used is not None else names_used(decl)
    return [frame(decl, f, ev) for f in state_frames(R, used)]


def js_frames(decl, sframes, node="node"):
    def fin(v):
        if isinstance(v, float) and not math.isfinite(v):
            return "nan" if v != v else ("inf" if v > 0 else "-inf")
        return v
    req = {"decl": ts.embedded(decl), "frames": [{k: fin(v) for k, v in f.items()} for f in sframes]}
    p = subprocess.run([node, MJS], input=json.dumps(req), capture_output=True, text=True, timeout=600)
    if p.returncode:
        raise RuntimeError(f"twin_sound.mjs: {p.stderr.strip()[-600:]}")
    return [(f["sources"], f["errors"]) for f in json.loads(p.stdout)["frames"]]


def check(decl, B, stage=None, xcheck=None):
    """Raise ValueError unless every expression passes the port whitelist and names only this twin's states, and
    (with the stage) every `pos` names a prim under the package root."""
    xcheck = xcheck or default_check()
    sids = {s["id"] for s in B["states"]}
    for s in decl["sources"]:
        for k in ts.EXPR_KEYS:
            try:
                xcheck(s[k])
            except Exception as e:  # noqa: BLE001
                raise ValueError(f"twin:sound {s['id']}.{k}: {e}")
            for n in ast.walk(ast.parse(s[k], mode="eval")):
                if isinstance(n, ast.Name) and n.id not in FUNCS and n.id not in ("True", "False") and n.id not in sids:
                    raise ValueError(f"twin:sound {s['id']}.{k}: {n.id!r} is not a state of this twin")
        if stage is not None and s.get("pos"):
            if not stage.GetPrimAtPath(f"{B['root']}/{s['pos']}"):
                raise ValueError(f"twin:sound {s['id']}.pos: no prim {B['root']}/{s['pos']}")
    return True


def same(a, b, tol=1e-9):
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a == b
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def compare(fa, fb, label, tol=1e-9):
    """(max relative difference, exact frames, mismatches) between two frame lists [(sources, errors)]."""
    worst, exact, bad = 0.0, 0, []
    if len(fa) != len(fb):
        return 1.0, 0, [f"{label}: {len(fa)} vs {len(fb)} frames"]
    for i, ((sa, ea), (sb, eb)) in enumerate(zip(fa, fb)):
        ex = True
        if bool(ea) != bool(eb):
            bad.append(f"{label} frame {i}: errors python {ea} vs js {eb}")
        for sid, ra in sa.items():
            rb = sb.get(sid, {})
            for k in ts.EXPR_KEYS:
                a, b = ra.get(k), rb.get(k)
                ex &= a == b
                if not same(a, b, tol):
                    bad.append(f"{label} frame {i} {sid}.{k}: {a!r} vs {b!r}")
                elif isinstance(a, float) and not isinstance(a, bool):
                    worst = max(worst, abs(a - b) / max(1.0, abs(a)))
        exact += ex
    return worst, exact, bad


def baked_states(stage, B, used, n):
    """[{state: value}] per baked frame, read from the package's fab:value time samples."""
    out = [dict() for _ in range(n)]
    for s in B["states"]:
        if s["id"] not in used:
            continue
        a = stage.GetPrimAtPath(s["prim"]).GetAttribute("fab:value")
        for i in range(n):
            v = a.Get(i) if a else None
            out[i][s["id"]] = float(v if v is not None else (s["init"] or 0.0))
    return out


def _demo_items(pkg):
    spec = json.load(open(os.path.join(pkg, "spec.json")))
    return spec.get("scenario", []), spec


def _run(B, items, rt, seconds=None, node="node"):
    import twin_runtime as tr
    keys, end, _ = tr.parse_actions(B, "", items)
    n = tr.frames_for(seconds if seconds is not None else end + 1.0, B["fps"]) + 1
    if rt == "js":
        return tr.run_js(B, keys, n, B["fps"], B["substeps"], node)
    return tr.run_python(B, keys, n, B["fps"], B["substeps"])


def _sounding(fr):
    return [sid for sid, r in fr[0].items() if r["on"]]


def off_test(decl, B, items, R, test, ev, node="node"):
    """One switch-off: the demo up to `at` (default: the first frame where the most sources sound), then the controls
    in `set` moved there (a 20 ms hand move; buttons and toggles step), 0.3 s more. Every source sounding at `at`
    must have on <= 0.5, or level_db >= 40 dB below its level at `at`, by at + 0.3 s."""
    fps = B["fps"]
    used = names_used(decl)
    if "at" in test:
        i0 = min(int(round(float(test["at"]) * fps)), len(R["T"]) - 1)
    else:
        demo = frames(decl, R, ev, used)
        counts = [len(_sounding(f)) for f in demo]
        if not counts or max(counts) == 0:
            return {"ok": False, "problem": "no source sounds anywhere in the demo: off-means-off cannot be checked"}
        i0 = counts.index(max(counts))
    at = R["T"][i0]
    cid = {c["id"]: c for c in B["controls"]}
    for c in test["set"]:
        if c not in cid:
            return {"ok": False, "problem": f"test.off: no control {c!r}"}
    run = [it for it in items if float(it.get("t", 0)) <= at + 1e-9]
    for c, v in test["set"].items():
        run.append({"t": at, "control": c, "value": R["C"][c][i0]})
        run.append({"t": round(at + 0.02, 9), "control": c, "value": v})
    R2 = _run(B, run, "python", seconds=at + ts.OFF_WITHIN + 1.0 / fps, node=node)
    f2 = frames(decl, R2, ev, used)
    j0 = min(range(len(R2["T"])), key=lambda j: abs(R2["T"][j] - at))
    j1 = min(range(len(R2["T"])), key=lambda j: abs(R2["T"][j] - (at + ts.OFF_WITHIN)))
    before = f2[j0][0]
    on0 = [sid for sid, r in before.items() if r["on"]]
    res = {"at": round(at, 6), "set": test["set"], "desc": test.get("desc", ""), "sources": {}, "ok": bool(on0)}
    if not on0:
        res["problem"] = f"no source sounds at t = {at:g} s: nothing to switch off"
        return res
    for sid in on0:
        L0 = before[sid]["level_db"]
        flip = None
        for j in range(j0 + 1, j1 + 1):
            r = f2[j][0][sid]
            if not r["on"] or (r["level_db"] is not None and L0 is not None and r["level_db"] <= L0 - ts.OFF_DROP_DB):
                flip = flip if flip is not None else round(R2["T"][j] - at, 6)
            else:
                flip = None                            # it must STAY off (or quiet) to the end of the window
        end = f2[j1][0][sid]
        how = "on falls" if not end["on"] else f"level {L0:.1f} -> {end['level_db']:.1f} dB"
        res["sources"][sid] = {"off_s": flip, "how": how}
        if flip is None:
            res["ok"] = False
    return res


def gate(usd, runs=None, node="node"):
    """tools/twin_test.py's sound check. runs: {"python": R, "js": R} of the demo (twin_test's own), else run here.
    Returns {ok, sources, parse, baked, new_input, off, pos, states, problems}."""
    from pxr import Usd
    import twin_mcp as tm
    import twin_runtime as tr
    stage, B = tr.read_twin(usd)
    pid = tm.package_id(usd)
    pkg = os.path.dirname(os.path.abspath(usd))
    rep = {"twin": pid, "ok": True, "problems": []}
    try:
        decl, source = ts.read(stage, pid)
    except Exception as e:  # noqa: BLE001
        rep.update(ok=False, problems=[f"twin:sound unreadable: {type(e).__name__}: {e}"])
        return rep
    if decl is None:
        rep["skipped"] = "no twin:sound"
        return rep
    rep["source"], rep["sources"] = source, [s["id"] for s in decl["sources"]]
    P = rep["problems"]
    side = ts.load_side(pid)
    if source == "usd" and side is not None and ts.dumps(side) != ts.dumps(decl):
        P.append("embedded twin:sound differs from fab/objects/<id>/twin_sound.json: run fab/fablib/funcmeta.py on the package")
    fn = stage.GetDefaultPrim().GetChild("Function")
    a = fn.GetAttribute(ts.ATTR)
    if a and a.HasAuthoredValue() and set(json.loads(a.Get())) != {"sound_api", "sources"}:
        P.append("embedded twin:sound carries keys other than {sound_api, sources}")
    # 1. whitelist + names + pos
    try:
        check(decl, B, None, tm.expr_check)
        rep["parse"] = "ok"
    except ValueError as e:
        rep["parse"] = str(e)
        P.append(str(e))
    bad_pos = [s["id"] + ": " + s["pos"] for s in decl["sources"] if s.get("pos")
               and not stage.GetPrimAtPath(f"{B['root']}/{s['pos']}")]
    rep["pos"] = {"declared": sum(1 for s in decl["sources"] if s.get("pos")), "missing": bad_pos}
    P += [f"pos prim missing: {b}" for b in bad_pos]
    # 2. no new states: the package's State prims are the spec's states, and the embedded JSON adds no key
    spec_items, spec = _demo_items(pkg)
    want = {str(s["id"]) for s in spec.get("state", [])}
    have = {s["id"] for s in B["states"]}
    rep["states"] = {"package": len(have), "spec": len(want), "extra": sorted(have - want)[:10]}
    if have - want:
        P.append(f"states not in spec.json: {sorted(have - want)[:10]}")
    if rep.get("parse") != "ok":
        rep["ok"] = False
        return rep
    used = names_used(decl)
    ev = tm.expr_eval
    # 3. Python = JS: the baked demo (states as stored in the package), the live demo on both runtimes, a new input
    if runs is None:
        runs = {rt: _run(B, spec_items, rt, node=node) for rt in ("python", "js")}
    n0 = int(stage.GetEndTimeCode()) + 1
    bk = baked_states(stage, B, used, n0)
    fb_py = [frame(decl, f, ev) for f in bk]
    fb_js = js_frames(decl, bk, node)
    w1, x1, b1 = compare(fb_py, fb_js, "baked")
    fd_py = frames(decl, runs["python"], ev, used)
    fd_js = js_frames(decl, state_frames(runs["js"], used), node)
    w2, x2, b2 = compare(fd_py, fd_js, "demo")
    wb, _, bb = compare(fb_py, fd_py[:n0], "baked-vs-live", tol=2e-5)
    rep["baked"] = {"frames": n0, "py_vs_js_max": w1, "exact": x1, "demo_py_vs_js_max": w2,
                    "live_vs_baked_max": wb, "sounding_frames": sum(1 for f in fb_py if _sounding(f))}
    errs = sorted({e for f in fb_py + fd_py for e in f[1]})
    if errs:
        P.append(f"expressions fail: {errs[:6]}")
    P += (b1 + b2)[:12] + bb[:4]
    auth = ts.authoring(pid).get("test", {})
    ni = {**NEW_INPUT, **auth.get("new_input", {})}
    items2 = [dict(it, t=0.0 if float(it.get("t", 0)) == 0 else round(ni["shift"] + ni["stretch"] * float(it["t"]), 6))
              for it in spec_items]
    R2 = {rt: _run(B, items2, rt, node=node) for rt in ("python", "js")}
    fn_py = frames(decl, R2["python"], ev, used)
    fn_js = js_frames(decl, state_frames(R2["js"], used), node)
    w3, x3, b3 = compare(fn_py, fn_js, "new-input")
    rep["new_input"] = {"frames": len(fn_py), "stretch": ni["stretch"], "shift": ni["shift"], "py_vs_js_max": w3,
                        "exact": x3, "sounding_frames": sum(1 for f in fn_py if _sounding(f))}
    P += b3[:12]
    if rep["baked"]["sounding_frames"] == 0 and rep["new_input"]["sounding_frames"] == 0:
        P.append("no source is ever on over the demo or the new input")
    # 4. off-means-off
    offs = auth.get("off") or []
    if not offs:
        P.append("no switch-off declared (fab/objects/<id>/twin_sound.json test.off): off-means-off is not checked")
    rep["off"] = [off_test(decl, B, spec_items, runs["python"], o, ev, node) for o in offs]
    for o in rep["off"]:
        if not o["ok"]:
            P.append(f"off-means-off {o.get('set')}: " + (o.get("problem") or json.dumps(o.get("sources"))))
    rep["ok"] = not P
    return rep


def summary(rep):
    """The one-line form tools/twin_test.py prints after `sound:`."""
    if rep.get("skipped"):
        return "none"
    b, n = rep.get("baked", {}), rep.get("new_input", {})
    off = "; ".join(", ".join(f"{sid} {v['off_s'] * 1000:.0f} ms" if v["off_s"] is not None else f"{sid} NO"
                              for sid, v in o.get("sources", {}).items()) or o.get("problem", "?")
                    for o in rep.get("off", [])) or "none"
    return (f"{len(rep.get('sources', []))} sources; parse {'ok' if rep.get('parse') == 'ok' else 'FAIL'}; "
            f"py-vs-js baked {b.get('frames', 0)} fr max {b.get('py_vs_js_max', 0):.1e} "
            f"(live {b.get('demo_py_vs_js_max', 0):.1e}), new input {n.get('frames', 0)} fr max "
            f"{n.get('py_vs_js_max', 0):.1e}; sounding {b.get('sounding_frames', 0)}/{n.get('sounding_frames', 0)} fr; "
            f"off: {off}; pos {rep.get('pos', {}).get('declared', 0)} ok"
            f"{'' if not rep.get('pos', {}).get('missing') else ' MISSING'}; new states "
            f"{len(rep.get('states', {}).get('extra', []))} "
            f"{'OK' if rep['ok'] else 'FAIL'}")


def main():
    args = sys.argv[1:]
    if args and args[0] == "--frames":
        import twin_runtime as tr
        import twin_mcp as tm
        pkg = os.path.abspath(args[1].rstrip("/"))
        secs = float(args[args.index("--seconds") + 1]) if "--seconds" in args else None
        usd = os.path.join(pkg, os.path.basename(pkg) + ".usda")
        stage, B = tr.read_twin(usd)
        decl, _ = ts.read(stage, os.path.basename(pkg))
        items, _ = _demo_items(pkg)
        R = _run(B, items, "python", seconds=secs)
        for t, (src, err) in zip(R["T"], frames(decl, R, tm.expr_eval)):
            print(json.dumps({"t": round(t, 6), "sources": src, **({"errors": err} if err else {})}))
        return 0
    ok = True
    for p in args:
        p = os.path.abspath(p.rstrip("/"))
        usd = p if p.endswith(".usda") else os.path.join(p, os.path.basename(p) + ".usda")
        r = gate(usd)
        print(json.dumps(r, indent=1, default=str))
        print(f"{r['twin']:<16} sound: {summary(r)}")
        ok &= r["ok"]
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
