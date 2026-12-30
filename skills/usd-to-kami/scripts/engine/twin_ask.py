#!/usr/bin/env python3
# Copyright (c) 2026 Lucab Ltd.
"""Ask a twin what it does: answers from the documentation embedded in its USD, and RUNS it when asked "what if".

    twin_ask.py TWIN.usda "¿qué pasa si pulso 7 × 8 =?"          -> La pantalla muestra 56.
    twin_ask.py TWIN.usda "how do I set the time?"                -> the how-to lines of the matching controls
    twin_ask.py TWIN.usda "what is it?" --json                    -> machine-readable answer
    twin_ask.py TWIN.usda --list-questions                        -> the embedded, verified examples
    twin_ask.py TWIN.usda "..." --runtime both                    -> run in Python and JS and compare

Offline and deterministic (no language model): everything comes from the USD -- twin:doc:* and twin:examples
(written by tools/twin_doc.py) and the executable twin:script:* (run with tools/twin_runtime.py).

How a question is answered:
 1. A question that is (almost) one of the embedded examples runs that example's script.
 2. Otherwise actions are read from the question: control ids, labels and twin:doc:aliases words; a press verb
    or a button -> press; on/off words -> set a toggle; a number after a continuous control -> set it to that
    value ('80%' = 80 % of its range, max/min/half); key runs like "7 × 8 =" on a keypad -> type; "wait / after
    / espero / después de N s|min" -> wait. twin:doc:prelude (e.g. press ON) goes first unless the question
    already operates its controls.
 3. With actions: the embedded function runs (Python; --runtime js|both) and the answer is the twin:doc:readout
    sentences filled with the final states, or else the states that changed most.
 4. Without actions: the matching section of the documentation (what it is, how to operate a control, a state,
    the laws, the limits, the examples).
"""
import argparse
import json
import os
import re
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import twin_runtime as tr  # noqa: E402
import twin_doc as td  # noqa: E402

ES_WORDS = set("qué que cómo como cuál cual cuánto cuanto pasa si pulso pulsar aprieto presiono pongo poner giro "
               "girar enciendo encender apago apagar es el la los las un una para por con del al se hace muestra "
               "marca dónde donde hora espero esperar después tecleo subo bajo abro cierro".split())
EN_WORDS = set("what how which is the a an if i press push set turn on off does do it of to for with show "
               "shows display after wait type open close switch happens when".split())
MOVE_W = ("pong", "muev", "gir", "sub", "baj", "abr", "tir", "empuj", "inclin", "desliz", "levant", "set", "move",
          "turn", "pull", "push", "raise", "lower", "open", "tilt", "slide", "lift", "rotate")
PRESS_W = ("puls", "presion", "aprie", "toco", "toca", "press", "push", "tap", "hit", "click")
ON_W = ("enciend", "encender", "enciende", "activ", "conect", "switch on", "turn on", "turn it on", "abre", "abro",
        "open", "enable", "on")
OFF_W = ("apag", "desactiv", "desconect", "switch off", "turn off", "cierr", "close", "disable", "off")
MAX_W = ("máximo", "maximo", "max", "tope", "full", "fondo", "all the way")
MIN_W = ("mínimo", "minimo", "min", "zero", "cero")
HALF_W = ("mitad", "medio", "half")
KEYCHARS = "0123456789+-−×x*÷/=.,%"
TOPICS = [
    ("limits", ("no modela", "limite", "límite", "limitacion", "limitación", "no simula", "not model", "limit",
                "missing", "falta", "no incluye", "what can't", "cannot", "no puede")),
    ("laws", ("ley", "leyes", "ecuacion", "ecuación", "formula", "fórmula", "por qué", "porque", "physics", "física",
              "law", "equation", "why", "model", "modelo", "funciona por dentro", "how does it work", "cómo funciona",
              "como funciona", "source", "fuente")),
    ("examples", ("ejemplo", "example", "preguntas", "questions", "qué puedo preguntar", "what can i ask")),
    ("states", ("estado", "estados", "state", "states", "variable", "mide", "measure", "magnitud", "unidad", "unit",
                "salida", "output")),
    ("howto", ("cómo", "como", "how", "usar", "use", "operate", "manejar", "control", "botón", "boton", "button",
               "tecla", "key", "mando", "ajust", "funcion", "función")),
    ("summary", ("qué es", "que es", "what is", "what's", "para qué", "para que", "what does", "describe", "qué hace",
                 "que hace", "summary", "resumen")),
]


def norm(s):
    s = unicodedata.normalize("NFKD", str(s).lower())
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def words(s):
    return re.findall(r"[a-z0-9_]+", norm(s))


