#!/usr/bin/env python3
# Copyright (c) 2026 Lucab Ltd.
"""MCP server per digital twin: an LLM client operates and queries ONE object from its USD alone.

    twin_mcp.py package/<id>/<id>.usda [--runtime python|js]   stdio MCP server "twin-<id>"
    twin_mcp.py --all package/ [--runtime python|js]           one server for every package ("twin-all")
    twin_mcp.py --write-manifest package/<id> [...]            embed twin:mcp:manifest (and the twin's version,
                                                               tools/twin_version.py) in the usda, regenerate the usdz
    twin_mcp.py --print-manifest package/<id>/<id>.usda        print the manifest (embedded, or generated)

Everything comes from /<Obj>/Function (twin:script:*, controls, states, effects, twin:doc:*, twin:examples), nothing
from spec.json. The server holds a LIVE session: init() once, then the embedded function is stepped at
twin:fps x twin:substeps exactly like tools/twin_runtime.py's loop (Python: the AST-whitelisted twin_runtime.load_python;
JS: tools/twin_mcp_js.mjs, which loads the script through twin_runtime.mjs's whitelist). Tools are generated per object:

    press_<control> (button)  toggle_<control> (toggle)  set_<control> (slider, rotary, hinge, drawer, screw)
    type_keys (twins with buttons)  advance  run_script  get_state  ask  reset  describe  list_controls  render_state
    list_variants  set_variant (twins with a "colorway" variantSet, fablib/variants.py; visual only)

Every operating tool returns the states that changed, the readout sentences (twin:doc:readout) and the session time.
Resources: twin://<id>/doc/{summary,howto,states,laws,limits,sources}, twin://<id>/examples, twin://<id>/usd,
twin://<id>/manifest. Protocol: MCP over stdio, JSON-RPC 2.0, one message per line (2025-06-18; older client versions
are answered in their own version). Stdlib + pxr (+ node for --runtime js).
"""
import argparse
import glob
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import twin_runtime as tr  # noqa: E402
import twin_doc as td  # noqa: E402
import ports_standard as pstd  # noqa: E402

MCP_API = 1
MANIFEST_VERSION = "1.2"      # format of twin:mcp:manifest (documented in fab/SCHEMA.md, "MCP per object")
SERVER_VERSION = "1.0.0"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_SECONDS = 3600.0          # most seconds a `set ... over` move may take (schema); not a cap on a run's length
MAX_COMPUTE = 120.0           # wall-clock seconds one call may compute: a longer run is refused up front (speed measured
                              # on its first frames, rolled back) or, if the estimate was wrong, stops early (reported)
RANGE_RTOL = 1e-6             # relative tolerance on numeric bounds (USD ranges are float32: 1.2 is 1.2000000477)
MAX_SCRIPT = 4000             # characters of a run_script script
SETTLE = 0.5                  # seconds the session runs on after a control tool's action
DOC_KEYS = ("summary", "howto", "states", "laws", "limits", "sources")
FIXED_TOOLS = ("advance", "run_script", "get_state", "ask", "reset", "describe", "list_controls", "render_state",
               "type_keys")


GLOBAL_LOCK = threading.RLock()        # one twin or a linked group steps at a time (stdio + peer sockets)


class TooLong(Exception):
    """A run whose measured speed says it would compute for more than MAX_COMPUTE (raised before any change)."""
    def __init__(self, est):
        super().__init__(f"{est:.0f} s")
        self.est = est


class ToolInputError(Exception):
    """Invalid tool arguments: answered as a JSON-RPC error (-32602)."""


def log(*a):
    print("twin_mcp:", *a, file=sys.stderr, flush=True)


