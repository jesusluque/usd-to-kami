#!/usr/bin/env python3
# Copyright (c) 2026 Lucab Ltd.
"""Twin self-description: what a twin is, how to operate it and verified Q&A examples, INSIDE its USD.

Adds (and only adds) string attributes on /<Obj>/Function, next to the twin: contract (twin:api 1 stays valid):

    twin:doc:api          1
    twin:doc:summary:en   what the object is and what it does (3-6 sentences)
    twin:doc:summary:es   the same in Spanish
    twin:doc:howto        how to operate it: each control, what it does, its range / positions (plain words)
    twin:doc:states       each state: meaning, unit, init, limits, range seen in the demo
    twin:doc:laws         the operating laws in words (+ the law), with source ids [S#] or "est." marks
    twin:doc:limits       what is NOT modelled; estimates and simplifications
    twin:doc:sources      JSON [{id, url, what}] (the S# of the laws)
    twin:doc:prelude      runtime script run before any question's actions (e.g. "press ON"), may be ""
    twin:doc:readout      JSON [{state, en, es, if?, stop?}]: how to say the result ("The display shows {X}.")
    twin:doc:aliases      JSON {word: control id}: words (Spanish, synonyms) that name a control
    twin:doc:digit_map    optional JSON: how a dialled / entered digit string becomes the object's real input
                          {control, value, digit0?, over?, release?, release_over?, wait?, verbs?} (see twin_ask.py)
    twin:doc:text_map     optional JSON: how a line of text is typed on the object's keyboard
                          {tokens: {token: script}, before?, end?, verbs?} (see twin_ask.py)
    twin:examples         JSON [{question_en, script, expect: {state: value}, tol?, duration?}]
                          every one RUN with the embedded Python AND the embedded JS before it is written

Text comes from the package's spec.json (summary, controls, states, behaviors with src / est, assumptions,
sources) and from the hand-written fab/objects/<id>/twin_doc.json when there is one (summary_en, summary_es,
howto_notes, law_notes, limits, prelude, readout, aliases, examples; sources / assumptions when the spec has none). Without curated examples, examples are made by
operating each main control and recording what the runtime gives (regression examples).

    tools/twin_doc.py package/<id> [...]     write into package/<id>/<id>.usda, verify, regenerate the .usdz
    tools/twin_doc.py --all                  every package with data/package_check.json (minus --skip)
    tools/twin_doc.py --check package/<id>   verify the examples already embedded (no write)
    tools/twin_doc.py --dry package/<id>     compose + verify, print, do not write

A package whose examples fail is NOT written (exit 1). Python: fab/.venv/bin/python (pxr).
"""
import argparse
import glob
import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import twin_runtime as tr  # noqa: E402

DOC_API = 1
SKIP_DEFAULT = ()                      # lettera32, mac128k, gameboy_dmg01 and anglepoise1227 are finished (documented)
SETTLE = 1.0
KIND_HOW = {
    "button": "press it (1 while held, back to {d} when released)",
    "toggle": "switch it: {lo} = off, {hi} = on",
    "slider": "slide it to a value from {lo} to {hi}",
    "rotary": "turn it to a value from {lo} to {hi}",
    "hinge": "swing it from {lo} to {hi}",
    "drawer": "pull it from {lo} (closed) to {hi}",
    "screw": "screw it from {lo} to {hi}",
}
VERB = {"button": "press {c}", "toggle": "toggle {c}"}


# ------------------------------------------------------------------ helpers
def fmt(v):
    """A number as a person reads it: integers without '.0', else up to 10 significant digits."""
    if v is None:
        return "-"
    v = float(v)
    if v != v:
        return "nan"
    if abs(v) == float("inf"):
        return "inf" if v > 0 else "-inf"
    if abs(v - round(v)) < 1e-9 * max(1.0, abs(v)) and abs(v) < 1e15:
        return str(int(round(v)))
    s = f"{v:.10g}"
    return s


def rnd(v, sig=6):
    v = float(v)
    if v == 0 or v != v or abs(v) == float("inf"):
        return v
    r = round(v, sig - 1 - int(math.floor(math.log10(abs(v)))))
    return int(r) if r == int(r) and abs(r) < 1e15 else r


def close(a, e, tol=None):
    a, e = float(a), float(e)
    if e != e:
        return a != a
    if tol is None:
        return abs(a - e) <= 1e-6 + 1e-3 * abs(e)
    return abs(a - e) <= float(tol)


def package_paths(pkg):
    pkg = os.path.abspath(pkg.rstrip("/"))
    pid = os.path.basename(pkg)
    return pkg, pid, os.path.join(pkg, f"{pid}.usda")