def lang_of(q):
    if any(ch in q for ch in "¿¡ñáéíóú"):
        return "es"
    w = words(q)
    es = sum(x in {norm(e) for e in ES_WORDS} for x in w)
    en = sum(x in EN_WORDS for x in w)
    return "es" if es > en else "en"


def has_word(w, text):
    """A cue word in text: whole word for short ones ('on', 'off'), a stem ('apag', 'cierr') otherwise."""
    w = norm(w)
    tail = r"(?![a-z])" if len(w) <= 3 else ""
    return re.search(r"(?<![a-z])" + re.escape(w) + tail, text) is not None


def num(s):
    return float(s.replace(",", ".").replace("−", "-"))


# ------------------------------------------------------------------ the twin, read once
class Twin:
    def __init__(self, path):
        from pxr import Usd
        self.path = path
        self.stage, self.B = tr.read_twin(path)
        self.doc = td.read_doc(self.stage)
        self.examples = self.doc.get("twin:examples") or []
        self.aliases = self.doc.get("twin:doc:aliases") or {}
        self.digit_map = self.doc.get("twin:doc:digit_map") or None
        self.text_map = self.doc.get("twin:doc:text_map") or None
        self.readout = self.doc.get("twin:doc:readout") or []
        self.prelude = self.doc.get("twin:doc:prelude") or ""
        self.cid = {c["id"]: c for c in self.B["controls"]}
        self.sid = {s["id"]: s for s in self.B["states"]}
        del Usd

    def names(self, c):
        """Names a control can be called by in a question: (normalised phrase, strong?)."""
        out = [(norm(c["id"]), True), (norm(c["id"].replace("_", " ")), True)]
        if c["label"]:
            out.append((norm(c["label"]), len(c["label"]) > 1 and not c["label"].isdigit()))
        for w, i in self.aliases.items():
            if i == c["id"]:
                out.append((norm(w), "alias"))
        return [(n, s) for n, s in out if n.strip()]


# ------------------------------------------------------------------ question -> actions
def numbers(s):
    return sorted(re.findall(r"\d+(?:[.,]\d+)?", str(s)))


def match_example(T, q):
    qw = set(words(q))
    qn = numbers(q)
    best, bs = None, 0.0
    for ex in T.examples:
        for k in ("question_es", "question_en"):
            if numbers(ex.get(k, "")) != qn:
                continue
            ew = set(words(ex.get(k, "")))
            if not ew or not qw:
                continue
            s = len(qw & ew) / len(qw | ew)
            if norm(ex.get(k, "")).strip(" ?¿!.") == norm(q).strip(" ?¿!.") or s > bs:
                best, bs = ex, (1.0 if norm(ex.get(k, "")).strip(" ?¿!.") == norm(q).strip(" ?¿!.") else s)
    return (best, bs) if bs >= 0.75 else (None, bs)


WORD_OPS = [(r"dividido (?:entre|por)|divided by|entre|over", "÷"), (r"multiplicado por|times|por|veces", "×"),
            (r"m[aá]s|plus", "+"), (r"menos|minus", "−"), (r"elevado a", "^")]


def word_ops(q):
    """'5 entre 0' -> '5 ÷ 0', '3 más 4' -> '3 + 4' (only between numbers)."""
    for pat, op in WORD_OPS:
        q = re.sub(r"(\d)\s+(?:" + pat + r")\s+(?=\d)", lambda m: m.group(1) + f" {op} ", q, flags=re.I)
    return re.sub(r"(\d)\s+(?:es igual|igual a|igual|equals)\b", lambda m: m.group(1) + " =", q, flags=re.I)


def key_runs(T, q, used=()):
    """Runs like '7 × 8 =' whose every character is a key of this twin -> [(start, end, keys)]."""
    out = []
    for m in re.finditer(r"[0-9=+\-−×*÷/%.,^](?:[\s0-9=+\-−×x*÷/%.,^]*[0-9=+\-−×*÷/%.,^])?", q):
        s = m.group(0)
        if any(a <= m.start() < b for a, b in used):
            continue
        keys = s.replace(" ", "").replace(",", ".")
        if not keys or not any(ch.isdigit() or ch == "=" for ch in keys):
            continue
        if len(keys) == 1 and not keys.isdigit():
            continue
        try:
            for ch in keys:
                tr.find_control(T.B, ch)
        except tr.TwinError:
            continue
        eq = ""
        if any(ch in keys for ch in "+-−×x*÷/^") and keys[-1] not in "=%":
            if T.aliases.get("="):
                eq = T.aliases["="]                 # the twin's "equals" key (ENTER on a TI-84)
            else:
                try:
                    tr.find_control(T.B, "=")
                    keys += "="                      # "what is 5 ÷ 0" on a calculator with an = key
                except tr.TwinError:
                    pass
        out.append((m.start(), m.end(), keys + ("\x00" + eq if eq else "")))
    return out