def clean(v):
    """JSON-safe (no NaN / inf), floats rounded to 12 significant digits."""
    if isinstance(v, float):
        if v != v:
            return "nan"
        if abs(v) == math.inf:
            return "inf" if v > 0 else "-inf"
        return float(f"{v:.12g}")
    if isinstance(v, dict):
        return {str(k): clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    return v


def num7(v):
    return float(f"{float(v):.7g}")


# ------------------------------------------------------------------ the manifest (tools, resources) from the USD
def tool_name(prefix, cid, taken):
    base = re.sub(r"[^A-Za-z0-9_]", "_", cid).strip("_") or "control"
    name = f"{prefix}_{base}"[:48]
    if name in taken:
        h = hashlib.sha1(cid.encode()).hexdigest()[:6]
        name = f"{name[:41]}_{h}"
    taken.add(name)
    return name


def howto_lines(doc):
    how = doc.get("twin:doc:howto") or ""
    lines = {}
    for ln in how.splitlines():
        m = re.match(r"- (?:'.*?' )?\[([^,\]]+), ", ln)
        if m:
            lines[m.group(1)] = ln[2:].strip()
    notes = [ln[2:].strip() for ln in how.splitlines() if ln.startswith("* ")]
    return lines, notes


def controls_sig(B):
    s = json.dumps([[c["id"], c["kind"], c["range"], c["default"]] for c in B["controls"]], sort_keys=True)
    return hashlib.sha1(s.encode()).hexdigest()[:16]


SETTLE_SCHEMA = {"type": "number", "minimum": 0, "maximum": 60,
                 "description": f"seconds the twin keeps running after the action (default {SETTLE})"}


def control_tool(c, line, taken):
    lo, hi = c["range"]
    lo7, hi7, d7 = num7(min(lo, hi)), num7(max(lo, hi)), num7(c["default"])
    lab = f"'{c['label']}' " if c["label"] else ""
    what = line or f"{lab}[{c['id']}, {c['kind']}]: {c['desc']}"
    rng = f"Range {lo7:g}..{hi7:g}, default {d7:g} (the control's own units; see list_controls / get_state)."
    if c["kind"] == "button":
        name = tool_name("press", c["id"], taken)
        desc = f"Press the {lab}button ({c['id']}) and release it. {what}"
        schema = {"type": "object", "properties": {
            "hold_seconds": {"type": "number", "minimum": 0.01, "maximum": 600,
                             "description": "how long the button is held down (default 0.15 s)"},
            "settle": SETTLE_SCHEMA}, "additionalProperties": False}
        verb = "press"
        action = f"press {c['id']} {{hold_seconds=0.15}}"
    elif c["kind"] == "toggle":
        name = tool_name("toggle", c["id"], taken)
        desc = f"Switch the {lab}toggle ({c['id']}): on = {hi7:g}, off = {lo7:g}; without `on` it flips. {what}"
        schema = {"type": "object", "properties": {
            "on": {"type": "boolean", "description": "true = on, false = off; omitted = flip"},
            "settle": SETTLE_SCHEMA}, "additionalProperties": False}
        verb = "toggle"
        action = f"on=true: set {c['id']} {hi7:g} | on=false: set {c['id']} {lo7:g} | on omitted: toggle {c['id']}"
    else:
        name = tool_name("set", c["id"], taken)
        desc = f"Set the {lab}{c['kind']} ({c['id']}) to a value. {what} {rng}"
        schema = {"type": "object", "properties": {
            "value": {"type": "number", "minimum": lo7, "maximum": hi7,
                      "description": f"target value, {lo7:g}..{hi7:g} (default position {d7:g})"},
            "over": {"type": "number", "minimum": 0.001, "maximum": MAX_SECONDS,
                     "description": "seconds the move takes (default 0.1 s)"},
            "settle": SETTLE_SCHEMA}, "required": ["value"], "additionalProperties": False}
        verb = "set"
        action = f"set {c['id']} {{value}} [over {{over}}]"
    return {"name": name, "description": desc[:1500], "inputSchema": schema,
            "_meta": {"twin/control": c["id"], "twin/verb": verb, "twin/action": action,
                      "twin/range": [lo7, hi7], "twin/default": d7, "twin/kind": c["kind"]}}


def fixed_tools(B, doc, multi=False):
    """The object-independent tools. multi: with an optional `object` argument (the multiplexer)."""
    has_keys = any(c["kind"] == "button" for c in B["controls"]) if B else True
    obj = {"object": {"type": "string", "description": "package id (default: the selected object)"}} if multi else {}

    def T(name, desc, props=None, req=None):
        s = {"type": "object", "properties": {**obj, **(props or {})}, "additionalProperties": False}
        if req:
            s["required"] = req
        return {"name": name, "description": desc, "inputSchema": s}

    out = [
        T("advance", "Run time forward by `seconds` with the controls as they are (the clock ticks, things warm up, "
                     "swing, settle). Returns the states that changed.",
          {"seconds": {"type": "number", "minimum": 0,
                       "description": f"simulated seconds (no fixed cap: a run that would compute for more than "
                                      f"{MAX_COMPUTE:g} s, measured on its first frames, is refused)"}},
          ["seconds"]),
        T("run_script", "Run a twin runtime script on the live session, starting now (same grammar as "
                        "twin_runtime.py --script and twin:examples[*].script): one action per line or ';' between "
                        "them, optional '<seconds>' or '+<seconds>' first: press <control> [s] | hold <control> <s> | "
                        "set <control> <value> [over <s>] | toggle <control> | release <control> | type <keys> | "
                        "wait <s>. A control is its id or its printed label. Only this action grammar is accepted "
                        "(nothing is evaluated). Returns the final and changed states.",
          {"script": {"type": "string", "maxLength": MAX_SCRIPT},
           "settle": {"type": "number", "minimum": 0, "maximum": 60,
                      "description": "seconds after the last action (default 1, as the examples)"},
           "duration": {"type": "number", "minimum": 0,
                        "description": "total seconds from the script's start (overrides settle)"}},
          ["script"]),
        T("get_state", "Current states (value + unit + meaning), control positions, the readout sentences (what a "
                       "person would see, e.g. the display) and the active effects.",
          {"names": {"type": "array", "items": {"type": "string"}, "maxItems": 500,
                     "description": "only these state ids (default all)"},
           "effects": {"type": "boolean", "description": "include the active effects (default true)"}}),
        T("reset", "Reset the twin: init() again, controls back to their defaults, time 0."),
        T("describe", "What the object is (twin:doc:summary), the operating notes, prelude, limits of the model "
                      "and the example questions.",
          {"lang": {"type": "string", "enum": ["en", "es", "both"], "description": "summary language (default both)"}}),
        T("list_controls", "Every control: id, kind, label, range, default, current value, the tool that operates it "
                           "and its how-to line."),
        T("render_state", "Write the current state as a USD layer over the twin (twin_live.usda and "
                          "twin_live_yup.usda, like twin_runtime.py --live) so a viewer (Athenea, Blender, "
                          "usdview) shows it. Returns the paths.",
          {"dir": {"type": "string", "maxLength": 1024,
                   "description": "output directory (default: a per-object folder in the system temp dir)"}}),
    ]
    if doc.get("twin:doc:summary:en") or not B:
        out.insert(3, T("ask", "Ask the twin a question in Spanish or English ('¿qué pasa si pulso 7 × 8 =?', 'what "
                               "does it show after 20 s?', 'how do I set the time?'). Deterministic (twin_ask.py, no "
                               "language model): a what-if question is turned into actions and RUN from a fresh start "
                               "(not on the live session unless apply=true); other questions are answered from the "
                               "embedded documentation. Returns the answer sentence, the script and the actions used.",
                        {"question": {"type": "string", "maxLength": 1000},
                         "apply": {"type": "boolean",
                                   "description": "also run the question's actions on the live session"}},
                        ["question"]))
    if has_keys:
        out.insert(2, T("type_keys", "Type a sequence of keys by their printed labels, each pressed 0.15 s and "
                                     "released 0.15 s apart, e.g. '7×8=' or '12+3='. Letters / symbols must be keys "
                                     "of this object (see list_controls).",
                        {"keys": {"type": "string", "maxLength": 200}, "settle": SETTLE_SCHEMA}, ["keys"]))
    return out


FIXED_ACTIONS = {
    "advance": "run twin_runtime.frames_for(seconds, fps) = floor(seconds * fps) frames, controls held",
    "run_script": "the script itself (runtime grammar), from now; frames = twin_runtime.frames_for(end + settle, fps) "
                  "= floor((end + settle) * fps), or the same of duration (as twin_doc / twin_ask / twin:examples)",
    "type_keys": "type {keys}",
    "get_state": "read only",
    "ask": "twin_ask.ask(question) from a fresh start (t = 0); apply=true also runs its script on the session",
    "reset": "init() again, frame 0, controls at their defaults",
    "describe": "read only (twin:doc:*)",
    "list_controls": "read only",
    "render_state": "write twin_live.usda / twin_live_yup.usda (twin_runtime.make_tracks + write_frame)",
}
OUTPUT_SHAPE = {
    "content": "[{type: text, text: one readable line}, {type: text, text: JSON of structuredContent}]",
    "operating tools": "{object, action, t, script?, actions?, seconds, changed: {state: {from, to, unit, desc}}, "
                       "readout: {en: [..], es: [..]}}",
    "get_state": "{object, t, runtime, states: {id: {value, unit, desc}}, controls: {id: value}, readout: {en, es}, "
                 "effects: [{effect, kind, target, state, value, what}], effects_active}",
    "ask": "{object, question, lang, mode, answer, script?, actions?, readout?, changed?, section?, applied?}",
    "list_controls": "{object, notes, prelude, controls: [{id, kind, label, range, default, now, joint, tool, "
                     "inputSchema, howto}]}",
    "describe": "{object, root, usd, runtime, script, twin_sha256, fps, substeps, controls, states, effects, prelude, "
                "manifest, summary_en, summary_es, limits, examples}",
    "render_state": "{object, t, usda, usda_yup, animated_attributes}",
    "errors": "invalid arguments (schema, range, refused script) -> JSON-RPC error -32602; twin errors -> isError",
}


COMPAT_OUTPUT = ("get_state adds compat: {predicate: value} (+ compat_errors); describe adds compat: {compat_api, "
                 "predicates: {name: {type, ai2thor, omnigibson, meaning, expr | cases}}, actions, unsupported_actions}; "
                 "a generic action returns the operating result + steps + compat: {before, after}")


def port_tools(multi=False):
    obj = {"object": {"type": "string", "description": "package id (default: the selected object)"}} if multi else {}
    ref = "'<object id>.<port name>'"
    tools = [
        {"name": "twin_ports", "description": "This twin's I/O ports (direction, kind, fields, carrier, how it accepts "
                                              "a signal) and its current links.",
         "inputSchema": {"type": "object", "properties": dict(obj), "additionalProperties": False}},
        {"name": "twin_connect", "description": f"Connect an out-port to an in-port, from={ref}, to={ref} (kinds must "
                                                "match). From then on the twins share one clock: every substep the "
                                                "source's out-port fields reach the receiver's port channel, and the "
                                                "receiver's own logic decides what happens (no picture if the TV is off "
                                                "or tuned elsewhere). `peer`: the other twin's server, a .usda path (a "
                                                "server is started for it) or 'socket:<path>' or its id (a server "
                                                "already running and listening).",
         "inputSchema": {"type": "object", "properties": {"from": {"type": "string", "maxLength": 200},
                                                          "to": {"type": "string", "maxLength": 200},
                                                          "peer": {"type": "string", "maxLength": 1024}},
                         "required": ["from", "to"], "additionalProperties": False}},
        {"name": "twin_disconnect", "description": f"Remove the link into the in-port to={ref} (or every link of an "
                                                   "object when `to` is just its id).",
         "inputSchema": {"type": "object", "properties": {"to": {"type": "string", "maxLength": 200}},
                         "required": ["to"], "additionalProperties": False}},
        {"name": "twin_links", "description": "Every link, and what each receiving in-port makes of its signal now.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "twin_declare_port", "description": "Declare (or replace) a port of the twin for this session only, "
                                                     "same JSON as twin:port:<name> (fab/SCHEMA.md, Ports).",
         "inputSchema": {"type": "object", "properties": {**obj, "port": {"type": "object"}}, "required": ["port"],
                         "additionalProperties": False}},
    ]
    if not multi:
        tools.append({"name": "port_step", "description": "For a linked peer server: write this twin's port channel "
                                                          "(inputs {'<in port>.<field>': number}), run `frames` frames, "
                                                          "return the out-port states and payloads.",
                      "inputSchema": {"type": "object", "properties": {
                          "inputs": {"type": "object"}, "frames": {"type": "number", "minimum": 0, "maximum": 108000},
                          "payloads": {"type": "object", "description": "{in port: the source's frame description}"}},
                          "required": ["inputs", "frames"], "additionalProperties": False}})
    for t in tools:
        t["_meta"] = {"twin/action": "ports (fab/SCHEMA.md, Ports and connections)"}
    return tools


SOUND_META = "read only: twin:sound (docs/SPEC.md 9a) evaluated over the states (tools/twin_sound.py frame)"


def sound_tool(multi=False):
    """sound_frame: the twin's declared sound sources evaluated at a frame (twin:sound, sound_api 0)."""
    obj = {"object": {"type": "string", "description": "package id (default: the selected object)"}} if multi else {}
    return {"name": "sound_frame",
            "description": "The twin's sound sources (twin:sound) evaluated at one frame: for each its wave, freq (Hz), "
                           "level_db (dB SPL at 1 m), on, env, partials and pos, as a player would synthesise them. "
                           "Without `t`: the live session now. With `t`: the baked demo's frame at t seconds. "
                           "Read only." + (" Objects that declare no sound return an error." if multi else ""),
            "inputSchema": {"type": "object", "properties": {
                **obj, "t": {"type": "number", "minimum": 0, "description": "seconds into the baked demo (default: now)"},
                "source": {"type": "string", "maxLength": 200, "description": "only this source id"}},
                "additionalProperties": False},
            "_meta": {"twin/action": SOUND_META}}


# ------------------------------------------------------------------ emulated SoC (twin:emulator, docs/SPEC.md "Emulated SoC")
EMU_TOOLS = ("insert_cartridge", "press", "step_frames", "screenshot", "save_state", "load_state")
EMU_META = ("emulated SoC (twin:emulator): the runtime's CPU core (tools/twin_emu.mjs, Python through Node) stepped from "
            "the twin's states once per frame by the declared frame-sync rule")


def emu_tools(decl=None, multi=False):
    """The emulator tools of a twin that declares twin:emulator (all of them, with `object`, in a multiplexer)."""
    obj = {"object": {"type": "string", "description": "package id (default: the selected object)"}} if multi else {}
    btns = sorted(k.lower() for k in ((decl or {}).get("sync", {}).get("joypad") or
                                      {"Right": 1, "Left": 1, "Up": 1, "Down": 1, "A": 1, "B": 1, "Select": 1, "Start": 1}))
    tools = [
        {"name": "insert_cartridge", "description": "Seat a cartridge twin in this console: links the cartridge's ROM "
                                                    "out-port to the console's cartridge in-port (twin_connect) and "
                                                    "pushes it fully in (its `insert` control). Insert before power-on: "
                                                    "the boot ROM reads the cartridge at power-on. eject=true pulls it "
                                                    "out and unlinks it. Multiplexer only (both twins in one server).",
         "inputSchema": {"type": "object", "properties": {**obj, "cartridge": {"type": "string", "maxLength": 200,
                                                                               "description": "the cartridge's package id"},
                                                          "eject": {"type": "boolean"}},
                         "additionalProperties": False}},
        {"name": "press", "description": "Hold a joypad button for a number of EMULATED frames (59.7275 Hz), then "
                                         "release it; the twin runs meanwhile.",
         "inputSchema": {"type": "object", "properties": {**obj, "button": {"type": "string", "enum": btns},
                                                          "frames": {"type": "integer", "minimum": 1, "maximum": 3600}},
                         "required": ["button"], "additionalProperties": False}},
        {"name": "step_frames", "description": "Run the twin until the emulated SoC has run `frames` more frames "
                                               "(59.7275 Hz; one twin frame at 30 fps carries 1 or 2 of them, so the "
                                               "count reached may exceed the request by one: see frames_run).",
         "inputSchema": {"type": "object", "properties": {**obj, "frames": {"type": "integer", "minimum": 1,
                                                                              "maximum": 36000}},
                         "required": ["frames"], "additionalProperties": False}},
        {"name": "screenshot", "description": "The emulated framebuffer now as a PNG (160 x 144 x scale, the LCD's own "
                                              "greens at its current contrast): base64, sha256 of the raw RGBA, and the "
                                              "file written (default: a temp file).",
         "inputSchema": {"type": "object", "properties": {**obj, "path": {"type": "string", "maxLength": 1024},
                                                          "scale": {"type": "integer", "minimum": 1, "maximum": 8}},
                         "additionalProperties": False}},
        {"name": "save_state", "description": "Remember the whole session (twin states, controls, emulated SoC) "
                                              "under `name` (default 'quick').",
         "inputSchema": {"type": "object", "properties": {**obj, "name": {"type": "string", "maxLength": 64}},
                         "additionalProperties": False}},
        {"name": "load_state", "description": "Go back to a state saved by save_state (same cartridge).",
         "inputSchema": {"type": "object", "properties": {**obj, "name": {"type": "string", "maxLength": 64}},
                         "additionalProperties": False}},
    ]
    for t in tools:
        t["_meta"] = {"twin/action": EMU_META}
    return tools


def load_emulator(stage):
    """{core, target, sync} declared by twin:emulator*, or None."""
    try:
        import twin_emu as temu
    except ImportError:
        return None
    return temu.read_decl(stage)


class EmuSide:
    """A live session's emulated SoC: the Node core (tools/twin_emu.mjs) stepped after every twin frame."""

    def __init__(self, decl):
        import twin_emu as temu
        self.temu, self.decl, self.sync = temu, decl, decl.get("sync") or {}
        self.emu = temu.Emu(self.sync)
        self.port = (self.sync.get("rom") or {}).get("port")
        self.rom, self.last, self.level = None, {}, 0.0
        self.feedback = (self.sync.get("audio") or {}).get("feedback", "emu.audio_level")

    def rom_link(self, sess):
        if sess.group is None or not self.port:
            return None
        for l in sess.group.links:
            if l.dst is sess and l.dport["name"] == self.port:
                return l
        return None

    def sync_rom(self, sess):
        l = self.rom_link(sess)
        want = None
        if l is not None:
            r = (link_payload(l).get("rom") or {})
            if r.get("path") and r.get("package"):
                want = (os.path.join(r["package"], r["path"]), r.get("sha256"), l.describe()["from"], r.get("title"))
        if want != self.rom:
            if want is None:
                self.emu.eject()
            else:
                self.emu.insert(want[0], want[1])
            self.rom = want

    def reset(self, sess):
        self.emu.h.req({"op": "reset", "id": self.emu.id})        # the core restarts at the next power-on
        self.last, self.level = {}, 0.0
        sess.runner.ports[self.feedback] = 0.0

    def after_frame(self, sess):
        self.sync_rom(sess)
        self.last = self.emu.step(sess.snap["S"], sess.snap["C"])
        self.level = min(1.0, 4.0 * float(self.last.get("rms") or 0.0))
        sess.runner.ports[self.feedback] = self.level

    def view(self):
        v = {"core": self.decl.get("core"), "target": self.decl.get("target"), "available": True,
             "cartridge": ({"from": self.rom[2], "rom": os.path.basename(self.rom[0]), "rom_sha256": self.rom[1],
                            "title": self.rom[3]} if self.rom else None),
             "running": bool(self.last.get("run")), "frames": int(self.last.get("frames") or 0),
             "blank": bool(self.last.get("blank", True)), "rgba_sha256": self.last.get("rgba_sha256"),
             "audio_level": round(self.level, 6)}
        return v


COMPAT_ACTIONS = ("toggle_on", "toggle_off", "open", "close", "fill", "empty")
COMPAT_META = "compat action (twin:compat, fab/SCHEMA.md \"Compatibility layer\"): the declared steps over the twin's own controls"


def compat_tools(decl=None, taken=None, multi=False):
    """The generic actions (OmniGibson / AI2-THOR vocabulary) as tools: the ones `decl` declares, or (multiplexer) all
    of them with an `object` argument. A name taken by a control tool becomes compat_<action>."""
    obj = {"object": {"type": "string", "description": "package id (default: the selected object)"}} if multi else {}
    out = []
    for a in COMPAT_ACTIONS:
        if decl is not None and a not in decl["actions"]:
            continue
        props = {**obj}
        if a == "open":
            props["openness"] = {"type": "number", "minimum": 0, "maximum": 1, "description": "0 closed .. 1 fully open (default 1)"}
        if a == "fill":
            liq = list(decl["actions"]["fill"]["liquids"]) if decl is not None else None
            props["liquid"] = {"type": "string", "maxLength": 64, **({"enum": liq} if liq else {}),
                               "description": "the liquid" + (f" ({', '.join(liq)}; default {liq[0]})" if liq else "")}
        props["settle"] = SETTLE_SCHEMA
        name = a if not taken or a not in taken else f"compat_{a}"
        if taken is not None:
            taken.add(name)
        desc = {"toggle_on": "Switch the object on (generic action, AI2-THOR ToggleObjectOn / OmniGibson ToggledOn), "
                             "mapped onto its real controls.",
                "toggle_off": "Switch the object off (generic action, ToggleObjectOff), mapped onto its real controls.",
                "open": "Open its lid / door / drawer to `openness` 0..1 (generic action, OpenObject).",
                "close": "Close its lid / door / drawer (generic action, CloseObject).",
                "fill": "Fill it with `liquid` (generic action, FillObjectWithLiquid / Filled).",
                "empty": "Empty its liquid (generic action, EmptyLiquidFromObject)."}[a]
        if multi:
            desc += " Objects that do not declare it (twin:compat) return an error naming what they support."
        out.append({"name": name, "description": desc + " Returns the changed states and compat {before, after}.",
                    "inputSchema": {"type": "object", "properties": props, "additionalProperties": False},
                    "_meta": {"twin/compat": a, "twin/action": COMPAT_META}})
    return out


VARIANT_TOOLS = ("list_variants", "set_variant")
VARIANT_META = ("visual only: the USD variantSet \"colorway\" (factory finishes of identical geometry, fab/SCHEMA.md "
                "\"Variants\"); the logic, states and controls do not change")


def load_variants(stage):
    """The twin's colorway variants as the manifest lists them ({set, default, variants: [{slug, name, years, official,
    confidence, colour_basis}]}), or None when the twin carries no twin:variants customData (fablib/variants.py)."""
    try:
        root = stage.GetDefaultPrim()
        raw = root.GetCustomDataByKey("twin:variants")
        if not raw:
            return None
        meta = json.loads(raw)
        vs = root.GetVariantSets().GetVariantSet(meta.get("set") or "colorway")
        names = set(vs.GetVariantNames()) if vs else set()
        keep = ("slug", "name", "years", "official", "confidence", "colour_basis")
        out = [{k: v.get(k) for k in keep if k in v} for v in meta.get("variants", []) if v.get("slug") in names]
        if not out:
            return None
        return {"set": meta.get("set") or "colorway", "default": meta.get("default") or out[0]["slug"], "variants": out}
    except Exception as e:  # noqa: BLE001  -- a bad declaration never stops the twin
        log(f"twin:variants ignored: {type(e).__name__}: {e}")
        return None


def variant_tools(variants=None, multi=False):
    obj = {"object": {"type": "string", "description": "package id (default: the selected object)"}} if multi else {}
    names = [v["slug"] for v in variants["variants"]] if variants else None
    return [
        {"name": "list_variants", "description": "The object's factory finishes (colourways / materials of the same "
                                                 "model, identical geometry): slug, name, years, confidence and "
                                                 "colour_basis (how the colour was obtained), the default and the "
                                                 "current one. Visual only.",
         "inputSchema": {"type": "object", "properties": {**obj}, "additionalProperties": False},
         "_meta": {"twin/action": "read only (" + VARIANT_META + ")"}},
        {"name": "set_variant", "description": "Show the object in another factory finish (a slug from "
                                               "list_variants). Visual only: states, controls and the logic are "
                                               "unchanged; get_state reports it as `variant`, render_state renders it.",
         "inputSchema": {"type": "object", "properties": {**obj, "name": {"type": "string", "maxLength": 64,
                                                                           **({"enum": names} if names else {})}},
                         "required": ["name"], "additionalProperties": False},
         "_meta": {"twin/action": "select the colorway variant (" + VARIANT_META + ")"}},
    ]


def ports_public(ports):
    return [{k: v for k, v in p.items() if k != "source"} for _, p in sorted((ports or {}).items())]


def build_manifest(B, doc, pid, ports=None, compat=None, sound=None, version=None, emulator=None, variants=None):
    lines, notes = howto_lines(doc)
    taken = set(FIXED_TOOLS)
    tools = [control_tool(c, lines.get(c["id"]), taken) for c in B["controls"]]
    tools += fixed_tools(B, doc)
    if ports:
        tools += port_tools()
    if compat:
        tools += compat_tools(compat, taken)
    if sound and "sound_frame" not in {t["name"] for t in tools}:
        tools.append(sound_tool())
    if emulator:
        have = {t["name"] for t in tools}
        tools += [t for t in emu_tools(emulator) if t["name"] not in have]
    if variants:
        have = {t["name"] for t in tools}
        tools += [t for t in variant_tools(variants) if t["name"] not in have]
    uri = f"twin://{pid}"
    res = []
    for k in DOC_KEYS:
        if k == "summary" and not (doc.get("twin:doc:summary:en") or doc.get("twin:doc:summary:es")):
            continue
        if k != "summary" and not doc.get(f"twin:doc:{k}"):
            continue
        res.append({"uri": f"{uri}/doc/{k}", "name": f"{pid} {k}",
                    "mimeType": "application/json" if k == "sources" else "text/plain",
                    "description": {"summary": "what the object is and what its twin does (en + es)",
                                    "howto": "how to operate each control", "states": "each state: meaning, unit",
                                    "laws": "the operating laws, with sources", "limits": "what is not modelled",
                                    "sources": "sources [{id, url, what}]"}[k]})
    if doc.get("twin:examples"):
        res.append({"uri": f"{uri}/examples", "name": f"{pid} examples", "mimeType": "application/json",
                    "description": "verified questions -> runtime script -> expected states"})
    res.append({"uri": f"{uri}/usd", "name": f"{pid} usd", "mimeType": "text/plain",
                "description": "path of the twin's USD file"})
    res.append({"uri": f"{uri}/manifest", "name": f"{pid} manifest", "mimeType": "application/json",
                "description": "this server's manifest (twin:mcp:manifest)"})
    summ = (doc.get("twin:doc:summary:en") or "").strip()
    title = re.split(r"(?<=\.)\s", summ, maxsplit=1)[0][:160] if summ else f"{B['name']} digital twin"
    prelude = doc.get("twin:doc:prelude") or ""
    instr = (f"Digital twin '{pid}' ({B['name']}). {summ} "
             f"Operate it with the control tools (press_*, set_*, toggle_*{', type_keys' if any(c['kind'] == 'button' for c in B['controls']) else ''}), "
             f"run time with advance, read it with get_state; run_script takes several actions at once; ask answers "
             f"questions deterministically from the twin. The session keeps its state between calls (reset to start "
             f"again).{' Usually first: ' + prelude + '.' if prelude else ''} Do not claim behaviour that is not in "
             f"the how-to / laws; twin://{pid}/doc/limits lists what is not modelled.").strip()
    if notes:
        instr += " Notes: " + " ".join(notes)
    for t in tools:
        if not t.get("_meta"):
            t["_meta"] = {"twin/action": FIXED_ACTIONS[t["name"]]}
    return {"server": f"twin-{pid}", "version": MANIFEST_VERSION, "api": MCP_API, "object": pid, "root": B["name"], "title": title,
            "twin_sha256": B["sha256"], "controls_sig": controls_sig(B), "fps": B["fps"], "substeps": B["substeps"],
            **({"twin_version": version.get("version") or "1.0.0", "twin_version_date": version.get("version_date") or "",
                "twin_content_sha256": version.get("content_sha256") or ""} if version else {}),
            "prelude": prelude, "instructions": instr[:4000],
            "session": {"loop": "init() once; frame 0 = one step(state, controls, 0, dt); every later frame = "
                                "`substeps` steps of dt = 1/(fps*substeps), t advancing by dt, then t = frame/fps "
                                "(twin_runtime.py run_python)",
                        "actions": "a control tool = one runtime script line, parsed by twin_runtime.parse_actions "
                                   "with the controls' CURRENT positions as start (buttons spring back to their "
                                   "default); keys are shifted to the session time t and the session runs "
                                   "twin_runtime.frames_for(end + settle, fps) = floor((end + settle) * fps) frames, "
                                   "the same count as twin_doc / twin_ask / twin:examples; at t = 0 (just after "
                                   "init / reset) frame 0 is run again with the script's keys, so a script from a "
                                   "reset gives exactly the states twin_doc / twin_ask give",
                        "settle_default": SETTLE, "run_script_settle_default": 1.0, "max_seconds": None,
                        "max_compute_seconds": MAX_COMPUTE, "range_rtol": RANGE_RTOL,
                        "press_seconds": tr.PRESS},
            "output": OUTPUT_SHAPE if not compat else dict(OUTPUT_SHAPE, compat=COMPAT_OUTPUT),
            **({"ports": ports_public(ports), "port_api": PORT_API} if ports else {}),
            **({"compat": compat, "compat_api": compat["compat_api"]} if compat else {}),
            **({"sound": sound, "sound_api": sound["sound_api"]} if sound else {}),
            **({"emulator": emulator} if emulator else {}),
            **({"variants": variants} if variants else {}),
            "tools": tools, "resources": res,
            "prompts": [{"name": "operate", "description": f"Context to operate {pid}: summary, how-to, examples",
                         "arguments": [{"name": "goal", "description": "what you want to do with it",
                                        "required": False}]}]}


_UNCHECKED = object()


def manifest_ok(m, B, ports=None, compat=None, sound=None, emulator=_UNCHECKED, variants=_UNCHECKED):
    """`emulator` / `variants`: the twin:emulator / twin:variants declaration to compare (callers that predate them
    leave them unchecked)."""
    return (isinstance(m, dict) and m.get("api") == MCP_API and m.get("version") == MANIFEST_VERSION
            and m.get("twin_sha256") == B["sha256"] and m.get("controls_sig") == controls_sig(B)
            and isinstance(m.get("tools"), list) and m.get("ports", []) == ports_public(ports)
            and m.get("compat") == (compat or None) and m.get("sound") == (sound or None)
            and (emulator is _UNCHECKED or m.get("emulator") == (emulator or None))
            and (variants is _UNCHECKED or m.get("variants") == (variants or None)))


# ------------------------------------------------------------------ input validation (the subset of JSON schema used)
def validate(args, schema, where="arguments"):
    if not isinstance(args, dict):
        raise ToolInputError(f"{where}: an object is required")
    props = schema.get("properties", {})
    for k in schema.get("required", []):
        if k not in args:
            raise ToolInputError(f"{where}: missing required '{k}'")
    for k, v in args.items():
        if k not in props:
            if schema.get("additionalProperties") is False:
                raise ToolInputError(f"{where}: unknown argument '{k}' (allowed: {', '.join(props) or 'none'})")
            continue
        p = props[k]
        t = p.get("type")
        if t == "number":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ToolInputError(f"'{k}' must be a finite number, got {v!r}")
            if "minimum" in p and v < p["minimum"] - RANGE_RTOL * max(1.0, abs(p["minimum"])):
                raise ToolInputError(f"'{k}' = {v} is below the minimum {p['minimum']:g}")
            if "maximum" in p and v > p["maximum"] + RANGE_RTOL * max(1.0, abs(p["maximum"])):
                raise ToolInputError(f"'{k}' = {v} is above the maximum {p['maximum']:g}")
        elif t == "boolean" and not isinstance(v, bool):
            raise ToolInputError(f"'{k}' must be true or false, got {v!r}")
        elif t == "string":
            if not isinstance(v, str):
                raise ToolInputError(f"'{k}' must be a string")
            if "maxLength" in p and len(v) > p["maxLength"]:
                raise ToolInputError(f"'{k}' is longer than {p['maxLength']} characters")
            if "enum" in p and v not in p["enum"]:
                raise ToolInputError(f"'{k}' must be one of {p['enum']}")
        elif t == "object" and not isinstance(v, dict):
            raise ToolInputError(f"'{k}' must be an object")
        elif t == "array":
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ToolInputError(f"'{k}' must be a list of strings")
            if len(v) > p.get("maxItems", 10 ** 9):
                raise ToolInputError(f"'{k}' has too many items")


def check_script_text(s):
    if not isinstance(s, str):
        raise ToolInputError("script must be a string")
    if len(s) > MAX_SCRIPT:
        raise ToolInputError(f"script longer than {MAX_SCRIPT} characters")
    if "__" in s or any(ord(ch) < 32 and ch not in "\n\t" for ch in s):
        raise ToolInputError("script refused: only the runtime's action grammar is accepted "
                             "(press / hold / set / toggle / release / type / wait / key)")


# ------------------------------------------------------------------ live runners (state in memory)
class PyRunner:
    """twin_runtime.run_python's loop, one step at a time (frame 0 = one step at t = 0). `ports` = the port channel:
    extra entries "<in port>.<field>" of the controls argument, written by the links (never a user control)."""

    def __init__(self, B, name=None, phys=None):
        self.B = B
        self.init, self.step, self.eff = tr.load_python(B["python"])     # the AST-whitelisted loader
        self.phys = phys                     # twin_physics.Physics in "dynamic" mode
        if phys is not None:
            phys._eval = expr_eval            # servo_when: the same AST-checked arithmetic as the ports
        self.jmap = {j["id"]: j for j in B["joints"]}
        self.jeff = {}
        self.on_substep = None
        self.reset()

    def reset(self, keys=None):
        """init() and frame 0; keys: frame 0 already sees them (a script that starts at t = 0, as twin_doc runs it)."""
        self.S, self.i, self.k, self.t, self.keys, self.ports = dict(self.init()), 0, 0, 0.0, dict(keys or {}), {}
        if self.phys is not None:
            self.phys.reset()
            self.ports.update(self.phys.feedback())
        self.frames(1)
        return self.snapshot()

    def save(self):
        """Everything the next step depends on (for a what-if that is rolled back)."""
        import copy
        st = {"S": copy.deepcopy(self.S), "i": self.i, "k": self.k, "t": self.t, "keys": copy.deepcopy(self.keys),
              "ports": dict(self.ports), "jeff": dict(self.jeff)}
        if self.phys is not None:
            ph = self.phys
            n = ph.mj.mj_stateSize(ph.m, ph.mj.mjtState.mjSTATE_INTEGRATION)
            buf = np.zeros(n)
            ph.mj.mj_getState(ph.m, ph.d, buf, ph.mj.mjtState.mjSTATE_INTEGRATION)
            st["mj"] = buf
            st["cab"] = [(c.x.copy(), c.v.copy(), c.lam.copy()) for c in ph.cables]
            st["target"] = dict(ph.target)
        return st

    def restore(self, st):
        self.S, self.i, self.k, self.t = st["S"], st["i"], st["k"], st["t"]
        self.keys, self.ports, self.jeff = st["keys"], st["ports"], st["jeff"]
        if self.phys is not None:
            ph = self.phys
            ph.mj.mj_setState(ph.m, ph.d, st["mj"], ph.mj.mjtState.mjSTATE_INTEGRATION)
            ph.mj.mj_forward(ph.m, ph.d)
            for c, (x, v, lam) in zip(ph.cables, st["cab"]):
                c.x, c.v, c.lam = x, v, lam
            ph.target = st["target"]

    def joint_targets(self, cv):
        """What the twin would set kinematically: control joints (normalised over the joint range) + joint effects."""
        jv = {}
        for c in self.B["controls"]:
            j = self.jmap.get(c.get("joint"))
            if j and j["range"]:
                lo, hi = j["range"]
                r0, r1 = c["range"]
                jv[j["id"]] = lo + min(max((cv[c["id"]] - r0) / max(r1 - r0, 1e-9), 0.0), 1.0) * (hi - lo)
        jv.update(self.jeff)
        return jv

    def cv(self, t, ports=True):
        c = {c["id"]: tr.control_at(c, self.keys.get(c["id"]), t) for c in self.B["controls"]}
        if ports and self.ports:
            c.update(self.ports)
        return c

    def step_once(self):
        """One step; True when it completes a frame."""
        fps, sub = self.B["fps"], self.B["substeps"]
        cv = self.cv(self.t)
        self.S = self.step(self.S, cv, self.t, 1.0 / (fps * sub))
        if self.phys is not None:
            self.phys.set_targets(self.joint_targets(cv), {**cv, **self.S})
            self.phys.step()
            self.ports.update(self.phys.feedback())
            if self.on_substep is not None:      # tools/twin_bake.py samples the physics here
                self.on_substep(self)
        if self.i:
            self.t += 1.0 / (fps * sub)
        self.k += 1
        if self.k >= (sub if self.i else 1):
            self.t, self.i, self.k = self.i / fps, self.i + 1, 0
            if self.phys is not None:            # joint effects: drive targets, refreshed once per frame
                ev = self.eff(self.S, self.cv(self.t), self.t)
                self.jeff = {e["target"].rsplit("/", 1)[-1]: float(ev.get(e["name"], 0.0)) for e in self.B["effects"]
                             if e["kind"] == "joint" and e["target"]}
            return True
        return False

    def frames(self, n):
        for _ in range(n):
            while not self.step_once():
                pass

    def advance(self, n, keys):
        self.keys = keys
        self.frames(n)
        return self.snapshot()

    def snapshot(self):
        cv = self.cv(self.t)
        ev = self.eff(self.S, cv, self.t)
        return {"t": self.t, "S": {s["id"]: float(self.S[s["id"]]) for s in self.B["states"]},
                "C": {c["id"]: cv[c["id"]] for c in self.B["controls"]},
                "E": {e["name"]: float(ev.get(e["name"], 0.0)) for e in self.B["effects"]},
                **({"K": {e["name"]: [float(v) for v in (self.S.get(e["cable"]["key"]) or [])]
                          for e in self.B["effects"] if e.get("cable")}} if any(e.get("cable") for e in self.B["effects"]) else {}),
                **({"P": self.phys.summary(), "JV": self.phys.joint_values()} if self.phys is not None else {})}

    def close(self):
        pass


def find_node(node="node"):
    for c in (node, "/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        p = shutil.which(c) if os.sep not in c else (c if os.access(c, os.X_OK) else None)
        if p:
            return p
    return None


class JsHost:
    """One persistent Node process (tools/twin_mcp_js.mjs) holding every JS twin of this server, so linked twins
    can step in lockstep inside it."""
    _hosts = {}

    @classmethod
    def get(cls, node="node"):
        h = cls._hosts.get(node)
        if h is None or h.p.poll() is not None:
            exe = find_node(node)
            if not exe:
                raise tr.TwinError("no 'node' found: --runtime js needs Node")
            h = cls()
            h.p = subprocess.Popen([exe, os.path.join(HERE, "twin_mcp_js.mjs")], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=sys.stderr, text=True, bufsize=1)
            h.lock = threading.Lock()
            cls._hosts[node] = h
        return h

    def req(self, r):
        with self.lock:
            self.p.stdin.write(json.dumps(r) + "\n")
            self.p.stdin.flush()
            line = self.p.stdout.readline()
        if not line:
            raise tr.TwinError("the JS runtime stopped")
        out = json.loads(line)
        if not out.get("ok"):
            raise tr.TwinError("twin script (js): " + str(out.get("error")))
        return out


def _snap(out):
    r = {"t": float(out["t"]), "S": {k: float(v) for k, v in out["S"].items()},
         "C": {k: float(v) for k, v in out["C"].items()}, "E": {k: float(v) for k, v in out["E"].items()}}
    if out.get("K"):
        r["K"] = {k: [float(x) for x in v] for k, v in out["K"].items()}
    return r


# ------------------------------------------------------------------ cables (deforming meshes driven by the twin)
def cable_view(B, S, K):
    """Per cable effect: the centreline the twin computed (its XPBD nodes) read as a physical element.
    length / rest / max from the nodes and the effect's twin:cable:mesh (L0, Lmax); tension, contact and taut from
    states the twin declares (mesh keys tension_state / contact_state / taut_state, or states <key>_tension,
    <key>_contact, <key>_taut), else taut from the geometry (length >= 0.98 Lmax or chord/length >= 0.995)."""
    out = {}
    for e in B["effects"]:
        if not e.get("cable"):
            continue
        key, M = e["cable"]["key"], e["cable"].get("mesh") or {}
        xs = K.get(e["name"]) or []
        P = [xs[i:i + 3] for i in range(0, len(xs) - 2, 3)]
        L = sum(math.dist(P[i], P[i + 1]) for i in range(len(P) - 1)) if len(P) > 1 else 0.0
        chord = math.dist(P[0], P[-1]) if len(P) > 1 else 0.0
        v = {"nodes": len(P), "length_m": round(L, 5), "chord_m": round(chord, 5), "topology": "fixed (mesh points animated)"}
        if M.get("L0") is not None:
            v["rest_m"] = float(M["L0"])
        if M.get("Lmax") is not None:
            v["max_m"] = float(M["Lmax"])

        def st(name, *alts):
            for n in ((M.get(name),) if M.get(name) else ()) + alts:
                if n in S:
                    return S[n]
            return None
        T = st("tension_state", f"{key}_tension", f"{key}_T")
        C = st("contact_state", f"{key}_contact")
        tt = st("taut_state", f"{key}_taut")
        if T is not None:
            v["tension_N"] = round(T, 5)
        if C is not None:
            v["contact"] = round(C, 5)
        if tt is not None:
            v["taut"] = tt > 0.5
        elif L > 0:
            v["taut"] = bool((M.get("Lmax") and L >= 0.98 * float(M["Lmax"])) or chord / L >= 0.995)
        out[e["name"]] = v
    return out


class JsRunner:
    """The embedded JS in the shared Node process (same loop as twin_runtime.mjs)."""

    def __init__(self, B, node="node", name="twin"):
        if not B["js"]:
            raise tr.TwinError("this twin carries no twin:script:js")
        self.B, self.name, self.host = B, name, JsHost.get(node)
        self.ports = {}
        self.keys = {}
        self.host.req({"op": "load", "name": name, "js": B["js"], "states": [s["id"] for s in B["states"]],
                       "cables": [{"name": e["name"], "key": e["cable"]["key"]} for e in B["effects"] if e.get("cable")],
                       "effects": [e["name"] for e in B["effects"]], "fps": B["fps"], "substeps": B["substeps"],
                       "controls": [{"id": c["id"], "kind": c["kind"], "default": c["default"]} for c in B["controls"]]})

    def save(self):
        self.host.req({"op": "save", "name": self.name})
        return {"ports": dict(self.ports), "keys": dict(self.keys)}

    def restore(self, st):
        self.ports, self.keys = st["ports"], st["keys"]
        self.host.req({"op": "restore", "name": self.name})

    def dump(self):
        """The host's whole state of this twin (JSON string), for save_state (twin:emulator)."""
        return {"host": self.host.req({"op": "dump", "name": self.name})["state"], "ports": dict(self.ports),
                "keys": dict(self.keys)}

    def undump(self, st):
        self.ports, self.keys = dict(st["ports"]), dict(st["keys"])
        self.host.req({"op": "undump", "name": self.name, "state": st["host"]})

    def reset(self, keys=None):
        self.ports, self.keys = {}, dict(keys or {})
        return _snap(self.host.req({"op": "reset", "name": self.name,
                                    "keys": {k: [list(x) for x in v] for k, v in self.keys.items()}}))

    def advance(self, n, keys):
        self.keys = keys
        return _snap(self.host.req({"op": "advance", "name": self.name, "frames": int(n), "ports": self.ports,
                                    "keys": {k: [list(x) for x in v] for k, v in keys.items()}}))

    def close(self):
        pass


# ------------------------------------------------------------------ ports and links (fab/SCHEMA.md "Ports and connections")
PORT_API = "1.2"                 # 1.1 = 1 + carrier values that follow a state ({"state": id}); 1.2 = standard
                                 # interfaces / signals / ISO 80000 fields, power gates, utility passthrough (SPEC 8.2-8.4)
PORTS_STRICT = False       # SPEC 0.6.0 violations are warnings (stderr + PORT_WARNINGS) until every package is
                           # re-embedded and mcp_check passes everywhere; then True makes them load errors
PORT_WARNINGS = []
PORT_KINDS = ("rf_video", "composite", "rgb", "audio", "audio_line", "power", "mechanical", "data", "light", "fluid", "heat")


def load_ports(stage, pid):
    """{name: port} from the twin:port:<name> attributes on /<Obj>/Function; while a package does not carry them yet,
    from fab/objects/<id>/twin_ports.json (the source --write-manifest embeds)."""
    fn = stage.GetDefaultPrim().GetChild("Function")
    out = {}
    for a in fn.GetAttributes():
        n = a.GetName()
        if n.startswith("twin:port:") and n.count(":") == 2:
            try:
                p = json.loads(a.Get() or "null")
            except ValueError:
                continue
            if isinstance(p, dict):
                p.setdefault("name", n.split(":")[2])
                p["source"] = "usd"
                out[p["name"]] = p
    if not out:
        side = os.path.join(ROOT, "fab", "objects", pid, "twin_ports.json")
        if os.path.exists(side):
            for p in json.load(open(side)).get("ports", []):
                p = dict(p, source="fab/objects/%s/twin_ports.json" % pid)
                out[p["name"]] = p
    return out


def load_compat(stage, pid):
    """(twin:compat declaration or None, source). A bad declaration is logged and ignored (the twin still runs)."""
    try:
        import twin_compat as tcx
        return tcx.tc.read(stage, pid)
    except Exception as e:  # noqa: BLE001
        log(f"{pid}: twin:compat ignored: {type(e).__name__}: {e}")
        return None, None


def load_sound(stage, pid):
    """(twin:sound declaration {sound_api, sources} or None, source). A bad one is logged and ignored."""
    try:
        import twin_sound as tsx
        d, src = tsx.ts.read(stage, pid)
        return (tsx.ts.embedded(d) if d else None), src
    except Exception as e:  # noqa: BLE001
        log(f"{pid}: twin:sound ignored: {type(e).__name__}: {e}")
        return None, None


def check_port(p, B):
    """Raise ToolInputError unless the declaration is well formed and names this twin's states / controls."""
    sids = {s["id"] for s in B["states"]}
    cids = {c["id"] for c in B["controls"]}
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", str(p.get("name", ""))):
        raise ToolInputError(f"port name {p.get('name')!r}: letters, digits, _")
    if p.get("direction") not in ("in", "out"):
        raise ToolInputError(f"port {p['name']}: direction must be 'in' or 'out'")
    probs = pstd.check_port(p, sids)                 # SPEC 0.6.0 8.2: registry interface, signal, id, ISO 80000 fields
    if probs:
        msg = f"port {p['name']}: " + "; ".join(probs) + " (docs/SPEC.md 8.2, tools/ports_standard.py)"
        if PORTS_STRICT:
            raise ToolInputError(msg)
        if msg not in PORT_WARNINGS:
            PORT_WARNINGS.append(msg)
            print(f"twin_mcp: warning: {msg}", file=sys.stderr)
    g = p.get("gate") or {}
    if g.get("control") and g["control"] not in cids:
        raise ToolInputError(f"port {p['name']}: gate control {g['control']!r} is not a control of this twin")
    if g.get("on_when"):
        expr_check(g["on_when"])
    if not isinstance(p.get("kind"), str) or not p["kind"]:
        raise ToolInputError(f"port {p['name']}: kind required ({', '.join(PORT_KINDS)} ...)")
    for f, d in (p.get("fields") or {}).items():
        if p["direction"] == "out" and d.get("state") not in sids:
            raise ToolInputError(f"port {p['name']}.{f}: state {d.get('state')!r} is not a state of this twin")
    if p.get("active") and p["active"] not in sids:
        raise ToolInputError(f"port {p['name']}: active state {p['active']!r} unknown")
    for k, d in (p.get("arrays") or {}).items():
        try:
            re.compile(d["states"])
        except (KeyError, re.error) as e:
            raise ToolInputError(f"port {p['name']}.{k}: 'states' must be a regex over state ids ({e})")
    for k, v in (p.get("carrier") or {}).items():
        if isinstance(v, dict) and v.get("state") not in sids:
            raise ToolInputError(f"port {p['name']}: carrier {k} follows unknown state {v.get('state')!r}")
    if p["direction"] == "in":
        tu = p.get("tuning")
        if tu and tu.get("state") not in sids:
            raise ToolInputError(f"port {p['name']}: tuning state {tu.get('state')!r} unknown")
        for c in (p.get("drive") or {}):
            if c not in cids:
                raise ToolInputError(f"port {p['name']}: drive control {c!r} is not a control of this twin")
        for e in [p.get("accept")] + list((p.get("drive") or {}).values()):
            if e:
                expr_check(e)


_EXPR_FUNCS = {"min": min, "max": max, "abs": abs, "sqrt": lambda x: math.sqrt(max(x, 0.0)),
               "log10": lambda x: math.log10(max(x, 1e-300)), "clamp": lambda x, a, b: min(max(x, a), b),
               "lerp": lambda a, b, u: a + (b - a) * u}


def expr_check(expr):
    import ast
    try:
        tree = ast.parse(str(expr), mode="eval")
    except SyntaxError as e:
        raise ToolInputError(f"expression {expr!r}: {e.msg}")
    ok = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Name, ast.Load, ast.Constant,
          ast.Call, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or,
          ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)
    for n in ast.walk(tree):
        if not isinstance(n, ok):
            raise ToolInputError(f"expression {expr!r}: {type(n).__name__} not allowed")
        if isinstance(n, ast.Name) and "__" in n.id:
            raise ToolInputError(f"expression {expr!r}: name {n.id!r} not allowed")
        if isinstance(n, ast.Constant) and not isinstance(n.value, (int, float, bool)):
            raise ToolInputError(f"expression {expr!r}: only numbers")
        if isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in _EXPR_FUNCS and not n.keywords):
            raise ToolInputError(f"expression {expr!r}: only {', '.join(_EXPR_FUNCS)} may be called")
    return compile(tree, "<port expr>", "eval")