def load_curated(pid):
    p = os.path.join(ROOT, "fab", "objects", pid, "twin_doc.json")
    return json.load(open(p)) if os.path.exists(p) else {}


# ------------------------------------------------------------------ running a script (shared with twin_ask)
def run_script(B, script, runtime="python", duration=0.0, settle=SETTLE, node="node"):
    """Final {state: value} after the script (+settle s), and the resolved actions."""
    keys, end, actions = tr.parse_actions(B, script or "")
    end = float(duration) if duration and float(duration) > 0 else end + settle
    n = tr.frames_for(end, B["fps"]) + 1                 # the shared convention (twin_mcp runs the same frames)
    R = tr.run_js(B, keys, n, B["fps"], B["substeps"], node) if runtime == "js" else \
        tr.run_python(B, keys, n, B["fps"], B["substeps"])
    return {k: v[-1] for k, v in R["X"].items()}, actions, end


def verify_examples(B, examples, runtimes=("python", "js")):
    rep = []
    for k, ex in enumerate(examples):
        r = {"n": k, "question_en": ex.get("question_en", ""), "ok": True, "fail": []}
        for rt in runtimes:
            try:
                fin, _, _ = run_script(B, ex["script"], rt, ex.get("duration", 0))
            except tr.TwinError as e:
                r["ok"] = False
                r["fail"].append(f"{rt}: {e}")
                continue
            for s, v in ex.get("expect", {}).items():
                if s not in fin:
                    r["ok"] = False
                    r["fail"].append(f"{rt}: no state {s}")
                elif not close(fin[s], v, ex.get("tol")):
                    r["ok"] = False
                    r["fail"].append(f"{rt}: {s} = {fmt(fin[s])}, expected {fmt(v)}")
        rep.append(r)
    return rep


# ------------------------------------------------------------------ composing the documentation
def demo_ranges(stage, B):
    out = {}
    for s in B["states"]:
        a = stage.GetPrimAtPath(s["prim"]).GetAttribute("fab:value")
        ts = a.GetTimeSamples() if a else []
        if ts:
            vs = [a.Get(t) for t in ts]
            vs = [float(v) for v in vs if v is not None]
            if vs:
                out[s["id"]] = (min(vs), max(vs))
    return out


def controls_text(B, spec, cur):
    sc = {c["id"]: c for c in spec.get("controls", [])}
    L = []
    for n in cur.get("howto_notes", []):
        L.append(f"* {n}")
    if L:
        L.append("")
    L.append("Controls (in a runtime script a control is its id or the label printed on it; values are the "
             "control's own units, buttons and toggles 0/1):")
    for c in B["controls"]:
        lo, hi = c["range"]
        how = KIND_HOW.get(c["kind"], "set it to a value from {lo} to {hi}").format(lo=fmt(rnd(lo, 7)), hi=fmt(rnd(hi, 7)),
                                                                                d=fmt(rnd(c["default"], 7)))
        lab = f"'{c['label']}' " if c["label"] else ""
        joint = f"; moves joint {c['joint']}" if c["joint"] else ""
        part = sc.get(c["id"], {}).get("part")
        part = f" (part {part})" if part else ""
        verb = VERB.get(c["kind"], "set {c} <value>").format(c=c["id"])
        desc = c["desc"].rstrip(".")
        L.append(f"- {lab}[{c['id']}, {c['kind']}{part}]: {desc}. To operate: {how}; default {fmt(c['default'])}"
                 f"{joint}. Script: `{verb}`.")
    L.append("")
    L.append("Script grammar (twin_runtime.py --script): one action per line or ';' between them, optional "
             "'<seconds>' or '+<seconds>' first: press <control> [s] | hold <control> <s> | set <control> <value> "
             "[over <s>] | toggle <control> | release <control> | type <keys> | wait <s>.")
    return "\n".join(L)


def states_text(B, ranges):
    L = ["States (computed by the function every step; read them from the runtime's final state):"]
    for s in B["states"]:
        unit = s["unit"] if s["unit"] and s["unit"] != "-" else "no unit"
        lim = ""
        if s["min"] is not None or s["max"] is not None:
            lim = f"; limits {fmt(s['min'])}..{fmt(s['max'])}"
        rg = ranges.get(s["id"])
        demo = f"; demo range {fmt(rnd(rg[0], 4))}..{fmt(rnd(rg[1], 4))}" if rg else ""
        L.append(f"- {s['id']} [{unit}]: {s['desc'].rstrip('.') or '-'}. Init {fmt(s['init'])}{lim}{demo}.")
    return "\n".join(L)