UNIT_SYN = {"°": "deg", "grados": "deg", "grado": "deg", "degrees": "deg", "degree": "deg", "kilos": "kg", "kilo": "kg",
            "kilogramos": "kg", "newton": "n", "newtons": "n", "milimetros": "mm", "millimetres": "mm", "millimeters": "mm",
            "centimetros": "cm", "metros": "m", "metres": "m", "meters": "m", "vatios": "w", "watts": "w", "voltios": "v",
            "volts": "v", "segundos": "s", "seconds": "s", "seg": "s", "litros": "l", "litres": "l", "liters": "l",
            "hercios": "hz", "hertz": "hz", "por ciento": "%", "porciento": "%", "percent": "%", "c": "c", "ºc": "c", "°c": "c"}
UNIT_RE = r"(°c|ºc|°|%|por ?ciento|percent|[a-z]{1,4}(?:/[a-z]{1,3})?|grados|degrees|kilos|kilogramos|newtons?|vatios|watts|voltios|volts|segundos|seconds|litros|litres|hercios|hertz)"


def unit_key(u):
    """(base unit, multiplier) of a unit word: 'kHz' -> ('hz', 1000), 'grados' -> ('deg', 1)."""
    u = norm(u or "").strip().replace(" ", "")
    u = UNIT_SYN.get(u, u)
    if u in ("deg", "rad", "rad/s", "kg", "n", "mm", "cm", "m", "w", "v", "s", "l", "hz", "%", "c", "db", "dbv", "ml", "ml/s",
             "g", "bar", "rpm", "lx", "lux", "nm", "mw", "ma", "min", "h", "khz", "kw", "kn", "km/h", "kpa", "mpa"):
        if u in ("khz", "kw", "kn"):
            return u[1:], 1000.0
        if u == "min":
            return "s", 60.0
        if u == "h":
            return "s", 3600.0
        if u == "cm":
            return "mm", 10.0
        if u == "m":
            return "mm", 1000.0
        if u == "l":
            return "ml", 1000.0
        if u == "lux":
            return "lx", 1.0
        return u, 1.0
    return None, 1.0


def phys_range(c):
    """(A, B, unit, log) when a normalised 0..1 control says what physical values its ends mean
    ('0..1 = 0..110 kg', '0 = -40 deg, 1 = +45 deg', '0 .. 35 rad/s', 'log scale 5 Hz .. 30 kHz'); else None."""
    lo, hi = c["range"]
    if (lo, hi) != (0.0, 1.0):
        return None
    d = c.get("desc") or ""
    nb = r"([-+]?\d+(?:\.\d+)?)"
    un = r"\s*(°c|°|%|k?hz|dbv|db|rad/s|ml/s|km/h|[a-zA-Z]{1,3}\b)"
    log = bool(re.search(r"\blog", d, re.I))
    pats = [nb + r"\s*\.\.\s*" + nb + r"\s*=\s*" + nb + r"\s*(?:" + un + r")?\s*\.\.\s*" + nb + un,   # 0..1 = A..B U
            r"0\s*\.\.\s*1\s*=\s*" + nb + un + r"?(?!\s*\.\.)",                                     # (0 .. 1 = 300 N)
            r"\b0\s*=\s*" + nb + un + r"[^=]{0,40}?\b1\s*=\s*" + nb + un,                          # 0 = A U .. 1 = B U
            nb + un + r"?\s*\.\.\s*" + nb + un]                                                    # A (U) .. B U
    for k, pt in enumerate(pats):
        m = re.search(pt, d, re.I)
        if not m:
            continue
        g = m.groups()
        try:
            if k == 0:
                if float(g[0]) != 0 or float(g[1]) != 1:
                    continue
                a, b, u = float(g[2]), float(g[4]), g[5]
                ua = g[3]
            elif k == 1:
                a, b, u, ua = 0.0, float(g[0]), g[1], None
            elif k == 2:
                a, ua, b, u = float(g[0]), g[1], float(g[2]), g[3]
            else:
                a, ua, b, u = float(g[0]), g[1], float(g[2]), g[3]
        except (TypeError, ValueError):
            continue
        uk, mul = unit_key(u)
        if not uk or a == b:
            continue
        ka, mula = unit_key(ua) if ua else (uk, mul)
        if ka != uk:
            continue
        a, b = a * mula, b * mul
        if log and (a <= 0 or b <= 0):
            log = False
        return a, b, uk, log
    return None