def expr_eval(expr, names):
    code = expr_check(expr)
    env = {"__builtins__": {}}
    env.update(_EXPR_FUNCS)
    try:
        return float(eval(code, env, dict(names)))       # checked AST: arithmetic over the given names only
    except NameError as e:
        raise tr.TwinError(f"expression {expr!r}: {e}")
    except (ZeroDivisionError, ValueError, OverflowError):
        return 0.0


def zx_text(cells):
    """ZX Spectrum character cells {(row, col): code} -> the printed text lines (+256 = inverse video)."""
    rows = {}
    for (r, c), v in cells.items():
        v = int(round(v)) % 256
        ch = "©" if v == 127 else chr(v) if 32 <= v < 127 else " "
        rows.setdefault(r, {})[c] = ch
    lines = []
    for r in sorted(rows):
        line = "".join(rows[r].get(c, " ") for c in range(max(rows[r]) + 1)).rstrip()
        if line:
            lines.append({"row": r, "text": line})
    return lines


ENCODINGS = {"zx_spectrum_char": zx_text, "ascii": zx_text}


def map_lookup(m, x):
    """A carrier `map` entry for the state value x: the exact key ("61.25", "3"), else the rounded integer key ("61"),
    else the nearest numeric key within 0.5; x itself when nothing matches. Keys may be decimals: the Atari's
    {"55.25": 2, "61.25": 3} picks the channel by its rf_mhz state."""
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return x
    for k in (f"{xf:.7g}", str(xf), str(int(round(xf)))):
        if k in m:
            return m[k]
    best, bd = None, 0.5
    for k, v in m.items():
        try:
            d = abs(float(k) - xf)
        except (TypeError, ValueError):
            continue
        if d <= bd:
            best, bd = v, d
    return x if best is None else best