def laws_text(B, spec, cur):
    units = {s["id"]: s["unit"] for s in B["states"]}
    L = []
    if not B["generated"]:
        L.append("The executable function is HAND-WRITTEN (twin:script:python / :js, same contract); the laws "
                 "below are the object's declared behaviours and summarise it. When they differ, the script rules.")
    else:
        L.append("The executable function (twin:script:python / :js) is generated from these laws, in this order, "
                 "every substep: set = recomputed, lag = relaxes towards the expression with time constant tau (tau_off, if given, when falling), "
                 "ode = integrates the expression.")
    L.append("Marks: [S#] = source in twin:doc:sources, est. = estimated, no mark = definition / bookkeeping.")
    for n in cur.get("law_notes", []):
        L.append(f"* {n}")
    for b in spec.get("behaviors", []):
        tgt = b.get("target", "")
        u = units.get(tgt, "")
        kind = b.get("kind", "set") + (f", tau {fmt(b['tau'])} s" if b.get("kind") == "lag" and "tau" in b else "") \
            + (f", falling tau {fmt(b['tau_off'])} s" if b.get("kind") == "lag" and b.get("tau_off") is not None else "")
        expr = str(b.get("expr", ""))
        if len(expr) > 260:
            expr = expr[:257] + "..."
        marks = []
        if b.get("src"):
            marks.append(str(b["src"]))
        if b.get("est"):
            marks.append("est.")
        mk = f" [{'; '.join(marks)}]" if marks else ""
        desc = str(b.get("desc", "")).strip().rstrip(".")
        L.append(f"- {tgt}{' [' + u + ']' if u and u != '-' else ''} ({kind}): {desc + '. ' if desc else ''}"
                 f"Law: {tgt} {'=' if b.get('kind', 'set') == 'set' else '->' if b.get('kind') == 'lag' else ' d/dt ='} {expr}{mk}")
    return "\n".join(L)


def limits_text(spec, cur):
    L = ["Not modelled:"]
    for n in cur.get("limits", []):
        L.append(f"- {n}")
    L += ["- Anything not listed under how-to: the twin has only the controls and states it declares; other "
          "functions of the real object are absent.",
          "- The function is a behavioural model of the object's working (laws over states), not a circuit, "
          "fluid or finite-element simulation; values marked est. are estimates.",
          "- Forces, contacts and collisions are not part of the function: controls are set directly (a finger "
          "or hand is not simulated); the physical rig (UsdPhysics) is a separate model."]
    a = spec.get("assumptions") or cur.get("assumptions", [])
    if a:
        L.append("Estimates and simplifications (from the build):")
        L += [f"- {x}" for x in a]
    return "\n".join(L)


def summary_en(spec, B, cur):
    if cur.get("summary_en"):
        return cur["summary_en"]
    labels = [c["label"] or c["id"] for c in B["controls"]]
    return (f"{spec.get('summary', '').strip()} Its digital twin can be operated with {len(labels)} control"
            f"{'s' if len(labels) != 1 else ''} ({', '.join(labels[:12])}{', ...' if len(labels) > 12 else ''}) and "
            f"computes {len(B['states'])} states from them with the laws in twin:doc:laws.")


def summary_es(spec, B, cur):
    if cur.get("summary_es"):
        return cur["summary_es"]
    labels = [c["label"] or c["id"] for c in B["controls"]]
    return (f"{spec.get('name', B['name'])} ({spec.get('brand', '')} {spec.get('model', '')}). Gemelo digital con "
            f"{len(labels)} control{'es' if len(labels) != 1 else ''} ({', '.join(labels[:12])}"
            f"{', ...' if len(labels) > 12 else ''}) y {len(B['states'])} estados calculados por las leyes de "
            f"twin:doc:laws. Descripción completa en inglés en twin:doc:summary:en.")


# ------------------------------------------------------------------ automatic (regression) examples
INTERNAL = re.compile(r"memory of|edge detection|previous|\(edge|counter of|bookkeeping|timer of", re.I)