def to_control(c, v, unit):
    """A physical value given with its unit -> the control's normalised value, or None if the unit does not fit."""
    pr = phys_range(c)
    uk, mul = unit_key(unit)
    if not pr or not uk or uk != pr[2]:
        return None
    a, b, _, log = pr
    v *= mul
    import math
    u = (math.log(v / a) / math.log(b / a)) if (log and v > 0) else (v - a) / (b - a)
    return min(max(u, 0.0), 1.0)


def value_after(T, c, nq, pos, used, start=None):
    """A value for a continuous control from the words after its mention."""
    lo, hi = c["range"]
    tail = nq[pos:pos + 60]
    m = re.match(r"\s*(?:(?:a|al|to|at|en|=|de|hasta|up to|of|it|lo|la|el|the|un|una|agua|water|con|with|by|is|set|esta)\s+){0,4}(-?\d+(?:[.,]\d+)?)\s*" + UNIT_RE + "?", tail)
    if m and not any(a <= pos + m.start() < b for a, b in used):
        return phys_value(c, num(m.group(1)), m.group(2)), pos + m.end()
    # a number just before the name: "30 kg de carga", "50 N push"
    st = pos if start is None else start
    head = nq[max(0, st - 60):st]
    mb = re.search(r"(-?\d+(?:[.,]\d+)?)\s*(%|por ?ciento|percent|°c|°|[a-z/]{1,9})?\s+(?:de\s+(?:la\s+|el\s+)?)?(?:\S+\s+)?$",
                   head + " ")
    if mb and not any(a <= st - len(head) + mb.start(1) < b for a, b in used) and len(head) - mb.end(1) < 25:
        return phys_value(c, num(mb.group(1)), mb.group(2)), pos
    for ws, v in ((MAX_W, hi), (MIN_W, lo), (HALF_W, (lo + hi) / 2)):
        for w in ws:
            k = re.search(r"(?<![a-z])" + re.escape(norm(w)) + r"(?![a-z])", tail[:20])
            if k:
                return v, pos + k.end()
    return None, pos


def phys_value(c, v, unit):
    """The control value for a number read in the question: '80 %' of the range, '100 kg' / '45 grados' through the
    physical range the control's description gives, a bare number outside the 0..1 range of a normalised control also
    as a physical value; otherwise the number itself (clamped to the range)."""
    lo, hi = c["range"]
    nu = norm(unit or "").strip()
    if nu in ("%", "por ciento", "porciento", "percent"):
        return lo + (hi - lo) * v / 100.0
    if nu:
        u = to_control(c, v, nu)
        if u is not None:
            return lo + (hi - lo) * u
    elif not (min(lo, hi) <= v <= max(lo, hi)):
        pr = phys_range(c)
        if pr:
            u = to_control(c, v, pr[2])
            if u is not None:
                return lo + (hi - lo) * u
    return min(max(v, min(lo, hi)), max(lo, hi))


TYPE_W = ("tecle", "escrib", "marc", "puls", "presion", "aprie", "type", "enter", "key in", "dial", "press", "push", "tap", "calcul")


def is_key_sequence(q, a, b, keys):
    """A digit run is typed on the keys only when it reads as a key sequence: it has an operator or '=', or a typing /
    pressing verb comes just before it -- and it is not part of a word ('C4') or a value for a control ('volumen a 1')."""
    if (a > 0 and q[a - 1].isalpha()) or (b < len(q) and q[b].isalpha()):
        return False
    if any(ch in keys for ch in "+-−×x*÷/^="):
        return True
    before = norm(q[max(0, a - 18):a])
    return any(w in before for w in TYPE_W) or bool(re.search(r"(cuanto es|what is|how much is)\s*$", before))


DIAL_VERBS = ("marc", "llam", "dial", "call", "ring up", "phone")


def arith(expr, **names):
    """A digit_map expression (numbers, + - * / ** ( ), the given names, min/max) -> float. Nothing else is accepted."""
    import ast
    tree = ast.parse(str(expr), mode="eval")
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            if not (isinstance(n.func, ast.Name) and n.func.id in ("min", "max") and not n.keywords):
                raise tr.TwinError(f"digit_map: call not allowed in {expr!r}")
        elif isinstance(n, ast.Name):
            if n.id not in names and n.id not in ("min", "max"):
                raise tr.TwinError(f"digit_map: unknown name {n.id!r} in {expr!r}")
        elif not isinstance(n, (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Load, ast.Add, ast.Sub,
                                ast.Mult, ast.Div, ast.Pow, ast.USub, ast.UAdd)):
            raise tr.TwinError(f"digit_map: {type(n).__name__} not allowed in {expr!r}")
        if isinstance(n, ast.Constant) and not isinstance(n.value, (int, float)):
            raise tr.TwinError(f"digit_map: constant {n.value!r} not allowed")
    return float(eval(compile(tree, "<digit_map>", "eval"), {"__builtins__": {}, "min": min, "max": max}, names))


