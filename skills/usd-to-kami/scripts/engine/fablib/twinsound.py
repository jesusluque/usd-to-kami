"""The sound of a twin (`twin:sound`, sound_api 0, docs/SPEC.md section 9a): how a player synthesises it.

A DERIVED view, never new state. A twin that makes sound may declare, in fab/objects/<id>/twin_sound.json, its sound
sources: for each a waveform, and `freq` (Hz), `level_db` (dB SPL at 1 m) and `on` (> 0.5 = sounding) as expressions
over its OWN states in the port expression language (numbers, names, + - * / ** %, comparisons, and or not,
a if c else b, min max abs sqrt log10 clamp lerp), evaluated once per frame. funcmeta (every build, and in place on an
existing package) and twin_mcp --write-manifest embed it, canonical and compact, as the string attribute `twin:sound`
on /<Obj>/Function: exactly `{sound_api, sources}`. fab/SCHEMA.md, "Sound", documents the authoring;
tools/twin_sound.py (Python) and tools/twin_sound.mjs (JS) evaluate it.

The authored file may also carry `test` (the validator's switch-off checks, see SWITCH-OFF below) and `notes`. They
are authoring data: they stay in the side file and are NOT embedded, so the embedded JSON is exactly the SPEC's.

This module has no USD / numpy dependency at import: vocabulary, structural validation, embedding, reading.
"""
import json
import math
import os

SOUND_API = 0
ATTR = "twin:sound"
OBJECTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "objects")

WAVES = ("sine", "square", "saw", "triangle", "noise", "pink", "sample", "stream")
SOURCE_KEYS = ("id", "wave", "freq", "level_db", "on", "env", "partials", "sample", "sample_hz", "pos", "directivity",
               "stream", "mutes")
# wave "stream" (since 2026-12-06, twin:emulator): the samples come from a runtime extension, not from the expressions:
# `stream` names the producer ("emulator": the core's consumeAudioSamples(), PCM in -1..1 at its own rate), `level_db`
# is the SPL at 1 m of a full-scale sample, `on` gates it, `freq` is unused (write "1"). `mutes`: ids of scripted
# sources silenced while the stream is live (a player with the extension); without it the stream is silent and the
# muted sources play (the scripted fallback).
EXPR_KEYS = ("freq", "level_db", "on")
OFF_WITHIN = 0.3            # s: off-means-off (SPEC 9a)
OFF_DROP_DB = 40.0          # dB: or the level drops by at least this much


class SoundError(ValueError):
    pass


def _expr(e, where):
    """An expression, canonically a string (a JSON number is accepted and written as its string)."""
    if isinstance(e, bool):
        e = "1" if e else "0"
    if isinstance(e, (int, float)):
        if not math.isfinite(float(e)):
            raise SoundError(f"{where}: a finite number is required")
        e = repr(e) if isinstance(e, float) else str(e)
    if not isinstance(e, str) or not e.strip() or "__" in e or len(e) > 4000:
        raise SoundError(f"{where}: an expression (string or number) is required, got {e!r}")
    return e.strip()


def _num(v, where, lo=None, hi=None):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        raise SoundError(f"{where}: a number is required, got {v!r}")
    v = float(v)
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise SoundError(f"{where}: {v:g} outside {lo}..{hi}")
    return int(v) if v.is_integer() else v


