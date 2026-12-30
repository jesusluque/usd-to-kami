#!/usr/bin/env python3
"""Port standard (docs/SPEC.md §8.2-8.4, SPEC 0.6.0): the registry, the validator and the mating rules.

    fab/.venv/bin/python tools/ports_standard.py --check [id ...]        validate fab/objects/*/twin_ports.json
    fab/.venv/bin/python tools/ports_standard.py --mates a.port b.port   can this out-port feed that in-port?
    (link mating: tools/links_check.py utility_route() checks that every registered link mates, directly or via a utility twin)

Used by tools/twin_mcp.py (twin_connect refuses what does not mate) and tools/links_check.py. The registry is
fab/ports/interfaces.json (written by fab/ports/build_registry.py). Renaming legacy ids and fields is
tools/ports_rename.py (fab/ports/rename_map.json); this file only checks.
"""
import argparse
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REGISTRY = os.path.join(ROOT, "fab", "ports", "interfaces.json")
_REG = None

KIND_CLASS = {"rf_video": "rf_video", "composite": "composite", "rgb": "rgb", "audio": "audio",
              "audio_line": "audio_line", "power": "power", "mechanical": "mechanical", "data": "data",
              "light": "light", "fluid": "fluid", "heat": "heat"}


def registry():
    global _REG
    if _REG is None:
        _REG = json.load(open(REGISTRY))
    return _REG


def iface(name):
    return registry()["interfaces"].get(name)


def short_of(name):
    i = iface(name)
    return i["short"] if i else None


def signals_of(p):
    s = p.get("signal")
    return [s] if isinstance(s, str) else list(s or [])


# ------------------------------------------------------------------ validation of one port
def id_ok(name, interface):
    sh = short_of(interface)
    if not sh:
        return False
    return re.fullmatch(registry()["naming"]["port_id_regex"].replace("{short}", re.escape(sh)), name) is not None


def check_port(p, states=None, powered_hint=None):
    """List of problems (strings) of one port declaration against the registry. `states`: the twin's state ids."""
    R = registry()
    out = []
    n = p.get("name", "?")
    if p.get("direction") not in ("in", "out"):
        out.append(f"{n}: direction must be in / out")
    it = p.get("interface")
    if not it:
        out.append(f"{n}: no interface (SPEC 0.6.0 §8.2)")
    elif it not in R["interfaces"]:
        out.append(f"{n}: interface {it!r} is not in the registry")
    elif not id_ok(n, it):
        out.append(f"{n}: id is not <function>_{short_of(it)}[_<index>] (lower snake_case; §8.2)")
    sigs = signals_of(p)
    if not sigs:
        out.append(f"{n}: no signal")
    for s in sigs:
        if s not in R["signals"]:
            out.append(f"{n}: signal {s!r} is not in the registry")
        elif p.get("kind") and R["signals"][s]["class"] != p["kind"]:
            out.append(f"{n}: signal {s} is class {R['signals'][s]['class']}, the port's kind is {p.get('kind')}")
    frx = re.compile(R["naming"]["field_regex"])
    bad_suf = tuple(R["naming"]["forbidden_field_suffixes"])
    for f, d in (p.get("fields") or {}).items():
        if not frx.fullmatch(f):
            out.append(f"{n}.{f}: field names are lower snake_case")
        elif f.endswith(bad_suf) and not d.get("quantity") in ("code", "count", "logical", "data_word"):
            out.append(f"{n}.{f}: no unit in a field name (§8.2)")
        q = d.get("quantity")
        if not q:
            out.append(f"{n}.{f}: no quantity")
        elif q not in R["quantities"]:
            out.append(f"{n}.{f}: quantity {q!r} is not in the registry")
        elif d.get("unit") != R["quantities"][q]["unit"]:
            out.append(f"{n}.{f}: unit {d.get('unit')!r}, the canonical unit of {q} is {R['quantities'][q]['unit']!r}")
        if states is not None and d.get("state") not in states:
            out.append(f"{n}.{f}: state {d.get('state')!r} unknown")
    for f in p.get("reads") or []:
        if not frx.fullmatch(f):
            out.append(f"{n}: reads {f!r}: field names are lower snake_case")
    if p.get("kind") == "power" and p.get("direction") == "in" and (p.get("interface") or "") != "test_probe":
        if "dc" in sigs and not p.get("dc"):
            out.append(f"{n}: a DC power in-port declares dc: {{volts, tolerance, polarity}}")
        if (it or "").startswith("iec60086_") and not p.get("cells"):
            out.append(f"{n}: a battery holder declares cells: {{designation, count}}")
        if not p.get("supply"):
            out.append(f"{n}: a power in-port declares supply: {{assumed: true, ...}} (§8.4)")
    if p.get("gate"):
        g = p["gate"]
        if not g.get("script") and not g.get("drive") and not (g.get("control") and "off" in g and g.get("on_when")):
            out.append(f"{n}: gate is {{control, off, on_when[, latch]}}, {{drive: control}} or {{script: true}}")
    return out