def auto_examples(B, prelude="", limit=4):
    """Operate the main controls one by one and record what changes (verified later on both runtimes)."""
    cs = [c for c in B["controls"] if c["kind"] != "button" or True]
    cs.sort(key=lambda c: (c["joint"] is None, c["kind"] == "button"))
    base, _, _ = run_script(B, prelude + "; wait 0.5" if prelude else "wait 0.5")
    sid = {s["id"]: s for s in B["states"]}
    out = []
    for c in cs:
        if len(out) >= limit:
            break
        lo, hi = c["range"]
        lab = c["label"] or c["id"]
        if c["kind"] == "button":
            act, q_en = f"press {c['id']}", f"What happens if I press {lab}?"
        elif c["kind"] == "toggle":
            v = lo if c["default"] > (lo + hi) / 2 else hi
            act = f"set {c['id']} {fmt(v)}"
            w_en = "switch on" if v == hi else "switch off"
            q_en = f"What happens if I {w_en} {lab}?"
        else:
            v = hi if abs(c["default"] - hi) > 1e-9 else lo
            act = f"set {c['id']} {fmt(v)} over 0.5"
            q_en = f"What happens if I set {lab} to {fmt(v)}?"
        script = (prelude + "; " if prelude else "") + act + "; wait 2"
        try:
            fin, _, _ = run_script(B, script)
            ref, _, _ = run_script(B, (prelude + "; " if prelude else "") + "wait 0.5; wait 2.5")
        except tr.TwinError:
            continue
        ch = []
        for k, v1 in fin.items():
            v0 = ref.get(k, base.get(k))
            if v0 is None or v1 != v1 or abs(v1) == float("inf") or INTERNAL.search(sid[k]["desc"]):
                continue
            d = abs(v1 - v0) / max(1e-9, abs(v0), abs(v1))
            if abs(v1 - v0) > 1e-6 * max(1.0, abs(v0)):
                ch.append((d, k, v1))
        if not ch:
            continue
        ch.sort(reverse=True)
        exp = {k: rnd(v) for _, k, v in ch[:3]}
        out.append({"question_en": q_en, "script": script, "expect": exp, "auto": True})
    return out


# ------------------------------------------------------------------ compose / write
def compose(pkg):
    from pxr import Usd
    pkg, pid, usd = package_paths(pkg)
    spec = json.load(open(os.path.join(pkg, "spec.json")))
    stage, B = tr.read_twin(usd)
    cur = load_curated(pid)
    prelude = cur.get("prelude", "")
    examples = [dict(e) for e in cur.get("examples", [])]
    if len(examples) < 3:
        have = {e["script"] for e in examples}
        examples += [e for e in auto_examples(B, prelude, limit=max(3, 6 - len(examples))) if e["script"] not in have]
    doc = {
        "twin:doc:summary:en": summary_en(spec, B, cur),
        "twin:doc:summary:es": summary_es(spec, B, cur),
        "twin:doc:howto": controls_text(B, spec, cur),
        "twin:doc:states": states_text(B, demo_ranges(stage, B)),
        "twin:doc:laws": laws_text(B, spec, cur),
        "twin:doc:limits": limits_text(spec, cur),
        "twin:doc:sources": json.dumps(spec.get("sources") or cur.get("sources", []), ensure_ascii=False),
        "twin:doc:prelude": prelude,
        "twin:doc:readout": json.dumps(cur.get("readout", []), ensure_ascii=False),
        "twin:doc:aliases": json.dumps(cur.get("aliases", {}), ensure_ascii=False),
        **({"twin:doc:digit_map": json.dumps(cur["digit_map"], ensure_ascii=False)} if cur.get("digit_map") else {}),
        **({"twin:doc:text_map": json.dumps(cur["text_map"], ensure_ascii=False)} if cur.get("text_map") else {}),
        "twin:examples": json.dumps(examples, ensure_ascii=False),
    }
    del stage
    return {"pkg": pkg, "id": pid, "usd": usd, "B": B, "doc": doc, "examples": examples, "curated": bool(cur)}


def write_doc(usd, doc):
    from pxr import Sdf, Usd
    stage = Usd.Stage.Open(usd)
    fn = stage.GetDefaultPrim().GetChild("Function")
    T = Sdf.ValueTypeNames
    fn.CreateAttribute("twin:doc:api", T.Int).Set(DOC_API)
    for k, v in doc.items():
        fn.CreateAttribute(k, T.String).Set(v)
    stage.GetRootLayer().Save()
    del stage
    return package_usdz(usd)


def package_usdz(usd):
    """Regenerate <id>.usdz next to <id>.usda (also used by tools/twin_mcp.py --write-manifest)."""
    from pxr import Sdf, UsdUtils
    # the packager warns about every texture of the package; keep the console readable
    fd = os.dup(2)
    try:
        with open(os.devnull, "w") as dn:
            os.dup2(dn.fileno(), 2)
            ok = bool(UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(usd), usd[:-5] + ".usdz"))
    finally:
        os.dup2(fd, 2)
        os.close(fd)
    return ok