def digit_actions(T, digits):
    """The object's real input for a digit string, from twin:doc:digit_map:
    {"control": "dial", "value": "(n+1)/11", "digit0": 10, "over": "0.4", "release": 0, "release_over": 0.05,
     "wait": "0.1*n + 0.6", "verbs": [...]}; d = the digit, n = d (or digit0 for 0); value, over and wait are
    expressions in d and n; release = the value the control goes back to (omit: no release)."""
    M = T.digit_map
    c = tr.find_control(T.B, M["control"])
    lo, hi = min(c["range"]), max(c["range"])
    out = []
    for ch in digits:
        d = int(ch)
        n = float(M.get("digit0", 0)) if d == 0 else float(d)
        v = min(max(arith(M["value"], d=d, n=n), lo), hi)
        line = f"set {c['id']} {td.fmt(td.rnd(v, 6))} over {td.fmt(arith(M.get('over', 0.3), d=d, n=n))}"
        if "release" in M:
            line += f"; set {c['id']} {td.fmt(float(M['release']))} over {td.fmt(float(M.get('release_over', 0.05)))}"
        w = arith(M.get("wait", 0.3), d=d, n=n)
        if w > 0:
            line += f"; wait {td.fmt(td.rnd(w, 6))}"
        out.append(line)
    return "; ".join(out)


TEXT_VERBS = ("escrib", "teclea", "tecleo", "type", "write", "enter the line", "introduce")


def text_actions(T, text):
    """A text typed on the object's keyboard, from twin:doc:text_map: {"tokens": {token: script}, "end": script,
    "before": script, "verbs": [...]}: longest token first, spaces skipped; None if a character has no token."""
    M = T.text_map
    toks = sorted(M.get("tokens", {}).items(), key=lambda kv: -len(kv[0]))
    out, i = [], 0
    while i < len(text):
        if text[i].isspace():
            i += 1
            continue
        for k, v in toks:
            if text.startswith(k, i):
                out.append(v)
                i += len(k)
                break
        else:
            return None
    if not out:
        return None
    return "; ".join(([M["before"]] if M.get("before") else []) + out + ([M["end"]] if M.get("end") else []))