def field_value(S, d):
    """A field's value: the source state x scale + offset (port_api 1.2, SPEC 8.2); None when the state is unknown."""
    v = S.get(d["state"])
    if v is None or ("scale" not in d and "offset" not in d):
        return v
    return float(v) * float(d.get("scale", 1.0)) + float(d.get("offset", 0.0))


def out_payload(sess, port):
    """The frame description an out-port carries now: {carrier, active, fields, arrays (+ text)}."""
    S = sess.snap["S"]
    car = {}
    for k, v in (port.get("carrier") or {}).items():        # a carrier value is a constant or {"state": id[, "map"]}
        if isinstance(v, dict) and "state" in v:
            x = S.get(v["state"], 0.0)
            if v.get("map"):                                 # {"0": 55.25, "1": 61.25}: the state picks a value
                x = map_lookup(v["map"], x)
            car[k] = x
        else:
            car[k] = v
    pl = {"from": f"{sess.id}.{port['name']}", "kind": port["kind"], "carrier": car,
          "active": bool(S.get(port["active"], 0.0) > 0.5) if port.get("active") else True,
          "fields": {f: field_value(S, d) for f, d in (port.get("fields") or {}).items()}}
    if port.get("layer_set"):
        pl["layer_set"] = port["layer_set"]
    if port.get("rom"):                                      # a cartridge's ROM (twin:emulator, SPEC Emulated SoC):
        pl["rom"] = dict(port["rom"], package=os.path.dirname(sess.usd))   # package-relative path + its package dir
    arrs = {}
    for k, d in (port.get("arrays") or {}).items():
        rx = re.compile(d["states"])
        cells = {}
        for sid, v in S.items():
            m = rx.match(sid)
            if m:
                cells[tuple(int(g) for g in m.groups())] = v
        a = {"shape": d.get("shape"), "encoding": d.get("encoding"), "count": len(cells),
             "nonzero": {"_".join(str(x) for x in key): v for key, v in sorted(cells.items()) if v}}
        dec = ENCODINGS.get(d.get("encoding"))
        if dec:
            a["text"] = dec(cells)
        arrs[k] = a
    if arrs:
        pl["arrays"] = arrs
    return pl


class Link:
    def __init__(self, src, sport, dst, dport):
        self.src, self.sport, self.dst, self.dport = src, sport, dst, dport     # src/dst: TwinSession or PeerTwin
        self.up = None             # the link into the source's passthrough in-port (utility twins, SPEC 8.3)
        self.gate_user = None      # power gate: the user's position of the gated control while power is off

    def origin(self):
        """The link whose source really sends the values: through utility twins' passthrough out-ports."""
        l, seen = self, set()
        while l.sport.get("passthrough") and l.up is not None and id(l) not in seen:
            seen.add(id(l))
            l = l.up
        return l

    def fields_x(self):
        """{field: (source state, scale, offset)} carried every substep, from the origin's out-port."""
        o = self.origin()
        want = self.dport.get("reads")
        return {f: (d["state"], float(d.get("scale", 1.0)), float(d.get("offset", 0.0)))
                for f, d in (o.sport.get("fields") or {}).items() if want is None or f in want}

    def channel(self, S):
        """{'<in port>.<field>': value} from the origin source's states S."""
        out = {}
        for f, (st, k, off) in self.fields_x().items():
            v = float(S.get(st, 0.0))
            out[f"{self.dport['name']}.{f}"] = v * k + off if (k != 1.0 or off != 0.0) else v
        return out

    def js_link(self):
        fx = self.fields_x()
        d = {"src": self.origin().src.id, "fields": {f: v[0] for f, v in fx.items()}, "dst": self.dst.id,
             "port": self.dport["name"]}
        sc = {f: [v[1], v[2]] for f, v in fx.items() if v[1] != 1.0 or v[2] != 0.0}
        if sc:
            d["scale"] = sc
        return d

    @property
    def key(self):
        return (self.dst.id, self.dport["name"], self.src.id, self.sport["name"])

    def fields(self):
        """{field: source state} carried every substep in the port channel (scalar fields of the out-port that the
        in-port reads; an in-port without `reads` reads all of them)."""
        return {f: v[0] for f, v in self.fields_x().items()}

    def describe(self):
        o = self.origin()
        return {"from": f"{self.src.id}.{self.sport['name']}", "to": f"{self.dst.id}.{self.dport['name']}",
                "kind": self.sport["kind"], "channel": [f"{self.dport['name']}.{f}" for f in self.fields()],
                **({"origin": f"{o.src.id}.{o.sport['name']}"} if o is not self else {}),
                **({"interface": [self.sport.get("interface"), self.dport.get("interface")]}
                   if self.sport.get("interface") else {}),
                "drive": list((self.dport.get("drive") or {}).keys()),
                "peer": getattr(self.src, "peer_desc", None) or getattr(self.dst, "peer_desc", None)}


class Group:
    """Twins linked by ports: one shared clock. Every substep each link copies its source's out-port fields (the
    states after the previous substep) into the receiver's port channel, then every member steps; so order does not
    matter (one-substep latency). Compat `drive` links set a receiver control once per frame. Peers (other servers)
    exchange once per frame (one-frame latency)."""

    def __init__(self):
        self.members, self.links = {}, []

    def local(self):
        return [m for _, m in sorted(self.members.items()) if isinstance(m, TwinSession)]

    def peers(self):
        return [m for _, m in sorted(self.members.items()) if not isinstance(m, TwinSession)]

    def run(self, n):
        loc = self.local()
        for m in loc:
            m._prune(m.snap["t"])
        local_links = [l for l in sorted(self.links, key=lambda l: l.key)
                       if isinstance(l.src, TwinSession) and isinstance(l.dst, TwinSession)]
        js = loc and loc[0].runtime == "js"
        if not self.peers() and not any(l.dport.get("drive") or gated(l) for l in self.links) and js:
            out = loc[0].runner.host.req({
                "op": "group", "frames": int(n), "members": [m.id for m in loc],
                "keys": {m.id: {k: [list(x) for x in v] for k, v in m.runner_keys.items()} for m in loc},
                "links": [l.js_link() for l in local_links], **_emu_ports(loc)})
            for m in loc:
                m.snap = _snap(out["twins"][m.id])
            return
        for _ in range(int(n)):
            self.frame(loc, local_links)

    def frame(self, loc, local_links):
        # 1. peers: exchange once per frame (their out-ports in, ours out)
        for p in self.peers():
            ins, pls = {}, {}
            for l in self.links:
                if l.dst is p:
                    ins.update(l.channel(l.origin().src.snap["S"]))
                    pls[l.dport["name"]] = link_payload(l)
            p.step(1, ins, pls)
            for l in self.links:
                if l.src is p and isinstance(l.dst, TwinSession):
                    l.dst.runner.ports.update(l.channel(p.snap["S"]))
        # 2. compat drives: a receiver control follows an expression of the source's fields, once per frame
        for l in sorted(self.links, key=lambda l: l.key):
            if gated(l) and isinstance(l.dst, TwinSession):
                apply_gate(l)
            if l.dport.get("drive") and isinstance(l.dst, TwinSession):
                names = source_names(l)
                for cid, ex in l.dport["drive"].items():
                    c = l.dst.cid[cid]
                    v = min(max(expr_eval(ex, names), min(c["range"])), max(c["range"]))
                    l.dst.runner_keys[cid] = [(l.dst.snap["t"], v)]
                    l.dst.hold[cid] = v
        # 3. local members in lockstep, substep by substep
        if not loc:
            return
        if loc[0].runtime == "js":
            out = loc[0].runner.host.req({
                "op": "group", "frames": 1, "members": [m.id for m in loc],
                "keys": {m.id: {k: [list(x) for x in v] for k, v in m.runner_keys.items()} for m in loc},
                "links": [l.js_link() for l in local_links], **_emu_ports(loc)})
            for m in loc:
                m.snap = _snap(out["twins"][m.id])
            return
        for m in loc:
            m.runner.keys = m.runner_keys
        for _ in range(loc[0].B["substeps"]):
            vals = [(l.dst, l.channel(l.origin().src.runner.S)) for l in local_links]
            for dst, v in vals:
                dst.runner.ports.update(v)
            for m in loc:
                m.runner.step_once()
        for m in loc:
            m.snap = m.runner.snapshot()


def _emu_ports(loc):
    """Runtime feedback entries ("emu.*", twin:emulator) to merge into members' port channels in the JS host."""
    m = {x.id: {k: v for k, v in x.runner.ports.items() if k.startswith("emu.")} for x in loc}
    m = {k: v for k, v in m.items() if v}
    return {"merge_ports": m} if m else {}


def source_names(l):
    """The names a drive / gate expression sees: the origin source's fields (scaled) and `active`."""
    o = l.origin()
    S = o.src.snap["S"]
    names = {f: (field_value(S, d) or 0.0) for f, d in (o.sport.get("fields") or {}).items()}
    for f in (l.dport.get("reads") or []):  # a field this port reads but this source doesn't send defaults to 0
        names.setdefault(f, 0.0)
    # `active` is what reaches this port: a utility hop that is not passing (SPEC 8.3) cuts it, as in_view says
    names["active"] = 1.0 if (out_payload_active(o.src, o.sport) if o is l else link_payload(l).get("active", True)) \
        else 0.0
    return names


def gated(l):
    g = l.dport.get("gate")
    return bool(g and not g.get("script") and g.get("control"))


def apply_gate(l):
    """No power means off (SPEC 8.4): while the linked supply does not satisfy on_when, hold the gated control at
    `off`; when power returns, give the control back at the user's position."""
    g, d = l.dport["gate"], l.dst
    cid = g["control"]
    if cid not in d.cid:
        return
    try:
        on = expr_eval(g["on_when"], source_names(l)) > 0.5
    except tr.TwinError:
        on = False
    t = d.snap["t"]
    if g.get("latch"):                           # a push button that toggles: press it once to switch off
        if not on:
            try:
                is_on = expr_eval(g["latch"], d.snap["S"]) > 0.5
            except tr.TwinError:
                is_on = False
            if is_on and t - (l.gate_user or -1e9) > 0.5:
                d.runner_keys[cid] = [(t, 1.0), (t + tr.PRESS, 0.0)]
                l.gate_user = t
        return
    if not on:
        if l.gate_user is None:
            l.gate_user = d.hold.get(cid, d.cid[cid]["default"])
        d.runner_keys[cid] = [(t, float(g["off"]))]
        d.hold[cid] = float(g["off"])
    elif l.gate_user is not None:
        d.runner_keys[cid] = [(t, float(l.gate_user))]
        d.hold[cid] = float(l.gate_user)
        l.gate_user = None


def link_payload(l):
    """The payload a link delivers: the origin's out-port payload; utility hops add their own carrier keys and
    are listed in `via` (SPEC 8.3)."""
    o = l.origin()
    pl = out_payload(o.src, o.sport) if isinstance(o.src, TwinSession) else o.src.payload(o.sport["name"])
    if o is l:
        return pl
    pl = dict(pl, origin_active=pl.get("active", True))
    via, k = [], l
    while k is not o:
        via.insert(0, f"{k.src.id}.{k.sport['name']}")
        own = out_payload(k.src, k.sport) if isinstance(k.src, TwinSession) else {}
        if own.get("carrier"):
            pl["carrier"] = dict(pl.get("carrier") or {}, **own["carrier"])
        if isinstance(k.src, TwinSession) and k.sport.get("active") and not own.get("active", True):
            pl["active"] = False
            pl.setdefault("blocked_by", [])
            pl["blocked_by"].insert(0, {"hop": f"{k.src.id}.{k.sport['name']}", "state": k.sport["active"]})
        k = k.up
    pl["via"] = via
    return pl


def out_payload_active(sess, port):
    return bool(sess.snap["S"].get(port["active"], 0.0) > 0.5) if port.get("active") else True


def in_view(sess, port, links, peer_payload=None):
    """What the receiving twin makes of its in-port now (decided by its own declaration over its own states)."""
    S = sess.snap["S"]
    v = {"port": port["name"], "kind": port["kind"], "direction": "in",
         "linked": [l.describe()["from"] for l in links] or ([peer_payload["from"] + " (peer)"] if peer_payload else [])}
    if port.get("supply"):
        v["supply"] = "linked" if (links or peer_payload) else "assumed"
        if not links and not peer_payload:
            v["assumed"] = {k: x for k, x in port["supply"].items() if k != "assumed"}
            v["receiving"] = True
            return v
    if not links and not peer_payload:
        v["receiving"] = False
        v["why"] = "not connected"
        return v
    if links:
        pl = link_payload(links[0])
    else:
        pl = peer_payload
    why = []
    if not pl.get("active", True):
        blk = pl.get("blocked_by") or []
        o_on = pl.get("origin_active", True) if blk else False
        if blk:
            why += [f"{b['hop']} is not passing ({b['state']} = 0)" for b in blk]
        if not o_on:
            why.append(f"{pl.get('from', '?')} is not transmitting")
    tu = port.get("tuning")
    if tu:
        want = (pl.get("carrier") or {}).get(tu.get("carrier_key", "mhz"))
        have = S.get(tu["state"])
        v["tuned"] = {"state": tu["state"], "value": have, "carrier": want, "tolerance": tu.get("tolerance", 0)}
        if want is None or have is None or abs(have - want) > float(tu.get("tolerance", 0)):
            why.append(f"tuned to {num7(have or 0):g}, the signal is at {want}")
    if port.get("accept"):
        try:
            ok = expr_eval(port["accept"], S) != 0
        except tr.TwinError as e:
            ok, why = False, why + [str(e)]
        if not ok:
            why.append(f"{port['accept']} is false here")
    v["receiving"] = not why
    if why:
        v["why"] = "; ".join(why)
    else:
        v["payload"] = pl
        texts = [x["text"] for a in (pl.get("arrays") or {}).values() for x in (a.get("text") or [])]
        if texts:
            v["shows"] = texts
    return v


# ------------------------------------------------------------------ peers: another twin's MCP server, as a client
class McpClient:
    """A minimal MCP client over a child process's stdio or a Unix socket."""

    def __init__(self, cmd=None, sock=None):
        import socket
        self.n = 0
        if sock:
            self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.s.connect(sock)
            self.r, self.w, self.p = self.s.makefile("rb"), self.s.makefile("wb"), None
        else:
            self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.r, self.w = self.p.stdout, self.p.stdin
        self.request("initialize", {"protocolVersion": PROTOCOLS[0], "capabilities": {},
                                    "clientInfo": {"name": "twin_mcp-peer", "version": SERVER_VERSION}})
        self.notify("notifications/initialized")

    def notify(self, m):
        self.w.write((json.dumps({"jsonrpc": "2.0", "method": m}) + "\n").encode())
        self.w.flush()

    def request(self, m, params=None):
        self.n += 1
        self.w.write((json.dumps({"jsonrpc": "2.0", "id": self.n, "method": m, "params": params or {}}) + "\n").encode())
        self.w.flush()
        while True:
            line = self.r.readline()
            if not line:
                raise tr.TwinError("the peer twin server closed the connection")
            msg = json.loads(line)
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise tr.TwinError(f"peer: {msg['error'].get('message')}")
                return msg["result"]

    def call(self, name, args):
        r = self.request("tools/call", {"name": name, "arguments": args})
        if r.get("isError"):
            raise tr.TwinError("peer: " + r["content"][0]["text"])
        return r["structuredContent"]

    def close(self):
        try:
            self.w.close()
            if self.p:
                self.p.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


def socket_path(pid):
    d = os.path.join(tempfile.gettempdir(), "twin_mcp", "sock")
    return os.path.join(d, f"twin-{pid}.sock")


class PeerTwin:
    """Another twin served by its own MCP server (spawned here, or already running and listening on its socket)."""

    def __init__(self, spec, node="node", runtime="python"):
        if spec.startswith("socket:"):
            path = spec[7:]
            self.c, self.peer_desc = McpClient(sock=path), spec
        elif spec.endswith(".usda") or spec.endswith(".usd") or spec.endswith(".usdz"):
            self.c = McpClient(cmd=[sys.executable, os.path.abspath(__file__), os.path.abspath(spec),
                                    "--runtime", runtime, "--no-listen"])
            self.peer_desc = f"spawned {os.path.abspath(spec)}"
        else:
            path = socket_path(spec)
            if not os.path.exists(path):
                raise ToolInputError(f"no running twin server for {spec!r} (expected {path}); give peer as a .usda path "
                                     f"to start one, or socket:<path>")
            self.c, self.peer_desc = McpClient(sock=path), f"socket:{path}"
        info = self.c.call("twin_ports", {})
        self.id = info["object"]
        self.ports = {p["name"]: p for p in info["ports"]}
        self.snap = {"t": 0.0, "S": {}}
        self._payload = {}

    def step(self, frames, inputs, payloads=None):
        r = self.c.call("port_step", {"inputs": inputs, "frames": int(frames), "payloads": payloads or {}})
        self.snap = {"t": r["t"], "S": r["out_states"]}
        self._payload = r.get("payloads", {})
        return r

    def payload(self, name):
        return self._payload.get(name) or {"active": False}

    def close(self):
        self.c.close()


# ------------------------------------------------------------------ one twin, one live session
def package_id(usd):
    return os.path.splitext(os.path.basename(usd))[0]


def read_version(stage):
    """{version, version_date, content_sha256} from twin:version* on /<root>/Function (or the root); a twin that does
    not carry them yet is 1.0.0 (SPEC 0.7.0 §12.1)."""
    root = stage.GetDefaultPrim()
    out = {"version": "1.0.0", "version_date": "", "content_sha256": ""}
    for p in (root.GetChild("Function"), root):
        if not p:
            continue
        a = p.GetAttribute("twin:version")
        if a and a.HasAuthoredValue():
            for k in out:
                b = p.GetAttribute("twin:" + k)
                if b and b.HasAuthoredValue():
                    out[k] = str(b.Get() or "")
            break
    return out