def check_twin(pid, ports, states=None, util=False):
    out = []
    seen = set()
    for p in ports:
        if p.get("name") in seen:
            out.append(f"{p.get('name')}: duplicate port id")
        seen.add(p.get("name"))
        out += check_port(p, states)
    if util and not pid.startswith("util_"):
        out.append("a utility twin's id starts with util_")
    return out


# ------------------------------------------------------------------ mating
def _also(sig):
    s = registry()["signals"].get(sig) or {}
    return set(s.get("also_accepts") or []) | {sig}


def interfaces_mate(a, b):
    """(ok, why) for two interface ids, in either order."""
    R = registry()["interfaces"]
    ia, ib = R.get(a), R.get(b)
    if ia is None or ib is None:
        return False, f"unknown interface {a if ia is None else b!r}"
    if b in ia["mates"] or a in ib["mates"]:
        return True, "mates"
    fam = registry()["families"]
    if (ia["family"] == ib["family"] and ia["gender"] == ib["gender"]
            and ia["gender"] in ("jack", "socket", "receptacle", "female", "terminal")
            and fam[ia["family"]].get("patch_cord")):
        return True, f"through a standard {fam[ia['family']]['name']} cord"
    return False, f"{a} does not mate {b}"


def signal_ok(sp, dp):
    """(ok, why): the out-port's signal (one of its list) is accepted by the in-port."""
    so, si = signals_of(sp), signals_of(dp)
    if not so or not si:
        return False, "signal missing"
    acc = set()
    for s in si:
        acc |= _also(s)
    hit = [s for s in so if s in acc]
    if not hit:
        return False, f"{'/'.join(so)} is not accepted by an input for {'/'.join(si)}"
    if "dc" in hit and (sp.get("dc") or dp.get("dc")):
        a, b = sp.get("dc") or {}, dp.get("dc") or {}
        if a.get("volts") is not None and b.get("volts") is not None:
            tol = float(b.get("tolerance", 0.1))
            va = float(a["volts"])
            cs, cd = (sp.get("cells") or {}).get("count"), (dp.get("cells") or {}).get("count")
            if isinstance(cs, dict) and isinstance(cd, (int, float)):
                va *= float(cd)                 # a battery utility's per-cell volts x the holder's count
            if abs(va - float(b["volts"])) > tol * float(b["volts"]) + 1e-9:
                return False, f"{va:g} V DC into a {b['volts']} V input (±{tol * 100:g} %)"
        if a.get("polarity") and b.get("polarity") and a["polarity"] != b["polarity"]:
            return False, f"polarity {a['polarity']} into a {b['polarity']} input"
        if a.get("size_mm") and b.get("size_mm") and list(a["size_mm"]) != list(b["size_mm"]):
            return False, f"barrel {a['size_mm']} mm into a {b['size_mm']} mm jack"
    a, b = sp.get("cells") or {}, dp.get("cells") or {}
    ca, cb = a.get("count"), b.get("count")           # a count may follow a state ({"state": ...}): checked live
    if isinstance(ca, (int, float)) and isinstance(cb, (int, float)) and int(ca) != int(cb):
        return False, f"{a['count']} cells into a holder for {b['count']}"
    tun = dp.get("tuner")
    car = sp.get("carrier") or {}
    if tun and isinstance(car.get("mhz"), (int, float)):
        if not any(lo <= car["mhz"] <= hi for lo, hi in tun.get("mhz", [])):
            return False, f"carrier {car['mhz']} MHz outside the tuner's ranges"
    return True, hit[0]