def parse_question(T, q):
    """[(position, action line)] read from the question."""
    nq = norm(q)
    acts, used = [], []
    # waits first: "espero 2 minutos", "after 20 seconds" (their numbers are durations, not values)
    for m in re.finditer(r"(espero|esperar|espera|despues de|tras|al cabo de|wait|after|for|durante|pasan|pasados)\s+"
                         r"(\d+(?:[.,]\d+)?)\s*(h|horas?|hours?|min|minutos?|minutes?|s|seg|segundos?|seconds?)\b", nq):
        v = num(m.group(2))
        u = m.group(3)
        v *= 3600 if u.startswith("h") else 60 if u.startswith("min") else 1
        acts.append((m.start(), f"wait {td.fmt(v)}"))
        used.append((m.start(), m.end()))
    if T.text_map:
        # a line typed on the object's keyboard (twin:doc:text_map): "escribe PRINT 2+2"
        verbs = tuple(norm(v) for v in T.text_map.get("verbs", TEXT_VERBS))
        nq0 = norm(q)
        for v in verbs:
            m = re.search(r"(?<![a-z])" + re.escape(v) + r"[a-z]*\s+(?:(?:el|la|lo|the|line|linea)\s+)?[\"'«“]?", nq0)
            if not m:
                continue
            end = len(q)
            stop = re.search(r"[\"'»”?¿!]|\s+(?:y|and)\s+(?:pulso|pulsa|press|espero|wait)\b", q[m.end():])
            if stop:
                end = m.end() + stop.start()
            txt = q[m.end():end].strip()
            sc = text_actions(T, txt) if txt else None
            if sc:
                acts.append((m.start(), sc))
                used.append((m.start(), end))
                break
    dialled = []
    if T.digit_map:
        # a number to dial / enter on an object that declares how (twin:doc:digit_map): "marco 5551234"
        verbs = tuple(norm(v) for v in T.digit_map.get("verbs", DIAL_VERBS))
        for m in re.finditer(r"(?<![\d.,])(?<![\d][.,])\d(?:[\s-]?\d)*(?!\d|[.,]\d)", q):
            if any(a <= m.start() < b for a, b in used):
                continue
            before = norm(q[max(0, m.start() - 25):m.start()])
            if not any(v in before for v in verbs):
                continue
            acts.append((m.start(), digit_actions(T, re.sub(r"\D", "", m.group(0)))))
            used.append((m.start(), m.end()))
            dialled.append(m.start())
    keypad = any(c["kind"] == "button" for c in T.B["controls"])
    if keypad:
        for a, b, keys in key_runs(T, q, list(used)):
            if not is_key_sequence(q, a, b, keys.partition("\x00")[0]):
                continue
            keys, _, eq = keys.partition("\x00")
            acts.append((a, f"type {keys}" + (f"; press {eq}" if eq else "")))
            used.append((a, b))
    # mentions of controls
    found = []
    for c in T.B["controls"]:
        for n, strong in T.names(c):
            pat = r"(?<![a-z0-9_])" + re.escape(n) + r"(?![a-z0-9_])"
            for m in re.finditer(pat, nq):
                if any(a <= m.start() < b for a, b in used):
                    continue
                if not strong:
                    # short labels (C, M+, 1) only right after a press verb or quoted / upper-case in the question
                    before = nq[max(0, m.start() - 14):m.start()]
                    orig = q[m.start():m.end()] if len(q) == len(nq) else n
                    if not (any(p in before for p in PRESS_W) or orig.isupper() or re.search(r"['\"«]$", before)):
                        continue
                found.append((m.start(), m.end(), c, strong == "alias"))
    found.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    last_end = -1
    for a, b, c, by_alias in found:
        if a < last_end:
            continue                                     # overlapped by a longer mention
        last_end = b
        used.append((a, b))
        if dialled and c["id"] == tr.find_control(T.B, T.digit_map["control"])["id"] and \
                any(0 <= s - b <= 25 for s in dialled):
            continue                                     # "dial 911": the digits already operate this control
        lo, hi = c["range"]
        window = nq[max(0, a - 25):b + 25]
        if c["kind"] == "button":
            dur = re.match(r"\s*(?:(?:durante|for|during)\s+)?(\d+(?:[.,]\d+)?)\s*(s|seg|segundos|seconds?)\b", nq[b:b + 30])
            if dur and any(x <= b + dur.start(1) < y for x, y in used):
                dur = None                              # that number is a wait ("y espero 3 s"), not a hold
            rep = re.match(r"\s*(?:(dos|2) veces|twice|(tres|3) veces|three times|(cuatro|4) veces|four times)", nq[b:b + 20])
            n = 1 if not rep else 2 if ("dos" in rep.group(0) or "2" in rep.group(0) or "twice" in rep.group(0)) \
                else 3 if ("tres" in rep.group(0) or "3" in rep.group(0) or "three" in rep.group(0)) else 4
            if dur:
                acts.append((a, f"hold {c['id']} {num(dur.group(1))}"))
            else:
                acts.append((a, "; ".join([f"press {c['id']}"] * n)))
        elif c["kind"] == "toggle":
            off = any(has_word(w, window) for w in OFF_W)
            on = any(has_word(w, window) for w in ON_W)
            v, _ = value_after(T, c, nq, b, used, a)
            if v is None:
                v = lo if (off and not on) else hi if on else (lo if c["default"] > (lo + hi) / 2 else hi)
            acts.append((a, f"set {c['id']} {td.fmt(v)}"))
        else:
            v, e = value_after(T, c, nq, b, used, a)
            if v is None:
                near = nq[max(0, a - 14):a]
                if any(has_word(w, near) for w in OFF_W + MIN_W):
                    v = lo
                elif any(has_word(w, near) for w in ON_W + MAX_W):
                    v = hi
                elif by_alias or any(has_word(w, near) for w in MOVE_W):
                    # named by an action word ("descuelgo") or after a move verb, no value: to its other end
                    v = hi if abs(c["default"] - hi) > abs(c["default"] - lo) else lo
            if v is not None:
                used.append((b, e))
                acts.append((a, f"set {c['id']} {td.fmt(v)} over 0.5"))
    acts.sort(key=lambda x: x[0])
    return [a for _, a in acts]


HOWQ = re.compile(r"^\W*(como|how|para que|what does|que hace|que significa|what is the|what are|cual es la funcion|"
                  r"explica|explain|describe|donde|where)\b")