def _source(s, k):
    where = f"sources[{k}]"
    if not isinstance(s, dict):
        raise SoundError(f"{where}: an object {{id, wave, freq, level_db, on, env?, partials?, sample?, pos?}}")
    bad = set(s) - set(SOURCE_KEYS) - {"desc"}
    if bad:
        raise SoundError(f"{where}: unknown key(s) {sorted(bad)} (known: {', '.join(SOURCE_KEYS)})")
    sid = s.get("id")
    if not isinstance(sid, str) or not sid.strip() or "__" in sid:
        raise SoundError(f"{where}: `id` (a non-empty string) is required")
    where = f"source {sid}"
    out = {"id": sid}
    if s.get("wave") not in WAVES:
        raise SoundError(f"{where}: wave {s.get('wave')!r} (one of {', '.join(WAVES)})")
    out["wave"] = s["wave"]
    for key in EXPR_KEYS:
        if key not in s:
            raise SoundError(f"{where}: `{key}` is required")
        out[key] = _expr(s[key], f"{where}.{key}")
    if "env" in s:
        e = s["env"]
        if not isinstance(e, dict) or set(e) != {"a", "d", "s", "r"}:
            raise SoundError(f"{where}.env: {{a, d, s, r}} (seconds, seconds, sustain fraction 0..1, seconds)")
        out["env"] = {"a": _num(e["a"], f"{where}.env.a", 0, 60), "d": _num(e["d"], f"{where}.env.d", 0, 60),
                      "s": _num(e["s"], f"{where}.env.s", 0, 1), "r": _num(e["r"], f"{where}.env.r", 0, 60)}
    if "partials" in s:
        p = s["partials"]
        if not isinstance(p, list) or not all(isinstance(q, list) and len(q) == 2 for q in p):
            raise SoundError(f"{where}.partials: [[ratio, gain_db], ...]")
        out["partials"] = [[_num(q[0], f"{where}.partials[{j}] ratio", 1e-6, 1e4),
                            _num(q[1], f"{where}.partials[{j}] gain_db", -200, 60)] for j, q in enumerate(p)]
    if out["wave"] == "sample" or "sample" in s:
        if out["wave"] != "sample":
            raise SoundError(f"{where}: `sample` needs wave 'sample'")
        f = s.get("sample")
        if not isinstance(f, str) or not f or f.startswith("/") or ".." in f.split("/"):
            raise SoundError(f"{where}.sample: a package-relative audio file")
        out["sample"] = f
        out["sample_hz"] = _num(s.get("sample_hz"), f"{where}.sample_hz", 1e-6, 1e6)
    elif "sample_hz" in s:
        raise SoundError(f"{where}: `sample_hz` only with wave 'sample'")
    if out["wave"] == "stream" or "stream" in s or "mutes" in s:
        if out["wave"] != "stream":
            raise SoundError(f"{where}: `stream` / `mutes` need wave 'stream'")
        if s.get("stream") not in ("emulator",):
            raise SoundError(f"{where}.stream: the producer ('emulator')")
        out["stream"] = s["stream"]
        m = s.get("mutes", [])
        if not isinstance(m, list) or not all(isinstance(x, str) and x for x in m):
            raise SoundError(f"{where}.mutes: a list of source ids")
        if m:
            out["mutes"] = list(m)
    if "pos" in s:
        pth = s["pos"]
        if not isinstance(pth, str) or not pth or pth.startswith("/") or ".." in pth.split("/") or "__" in pth:
            raise SoundError(f"{where}.pos: a prim path relative to the package root prim (e.g. Bodies/speaker)")
        out["pos"] = pth.rstrip("/")
    if "directivity" in s:
        d = s["directivity"]
        if not isinstance(d, dict) or set(d) != {"axis", "polar_db"} or not isinstance(d["axis"], list) \
                or len(d["axis"]) != 3 or not isinstance(d["polar_db"], list) or not d["polar_db"]:
            raise SoundError(f"{where}.directivity: {{axis: [x,y,z], polar_db: [[deg, dB], ...]}}")
        out["directivity"] = {"axis": [_num(x, f"{where}.directivity.axis") for x in d["axis"]],
                              "polar_db": [[_num(q[0], f"{where}.directivity deg", 0, 180),
                                            _num(q[1], f"{where}.directivity dB", -200, 60)]
                                           for q in d["polar_db"] if isinstance(q, list) and len(q) == 2]}
        if len(out["directivity"]["polar_db"]) != len(d["polar_db"]):
            raise SoundError(f"{where}.directivity.polar_db: [[deg, dB], ...]")
    return out