class TwinSession:
    def __init__(self, usd, runtime="python", node="node", max_seconds=0, physics="auto"):
        self.usd = os.path.abspath(usd)
        self.id = package_id(self.usd)
        # max_seconds: optional cap on the simulated seconds of one call (0 = none); compute is capped by MAX_COMPUTE
        self.runtime, self.node, self.max_seconds = runtime, node, float(max_seconds or 0)
        self.stage, self.B = tr.read_twin(self.usd)
        self.doc = td.read_doc(self.stage)
        self.ports = load_ports(self.stage, self.id)
        for p in self.ports.values():
            check_port(p, self.B)
        self.compat, self.compat_source = load_compat(self.stage, self.id)
        self.sound, self.sound_source = load_sound(self.stage, self.id)
        self.version = read_version(self.stage)
        self.emulator = load_emulator(self.stage)
        self.variants = load_variants(self.stage)
        self.variant = self.variants["default"] if self.variants else None
        fn = self.stage.GetDefaultPrim().GetChild("Function")
        a = fn.GetAttribute("twin:mcp:manifest")
        m = None
        if a and a.HasAuthoredValue():
            try:
                m = json.loads(a.Get() or "null")
            except ValueError:
                m = None
        self.manifest_source = "usd"
        if not manifest_ok(m, self.B, self.ports, self.compat, self.sound, self.emulator, self.variants):
            if m is not None:
                log(f"{self.id}: embedded twin:mcp:manifest is stale (script, controls, ports, compat or sound changed): "
                    "regenerated")
            m = build_manifest(self.B, self.doc, self.id, self.ports, self.compat, self.sound, self.version, self.emulator,
                               self.variants)
            self.manifest_source = "generated"
        m.setdefault("twin_version", self.version["version"])     # manifests embedded before SPEC 0.7.0
        self.manifest = m
        self.tools = {t["name"]: t for t in m["tools"]}
        self.cid = {c["id"]: c for c in self.B["controls"]}
        self.sid = {s["id"]: s for s in self.B["states"]}
        self.tool_of = {t["_meta"]["twin/control"]: t["name"] for t in m["tools"] if t.get("_meta", {}).get("twin/control")}
        self.readout_src = types.SimpleNamespace(readout=self.doc.get("twin:doc:readout") or [])
        self._ask = None
        self.lock = GLOBAL_LOCK
        self.physics_mode, self.physics_note, phys = "kinematic", "", None
        if physics in ("auto", "dynamic"):
            if runtime == "js":
                self.physics_note = "dynamic physics steps with the python engine; --runtime js runs the logic only"
            else:
                try:
                    import twin_physics as tp
                    decl = tp.read_decl(self.stage, self.id)
                    if decl.get("mode") == "kinematic":
                        raise tp.PhysicsError(decl.get("why") or "declared kinematic (twin:physics mode)")
                    phys = tp.Physics(self.stage, self.B, decl)
                    self.physics_mode = "dynamic"
                    if getattr(phys, "warnings", None):  # e.g. a cable dropped: still dynamic, but say so
                        self.physics_note = "; ".join(phys.warnings)
                except Exception as e:  # noqa: BLE001  -- any build problem: clean fallback
                    self.physics_note = f"kinematic fallback: {type(e).__name__}: {e}"
                    log(f"{self.id}: {self.physics_note}")
                    if physics == "dynamic":
                        raise tr.TwinError(f"physics dynamic unavailable: {e}")
        self.runner = JsRunner(self.B, node, self.id) if runtime == "js" else PyRunner(self.B, phys=phys)
        self.stopped_early = False              # the last run hit MAX_COMPUTE (see _run)
        self.group = None                       # a Group when linked to other twins (ports)
        self.peer_in = {}                       # in port -> the payload a peer server sent last (port_step)
        self.emu, self.emu_note, self.emu_saves = None, "", {}
        if self.emulator:
            try:
                import twin_emu as temu
                if not temu.available(self.emulator["core"]):
                    raise temu.EmuError(f"this runtime does not provide {self.emulator['core']} (or Node is missing)")
                self.emu = EmuSide(self.emulator)
            except Exception as e:  # noqa: BLE001  -- no core: the twin runs its scripted fallback
                self.emu_note = f"no emulator: {type(e).__name__}: {e} (the scripted fallback runs)"
                log(f"{self.id}: {self.emu_note}")
        self.snap = self.runner.reset()
        if self.emu is not None:
            self.emu.reset(self)
        self.hold = {c["id"]: c["default"] for c in self.B["controls"]}
        self.runner_keys = {}

    # ---- time / actions
    def _prune(self, t):
        keys = {}
        for k, ks in self.runner_keys.items():
            j = 0
            while j + 1 < len(ks) and ks[j + 1][0] <= t:
                j += 1
            keys[k] = ks[j:]
        self.runner_keys = keys

    def reset(self):
        with self.lock:
            self.runner_keys = {}
            self.snap = self.runner.reset()
            if self.emu is not None:
                self.emu.reset(self)
            self.hold = {c["id"]: c["default"] for c in self.B["controls"]}
            return self.result("reset", None, {})

    def _frames_for(self, seconds):
        return tr.frames_for(seconds, self.B["fps"])        # the shared convention (twin_doc, twin_ask, twin_runtime)

    def apply(self, script, settle=SETTLE, duration=None, what="script"):
        """Parse an action script (the runtime's grammar only), check every value against its control's range,
        and run it on the live session from now. Returns the result dict."""
        check_script_text(script)
        # parse with the controls' CURRENT positions as the starting point (buttons spring back to their default)
        Bl = dict(self.B)
        Bl["controls"] = [dict(c, default=(c["default"] if c["kind"] == "button" else self.hold[c["id"]]))
                          for c in self.B["controls"]]
        try:
            keys, end, actions = tr.parse_actions(Bl, script)
        except tr.TwinError as e:
            raise ToolInputError(f"script refused: {e}")
        for cid, ks in keys.items():
            c = self.cid[cid]
            lo, hi = min(c["range"]), max(c["range"])
            for _, v in ks:
                if not (math.isfinite(v) and lo - RANGE_RTOL * max(1.0, abs(lo)) <= v <= hi + RANGE_RTOL * max(1.0, abs(hi))):
                    raise ToolInputError(f"value {v:g} for control '{cid}' is outside its range {lo:g}..{hi:g}")
            keys[cid] = [(t, min(max(v, lo), hi)) for t, v in ks]     # within the tolerance: onto the range
        total = float(duration) if duration else end + float(settle)
        if self.max_seconds and total > self.max_seconds:
            raise ToolInputError(f"the script would run {total:g} s; the limit per call is {self.max_seconds:g} s")
        with self.lock:
            before = self.snap
            base = self.snap["t"]
            self._prune(base)
            keys0 = {k: list(v) for k, v in self.runner_keys.items()}
            for cid, ks in keys.items():
                self.runner_keys.setdefault(cid, [])
                self.runner_keys[cid] = sorted(self.runner_keys[cid] + [(base + t, v) for t, v in ks], key=lambda x: x[0])
            again = base == 0.0 and self.group is None and bool(keys)
            if again:
                # at t = 0 (only frame 0 has run): frame 0 runs again with the script's keys, as twin_runtime /
                # twin_doc run a script from t = 0, so an embedded example gives the same states here
                self.snap = self.runner.reset(self.runner_keys)
                if self.emu is not None:
                    self.emu.reset(self)
            try:
                others = self._run(self._frames_for(total), probe=True)
            except TooLong as e:
                self.runner_keys = keys0
                if again:
                    self.snap = self.runner.reset()
                raise ToolInputError(f"the script runs {total:g} simulated s, about {e.est:.0f} s of computing for this "
                                     f"twin; one call may compute {MAX_COMPUTE:g} s: run it in shorter parts "
                                     f"(advance / run_script continue from the current state)")
            return self.result(what, before, {"script": script, "actions": clean(actions),
                                              "seconds": round(self.snap["t"] - before["t"], 6),
                                              **self._stopped(base + total)}, others)

    def advance(self, seconds):
        seconds = float(seconds)
        if self.max_seconds and seconds > self.max_seconds:
            raise ToolInputError(f"seconds = {seconds:g} is above the limit {self.max_seconds:g}")
        with self.lock:
            before = self.snap
            self._prune(self.snap["t"])
            try:
                others = self._run(self._frames_for(seconds), probe=True)
            except TooLong as e:
                raise ToolInputError(f"advance {seconds:g} s would take about {e.est:.0f} s of computing for this twin; "
                                     f"one call may compute {MAX_COMPUTE:g} s: advance in shorter steps")
            return self.result("advance", before, {"seconds": round(self.snap["t"] - before["t"], 6),
                                                   **self._stopped(before["t"] + seconds)}, others)

    def _stopped(self, target):
        """The note a run that hit the compute cap adds to its result (empty when it ran to the end)."""
        if not self.stopped_early:
            return {}
        return {"stopped_early": {"reason": f"more than {MAX_COMPUTE:g} s of computing in one call",
                                  "t_reached": round(self.snap["t"], 6), "t_requested": round(target, 6),
                                  "resume": "call advance (or run_script) again: the session keeps the script's "
                                            "remaining actions and continues from t_reached"}}

    def _run(self, n, probe=False):
        """Run n frames: alone, or with every twin linked to this one (shared clock). Returns the other members'
        snapshots from before the run. Runs in chunks and stops early (self.stopped_early) once one call has
        computed more than MAX_COMPUTE wall-clock seconds; the state stays consistent at a frame boundary."""
        others = {m.id: m.snap for m in self.group.local() if m is not self} if self.group is not None else {}
        self.stopped_early = False
        emus = [m for m in (self.group.local() if self.group is not None else [self]) if getattr(m, "emu", None)]
        if emus:
            probe = False                  # the emulated SoC steps once per twin frame (twin:emulator frame-sync rule)
        t0, done, chunk = time.monotonic(), 0, max(1, int(self.B["fps"]))
        if probe and self.group is None and n > 60 * self.B["fps"]:
            # a long run: measure the speed on its first frames (about 0.3 s) and refuse it, rolled back, when it
            # would compute for more than MAX_COMPUTE; the cap is on computing, not on simulated seconds
            saved, snap0 = self.runner.save(), self.snap
            while done < n and time.monotonic() - t0 < 0.3:
                k = min(chunk, n - done)
                self.snap = self.runner.advance(k, self.runner_keys)
                done += k
                chunk = min(2 * chunk, n)
            spent = time.monotonic() - t0
            if done < n and spent * n / done > MAX_COMPUTE:
                self.runner.restore(saved)
                self.snap = snap0
                raise TooLong(spent * n / done)
        while done < n:
            k = 1 if emus else min(chunk, n - done)
            c0 = time.monotonic()
            if self.group is not None:
                self.group.run(k)
            else:
                self.snap = self.runner.advance(k, self.runner_keys)
            for m in emus:
                m.emu.after_frame(m)
            done += k
            now = time.monotonic()
            if done < n and now - t0 > MAX_COMPUTE:
                self.stopped_early = True
                break
            # about 0.5 s of computing per chunk: few round trips (JS runner, peers) and a prompt compute cap
            chunk = max(1, min(int(k * 0.5 / max(now - c0, 1e-4)), 4 * k, n))
        for cid, ks in self.runner_keys.items():
            if ks:
                self.hold[cid] = ks[-1][1]
        return others

    # ---- reading
    def readout(self, S):
        import twin_ask as ta
        return {lang: ta.readout(self.readout_src, S, lang) for lang in ("en", "es")}

    def changed(self, before, n=40):
        out = []
        for k, v1 in self.snap["S"].items():
            v0 = before["S"].get(k)
            if v0 is None or (v0 != v0 and v1 != v1):
                continue
            if v0 != v1 and not abs(v1 - v0) <= 1e-9 * max(1.0, abs(v0)):
                out.append((abs(v1 - v0) / max(1e-12, abs(v0), abs(v1)), k, v0, v1))
        out.sort(key=lambda x: -x[0])
        return {k: {"from": v0, "to": v1, "unit": self.sid[k]["unit"], "desc": self.sid[k]["desc"]}
                for _, k, v0, v1 in out[:n]}

    def effects_summary(self, limit=60):
        out = []
        for e in self.B["effects"]:
            v = self.snap["E"].get(e["name"], 0.0)
            if v == 0.0:
                continue
            tgt = (e["target"] or "").rsplit("/", 1)[-1]
            if e["kind"] == "visibility":
                desc = f"{tgt} {'visible' if v > 0.5 else 'hidden'}"
            elif e["kind"] == "joint":
                desc = f"joint {tgt} at {num7(v):g}"
            else:
                desc = f"{e['kind']} of {tgt} = {num7(v):g}"
            out.append({"effect": e["name"], "kind": e["kind"], "target": tgt, "state": e["state"],
                        "value": v, "what": desc})
        return out[:limit], len(out)

    def result(self, what, before, extra, others=None):
        S = self.snap["S"]
        r = {"object": self.id, "action": what, "t": round(self.snap["t"], 6), **extra}
        if before is not None:
            r["changed"] = self.changed(before)
        r["readout"] = self.readout(S)
        if self.snap.get("K"):
            r["cables"] = cable_view(self.B, S, self.snap["K"])
        r["physics"] = {"mode": self.physics_mode, **({"note": self.physics_note} if self.physics_note else {}),
                        **(self.snap.get("P") or {})}
        pv = self.port_views()
        if pv:
            r["ports"] = pv
        if others and self.group is not None:
            r["linked"] = {}
            for m in self.group.local():
                if m.id in others:
                    r["linked"][m.id] = {"t": round(m.snap["t"], 6), "changed": m.changed(others[m.id], 12),
                                         "readout": m.readout(m.snap["S"]), "ports": m.port_views()}
        return r

    def get_state(self, names=None, effects=True):
        S = self.snap["S"]
        bad = [n for n in (names or []) if n not in S]
        if bad:
            raise ToolInputError(f"unknown state(s) {bad}; states: {', '.join(S)}")
        ids = names or list(S)
        r = {"object": self.id, "t": round(self.snap["t"], 6), "runtime": self.runtime,
             "states": {k: {"value": S[k], "unit": self.sid[k]["unit"], "desc": self.sid[k]["desc"]} for k in ids},
             "controls": {k: v for k, v in self.snap["C"].items()},
             "readout": self.readout(S)}
        if effects:
            r["effects"], r["effects_active"] = self.effects_summary()
        if self.snap.get("K"):
            r["cables"] = cable_view(self.B, S, self.snap["K"])
        r["physics"] = {"mode": self.physics_mode, **({"note": self.physics_note} if self.physics_note else {}),
                        **(self.snap.get("P") or {})}
        pv = self.port_views()
        if pv:
            r["ports"] = pv
        if self.compat:
            import twin_compat as tcx
            r["compat"], err = tcx.predicates(self.compat, tcx.names(self.B, self.snap), expr_eval)
            if err:
                r["compat_errors"] = err
        if self.emulator:
            r["emulator"] = self.emu.view() if self.emu is not None else {
                "core": self.emulator["core"], "available": False, "note": self.emu_note}
        if self.variants:
            r["variant"] = self.variant
        return r

    # ---- colorway variants (visual only, fablib/variants.py)
    def list_variants(self):
        if not self.variants:
            raise ToolInputError(f"{self.id} carries no colorway variants (tools/twin_variants.py apply)")
        return {"object": self.id, "set": self.variants["set"], "default": self.variants["default"],
                "current": self.variant, "variants": self.variants["variants"],
                "note": "visual only: identical geometry and logic; confidence / colour_basis say how sure each colour is"}

    def set_variant(self, name):
        if not self.variants:
            raise ToolInputError(f"{self.id} carries no colorway variants (tools/twin_variants.py apply)")
        by = {v["slug"]: v for v in self.variants["variants"]}
        if name not in by:
            raise ToolInputError(f"unknown variant {name!r}; variants: {', '.join(by)}")
        prev, self.variant = self.variant, name
        try:                                     # the session's own stage shows it too (session layer, not the file)
            from pxr import Usd
            st = self.stage
            with Usd.EditContext(st, st.GetSessionLayer()):
                st.GetDefaultPrim().GetVariantSets().GetVariantSet(self.variants["set"]).SetVariantSelection(name)
        except Exception as e:  # noqa: BLE001
            log(f"{self.id}: variant selection on the session stage failed: {e}")
        return {"object": self.id, "variant": name, "previous": prev, **by[name], "t": round(self.snap["t"], 6),
                "changed": {}, "note": "visual only: no state or control changed"}

    # ---- the emulated SoC (twin:emulator)
    def _need_emu(self):
        if self.emu is None:
            raise ToolInputError(f"{self.id}: " + (self.emu_note or "declares no emulator (twin:emulator)"))
        return self.emu

    def emu_press(self, button, frames=5):
        e = self._need_emu()
        jp = {k.lower(): v for k, v in (e.sync.get("joypad") or {}).items()}
        if button.lower() not in jp:
            raise ToolInputError(f"no button {button!r} ({', '.join(sorted(jp))})")
        hz = float(e.sync.get("frame_hz") or 4194304 / 70224)
        secs = max(int(frames), 1) / hz
        r = self.apply(f"press {jp[button.lower()]} {secs:.6f}", settle=0.0, what="press")
        r["emulator"] = e.view()
        return r

    def emu_step_frames(self, frames):
        e = self._need_emu()
        frames = int(frames)
        if not e.last.get("run"):
            raise ToolInputError("the emulated SoC is not running: seat a cartridge (insert_cartridge), switch the "
                                 "console on and wait for the boot ROM to hand over (~5.6 s after power-on)")
        with self.lock:
            before = self.snap
            self._prune(self.snap["t"])
            start = int(e.last.get("frames") or 0)
            guard = int(frames * self.B["fps"] / 59.0) + 2 * self.B["fps"]
            t0, n = time.monotonic(), 0
            while int(e.last.get("frames") or 0) - start < frames and e.last.get("run") and n < guard:
                self._run(1)
                n += 1
                if time.monotonic() - t0 > MAX_COMPUTE:
                    break
            ran = int(e.last.get("frames") or 0) - start
            return self.result("step_frames", before, {"frames_requested": frames, "frames_run": ran,
                                                       "twin_frames": n, "seconds": round(self.snap["t"] - before["t"], 6),
                                                       "emulator": e.view()})

    def emu_screenshot(self, path=None, scale=1):
        e = self._need_emu()
        fbe = (e.sync.get("framebuffer") or {})
        dark = float(self.snap["E"].get(fbe.get("effect", ""), 0.0)) or 1.0
        base = (fbe.get("palette") or {}).get("base", "#8a9a2a")
        r = e.emu.frame(png=True, dark=dark, lcd=base, scale=int(scale or 1))
        if r.get("blank"):
            return {"object": self.id, "t": round(self.snap["t"], 6), "blank": True,
                    "why": "the LCD shows no emulated picture (off, no cartridge, or before the hand-over)"}
        import base64
        import tempfile
        out = path or os.path.join(tempfile.gettempdir(), f"twin_{self.id}_frame_{r['frames']:06d}.png")
        with open(out, "wb") as f:
            f.write(r["png"])
        return {"object": self.id, "t": round(self.snap["t"], 6), "blank": False, "frames": r["frames"],
                "rgba_sha256": r["rgba_sha256"], "path": out, "width": 160 * int(scale or 1),
                "height": 144 * int(scale or 1), "png_base64": base64.b64encode(r["png"]).decode()}

    def emu_save(self, name="quick"):
        e = self._need_emu()
        import copy
        st = {"snap": copy.deepcopy(self.snap), "keys": copy.deepcopy(self.runner_keys), "hold": dict(self.hold),
              "emu_last": dict(e.last), "rom": e.rom, "level": e.level}
        st["runner"] = self.runner.dump() if hasattr(self.runner, "dump") else self.runner.save()
        st["core"] = e.emu.save() if e.last.get("run") else None
        self.emu_saves[name] = st
        return {"object": self.id, "saved": name, "t": round(self.snap["t"], 6), "emulator": e.view()}

    def emu_load(self, name="quick"):
        e = self._need_emu()
        st = self.emu_saves.get(name)
        if st is None:
            raise ToolInputError(f"no saved state {name!r} ({', '.join(sorted(self.emu_saves)) or 'none'})")
        if st["rom"] != e.rom:
            raise ToolInputError("the saved state was taken with another cartridge")
        if hasattr(self.runner, "undump"):
            self.runner.undump(st["runner"])
        else:
            self.runner.restore(st["runner"])
        import copy
        self.snap, self.runner_keys, self.hold = copy.deepcopy(st["snap"]), copy.deepcopy(st["keys"]), dict(st["hold"])
        if st["core"] is not None:
            e.emu.load(st["core"])
        e.last, e.level = dict(st["emu_last"]), st["level"]
        return {"object": self.id, "loaded": name, "t": round(self.snap["t"], 6), "emulator": e.view()}

    def sound_frame(self, args):
        """twin:sound evaluated at a frame: now (live session), or the baked demo's frame at `t`."""
        if not self.sound:
            raise ToolInputError(f"{self.id} declares no sound (twin:sound)")
        import twin_sound as tsx
        used = tsx.names_used(self.sound)
        if args.get("t") is not None:
            fps = self.B["fps"]
            n0 = int(self.stage.GetEndTimeCode()) + 1
            i = int(round(float(args["t"]) * fps))
            if i >= n0:
                raise ToolInputError(f"t = {args['t']:g} s is past the baked demo ({(n0 - 1) / fps:g} s)")
            states, at, t = tsx.baked_states(self.stage, self.B, used, i + 1)[i], "baked demo", i / fps
        else:
            states, at, t = {k: float(self.snap["S"].get(k, 0.0)) for k in used}, "live", self.snap["t"]
        src, err = tsx.frame(self.sound, states, expr_eval)
        out = []
        for s in self.sound["sources"]:
            if args.get("source") and s["id"] != args["source"]:
                continue
            out.append({"id": s["id"], "wave": s["wave"], **src[s["id"]],
                        **{k: s[k] for k in ("env", "partials", "sample", "sample_hz", "pos", "directivity") if k in s}})
        if args.get("source") and not out:
            raise ToolInputError(f"no sound source '{args['source']}' ({', '.join(s['id'] for s in self.sound['sources'])})")
        r = {"object": self.id, "t": round(t, 9), "at": at, "sound_api": self.sound["sound_api"],
             "level_ref": "94 dB SPL -> -18 dBFS; level_db is SPL at 1 m; pos relative to the package root prim",
             "sounding": [s["id"] for s in out if s["on"]], "sources": out}
        if err:
            r["errors"] = err
        return r

    def compat_action(self, action, args):
        """A generic action (toggle_on, toggle_off, open, close, fill, empty) through the twin's declared steps."""
        if not self.compat:
            raise ToolInputError(f"{self.id} declares no compatibility layer (twin:compat): generic actions are not "
                                 f"available; operate its own controls (list_controls)")
        import twin_compat as tcx
        try:
            return tcx.run_action(self, self.compat, action, args, expr_eval, float(args.get("settle", SETTLE)))
        except tcx.Unsupported as e:
            raise ToolInputError(f"{self.id}: {e}")

    def list_controls(self):
        lines, notes = howto_lines(self.doc)
        return {"object": self.id, "notes": notes, "prelude": self.doc.get("twin:doc:prelude") or "",
                "controls": [{"id": c["id"], "kind": c["kind"], "label": c["label"], "range": c["range"],
                              "default": c["default"], "now": self.snap["C"].get(c["id"]), "joint": c["joint"],
                              "tool": self.tool_of.get(c["id"]),
                              "inputSchema": self.tools.get(self.tool_of.get(c["id"]), {}).get("inputSchema"),
                              "howto": lines.get(c["id"]) or c["desc"]} for c in self.B["controls"]]}

    def describe(self, lang="both"):
        d = self.doc
        r = {"object": self.id, "version": self.version["version"], "version_date": self.version["version_date"],
             "content_sha256": self.version["content_sha256"], "root": self.B["name"], "usd": self.usd,
             "runtime": self.runtime,
             "script": "generated" if self.B["generated"] else "hand-written", "twin_sha256": self.B["sha256"],
             "fps": self.B["fps"], "substeps": self.B["substeps"], "controls": len(self.B["controls"]),
             "states": len(self.B["states"]), "effects": len(self.B["effects"]),
             "prelude": d.get("twin:doc:prelude") or "", "manifest": self.manifest_source,
             "physics": self.physics_mode, **({"physics_note": self.physics_note} if self.physics_note else {})}
        for lg in ("en", "es"):
            if lang in (lg, "both"):
                r[f"summary_{lg}"] = d.get(f"twin:doc:summary:{lg}") or ""
        r["limits"] = d.get("twin:doc:limits") or ""
        r["examples"] = [{"question_en": e.get("question_en"), "question_es": e.get("question_es"),
                          "script": e.get("script")} for e in (d.get("twin:examples") or [])]
        if not d:
            r["note"] = "this twin carries no twin:doc:* yet (tools/twin_doc.py writes them)"
        if self.compat:
            import twin_compat as tcx
            r["compat"] = tcx.describe(self.compat)
        if self.sound:
            r["sound"] = {"sound_api": self.sound["sound_api"],
                          "sources": [{"id": s["id"], "wave": s["wave"], **({"pos": s["pos"]} if s.get("pos") else {})}
                                      for s in self.sound["sources"]], "tool": "sound_frame"}
        if self.variants:
            r["variants"] = {"default": self.variants["default"], "current": self.variant,
                             "slugs": [v["slug"] for v in self.variants["variants"]], "tools": list(VARIANT_TOOLS)}
        return r

    def ask(self, question, apply=False):
        """Answer from the LIVE session: the question's script runs from the current state (applied, or as a what-if
        that is rolled back), and the readout is the object's state after it; doc questions answer from the docs."""
        import twin_ask as ta
        if not self.doc:
            raise tr.TwinError("this twin has no twin:doc:* (tools/twin_doc.py package/<id> writes them)")
        if self._ask is None:
            self._ask = ta.Twin(self.usd)
        T = self._ask
        lang = ta.lang_of(question)
        script, mode, ex = ta.script_for(T, question)
        if not script:
            res = ta.ask(self.usd, question, "js" if self.runtime == "js" else "python", T)
            return {"object": self.id, "question": question, "lang": res.get("lang"), "mode": res.get("mode"),
                    "answer": res.get("answer"), "section": res.get("section")}
        fresh = self.snap["t"] < 1e-9 and not self.runner_keys
        with self.lock:
            dur = float(ex.get("duration", 0) or 0) if ex else 0.0       # as twin_ask: an example's own duration
            if apply:
                r = self.apply(script, settle=1.0, duration=dur or None, what="ask")
                finS = dict(self.snap["S"])
            else:
                if any(isinstance(l.src, PeerTwin) or isinstance(l.dst, PeerTwin) for l in (self.group.links if self.group else [])):
                    raise ToolInputError("this twin is linked to a peer server: a what-if cannot be rolled back there; "
                                         "ask with apply=true")
                members = self.group.local() if self.group is not None else [self]
                saved = [(m, m.runner.save(), m.snap, {k: list(v) for k, v in m.runner_keys.items()}, dict(m.hold))
                         for m in members]
                try:
                    r = self.apply(script, settle=1.0, duration=dur or None, what="ask (what-if)")
                    finS = dict(self.snap["S"])
                finally:
                    for m, st, snap, rk, hold in saved:
                        m.runner.restore(st)
                        m.snap, m.runner_keys, m.hold = snap, rk, hold
        ro = r["readout"][lang] if lang in r["readout"] else r["readout"]["en"]
        body = " ".join(ro) if ro else "; ".join(f"{k} {td.fmt(td.rnd(c['from'], 6))} -> {td.fmt(td.rnd(c['to'], 6))}"
                                                 for k, c in list((r.get("changed") or {}).items())[:8])
        head = ("Acciones: " if lang == "es" else "Actions: ") + f"`{script}`"
        when = (" (desde el estado actual, t = %.2f s)" if lang == "es" else " (from the current state, t = %.2f s)") % (
            r["t"] - r.get("seconds", 0))
        out = {"object": self.id, "question": question, "lang": lang, "mode": mode,
               "answer": (body or ("Sin cambios." if lang == "es" else "No change.")) + "\n" + head + when,
               "script": script, "readout": r["readout"], "changed": r.get("changed"), "seconds": r.get("seconds"),
               "applied": bool(apply)}
        if ex and ex.get("expect") and fresh:                 # the curated expectation holds from a fresh start
            out["expect"] = ex["expect"]
            out["expect_ok"] = all(td.close(finS[k], v, ex.get("tol")) for k, v in ex["expect"].items() if k in finS)
        if apply:
            out["result"] = r
        return out

    def type_script(self, keys):
        """keys -> an action script. Each character is the key with that printed label; a space presses a SPACE
        key when the object has one; an upper-case letter on an object with a SHIFT key is typed with SHIFT held
        (a typewriter); without a SHIFT key letters are case-blind (a calculator, a keyboard twin's own logic)."""
        def ctl(label):
            try:
                return tr.find_control(self.B, label)
            except tr.TwinError:
                return None
        shift = next((c for c in self.B["controls"] if c["kind"] == "button" and
                      (c["id"].lower() == "shift" or str(c.get("label", "")).strip().upper() == "SHIFT")), None)
        space = next((c for c in self.B["controls"] if c["kind"] == "button" and
                      (c["id"].lower() == "space" or str(c.get("label", "")).strip().upper() in ("SPACE", "SPACE BAR"))), None)
        out, run = [], []

        def flush():
            if run:
                out.append("type " + "".join(run))
                run.clear()
        for ch in keys:
            if ch.isspace():
                if space is not None:
                    flush()
                    out.append(f"press {space['id']}")
                continue
            c = ctl(ch)
            if c is None:
                raise ToolInputError(f"'{ch}' is not a key of {self.id}")
            if shift is not None and ch.isalpha() and ch.isupper():
                flush()
                out.append(f"key {shift['id']} 1; press {c['id']}; key {shift['id']} 0")
            elif ch in ";#\"\'" or not ch.isalnum():
                flush()
                out.append(f"press {c['id']}")
            else:
                run.append(ch)
        flush()
        return "; ".join(out)

    def render_state(self, out_dir=None):
        out_dir = os.path.abspath(os.path.expanduser(out_dir)) if out_dir else \
            os.path.join(tempfile.gettempdir(), "twin_mcp", self.id)
        if os.path.exists(out_dir) and not os.path.isdir(out_dir):
            raise ToolInputError(f"{out_dir} exists and is not a directory")
        os.makedirs(out_dir, exist_ok=True)
        s = self.snap
        R = {"T": [s["t"]], "C": {k: [v] for k, v in s["C"].items()}, "X": {k: [v] for k, v in s["S"].items()},
             "E": {k: [v] for k, v in s["E"].items()}}
        if s.get("K"):
            R["K"] = {k: [v] for k, v in s["K"].items()}
        tracks = tr.make_tracks(self.stage, self.B, R)
        ph = getattr(self.runner, "phys", None)
        if ph is not None and ph.cables:
            import numpy as np
            from pxr import Usd, UsdGeom
        for c in (ph.cables if ph is not None else []):          # physics cables: the mesh's points, deformed
            X = np.array(UsdGeom.Xformable(self.stage.GetPrimAtPath(c.path)).ComputeLocalToWorldTransform(
                Usd.TimeCode.Default()), float)
            Pw = c.points()                                       # object frame -> the mesh's own frame
            Pl = (np.c_[Pw, np.ones(len(Pw))] @ np.linalg.inv(X))[:, :3]
            tracks[f"{c.path}.points"] = ("point3f[]", False, [[tuple(map(float, p)) for p in Pl]])
        if s.get("JV") and self.B["bodies"]:                 # dynamic: the bodies where the physics put them
            M = tr.body_matrices(self.B, s["JV"])
            for b in self.B["bodies"]:
                key = f"{self.B['root']}/Bodies/{b}.xformOp:transform"
                if key in tracks:
                    tracks[key] = (tracks[key][0], tracks[key][1],
                                   [tuple(tuple(M[b][r][c] for r in range(4)) for c in range(4))])
        note = f"twin_mcp live state of {self.id} at t = {s['t']:.3f} s ({self.runtime})"
        a, b = os.path.join(out_dir, "twin_live.usda"), os.path.join(out_dir, "twin_live_yup.usda")
        tr.write_frame(a, self.B, tracks, 0, yup=False, note=note)
        tr.write_frame(b, self.B, tracks, 0, note=note + " (Y up)")
        if self.variants and self.variant != self.variants["default"]:
            from pxr import Sdf                  # the live layers select the session's colorway variant
            for f in (a, b):
                lay = Sdf.Layer.FindOrOpen(f)
                lay.Reload(force=True)
                ps = lay.GetPrimAtPath("/" + self.B["name"])
                if ps is not None:
                    ps.variantSelections[self.variants["set"]] = self.variant
                    lay.Save()
        return {"object": self.id, "t": round(s["t"], 6), "usda": a, "usda_yup": b, "animated_attributes": len(tracks),
                **({"variant": self.variant} if self.variants else {})}

    # ---- ports
    def links_in(self, name):
        if self.group is None:
            return []
        return [l for l in self.group.links if l.dst is self and l.dport["name"] == name]

    def port_views(self):
        if not self.ports or (self.group is None and not self.peer_in):
            return {}
        out = {}
        for n, p in sorted(self.ports.items()):
            if p["direction"] == "in":
                if self.links_in(n) or n in self.peer_in:
                    out[n] = in_view(self, p, self.links_in(n), self.peer_in.get(n))
            elif self.group is not None:
                ls = [l for l in self.group.links if l.src is self and l.sport["name"] == n]
                if ls:
                    pl = out_payload(self, p)
                    out[n] = {"port": n, "kind": p["kind"], "direction": "out", "active": pl["active"],
                              "to": [l.describe()["to"] for l in ls], "fields": pl["fields"]}
        return out

    def driven_controls(self):
        out = {}
        for l in (self.group.links if self.group else []):
            if l.dst is self:
                for c in (l.dport.get("drive") or {}):
                    out[c] = l.describe()["from"]
        return out

    def ports_info(self):
        return {"object": self.id, "fps": self.B["fps"], "substeps": self.B["substeps"],
                "ports": [{k: v for k, v in p.items()} for _, p in sorted(self.ports.items())],
                "links": [l.describe() for l in (self.group.links if self.group else [])]}

    def declare_port(self, port):
        if not isinstance(port, dict):
            raise ToolInputError("port must be an object")
        check_port(port, self.B)
        if self.group and any(port["name"] in (l.sport["name"], l.dport["name"]) for l in self.group.links
                              if self in (l.src, l.dst)):
            raise ToolInputError(f"port {port['name']} is connected: disconnect it first")
        self.ports[port["name"]] = dict(port, source="declared in this session")
        return {"object": self.id, "declared": port["name"], "ports": sorted(self.ports)}

    def port_step(self, inputs, frames, payloads=None):
        """For a peer server: set this twin's port channel, run `frames`, return the out-port states and payloads."""
        for pn, pl in (payloads or {}).items():
            if pn in self.ports and self.ports[pn]["direction"] == "in" and isinstance(pl, dict):
                self.peer_in[pn] = pl
        for k, v in inputs.items():
            pn = k.split(".", 1)[0]
            if pn not in self.ports or self.ports[pn]["direction"] != "in" or not isinstance(v, (int, float)):
                raise ToolInputError(f"input {k!r}: not '<in port>.<field>' = number of {self.id}")
        self.runner.ports.update({k: float(v) for k, v in inputs.items()})
        with self.lock:
            self._prune(self.snap["t"])
            self._run(int(frames))
        outs = {}
        pls = {}
        for n, p in self.ports.items():
            if p["direction"] == "out":
                for f, d in (p.get("fields") or {}).items():
                    outs[d["state"]] = self.snap["S"].get(d["state"], 0.0)
                if p.get("active"):
                    outs[p["active"]] = self.snap["S"].get(p["active"], 0.0)
                pls[n] = out_payload(self, p)
        return {"object": self.id, "t": round(self.snap["t"], 9), "out_states": outs, "payloads": pls}

    # ---- the per-object tools
    def call(self, name, args):
        t = self.tools.get(name)
        if t is None:
            raise ToolInputError(f"unknown tool '{name}'")
        validate(args, t["inputSchema"])
        meta = t.get("_meta") or {}
        settle = float(args.get("settle", SETTLE))
        if meta.get("twin/control"):
            return self.operate(meta["twin/control"], meta["twin/verb"], args, settle)
        if meta.get("twin/compat"):
            return self.compat_action(meta["twin/compat"], args)
        if name == "advance":
            return self.advance(args["seconds"])
        if name == "run_script":
            return self.apply(args["script"], float(args.get("settle", 1.0)), args.get("duration"), "run_script")
        if name == "type_keys":
            keys = args["keys"].strip()
            if not keys:
                raise ToolInputError("keys is empty")
            return self.apply(self.type_script(keys), settle, what="type_keys")
        if name == "get_state":
            return self.get_state(args.get("names"), args.get("effects", True))
        if name == "ask":
            return self.ask(args["question"], bool(args.get("apply", False)))
        if name == "reset":
            return self.reset()
        if name == "describe":
            return self.describe(args.get("lang", "both"))
        if name == "list_controls":
            return self.list_controls()
        if name == "render_state":
            return self.render_state(args.get("dir"))
        if name == "sound_frame":
            return self.sound_frame(args)
        if name == "list_variants":
            return self.list_variants()
        if name == "set_variant":
            return self.set_variant(args["name"])
        if name == "press":
            return self.emu_press(args["button"], args.get("frames", 5))
        if name == "step_frames":
            return self.emu_step_frames(args["frames"])
        if name == "screenshot":
            return self.emu_screenshot(args.get("path"), args.get("scale", 1))
        if name == "save_state":
            return self.emu_save(args.get("name", "quick"))
        if name == "load_state":
            return self.emu_load(args.get("name", "quick"))
        if name == "insert_cartridge":
            raise ToolInputError("insert_cartridge links two twins: use the multiplexer (tools/twin_mcp.py --all "
                                 "package/), or twin_connect with `peer` and the cartridge's own `insert` control")
        raise ToolInputError(f"unknown tool '{name}'")

    def operate(self, cid, verb, args, settle=SETTLE):
        c = self.cid.get(cid)
        if c is None:
            raise ToolInputError(f"no control '{cid}' in {self.id}")
        if cid in self.driven_controls():
            raise ToolInputError(f"'{cid}' is driven by a port link ({self.driven_controls()[cid]}); disconnect it first")
        lo, hi = c["range"]
        if verb == "press":
            hs = float(args.get("hold_seconds", tr.PRESS))
            line = f"press {cid} {hs!r}"
        elif verb == "toggle":
            if "on" in args:
                line = f"set {cid} {repr(float(hi if args['on'] else lo))}"
            else:
                line = f"toggle {cid}"
        elif verb == "set":
            v = float(args["value"])
            if not (min(lo, hi) - 1e-6 * max(1.0, abs(lo)) <= v <= max(lo, hi) + 1e-6 * max(1.0, abs(hi))):
                raise ToolInputError(f"value {v:g} for '{cid}' is outside its range {min(lo, hi):g}..{max(lo, hi):g}")
            v = min(max(v, min(lo, hi)), max(lo, hi))
            line = f"set {cid} {v!r}" + (f" over {float(args['over'])!r}" if "over" in args else "")
        elif verb == "release":
            line = f"release {cid}"
        else:
            raise ToolInputError(f"unknown action '{verb}' (press, set, toggle, release)")
        return self.apply(line, settle, what=f"{verb} {cid}")

    # ---- resources
    def resources(self):
        return [{k: v for k, v in r.items()} for r in self.manifest["resources"]]

    def read_resource(self, uri):
        pre = f"twin://{self.id}/"
        if not uri.startswith(pre):
            return None
        k = uri[len(pre):]
        d = self.doc
        if k == "doc/summary":
            txt = (f"{d.get('twin:doc:summary:en') or ''}\n\n[es] {d.get('twin:doc:summary:es') or ''}").strip()
            return "text/plain", txt
        if k.startswith("doc/") and k[4:] in DOC_KEYS:
            v = d.get(f"twin:doc:{k[4:]}")
            if v is None:
                return None
            return ("application/json", json.dumps(v, ensure_ascii=False, indent=1)) if k == "doc/sources" else \
                ("text/plain", str(v))
        if k == "examples":
            return "application/json", json.dumps(d.get("twin:examples") or [], ensure_ascii=False, indent=1)
        if k == "usd":
            return "text/plain", self.usd
        if k == "manifest":
            return "application/json", json.dumps(self.manifest, ensure_ascii=False, indent=1)
        return None

    def prompt(self, goal=""):
        d = self.doc
        ex = "\n".join(f"- {e.get('question_en')} -> run_script: {e.get('script')}" for e in (d.get("twin:examples") or []))
        txt = (f"You are operating the digital twin '{self.id}' through its MCP tools.\n\n"
               f"{d.get('twin:doc:summary:en') or ''}\n\nHow to operate it:\n{d.get('twin:doc:howto') or ''}\n\n"
               f"Prelude (usually first): {d.get('twin:doc:prelude') or '(none)'}\n\nVerified examples:\n{ex or '(none)'}\n\n"
               "Answer only from the tools' results; what twin://" + self.id + "/doc/limits lists is not modelled.")
        if goal:
            txt += f"\n\nGoal: {goal}"
        return {"description": f"operate {self.id}", "messages": [{"role": "user", "content": {"type": "text", "text": txt}}]}

    def close(self):
        self.runner.close()