CONDQ = re.compile(r"(\bsi\b|\bif\b|que pasa|what happens|cuanto|how much|what is \d|cuanto es|que muestra|what does it show)")


def script_for(T, q):
    q = word_ops(q)
    ex, score = match_example(T, q)
    if ex:
        return ex["script"], "example", ex
    nq = norm(q)
    if HOWQ.search(nq) and not CONDQ.search(nq):
        return "", "doc", None
    acts = parse_question(T, q)
    if not acts:
        return "", "doc", None
    script = "; ".join(acts)
    if T.prelude:
        pre_ctl = set(re.findall(r"(?:press|set|toggle|hold)\s+(\S+)", T.prelude))
        mine = set(re.findall(r"(?:press|set|toggle|hold)\s+(\S+)", script))
        pids = set()
        for w in pre_ctl:
            try:
                pids.add(tr.find_control(T.B, w)["id"])
            except tr.TwinError:
                pass
        if not (pids & mine):
            script = T.prelude + "; " + script
    return script, "parsed", None


# ------------------------------------------------------------------ answers
class _Fmt(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def fill(tpl, st):
    def rep(m):
        name, spec = m.group(1), m.group(2)
        if name not in st:
            return m.group(0)
        v = st[name]
        if spec and spec.startswith("fix="):                 # decimals taken from another state (FIX n)
            try:
                return format(v, f".{int(round(st[spec[4:]]))}f")
            except (KeyError, ValueError):
                return td.fmt(v)
        if spec:
            try:
                return format(v, spec)
            except ValueError:
                return td.fmt(v)
        return td.fmt(v)
    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]*))?\}", rep, tpl)