def _test(t):
    """The validator's switch-off checks: {off: [{desc?, at?, set: {control: value}}]} (authoring only)."""
    if not isinstance(t, dict) or set(t) - {"off", "new_input"}:
        raise SoundError("test: {off: [{desc?, at?, set: {control: value}}], new_input?}")
    out = {}
    offs = t.get("off") or []
    if not isinstance(offs, list):
        raise SoundError("test.off: a list of switch-offs")
    out["off"] = []
    for k, o in enumerate(offs):
        if not isinstance(o, dict) or not isinstance(o.get("set"), dict) or not o["set"] or set(o) - {"desc", "at", "set"}:
            raise SoundError(f"test.off[{k}]: {{desc?, at?, set: {{control: value}}}}")
        q = {"set": {str(c): _num(v, f"test.off[{k}].set.{c}") for c, v in o["set"].items()}}
        if "at" in o:
            q["at"] = _num(o["at"], f"test.off[{k}].at", 0)
        if o.get("desc"):
            q["desc"] = str(o["desc"])
        out["off"].append(q)
    if "new_input" in t:
        n = t["new_input"]
        if not isinstance(n, dict) or set(n) - {"stretch", "shift"}:
            raise SoundError("test.new_input: {stretch?, shift?} (the demo's key times t -> shift + stretch * t)")
        out["new_input"] = {k: _num(v, f"test.new_input.{k}", 0) for k, v in n.items()}
    return out


def normalize(d, keep_authoring=False):
    """The canonical declaration (raises SoundError): {sound_api, sources}. keep_authoring: also `test` / `notes`."""
    if not isinstance(d, dict):
        raise SoundError("twin_sound: a JSON object is required")
    bad = set(d) - {"sound_api", "sources", "test", "notes"}
    if bad:
        raise SoundError(f"twin_sound: unknown key(s) {sorted(bad)}")
    api = d.get("sound_api", SOUND_API)
    if isinstance(api, bool) or not isinstance(api, (int, float)) or int(api) != SOUND_API:
        raise SoundError(f"twin_sound: sound_api {api!r} (this reader knows {SOUND_API})")
    src = d.get("sources")
    if not isinstance(src, list) or not src:
        raise SoundError("twin_sound: `sources` (a non-empty list) is required")
    out = {"sound_api": SOUND_API, "sources": [_source(s, k) for k, s in enumerate(src)]}
    ids = [s["id"] for s in out["sources"]]
    if len(set(ids)) != len(ids):
        raise SoundError(f"twin_sound: duplicate source ids {sorted({i for i in ids if ids.count(i) > 1})}")
    if keep_authoring:
        if "test" in d:
            out["test"] = _test(d["test"])
        if d.get("notes"):
            out["notes"] = str(d["notes"])
    return out


def embedded(decl):
    """What is embedded: exactly {sound_api, sources} (SPEC 9a)."""
    return {"sound_api": decl["sound_api"], "sources": decl["sources"]}


def side_file(pid):
    return os.path.join(OBJECTS, str(pid), "twin_sound.json")


def load_side(pid, keep_authoring=False):
    """The canonical declaration from fab/objects/<id>/twin_sound.json, or None when the object has none."""
    f = side_file(pid)
    if not os.path.exists(f):
        return None
    with open(f) as fh:
        return normalize(json.load(fh), keep_authoring)


def dumps(decl):
    return json.dumps(embedded(decl), ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def embed(stage, root, pid):
    """Writes twin:sound on <root>/Function from the object's twin_sound.json. Returns the declaration or None
    (nothing written: the object declares no sound, so the stage is left exactly as it was)."""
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
    """(declaration or None, source): the embedded twin:sound, else (not embedded yet) the side file."""
    fn = stage.GetDefaultPrim().GetChild("Function")
    a = fn.GetAttribute(ATTR) if fn else None
    if a and a.HasAuthoredValue() and a.Get():
        return normalize(json.loads(a.Get())), "usd"
    if pid:
        d = load_side(pid)
        if d is not None:
            return d, f"fab/objects/{pid}/twin_sound.json"
    return None, None


def authoring(pid):
    """The side file's `test` and `notes` ({} when there is no side file or no test)."""
    d = load_side(pid, keep_authoring=True) if pid else None
    return {k: d[k] for k in ("test", "notes") if d and k in d}
