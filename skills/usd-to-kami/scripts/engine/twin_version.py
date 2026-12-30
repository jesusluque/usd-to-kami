#!/usr/bin/env python3
# Copyright (c) 2026 Lucab Ltd.
"""Versions of the flexo twins (SPEC 0.7.0 §12.1): one semver per twin, its history, and the copy embedded in the USD.

    twin_version.py bump <id> <major|minor|patch> --kind K --summary "..." [--rating N] [--date ISO]
    twin_version.py embed <id> [<id> ...] | --all [--force] [--min-free 25]
    twin_version.py rate <id> <score> "reason"      current rating (fab/valoracion.json) + history under the version
    twin_version.py show <id> [--usd]
    twin_version.py table [<id> ...] [--usd]

Where things live:
- `fab/objects/<id>/object.json`: "version" ("MAJOR.MINOR.PATCH") and "version_history"
  [{version, date, kind, summary, rating?, content_sha}], kind one of build|rework|fix|ports|sound|unbundle|variants|docs
  (variants = the colorway variantSet, tools/twin_variants.py, a MINOR bump; docs = only documentation, READMEs,
  twin_doc and manifests changed, no geometry, logic or materials, always a PATCH bump; SPEC 0.8.4).
  A twin with no "version" is 1.0.0.
- In the USD, on /<root>/Function (or the root prim when there is no Function): twin:version, twin:version_date,
  twin:content_sha256. The MCP manifest (twin:mcp:manifest) carries "twin_version", "twin_version_date" and
  "twin_content_sha256" (its own "version" field stays the manifest FORMAT, 1.2).
- `fab/valoracion.json` keeps {id: [score, reason]} (current); `fab/valoracion_history.json` keeps
  {id: [{version, score, reason, date}]}.

Bump rules: MAJOR = breaking change for consumers (a port, control or state id renamed or removed; an unbundle that
removes parts consumers used). MINOR = an improvement (visual or geometric rework, new logic, new ports, new sound,
re-rated up). PATCH = a fix with no behaviour change (labels, z-fight, size, metadata); kind docs is always PATCH.

twin:content_sha256 = sha256 of the usda root layer as USD writes it, without the lines of twin:version,
twin:version_date, twin:content_sha256, twin:mcp:manifest, twin:mcp:api and timestamp-like attributes (plus the bytes
of local sublayers, for layered packages). It covers the embedded scripts, ports, compat, sound and the geometry, and is
stable across re-embeds.

`tools/twin_mcp.py --write-manifest` calls embed_stage() itself, so every package it writes carries its version.
Writes are atomic (temp file + os.replace); object.json is re-read just before each write.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OBJ = os.path.join(ROOT, "fab", "objects")
PKG = os.path.join(ROOT, "package")
VAL = os.path.join(ROOT, "fab", "valoracion.json")
VALH = os.path.join(ROOT, "fab", "valoracion_history.json")
KINDS = ("build", "rework", "fix", "ports", "sound", "unbundle", "variants", "docs", "light")   # variants: colorway variantSet (MINOR)
PATCH_ONLY = ("docs",)   # docs: documentation / README / twin_doc / manifest only, no geometry, logic or materials
DEFAULT = "1.0.0"
ATTRS = ("twin:version", "twin:version_date", "twin:content_sha256")
_SKIP = re.compile(r"^\s*(?:custom\s+)?(?:uniform\s+)?[\w:]+(?:\[\])?\s+"
                   r"(?:twin:(?:version|version_date|content_sha256|mcp:manifest|mcp:api)"
                   r"|[\w:]*(?:timestamp|time_stamp|built_at|build_time|generated_at)[\w:]*)\s*=")
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class VersionError(Exception):
    pass


# ------------------------------------------------------------------ small helpers
def now():
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M")


def parse(v):
    m = _SEMVER.match(str(v or ""))
    if not m:
        raise VersionError(f"not a MAJOR.MINOR.PATCH version: {v!r}")
    return tuple(int(x) for x in m.groups())


def bumped(v, part):
    a, b, c = parse(v)
    return {"major": f"{a + 1}.0.0", "minor": f"{a}.{b + 1}.0", "patch": f"{a}.{b}.{c + 1}"}[part]


def write_json(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def obj_path(pid):
    return os.path.join(OBJ, pid, "object.json")


def load_obj(pid):
    p = obj_path(pid)
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def version_of(pid):
    """(version, date) from object.json; a twin with no version is 1.0.0."""
    o = load_obj(pid)
    h = o.get("version_history") or []
    return o.get("version") or DEFAULT, (h[-1].get("date") if h else "") or ""


def update_obj(pid, fn):
    """Re-read object.json, apply fn(dict) -> dict, write it atomically. Returns the new dict."""
    p = obj_path(pid)
    if not os.path.isdir(os.path.dirname(p)):
        raise VersionError(f"{pid}: no fab/objects/{pid}/")
    o = fn(load_obj(pid))
    write_json(p, o)
    return o


def pkg_usd(pid):
    return os.path.join(PKG, pid, f"{pid}.usda")


# ------------------------------------------------------------------ content hash
def layer_digest(text):
    h = hashlib.sha256()
    for line in text.splitlines(True):
        if "=" in line and _SKIP.match(line):
            continue
        h.update(line.encode("utf-8"))
    return h.hexdigest()


def content_sha(layer):
    """sha256 of an Sdf.Layer (or a usda path) without the version / manifest / timestamp lines."""
    if isinstance(layer, str):
        from pxr import Sdf
        layer = Sdf.Layer.FindOrOpen(layer)
    d = layer_digest(layer.ExportToString())
    subs = []
    for sp in layer.subLayerPaths:                    # layered packages (anglepoise1227): local sublayers' bytes too
        f = layer.ComputeAbsolutePath(sp)
        if f and os.path.isfile(f):
            with open(f, "rb") as fh:
                subs.append(hashlib.sha256(fh.read()).hexdigest())
    return hashlib.sha256((d + "".join(subs)).encode()).hexdigest() if subs else d


def read_usd_version(usd):
    """{twin:version, twin:version_date, twin:content_sha256} as written in a usda file (text scan, no USD load)."""
    out = {}
    rx = re.compile(r'^\s*(?:custom\s+)?string\s+(twin:(?:version|version_date|content_sha256))\s*=\s*"([^"]*)"')
    try:
        with open(usd, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "twin:version" in line or "twin:content_sha256" in line:
                    m = rx.match(line)
                    if m:
                        out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


# ------------------------------------------------------------------ bump / rate
def _ensure_history(o, pid):
    if not o.get("version_history"):
        v = o.get("version") or DEFAULT
        d = ""
        try:
            d = datetime.datetime.fromtimestamp(os.stat(os.path.join(OBJ, pid)).st_birthtime).strftime("%Y-%m-%dT%H:%M")
        except (OSError, AttributeError):
            pass
        o["version_history"] = [{"version": v, "date": d, "kind": "build",
                                 "summary": "First build (version assigned by default, history not recorded)",
                                 "content_sha": ""}]
        o["version"] = v
    return o


def bump(pid, part, kind, summary, rating=None, date=None):
    if kind not in KINDS:
        raise VersionError(f"kind must be one of {', '.join(KINDS)}")
    if part not in ("major", "minor", "patch"):
        raise VersionError("part must be major, minor or patch")
    if kind in PATCH_ONLY and part != "patch":
        raise VersionError(f"kind {kind} is a PATCH-level kind (documentation only); use part patch")
    summary = " ".join(str(summary or "").split())
    if not summary:
        raise VersionError("--summary is required (English, one line)")
    res = {}

    def fn(o):
        first = not o.get("version_history") and not o.get("version")
        if first and kind == "build":                # the first build of a new twin is 1.0.0
            new = DEFAULT
            o["version_history"] = []
        else:
            _ensure_history(o, pid)
            new = bumped(o["version"], part)
        e = {"version": new, "date": date or now(), "kind": kind, "summary": summary}
        if rating is not None:
            e["rating"] = rating
        e["content_sha"] = ""
        o["version"] = new
        o["version_history"].append(e)
        res.update(e)
        return o
    update_obj(pid, fn)
    return res


def load_valh():
    if os.path.exists(VALH):
        with open(VALH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def rate(pid, score, reason, date=None):
    """Current rating in fab/valoracion.json + an entry under the current version in fab/valoracion_history.json."""
    v, _ = version_of(pid)
    d = date or now()
    with open(VAL, encoding="utf-8") as f:
        val = json.load(f)
    val[pid] = [score, reason]
    write_json(VAL, val)
    h = load_valh()
    h.setdefault(pid, []).append({"version": v, "score": score, "reason": reason, "date": d})
    write_json(VALH, h)

    def fn(o):
        hist = o.get("version_history") or []
        if hist and hist[-1].get("version") == v:
            hist[-1]["rating"] = score
        return o
    if os.path.exists(obj_path(pid)):
        update_obj(pid, fn)
    return {"id": pid, "version": v, "score": score}


# ------------------------------------------------------------------ embed
def _record_sha(pid, ver, sha):
    """Fill content_sha of the history entry of `ver` if empty; warn when the content changed without a bump."""
    note = ""

    def fn(o):
        nonlocal note
        hist = o.get("version_history") or []
        if not hist or hist[-1].get("version") != ver:
            return o
        old = hist[-1].get("content_sha") or ""
        if not old:
            hist[-1]["content_sha"] = sha
        elif old != sha:
            note = (f"content changed since {ver} was recorded (sha {old[:12]} -> {sha[:12]}) without a bump: "
                    f"run tools/twin_version.py bump {pid} ... if the change is real")
        return o
    if os.path.exists(obj_path(pid)):
        o = load_obj(pid)
        hist = o.get("version_history") or []
        if not hist or hist[-1].get("version") != ver or hist[-1].get("content_sha") == sha:
            return ""                                 # nothing to record (no history yet, or already recorded)
        update_obj(pid, fn)
    return note


def info(pid, sha, ver=None, date=None):
    if ver is None:
        ver, date = version_of(pid)
    return {"version": ver, "version_date": date or "", "content_sha256": sha}


def embed_stage(stage, pid, record=True):
    """Write twin:version / twin:version_date / twin:content_sha256 on a Usd.Stage (not saved). Used by
    tools/twin_mcp.py --write-manifest just before it builds the manifest. Returns the info dict."""
    from pxr import Sdf
    sha = content_sha(stage.GetRootLayer())
    inf = info(pid, sha)
    root = stage.GetDefaultPrim()
    prim = root.GetChild("Function") or root
    for k, a in zip(("version", "version_date", "content_sha256"), ATTRS):
        prim.CreateAttribute(a, Sdf.ValueTypeNames.String).Set(inf[k])
    if record:
        n = _record_sha(pid, inf["version"], sha)
        if n:
            print(f"{pid}: warning: {n}", file=sys.stderr, flush=True)
    return inf


def manifest_fields(inf):
    return {"twin_version": inf["version"], "twin_version_date": inf["version_date"],
            "twin_content_sha256": inf["content_sha256"]}


def _target_prim(layer, root):
    from pxr import Sdf
    fp = Sdf.Path(f"/{root}/Function")
    spec = layer.GetPrimAtPath(fp)
    if spec:
        return spec
    from pxr import Usd                                # Function composed from elsewhere: author an over here
    st = Usd.Stage.Open(layer)
    if st.GetPrimAtPath(fp):
        return Sdf.CreatePrimInLayer(layer, fp)
    return layer.GetPrimAtPath(Sdf.Path(f"/{root}"))


def _set_str(prim_spec, name, value):
    from pxr import Sdf
    a = prim_spec.attributes.get(name) if hasattr(prim_spec.attributes, "get") else None
    if a is None:
        try:
            a = prim_spec.attributes[name]
        except (KeyError, IndexError):
            a = None
    if not a:
        a = Sdf.AttributeSpec(prim_spec, name, Sdf.ValueTypeNames.String, Sdf.VariabilityVarying, True)
    a.default = value


def _usdz(usd):
    from pxr import Sdf, UsdUtils
    out = usd[:-5] + ".usdz"
    tmp = os.path.join(os.path.dirname(usd), f".{os.path.basename(usd)[:-5]}.ver{os.getpid()}.usdz")
    fd = os.dup(2)
    try:
        with open(os.devnull, "w") as dn:
            os.dup2(dn.fileno(), 2)
            ok = bool(UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(usd), tmp))
    finally:
        os.dup2(fd, 2)
        os.close(fd)
    if ok:
        os.replace(tmp, out)
    elif os.path.exists(tmp):
        os.remove(tmp)
    return ok


class Busy(Exception):
    pass


def embed(pid, force=False, quiet_s=600):
    """Embed the version of fab/objects/<id>/object.json in package/<id>/<id>.usda (+ manifest field), regenerate the
    usdz. Raises Busy when the package changed in the last `quiet_s` seconds or while we worked (another agent)."""
    from pxr import Sdf
    usd = pkg_usd(pid)
    if not os.path.exists(usd):
        raise VersionError(f"{pid}: no {usd}")
    m0 = os.path.getmtime(usd)
    if not force and time.time() - m0 < quiet_s:
        raise Busy(f"usda modified {int(time.time() - m0)} s ago")
    layer = Sdf.Layer.FindOrOpen(usd)
    if layer.dirty:
        layer.Reload(True)
    root = layer.defaultPrim
    if not root:
        raise VersionError(f"{pid}: usda has no defaultPrim")
    sha = content_sha(layer)
    inf = info(pid, sha)
    old = {}
    prim = _target_prim(layer, root)
    for a in ATTRS:
        s = prim.attributes.get(a) if hasattr(prim.attributes, "get") else None
        old[a] = s.default if s else None
    mf = layer.GetAttributeAtPath(Sdf.Path(f"/{root}/Function.twin:mcp:manifest"))
    man = None
    if mf and isinstance(mf.default, str) and mf.default:
        try:
            man = json.loads(mf.default)
        except ValueError:
            man = None
    same = (old.get("twin:version") == inf["version"] and old.get("twin:version_date") == inf["version_date"]
            and old.get("twin:content_sha256") == sha
            and (man is None or all(man.get(k) == v for k, v in manifest_fields(inf).items())))
    note = _record_sha(pid, inf["version"], sha)
    if same:
        return dict(inf, id=pid, changed=False, note=note)
    for k, a in zip(("version", "version_date", "content_sha256"), ATTRS):
        _set_str(prim, a, inf[k])
    if man is not None:
        man.update(manifest_fields(inf))
        mf.default = json.dumps(man, ensure_ascii=False, separators=(",", ":"))
    tmp = os.path.join(os.path.dirname(usd), f".{pid}.ver{os.getpid()}.usda")
    if not layer.Export(tmp):
        raise VersionError(f"{pid}: export failed")
    if os.path.getmtime(usd) != m0:                   # someone wrote the package while we worked: leave it to them
        os.remove(tmp)
        layer.Reload(True)                            # drop our in-memory edits
        raise Busy("usda changed while embedding")
    os.replace(tmp, usd)
    del layer, prim, mf                               # the registry drops the edited layer with its last reference
    ok = _usdz(usd)
    return dict(inf, id=pid, changed=True, usdz=ok, manifest=man is not None, note=note)


def mem_free():
    try:
        out = subprocess.run(["memory_pressure"], capture_output=True, text=True, timeout=30).stdout
        m = re.search(r"free percentage:\s*(\d+)%", out)
        return int(m.group(1)) if m else 100
    except Exception:  # noqa: BLE001
        return 100


def packages():
    return sorted(d for d in os.listdir(PKG)
                  if not d.startswith((".", "_")) and os.path.exists(pkg_usd(d)))


def embed_many(ids, force=False, min_free=25, retry_wait=600):
    """One package at a time, waiting for memory; packages busy (changed < 10 min ago) are retried at the end."""
    res, later = {}, []
    for rnd in range(3):
        todo = ids if rnd == 0 else later
        later = []
        if rnd and todo:
            print(f"-- retry round {rnd}: {len(todo)} busy packages, waiting {retry_wait} s", flush=True)
            time.sleep(retry_wait)
        for pid in todo:
            while mem_free() < min_free:
                print(f"   memory below {min_free} % free: waiting", flush=True)
                time.sleep(30)
            t0 = time.time()
            try:
                r = embed(pid, force=force)
                res[pid] = r
                print(f"{pid:<26} {r['version']:<8} sha {r['content_sha256'][:12]} "
                      f"{'written' if r['changed'] else 'unchanged'}"
                      f"{'' if not r['changed'] else (', usdz ' + ('ok' if r['usdz'] else 'FAIL'))}"
                      f"{'' if r.get('manifest', True) else ', no manifest'} ({time.time() - t0:.0f} s)"
                      f"{('  NOTE ' + r['note']) if r.get('note') else ''}", flush=True)
            except Busy as e:
                later.append(pid)
                print(f"{pid:<26} busy ({e}): later", flush=True)
            except Exception as e:  # noqa: BLE001
                res[pid] = {"id": pid, "error": f"{type(e).__name__}: {e}"}
                print(f"{pid:<26} FAIL {type(e).__name__}: {e}", flush=True)
        if not later:
            break
    for pid in later:
        res[pid] = {"id": pid, "error": "busy (being rebuilt): not embedded, run embed again later"}
        print(f"{pid:<26} SKIPPED: still busy", flush=True)
    return res


# ------------------------------------------------------------------ show / table
def rating_hist(pid, valh=None):
    valh = load_valh() if valh is None else valh
    return valh.get(pid, [])


def show(pid, usd=False):
    o = load_obj(pid)
    print(f"{pid}: version {o.get('version') or DEFAULT + ' (default)'}")
    for e in o.get("version_history") or []:
        r = f" rating {e['rating']}" if e.get("rating") is not None else ""
        print(f"  {e['version']:<8} {e.get('date', ''):<17} {e.get('kind', ''):<9}{r}  {e.get('summary', '')}"
              f"{'  sha ' + e['content_sha'][:12] if e.get('content_sha') else ''}")
    rh = rating_hist(pid)
    if rh:
        print("  ratings: " + " -> ".join(f"{h['score']}@{h['version']}" for h in rh))
    if usd:
        u = read_usd_version(pkg_usd(pid))
        print(f"  usd: {u.get('twin:version', '(none)')} {u.get('twin:version_date', '')} "
              f"sha {u.get('twin:content_sha256', '')[:12]}")


def table(ids=None, usd=False):
    ids = ids or packages()
    valh = load_valh()
    try:
        with open(VAL, encoding="utf-8") as f:
            val = json.load(f)
    except OSError:
        val = {}
    print(f"{'id':<26} {'version':<8} {'date':<17} {'last':<9} {'rating':<6} {'ratings by version':<34}"
          f"{' usd' if usd else ''}")
    for pid in ids:
        o = load_obj(pid)
        h = o.get("version_history") or []
        last = h[-1] if h else {}
        rv = val.get(pid, [None])[0]
        rh = " -> ".join(f"{x['score'] if x['score'] is not None else '?'}@{x['version']}" for x in valh.get(pid, []))
        u = ""
        if usd:
            uv = read_usd_version(pkg_usd(pid)).get("twin:version", "-")
            u = f" {uv}{'' if uv == (o.get('version') or DEFAULT) else ' (!)'}"
        print(f"{pid:<26} {o.get('version') or DEFAULT:<8} {last.get('date', ''):<17} {last.get('kind', ''):<9} "
              f"{'' if rv is None else rv:<6} {rh:<34}{u}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sp = ap.add_subparsers(dest="cmd", required=True)
    b = sp.add_parser("bump")
    b.add_argument("id")
    b.add_argument("part", choices=["major", "minor", "patch"])
    b.add_argument("--kind", required=True, choices=KINDS)
    b.add_argument("--summary", required=True)
    b.add_argument("--rating", type=float)
    b.add_argument("--date")
    e = sp.add_parser("embed")
    e.add_argument("ids", nargs="*")
    e.add_argument("--all", action="store_true")
    e.add_argument("--force", action="store_true", help="embed even if the package changed in the last 10 min")
    e.add_argument("--min-free", type=int, default=25)
    r = sp.add_parser("rate")
    r.add_argument("id")
    r.add_argument("score", type=float)
    r.add_argument("reason")
    s = sp.add_parser("show")
    s.add_argument("id")
    s.add_argument("--usd", action="store_true")
    t = sp.add_parser("table")
    t.add_argument("ids", nargs="*")
    t.add_argument("--usd", action="store_true", help="also read twin:version from each usda (slow)")
    a = ap.parse_args()
    try:
        if a.cmd == "bump":
            rt = None if a.rating is None else (int(a.rating) if a.rating == int(a.rating) else a.rating)
            e = bump(a.id, a.part, a.kind, a.summary, rt, a.date)
            print(f"{a.id}: {e['version']} ({e['kind']}) {e['summary']}\n"
                  f"next: tools/twin_mcp.py --write-manifest package/{a.id} (embeds it) "
                  f"or tools/twin_version.py embed {a.id}")
        elif a.cmd == "embed":
            ids = packages() if a.all else a.ids
            if not ids:
                ap.error("give ids or --all")
            res = embed_many(ids, force=a.force, min_free=a.min_free)
            bad = [k for k, v in res.items() if v.get("error")]
            print(f"done: {len(res) - len(bad)} ok, {len(bad)} not embedded" + (f": {' '.join(bad)}" if bad else ""))
            return 1 if bad else 0
        elif a.cmd == "rate":
            sc = int(a.score) if a.score == int(a.score) else a.score
            r = rate(a.id, sc, a.reason)
            print(f"{a.id}: {r['score']} recorded under {r['version']}")
        elif a.cmd == "show":
            show(a.id, a.usd)
        elif a.cmd == "table":
            table(a.ids, a.usd)
    except VersionError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