def cond(expr, st):
    # compound conditions: "a > 1 and b < 2", "a == 0 or b == 1" ("and" binds tighter than "or")
    if expr and re.search(r"\s(and|or)\s", expr):
        return any(all(cond(t, st) for t in re.split(r"\s+and\s+", o)) for o in re.split(r"\s+or\s+", expr))
    m = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*(>=|<=|==|!=|>|<)\s*(-?[\d.eE+-]+)\s*", expr or "")
    if not m:
        return True
    a, op, b = float(st.get(m.group(1), 0.0)), m.group(2), float(m.group(3))
    return {">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b, "==": abs(a - b) < 1e-9, "!=": abs(a - b) >= 1e-9}[op]


def readout(T, st, lang):
    out = []
    for r in T.readout:
        if r.get("if") and not cond(r["if"], st):
            continue
        out.append(fill(r.get(lang) or r.get("en", ""), st))
        if r.get("stop"):
            break
    return out


def changed(T, fin, ref, n=6):
    ch = []
    for k, v1 in fin.items():
        v0 = ref.get(k)
        if v0 is None or td.INTERNAL.search(T.sid[k]["desc"]):
            continue
        if abs(v1 - v0) > 1e-6 * max(1.0, abs(v0)):
            ch.append((abs(v1 - v0) / max(1e-9, abs(v0), abs(v1)), k, v0, v1))
    ch.sort(reverse=True)
    return [(k, v0, v1) for _, k, v0, v1 in ch[:n]]


def state_line(T, k, v, lang):
    s = T.sid[k]
    u = f" {s['unit']}" if s["unit"] and s["unit"] not in ("-", "bool") else ""
    return f"{k} = {td.fmt(td.rnd(v, 6))}{u} ({s['desc']})"


def doc_section(T, q, lang):
    nq = norm(q)
    d = T.doc
    # a state named in the question
    for s in T.B["states"]:
        if re.search(r"(?<![a-z0-9_])" + re.escape(norm(s["id"])) + r"(?![a-z0-9_])", nq) and len(s["id"]) > 2:
            lines = [l for l in (d.get("twin:doc:states") or "").splitlines() if l.startswith(f"- {s['id']} ")]
            laws = [l for l in (d.get("twin:doc:laws") or "").splitlines() if l.startswith(f"- {s['id']} ")]
            return "states", "\n".join(lines + laws)
    topic = None
    for t, keys in TOPICS:
        if any(re.search(r"(?<![a-z])" + re.escape(norm(k)), nq) for k in keys):
            topic = t
            break
    if topic == "howto":
        ids = []
        for c in T.B["controls"]:
            for n, strong in T.names(c):
                if strong and re.search(r"(?<![a-z0-9_])" + re.escape(n) + r"(?![a-z0-9_])", nq):
                    ids.append(c["id"])
                    break
        how = d.get("twin:doc:howto") or ""
        if ids:
            sel = [l for l in how.splitlines() if any(f"[{i}," in l for i in ids)]
            notes = [l for l in how.splitlines() if l.startswith("* ")]
            return "howto", "\n".join(notes + sel)
        return "howto", how
    if topic == "examples":
        return "examples", "\n".join(f"- {e.get('question_' + lang) or e.get('question_en')}  ->  {e['script']}"
                                     for e in T.examples)
    if topic in ("laws", "limits", "states"):
        return topic, d.get(f"twin:doc:{topic}") or ""
    summ = d.get(f"twin:doc:summary:{lang}") or d.get("twin:doc:summary:en") or ""
    if topic == "summary":
        return "summary", summ
    exs = [e.get("question_" + lang) or e.get("question_en") for e in T.examples[:3]]
    more = ("Puedes preguntar, por ejemplo: " if lang == "es" else "You can ask, for example: ") + " | ".join(exs)
    return "summary", summ + ("\n" + more if exs else "")


def ask(path, q, runtime="python", T=None):
    T = T or Twin(path)
    lang = lang_of(q)
    if not T.doc:
        raise tr.TwinError(f"{path}: no twin:doc:* (write them: tools/twin_doc.py <package dir>)")
    script, mode, ex = script_for(T, q)
    res = {"twin": T.B["name"], "question": q, "lang": lang, "mode": mode}
    if not script:
        sec, text = doc_section(T, q, lang)
        res.update(section=sec, answer=text)
        if lang == "es" and sec not in ("summary",):
            res["answer"] = "(documentación en inglés)\n" + text
        return res
    dur = float(ex.get("duration", 0) or 0) if ex else 0.0
    fin, actions, end = td.run_script(T.B, script, "js" if runtime == "js" else "python", dur)
    res.update(script=script, actions=[{k: v for k, v in a.items()} for a in actions], seconds=round(end, 3))
    if runtime == "both":
        fj, _, _ = td.run_script(T.B, script, "js", dur)
        res["py_js_agree"] = all(td.close(fj[k], v, 1e-9 * max(1.0, abs(v))) for k, v in fin.items())
    pre = T.prelude if T.prelude and script.startswith(T.prelude) else "wait 0.01"
    ref, _, _ = td.run_script(T.B, pre, "python", end)        # the same time without the question's actions
    ch = changed(T, fin, ref)
    res["changed"] = {k: {"from": v0, "to": v1, "unit": T.sid[k]["unit"], "desc": T.sid[k]["desc"]} for k, v0, v1 in ch}
    ro = readout(T, fin, lang)
    res["readout"] = ro
    if ex and ex.get("expect"):
        res["expect"] = ex["expect"]
        res["expect_ok"] = all(td.close(fin[k], v, ex.get("tol")) for k, v in ex["expect"].items() if k in fin)
        if not ro:
            ro = [state_line(T, k, fin[k], lang) for k in ex["expect"] if k in fin]
    head = ("Acciones: " if lang == "es" else "Actions: ") + f"`{script}`"
    if ro:
        body = " ".join(ro)
    elif ch:
        body = (("Cambia: " if lang == "es" else "Changes: ") + "; ".join(
            f"{state_line(T, k, v1, lang)} (antes {td.fmt(td.rnd(v0, 6))})" if lang == "es" else
            f"{state_line(T, k, v1, lang)} (was {td.fmt(td.rnd(v0, 6))})" for k, v0, v1 in ch))
    else:
        body = "No cambia ningún estado." if lang == "es" else "No state changes."
    res["final"] = fin
    res["answer"] = body + "\n" + head
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("twin")
    ap.add_argument("question", nargs="?", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--runtime", default="python", choices=["python", "js", "both"])
    ap.add_argument("--list-questions", action="store_true")
    ap.add_argument("--script-only", action="store_true", help="print the runtime script read from the question")
    a = ap.parse_args()
    try:
        T = Twin(a.twin)
        if a.list_questions:
            if a.json:
                print(json.dumps(T.examples, ensure_ascii=False, indent=1))
            else:
                for e in T.examples:
                    print(f"- {e.get('question_es', '')}\n  {e.get('question_en', '')}\n  script: {e['script']}\n"
                          f"  expect: {json.dumps(e.get('expect', {}), ensure_ascii=False)}")
            return 0
        if not a.question:
            ap.error("give a question (or --list-questions)")
        if a.script_only:
            print(script_for(T, a.question)[0])
            return 0
        r = ask(a.twin, a.question, a.runtime, T)
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=1))
        else:
            print(r["answer"])
        return 0
    except tr.TwinError as e:
        print(f"twin_ask: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