# ------------------------------------------------------------------ the MCP server (stdio, JSON-RPC 2.0, one message per line)
class Server:
    def __init__(self, out, single=None, package_root=None, runtime="python", node="node", max_seconds=0,
                 physics="auto"):
        self.out = out
        self.physics = physics
        self.runtime, self.node, self.max_seconds = runtime, node, max_seconds
        self.single_usd = single
        self.package_root = package_root
        self.sessions = {}
        self.selected = None
        self.load_error = None
        self.loaded = threading.Event()
        self.protocol = PROTOCOLS[0]
        if single:
            self.name = f"twin-{package_id(single)}"
            threading.Thread(target=self._load_single, daemon=True).start()
        else:
            self.name = "twin-all"
            self.loaded.set()

    # ---- objects
    def _load_single(self):
        try:
            s = TwinSession(self.single_usd, self.runtime, self.node, self.max_seconds, self.physics)
            self.sessions[s.id] = s
            self.selected = s.id
        except Exception as e:  # noqa: BLE001
            self.load_error = f"{type(e).__name__}: {e}"
            log(self.load_error)
        self.loaded.set()

    def single(self):
        self.loaded.wait()
        if self.load_error:
            raise RpcError(-32603, f"cannot load {self.single_usd}: {self.load_error}")
        return self.sessions[self.selected]

    def candidates(self):
        out = {}
        for d in sorted(glob.glob(os.path.join(self.package_root, "*", ""))):
            pid = os.path.basename(os.path.dirname(d))
            usd = os.path.join(d, f"{pid}.usda")
            if os.path.exists(usd):
                out[pid] = usd
        return out

    def session(self, pid=None):
        if self.single_usd:
            s = self.single()
            if pid not in (None, s.id):
                raise ToolInputError(f"this server serves only '{s.id}'")
            return s
        pid = pid or self.selected
        if not pid:
            raise ToolInputError("no object selected: call select_object(id) or pass `object` (list_objects lists them)")
        if pid not in self.sessions:
            usd = self.candidates().get(pid)
            if not usd:
                raise ToolInputError(f"no package '{pid}' (list_objects lists them)")
            try:
                self.sessions[pid] = TwinSession(usd, self.runtime, self.node, self.max_seconds, self.physics)
            except tr.TwinError as e:
                raise ToolInputError(f"{pid} is not an operable twin: {e}")
        return self.sessions[pid]

    # ---- tool lists
    def tool_list(self):
        if self.single_usd:
            return [{k: v for k, v in t.items()} for t in self.single().manifest["tools"]]
        obj = {"object": {"type": "string", "description": "package id (default: the selected object)"}}
        tools = [
            {"name": "list_objects", "description": "Every digital twin package this server can open (id, size, "
                                                     "whether its MCP manifest is embedded, loaded or not).",
             "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
            {"name": "select_object", "description": "Open a twin (its live session starts at t = 0) and make it the "
                                                      "default `object` of the other tools. Returns its description "
                                                      "and controls.",
             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"],
                             "additionalProperties": False}},
            {"name": "operate", "description": "Operate one control of the object: press (buttons), set (to `value`, "
                                               "optionally `over` seconds), toggle (optionally `on`), release. The "
                                               "control is its id or printed label; list_controls gives each one's "
                                               "kind and range.",
             "inputSchema": {"type": "object", "properties": {
                 **obj, "control": {"type": "string"},
                 "action": {"type": "string", "enum": ["press", "set", "toggle", "release"]},
                 "value": {"type": "number"}, "over": {"type": "number", "minimum": 0.001, "maximum": MAX_SECONDS},
                 "on": {"type": "boolean"}, "hold_seconds": {"type": "number", "minimum": 0.01, "maximum": 600},
                 "settle": SETTLE_SCHEMA}, "required": ["control", "action"], "additionalProperties": False}},
        ]
        tools += fixed_tools(None, {}, multi=True)
        tools += port_tools(multi=True)
        tools += compat_tools(multi=True)
        tools.append(sound_tool(multi=True))
        tools += emu_tools(multi=True)
        tools += variant_tools(multi=True)
        return tools

    # ---- ports: links between twins
    PORT_TOOLS = ("twin_ports", "twin_connect", "twin_disconnect", "twin_links", "twin_declare_port", "port_step")

    def _end(self, ref, peer=None):
        """'<id>.<port>' -> (member, port). A member is a local TwinSession or a PeerTwin (another server)."""
        if not isinstance(ref, str) or "." not in ref:
            raise ToolInputError(f"{ref!r}: expected '<object id>.<port name>'")
        pid, pn = ref.rsplit(".", 1)
        if peer is not None and pid == peer.id:
            m = peer
        else:
            local_ids = [self.selected] if self.single_usd else None
            if self.single_usd and pid not in local_ids:
                if peer is None:
                    raise ToolInputError(f"{pid} is not served here: give `peer` (its .usda path, socket:<path> or id)")
                raise ToolInputError(f"{pid} is neither this twin nor the peer ({peer.id})")
            m = self.session(pid)
        if pn not in m.ports:
            raise ToolInputError(f"{pid} has no port {pn!r} (ports: {', '.join(sorted(m.ports)) or 'none'})")
        return m, m.ports[pn]

    def all_links(self):
        seen, out = set(), []
        for m in list(self.sessions.values()):
            for l in (m.group.links if m.group else []):
                if id(l) not in seen:
                    seen.add(id(l))
                    out.append(l)
        return out

    def regroup(self, links):
        """Connected components of the links -> one Group each (shared clock)."""
        for m in list(self.sessions.values()):
            m.group = None
        comp = {}
        for l in links:
            for m in (l.src, l.dst):
                comp.setdefault(m.id, {m.id})
            a, b = comp[l.src.id], comp[l.dst.id]
            if a is not b:
                a |= b
                for k in b:
                    comp[k] = a
        for l in links:                                   # utility passthrough: the link into the source's in-port
            pt = l.sport.get("passthrough")
            l.up = next((x for x in links if pt and x.dst is l.src and x.dport["name"] == pt), None)
        groups = {}
        for l in links:
            g = groups.setdefault(id(comp[l.src.id]), Group())
            g.links.append(l)
            g.members[l.src.id], g.members[l.dst.id] = l.src, l.dst
        for g in groups.values():
            for m in g.members.values():
                if isinstance(m, TwinSession):
                    m.group = g

    def port_tool(self, name, args):
        if name == "twin_links":
            return {"links": [dict(l.describe(), view=in_view(l.dst, l.dport, [l])) if isinstance(l.dst, TwinSession)
                              else l.describe() for l in self.all_links()]}
        if name == "twin_ports":
            return self.session(args.get("object")).ports_info()
        if name == "twin_declare_port":
            return self.session(args.get("object")).declare_port(args["port"])
        if name == "port_step":
            return self.single().port_step(args["inputs"], args["frames"], args.get("payloads"))
        if name == "twin_connect":
            peer = PeerTwin(args["peer"], self.node, self.runtime) if args.get("peer") else None
            try:
                (src, sp), (dst, dp) = self._end(args["from"], peer), self._end(args["to"], peer)
            except Exception:
                if peer:
                    peer.close()
                raise
            if sp["direction"] != "out" or dp["direction"] != "in":
                raise ToolInputError(f"connect an out-port to an in-port: {args['from']} is {sp['direction']}, "
                                     f"{args['to']} is {dp['direction']}")
            if sp["kind"] != dp["kind"]:
                raise ToolInputError(f"kinds differ: {args['from']} is {sp['kind']}, {args['to']} is {dp['kind']}")
            up = None
            if sp.get("passthrough"):
                up = next((x for x in self.all_links() if x.dst is src and x.dport["name"] == sp["passthrough"]), None)
            o_sp = up.origin().sport if up is not None else None
            ok, why = pstd.mates(sp, dp, sfields=(o_sp.get("fields") or {}) if o_sp else None)
            if not ok:
                raise ToolInputError(f"{args['from']} cannot feed {args['to']}: {'; '.join(why)}. Put a utility twin "
                                     f"between them (e.g. {pstd.utility_hint(sp, dp)}: docs/SPEC.md 8.3)")
            if src is dst:
                raise ToolInputError("a twin cannot be linked to itself")
            loc = [m for m in (src, dst) if isinstance(m, TwinSession)]
            rates = {round(m.B["fps"] * m.B["substeps"], 6) for m in loc}
            if peer is not None:
                info = peer.c.call("twin_ports", {})
                rates.add(round(info["fps"] * info["substeps"], 6))
            if len(rates) > 1:
                raise ToolInputError(f"the twins step at different rates ({sorted(rates)} steps/s): cannot share a clock")
            links = self.all_links()
            if any(l.dst.id == dst.id and l.dport["name"] == dp["name"] for l in links):
                raise ToolInputError(f"{args['to']} is already connected: twin_disconnect it first")
            l = Link(src, sp, dst, dp)
            self.regroup(links + [l])
            return {"connected": l.describe(), "rate_hz": sorted(rates)[0],
                    "view": in_view(dst, dp, [l]) if isinstance(dst, TwinSession) else None}
        if name == "twin_disconnect":
            to = args["to"]
            links = self.all_links()
            gone = [l for l in links if f"{l.dst.id}.{l.dport['name']}" == to or to in (l.src.id, l.dst.id)]
            if not gone:
                raise ToolInputError(f"no link into {to!r}")
            for l in gone:
                if isinstance(l.dst, TwinSession):
                    pre = l.dport["name"] + "."
                    l.dst.runner.ports = {k: v for k, v in l.dst.runner.ports.items() if not k.startswith(pre)}
                for m in (l.src, l.dst):
                    if isinstance(m, PeerTwin) and not any(m in (x.src, x.dst) for x in links if x not in gone):
                        m.close()
            self.regroup([l for l in links if l not in gone])
            return {"disconnected": [l.describe() for l in gone]}
        raise ToolInputError(f"unknown tool '{name}'")

    def insert_cartridge(self, console, args):
        """Link a cartridge twin's ROM out-port to the console's cartridge in-port and push it in (or pull it out)."""
        if not console.emulator:
            raise ToolInputError(f"{console.id} declares no emulated SoC (twin:emulator)")
        port = ((console.emulator.get("sync") or {}).get("rom") or {}).get("port")
        if not port or port not in console.ports:
            raise ToolInputError(f"{console.id}: the emulator names no cartridge in-port")
        into = [l for l in self.all_links() if l.dst is console and l.dport["name"] == port]
        if args.get("eject"):
            if not into:
                raise ToolInputError(f"no cartridge in {console.id}.{port}")
            cart = into[0].src
            cid = next((c["id"] for c in cart.B["controls"] if c["id"] == "insert"), None)
            if cid:
                cart.apply(f"set {cid} 0 over 0.4", settle=0.2, what="eject")
            self.port_tool("twin_disconnect", {"to": f"{console.id}.{port}"})
            return {"ejected": cart.id, "from": f"{console.id}.{port}", "console": console.get_state(
                ["cart_in", "cart_depth", "phase", "emu_run"], effects=False)}
        if not args.get("cartridge"):
            raise ToolInputError("give `cartridge` (a cartridge package id) or eject=true")
        if into:
            raise ToolInputError(f"{console.id}.{port} already holds {into[0].src.id}: eject it first")
        cart = self.session(args["cartridge"])
        outs = [p for p in cart.ports.values() if p["direction"] == "out" and p.get("rom")]
        if not outs:
            raise ToolInputError(f"{cart.id} has no ROM out-port (a port with a `rom` payload)")
        con = self.port_tool("twin_connect", {"from": f"{cart.id}.{outs[0]['name']}", "to": f"{console.id}.{port}"})
        r = None
        if any(c["id"] == "insert" for c in cart.B["controls"]):
            r = cart.apply("set insert 1 over 0.4", settle=0.3, what="insert")
        return {"inserted": cart.id, "connected": con["connected"], "cartridge": r and r.get("changed"),
                "console": console.get_state(["cart_in", "cart_depth", "phase", "emu_run"], effects=False)}

    def port_objects(self):
        """{id: ports} of the objects that declare ports: loaded twins, plus fab/objects/*/twin_ports.json."""
        out = {pid: m.ports for pid, m in self.sessions.items() if m.ports}
        cands = self.candidates()
        for f in glob.glob(os.path.join(ROOT, "fab", "objects", "*", "twin_ports.json")):
            pid = os.path.basename(os.path.dirname(f))
            if pid in cands and pid not in out:
                out[pid] = {p["name"]: p for p in json.load(open(f)).get("ports", [])}
        return out

    def ask_connect(self, q):
        """'conecta la Spectrum a la tele JVC y escribe PRINT 2+2': connect the two named objects through their
        compatible ports, then ask the rest of the question to the object it is about (applied to the live session)."""
        import twin_ask as ta
        nq = _norm(q)
        objs = self.port_objects()
        hits = []
        for pid, ports in objs.items():
            names = {pid.replace("_", " ")} | {w for w in pid.split("_") if len(w) >= 3 and not w.isdigit()}
            kinds = {(p["direction"], p["kind"]) for p in ports.values()}
            if ("in", "rf_video") in kinds or ("in", "composite") in kinds:
                names |= {"tele", "tv", "televisor", "television", "televisión", "tele jvc"}
            if ("in", "audio") in kinds:
                names |= {"auriculares", "cascos", "headphones"}
            for n in names:
                for m in re.finditer(r"(?<![a-z0-9])" + re.escape(_norm(n)) + r"(?![a-z0-9])", nq):
                    hits.append((m.start(), m.end(), pid))
        order = []
        for a, b, pid in sorted(hits):
            if pid not in [x[0] for x in order]:
                order.append((pid, b))
        if len(order) < 2:
            raise ToolInputError("name two objects that declare ports (e.g. 'conecta la Spectrum a la tele JVC'); "
                                 f"objects with ports: {', '.join(sorted(objs))}")
        (a, _), (b, _) = order[0], order[1]
        b_end = max(e for _, e, pid in hits if pid in (a, b))
        pair, near = None, None
        for src, dst in ((a, b), (b, a)):
            for sp in objs[src].values():
                for dp in objs[dst].values():
                    if sp["direction"] == "out" and dp["direction"] == "in" and sp["kind"] == dp["kind"]:
                        if pstd.mates(sp, dp)[0]:
                            pair = pair or (f"{src}.{sp['name']}", f"{dst}.{dp['name']}", src, dst)
                        else:
                            near = near or (f"{src}.{sp['name']}", f"{dst}.{dp['name']}", pstd.utility_hint(sp, dp))
        if not pair:
            hint = f"; {near[0]} -> {near[1]} needs a utility twin such as {near[2]}" if near else ""
            raise ToolInputError(f"{a} and {b} have no ports that mate (docs/SPEC.md 8.2){hint}")
        res = {"question": q}
        existing = [l for l in self.all_links() if f"{l.dst.id}.{l.dport['name']}" == pair[1]]
        if existing:
            res["connected"] = existing[0].describe()
        else:
            res["connected"] = self.port_tool("twin_connect", {"from": pair[0], "to": pair[1]})["connected"]
        rest = q[len(q) - len(nq) + b_end:] if len(q) == len(nq) else q[b_end:]
        rest = re.sub(r"^\W*(?:y|and|e|then|luego)\b", "", rest.strip(), flags=re.I).strip(" ,.;")
        target = pair[2]
        res["rest"] = rest
        if rest:
            sess = self.session(target)
            r = sess.ask(rest, apply=True)
            res["ask"] = {k: r[k] for k in ("answer", "script", "mode") if k in r}
            if "result" in r:
                res["applied"] = {k: r["result"][k] for k in ("t", "readout", "ports", "linked") if k in r["result"]}
        dst = self.session(pair[3])
        res["view"] = in_view(dst, dst.ports[pair[1].split(".")[1]], self.links_into(pair[1]))
        lang = ta.lang_of(q)
        v = res["view"]
        if v.get("receiving"):
            shows = " / ".join(v.get("shows") or []) or "the signal"
            ans = (f"{pair[3]} recibe {pair[0]}: muestra {shows}." if lang == "es" else
                   f"{pair[3]} receives {pair[0]}: it shows {shows}.")
        else:
            ans = (f"Conectado {pair[0]} → {pair[1]}, pero {pair[3]} no muestra nada: {v.get('why')}." if lang == "es" else
                   f"Connected {pair[0]} → {pair[1]}, but {pair[3]} shows nothing: {v.get('why')}.")
        res["answer"] = ans + ("\n" + res["ask"]["answer"] if res.get("ask") else "")
        return res

    def links_into(self, ref):
        return [l for l in self.all_links() if f"{l.dst.id}.{l.dport['name']}" == ref]

    def call_tool(self, name, args):
        if name in self.PORT_TOOLS:
            tdef = {t["name"]: t for t in self.tool_list()}.get(name)
            if tdef is None:
                raise ToolInputError(f"unknown tool '{name}' (this twin declares no ports)")
            validate(args, tdef["inputSchema"])
            with GLOBAL_LOCK:
                return self.port_tool(name, args)
        if self.single_usd:
            s = self.single()
            if name not in s.tools and name in COMPAT_ACTIONS:
                return s.compat_action(name, args)           # an undeclared generic action: the clear refusal
            if name not in s.tools:
                raise ToolInputError(f"unknown tool '{name}'")
            return s.call(name, args)
        if name == "list_objects":
            return {"objects": [{"id": pid, "size_mb": round(os.path.getsize(u) / 1e6, 1),
                                 **({"version": self.sessions[pid].version["version"]} if pid in self.sessions
                                    else _sidecar_version(pid)),
                                 "manifest": os.path.exists(os.path.join(os.path.dirname(u), "mcp.json")),
                                 "loaded": pid in self.sessions} for pid, u in self.candidates().items()],
                    "selected": self.selected}
        if name == "select_object":
            validate(args, {"properties": {"id": {"type": "string"}}, "required": ["id"], "additionalProperties": False})
            s = self.session(args["id"])
            self.selected = s.id
            return {"selected": s.id, "describe": s.describe("en"), "controls": s.list_controls()["controls"]}
        tdef = {t["name"]: t for t in self.tool_list()}.get(name)
        if tdef is None:
            raise ToolInputError(f"unknown tool '{name}'")
        validate(args, tdef["inputSchema"])
        if name == "ask" and CONNECT_RX.search(_norm(args["question"])):
            return self.ask_connect(args["question"])
        args = dict(args)
        s = self.session(args.pop("object", None))
        if name == "operate":
            try:
                c = tr.find_control(s.B, args["control"])
            except tr.TwinError as e:
                raise ToolInputError(str(e))
            act = args["action"]
            if act == "set":
                if "value" not in args:
                    raise ToolInputError("action 'set' needs `value`")
                sub = {k: args[k] for k in ("value", "over", "settle") if k in args}
            elif act == "toggle":
                sub = {k: args[k] for k in ("on", "settle") if k in args}
            else:
                sub = {k: args[k] for k in ("hold_seconds", "settle") if k in args}
            if act == "press" and c["kind"] != "button" and "hold_seconds" not in args:
                sub["hold_seconds"] = tr.PRESS
            return s.operate(c["id"], act, sub, float(args.get("settle", SETTLE)))
        if name in COMPAT_ACTIONS:
            return s.compat_action(name, args)
        if name == "sound_frame":
            return s.sound_frame(args)
        if name == "insert_cartridge":
            return self.insert_cartridge(s, args)
        if name in EMU_TOOLS and not s.emulator:
            raise ToolInputError(f"{s.id} declares no emulated SoC (twin:emulator)")
        if name == "list_variants":
            return s.list_variants()
        if name == "set_variant":
            return s.set_variant(args["name"])
        if name not in s.tools and name in ("ask", "type_keys"):
            raise ToolInputError(f"{s.id} has no '{name}' tool")
        return s.call(name, args)

    # ---- JSON-RPC
    def send(self, msg):
        self.out.write((json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        self.out.flush()

    def handle(self, msg):
        with GLOBAL_LOCK:                                     # stdio and peer sockets share the twins
            return self._handle(msg)

    def _handle(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
                return None                                   # a response to us: we send no requests
            return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                    "error": {"code": -32600, "message": "invalid request"}}
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        is_note = "id" not in msg
        try:
            result = self.dispatch(method, params)
        except RpcError as e:
            if is_note:
                return None
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": e.message,
                                                         **({"data": e.data} if e.data is not None else {})}}
        except Exception as e:  # noqa: BLE001
            log(traceback.format_exc())
            if is_note:
                return None
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}
        if is_note:
            return None
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def dispatch(self, method, params):
        if method == "initialize":
            want = str(params.get("protocolVersion") or "")
            self.protocol = want if want in PROTOCOLS else PROTOCOLS[0]
            instr = None
            if self.single_usd:
                self.loaded.wait(timeout=10)
                if self.loaded.is_set() and not self.load_error:
                    instr = self.sessions[self.selected].manifest.get("instructions")
            else:
                instr = ("Digital twins of the flexo packages. list_objects, then select_object(id); operate controls "
                         "with operate, run time with advance, read with get_state, ask questions with ask. Each "
                         "object keeps its own live session.")
            r = {"protocolVersion": self.protocol,
                 "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False},
                                  "prompts": {"listChanged": False}, "logging": {}},
                 "serverInfo": {"name": self.name, "version": SERVER_VERSION,
                                **({"title": f"Digital twin {package_id(self.single_usd)}"} if self.single_usd else
                                   {"title": "Digital twins (all packages)"})}}
            if instr:
                r["instructions"] = instr
            return r
        if method in ("notifications/initialized", "initialized", "notifications/cancelled",
                      "notifications/roots/list_changed"):
            return None
        if method == "ping":
            return {}
        if method == "logging/setLevel":
            return {}
        if method == "tools/list":
            return {"tools": self.tool_list()}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(name, str):
                raise RpcError(-32602, "tools/call needs a tool name")
            try:
                res = self.call_tool(name, args)
            except ToolInputError as e:
                raise RpcError(-32602, f"invalid arguments for {name}: {e}")
            except tr.TwinError as e:
                return {"content": [{"type": "text", "text": f"twin error: {e}"}], "isError": True}
            res = clean(res)
            return {"content": [{"type": "text", "text": human(name, res)},
                                {"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "structuredContent": res, "isError": False}
        if method == "resources/list":
            if self.single_usd:
                return {"resources": self.single().resources()}
            res = []
            for pid in self.candidates():
                for k in DOC_KEYS:
                    res.append({"uri": f"twin://{pid}/doc/{k}", "name": f"{pid} {k}",
                                "mimeType": "application/json" if k == "sources" else "text/plain"})
                res += [{"uri": f"twin://{pid}/examples", "name": f"{pid} examples", "mimeType": "application/json"},
                        {"uri": f"twin://{pid}/usd", "name": f"{pid} usd", "mimeType": "text/plain"}]
            return {"resources": res}
        if method == "resources/templates/list":
            if self.single_usd:
                return {"resourceTemplates": []}
            return {"resourceTemplates": [{"uriTemplate": "twin://{id}/doc/{section}", "name": "twin documentation",
                                           "description": "section: " + ", ".join(DOC_KEYS)},
                                          {"uriTemplate": "twin://{id}/examples", "name": "twin examples"}]}
        if method == "resources/read":
            uri = str(params.get("uri", ""))
            m = re.match(r"twin://([^/]+)/", uri)
            if not m:
                raise RpcError(-32002, f"resource not found: {uri}")
            try:
                s = self.session(m.group(1))
            except ToolInputError:
                raise RpcError(-32002, f"resource not found: {uri}")
            r = s.read_resource(uri)
            if r is None:
                raise RpcError(-32002, f"resource not found: {uri}")
            return {"contents": [{"uri": uri, "mimeType": r[0], "text": r[1]}]}
        if method == "prompts/list":
            if self.single_usd:
                return {"prompts": self.single().manifest.get("prompts", [])}
            return {"prompts": [{"name": "operate", "description": "Context to operate one twin",
                                 "arguments": [{"name": "object", "required": True}, {"name": "goal", "required": False}]}]}
        if method == "prompts/get":
            a = params.get("arguments") or {}
            if params.get("name") != "operate":
                raise RpcError(-32602, f"unknown prompt {params.get('name')!r}")
            try:
                s = self.session(a.get("object")) if not self.single_usd else self.single()
            except ToolInputError as e:
                raise RpcError(-32602, str(e))
            return s.prompt(str(a.get("goal", "")))
        raise RpcError(-32601, f"method not found: {method}")

    def listen(self):
        """Also serve this twin on a Unix socket, so another twin's server (launched separately) can link to it
        (twin_connect peer=<this id>). Same JSON-RPC lines as stdio."""
        import socket
        self.loaded.wait()
        if self.load_error:
            return
        path = socket_path(self.selected)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            try:
                c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                c.connect(path)
                c.close()
                log(f"{path} is served by another process: not listening")
                return
            except OSError:
                os.unlink(path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(4)
        self.sock_path = path
        log(f"listening for peer twins on {path}")

        def conn(c):
            r, w = c.makefile("rb"), c.makefile("wb")
            for raw in iter(r.readline, b""):
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                out = self.handle(msg) if isinstance(msg, dict) else None
                if out is not None:
                    w.write((json.dumps(out, ensure_ascii=False) + "\n").encode())
                    w.flush()
            c.close()

        while True:
            c, _ = srv.accept()
            threading.Thread(target=conn, args=(c,), daemon=True).start()

    def serve(self, inp):
        for raw in iter(inp.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            if isinstance(msg, list):                          # JSON-RPC batch (protocol 2025-03-26)
                out = [r for r in (self.handle(m) for m in msg) if r is not None]
                if out:
                    self.send(out)
                continue
            r = self.handle(msg)
            if r is not None:
                self.send(r)
        for s in self.sessions.values():
            s.close()
        for l in self.all_links():
            for m in (l.src, l.dst):
                if isinstance(m, PeerTwin):
                    m.close()
        if getattr(self, "sock_path", None) and os.path.exists(self.sock_path):
            os.unlink(self.sock_path)


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


CONNECT_RX = re.compile(r"(?<![a-z])(conect|enchuf|enlaz|connect|plug|link|hook up)")


def _norm(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s).lower())
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def human(name, r):
    """One readable line in front of the JSON."""
    if not isinstance(r, dict):
        return str(r)
    if "answer" in r:
        return str(r["answer"])
    parts = []
    if "t" in r:
        parts.append(f"t = {r['t']:g} s")
    ro = (r.get("readout") or {}).get("en") if isinstance(r.get("readout"), dict) else None
    if ro:
        parts.append(" ".join(ro))
    ch = r.get("changed")
    if isinstance(ch, dict):
        if ch:
            parts.append("changed: " + ", ".join(
                f"{k} {td.fmt(td.rnd(v['from'], 6)) if isinstance(v['from'], float) else v['from']} -> "
                f"{td.fmt(td.rnd(v['to'], 6)) if isinstance(v['to'], float) else v['to']}"
                f"{' ' + v['unit'] if v.get('unit') and v['unit'] not in ('-', 'bool') else ''}"
                for k, v in list(ch.items())[:8]) + (" ..." if len(ch) > 8 else ""))
        else:
            parts.append("no state changed")
    if "usda" in r:
        parts.append(f"written {r['usda']}")
    if not parts:
        return f"{name}: ok"
    return f"{r.get('object', '')}: " + "; ".join(parts)


# ------------------------------------------------------------------ writing the manifest into a package
def _sidecar_version(pid):
    """Cheap version for list_objects of a package not loaded yet: fab/objects/<id>/object.json (none if absent)."""
    try:
        with open(os.path.join(ROOT, "fab", "objects", pid, "object.json"), encoding="utf-8") as f:
            v = json.load(f).get("version")
        return {"version": v or "1.0.0"}
    except (OSError, ValueError):
        return {}


def write_manifest(pkg):
    from pxr import Sdf, Usd
    pkg = os.path.abspath(pkg.rstrip("/"))
    if pkg.endswith(".usda"):
        pkg = os.path.dirname(pkg)
    pid = os.path.basename(pkg)
    usd = os.path.join(pkg, f"{pid}.usda")
    stage, B = tr.read_twin(usd)
    doc = td.read_doc(stage)
    side = os.path.join(ROOT, "fab", "objects", pid, "twin_ports.json")
    fn0 = stage.GetDefaultPrim().GetChild("Function")
    if os.path.exists(side):                         # embed the hand-written ports as twin:port:<name>
        from pxr import Sdf as _Sdf
        new_ports = json.load(open(side)).get("ports", [])
        keep = {f"twin:port:{p['name']}" for p in new_ports}
        for a in list(fn0.GetAttributes()):          # a renamed port leaves no stale twin:port:<old> behind
            an = a.GetName()
            if an.startswith("twin:port:") and an.count(":") == 2 and an not in keep:
                fn0.RemoveProperty(an)
        for p in new_ports:
            check_port(p, B)
            fn0.CreateAttribute(f"twin:port:{p['name']}", _Sdf.ValueTypeNames.String).Set(
                json.dumps(p, ensure_ascii=False, separators=(",", ":")))
    ports = load_ports(stage, pid)
    import twin_compat as tcx
    compat = tcx.tc.embed(stage, stage.GetDefaultPrim().GetPath().pathString, pid)   # twin_compat.json -> twin:compat
    if compat is None:
        compat, _ = tcx.tc.read(stage, pid)
    if compat:
        tcx.check(compat, B)                         # names, controls and expressions resolve on this twin
    import twin_sound as tsx
    sound = tsx.ts.embed(stage, stage.GetDefaultPrim().GetPath().pathString, pid)    # twin_sound.json -> twin:sound
    if sound is None:
        sound, _ = tsx.ts.read(stage, pid)
    if sound:
        sound = tsx.ts.embedded(sound)
        tsx.check(sound, B, stage, expr_check)       # whitelist, state names, pos prims
    try:                                             # twin:version / twin:version_date / twin:content_sha256
        import twin_version as tvx                   # from fab/objects/<id>/object.json (1.0.0 when absent)
        version = tvx.embed_stage(stage, pid)
    except Exception as e:  # noqa: BLE001  -- never block a manifest on the version step
        log(f"{pid}: version not embedded: {type(e).__name__}: {e}")
        version = read_version(stage)
    variants = load_variants(stage)
    m = build_manifest(B, doc, pid, ports, compat, sound, version, load_emulator(stage), variants)
    PyRunner(B)                                      # the embedded Python loads and runs frame 0
    fn = stage.GetDefaultPrim().GetChild("Function")
    T = Sdf.ValueTypeNames
    fn.CreateAttribute("twin:mcp:api", T.Int).Set(MCP_API)
    fn.CreateAttribute("twin:mcp:manifest", T.String).Set(json.dumps(m, ensure_ascii=False, separators=(",", ":")))
    stage.GetRootLayer().Save()
    del stage
    ok = td.package_usdz(usd)
    cfg = {"mcpServers": {m["server"]: {"command": os.path.join(ROOT, "fab", ".venv", "bin", "python"),
                                        "args": [os.path.join(ROOT, "tools", "twin_mcp.py"), usd]}}}
    with open(os.path.join(pkg, "mcp.json"), "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    return {"id": pid, "version": version.get("version"), "tools": len(m["tools"]), "controls": len(B["controls"]),
            "resources": len(m["resources"]),
            "doc": bool(doc), "usdz": ok, **({"compat": len(compat["predicates"])} if compat else {}),
            **({"sound": len(sound["sources"])} if sound else {}),
            **({"variants": len(variants["variants"])} if variants else {})}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("target", nargs="*", help="package/<id>/<id>.usda (server), package dirs (--write-manifest)")
    ap.add_argument("--all", default="", metavar="PACKAGE_DIR", help="one server for every package under this dir")
    ap.add_argument("--runtime", default="python", choices=["python", "js"])
    ap.add_argument("--node", default="node")
    ap.add_argument("--max-seconds", type=float, default=0,
                    help="optional cap on the simulated seconds of one call (default 0: none)")
    ap.add_argument("--max-compute", type=float, default=MAX_COMPUTE,
                    help="wall-clock seconds one call may compute before it stops early (default %(default)g)")
    ap.add_argument("--write-manifest", action="store_true", help="embed twin:mcp:manifest, regenerate the usdz")
    ap.add_argument("--print-manifest", action="store_true")
    ap.add_argument("--no-listen", action="store_true", help="do not serve peers on the Unix socket")
    ap.add_argument("--physics", default="auto", choices=["auto", "dynamic", "kinematic"],
                    help="auto: dynamic (MuJoCo from the USD's physics) where the package's physics builds, else kinematic")
    a = ap.parse_args()
    globals()["MAX_COMPUTE"] = float(a.max_compute)
    if a.write_manifest:
        bad = 0
        for p in a.target:
            try:
                r = write_manifest(p)
                print(f"{r['id']:<22} manifest written (v{r.get('version')}): {r['tools']} tools ({r['controls']} controls), "
                      f"{r['resources']} resources, doc {'yes' if r['doc'] else 'NO'}, usdz {r['usdz']}"
                      + (f", compat {r['compat']} predicates" if r.get("compat") else "")
                      + (f", sound {r['sound']} sources" if r.get("sound") else "")
                      + (f", {r['variants']} colorway variants" if r.get("variants") else ""), flush=True)
                bad += not r["usdz"]
            except Exception as e:  # noqa: BLE001
                bad += 1
                print(f"{os.path.basename(p.rstrip('/')):<22} FAIL {type(e).__name__}: {e}", flush=True)
        return 1 if bad else 0
    if a.print_manifest:
        for p in a.target:
            s = TwinSession(p, "python")
            print(json.dumps(s.manifest, ensure_ascii=False, indent=1))
        return 0
    if not a.all and len(a.target) != 1:
        ap.error("give one twin .usda, or --all package/")
    # stdout carries only JSON-RPC: keep a private handle on it and send every stray print (C++ included) to stderr
    out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    srv = Server(out, single=None if a.all else a.target[0], package_root=os.path.abspath(a.all) if a.all else None,
                 runtime=a.runtime, node=a.node, max_seconds=a.max_seconds, physics=a.physics)
    if not a.all and not a.no_listen:
        threading.Thread(target=srv.listen, daemon=True).start()
    srv.serve(sys.stdin.buffer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