def fields_ok(sp, dp, sfields=None):
    """(ok, why): the receiver reads at least one field the source sends (case-exact). A passthrough source
    forwards its upstream's fields (`sfields`, when known)."""
    own = set(sp.get("fields") or {})
    want = dp.get("reads")
    if sp.get("passthrough"):                  # forwards its upstream's fields (+ its own): known only once linked
        if sfields is None:
            return True, "reads all (passthrough: the upstream's fields)"
        sent = set(sfields) | own
    else:
        sent = set(sfields) if sfields is not None else own
    if want is None:
        return True, "reads all"
    if not want and not sent:
        return True, "no fields"
    common = sorted(set(want) & sent)
    if not common:
        return False, f"reads {sorted(want)} but the source sends {sorted(sent)}"
    return True, f"reads {common}"


def mates(sp, dp, sfields=None):
    """(ok, reasons) for linking out-port sp to in-port dp: interface, signal, fields."""
    why = []
    if sp.get("direction") != "out" or dp.get("direction") != "in":
        return False, ["connect an out-port to an in-port"]
    if sp.get("kind") != dp.get("kind"):
        return False, [f"kinds differ: {sp.get('kind')} / {dp.get('kind')}"]
    if not sp.get("interface") or not dp.get("interface"):
        return True, ["legacy port without interface: not checked"]
    ok1, w1 = interfaces_mate(sp["interface"], dp["interface"])
    ok2, w2 = signal_ok(sp, dp)
    ok3, w3 = fields_ok(sp, dp, sfields)
    why = [w1, w2, w3]
    return ok1 and ok2 and ok3, why


def utility_hint(sp, dp):
    """The utility twin that would make an impossible link, by convention util_<from>_to_<to>."""
    a, b = short_of(sp.get("interface") or "") or "?", short_of(dp.get("interface") or "") or "?"
    so, si = signals_of(sp), signals_of(dp)
    if a == b and so and si and so[0] != si[0]:
        return f"util_{so[0].replace('_rf', '')}_to_{si[0].replace('_rf', '')}"
    return f"util_{a}_to_{b}"


# ------------------------------------------------------------------ CLI
def load_ports(pid):
    f = os.path.join(ROOT, "fab", "objects", pid, "twin_ports.json")
    return json.load(open(f)).get("ports", []) if os.path.exists(f) else []


def port_of(ref):
    pid, pn = ref.rsplit(".", 1)
    for p in load_ports(pid):
        if p.get("name") == pn:
            return p
    raise SystemExit(f"{ref}: no such port")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--mates", nargs=2, metavar=("FROM", "TO"))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.mates:
        ok, why = mates(port_of(a.mates[0]), port_of(a.mates[1]))
        print(("MATES" if ok else "DOES NOT MATE") + ": " + "; ".join(why))
        if not ok:
            print("utility:", utility_hint(port_of(a.mates[0]), port_of(a.mates[1])))
        return 0 if ok else 1
    files = sorted(glob.glob(os.path.join(ROOT, "fab", "objects", "*", "twin_ports.json")))
    ids = a.ids or [os.path.basename(os.path.dirname(f)) for f in files]
    bad, res = 0, {}
    for pid in ids:
        try:
            ports = load_ports(pid)
        except ValueError as e:
            res[pid] = [f"twin_ports.json: {e}"]
            bad += 1
            continue
        probs = check_twin(pid, ports, util=pid.startswith("util_"))
        res[pid] = probs
        bad += bool(probs)
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        for pid, probs in res.items():
            if probs:
                print(f"{pid}: {len(probs)} problem(s)")
                for x in probs[:12]:
                    print("   ", x)
        print(f"{len(ids) - bad}/{len(ids)} twins conform to the port standard")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