def read_doc(usd_or_stage):
    """{attribute name: value} of every twin:doc:* / twin:examples on /<Obj>/Function (JSON ones parsed)."""
    from pxr import Usd
    stage = Usd.Stage.Open(usd_or_stage) if isinstance(usd_or_stage, str) else usd_or_stage
    fn = stage.GetDefaultPrim().GetChild("Function")
    out = {}
    for a in (fn.GetAttributes() if fn else []):
        n = a.GetName()
        if n.startswith("twin:doc:") or n == "twin:examples":
            v = a.Get()
            if n in ("twin:examples", "twin:doc:sources", "twin:doc:readout", "twin:doc:aliases",
                     "twin:doc:digit_map", "twin:doc:text_map") and isinstance(v, str):
                try:
                    v = json.loads(v or "null")
                except ValueError:
                    pass
            out[n] = v
    return out


def process(pkg, write=True, check_only=False):
    if check_only:
        pkg, pid, usd = package_paths(pkg)
        _, B = tr.read_twin(usd)
        ex = read_doc(usd).get("twin:examples") or []
        rep = verify_examples(B, ex)
        return {"id": pid, "examples": len(ex), "passed": sum(r["ok"] for r in rep), "report": rep, "written": False}
    c = compose(pkg)
    rep = verify_examples(c["B"], c["examples"])
    ok = all(r["ok"] for r in rep) and len(rep) >= 3
    res = {"id": c["id"], "examples": len(rep), "passed": sum(r["ok"] for r in rep), "curated": c["curated"],
           "auto": sum(1 for e in c["examples"] if e.get("auto")), "report": rep, "written": False}
    if ok and write:
        res["usdz"] = write_doc(c["usd"], c["doc"])
        res["written"] = True
    res["doc"] = c["doc"]
    return res


def has_function(pkg):
    from pxr import Usd
    _, _, usd = package_paths(pkg)
    if not os.path.exists(usd):
        return False
    st = Usd.Stage.Open(usd)
    dp = st.GetDefaultPrim() if st else None
    fn = dp.GetChild("Function") if dp else None
    return bool(fn) and bool(fn.GetAttribute("twin:script:python"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("packages", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--skip", default=",".join(SKIP_DEFAULT), help="comma-separated ids skipped by --all")
    ap.add_argument("--check", action="store_true", help="verify the embedded examples only")
    ap.add_argument("--dry", action="store_true", help="compose and verify, do not write")
    ap.add_argument("--print", action="store_true", help="print the composed documentation")
    ap.add_argument("--json", default="", help="write the per-package report here")
    a = ap.parse_args()
    pkgs = list(a.packages)
    skipped = []
    if a.all:
        skip = {s for s in a.skip.split(",") if s}
        for d in sorted(glob.glob(os.path.join(ROOT, "package", "*", "data", "package_check.json"))):
            p = os.path.dirname(os.path.dirname(d))
            pid = os.path.basename(p)
            if pid in skip:
                skipped.append((pid, "skipped (--skip)"))
            elif not has_function(p):
                skipped.append((pid, "no Function prim / twin:script"))
            else:
                pkgs.append(p)
    if not pkgs and not skipped:
        ap.error("give package dirs or --all")
    allrep, bad = [], 0
    for p in pkgs:
        try:
            r = process(p, write=not a.dry, check_only=a.check)
        except Exception as e:  # noqa: BLE001 -- report and go on with the others
            r = {"id": os.path.basename(p.rstrip("/")), "error": f"{type(e).__name__}: {e}", "examples": 0, "passed": 0,
                 "written": False}
        ok = "error" not in r and r["passed"] == r["examples"] and r["examples"] >= 3
        bad += not ok
        extra = f" curated={int(r.get('curated', 0))} auto={r.get('auto', 0)}" if "curated" in r else ""
        print(f"{r['id']:<22} examples {r['passed']}/{r['examples']} {'OK ' if ok else 'FAIL'}"
              f"{' written' if r.get('written') else ''}{' usdz' if r.get('usdz') else ''}{extra}"
              f"{'  ' + r['error'] if 'error' in r else ''}", flush=True)
        for x in r.get("report", []):
            if not x["ok"]:
                print(f"    #{x['n']} {x['question_en']}: {'; '.join(x['fail'])}", flush=True)
        if a.print and "doc" in r:
            for k, v in r["doc"].items():
                print(f"--- {k}\n{v}")
        r.pop("doc", None)
        allrep.append(r)
    for pid, why in skipped:
        print(f"{pid:<22} SKIP {why}")
    if a.json:
        json.dump({"packages": allrep, "skipped": skipped}, open(a.json, "w"), indent=1, ensure_ascii=False)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
