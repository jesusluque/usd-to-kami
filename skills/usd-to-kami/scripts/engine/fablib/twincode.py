"""The Function graph of a fab object as executable source: Python and JavaScript, the same contract.

The declarative laws of a spec (controls -> behaviors -> state -> effects, see SCHEMA.md) are
transpiled, expression by expression (the whitelisted AST of func.py), into two equivalent scripts
that are stored INSIDE the USD (`twin:script:python`, `twin:script:js` on /<Obj>/Function):

    init()                    -> state      {state id: number}
    step(state, controls, t, dt) -> state   one integration step (set / lag / ode, clamps)
    effects(state, controls, t)  -> {effect prim name: number}

The scripts use nothing but arithmetic, their own helpers and the names of the twin API (v1), which
the runtime supplies in both languages with the same meaning:

    min max abs pow exp log sqrt sin cos tanh asin acos atan floor clamp lerp smoothstep hstep num
    pi nan inf

(`hstep(x)` is the spec's `step(x)`, 1 when x > 0: inside a script `step` is the contract's function.)

No imports, no attribute access, no globals: tools/twin_runtime.py checks the Python against an
AST whitelist and tools/twin_runtime.mjs checks the JS against a token whitelist before running.
A hand-written pair (fab/handmade/<id>/function.py + function.js) replaces the generated one.

Determinism: the runtimes' own sin/cos/exp/log/pow/tanh/asin/acos/atan (Python's libm, the JS engine's) may differ in
the last bit. Generated scripts never call them: every such call (and `^`) is emitted as the script's own portable
helper (_msin, _mcos, _mexp, ... from fablib/twinmath.py, + - * / sqrt floor only), so Python and JS give bit-identical
results, which history-sensitive twins (cables with contacts) need.
"""
import ast
import hashlib
import json
import keyword
import os
import re

API_VERSION = 1
API_FUNCS = ("min", "max", "abs", "pow", "exp", "log", "sqrt", "sin", "cos", "tanh", "asin", "acos", "atan",
             "floor", "clamp", "lerp", "smoothstep", "hstep", "num")
API_CONSTS = ("pi", "nan", "inf")
JS_RESERVED = set("""break case catch class const continue debugger default delete do else enum export extends false
finally for function if implements import in instanceof interface let new null package private protected public
return static super switch this throw true try typeof var void while with yield await async of get set
arguments eval undefined NaN Infinity Math Object Array Number String Boolean JSON globalThis window self""".split())
RESERVED = JS_RESERVED | set(keyword.kwlist) | set(API_FUNCS) | set(API_CONSTS) | {
    "s", "c", "t", "dt", "x", "r", "init", "step", "effects", "True", "False", "None"}

ALLOWED = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call,
           ast.Name, ast.Load, ast.Constant, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod,
           ast.FloorDiv, ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or, ast.Lt, ast.LtE, ast.Gt,
           ast.GtE, ast.Eq, ast.NotEq)
CMP = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}


try:
    from . import twinmath as _TM
except ImportError:                            # loaded as a plain module (sys.path = fablib)
    import twinmath as _TM


class TwinCodeError(ValueError):
    pass


def ident(s):
    s = re.sub(r"[^A-Za-z0-9_]", "_", str(s))
    return s if s and not s[0].isdigit() else "_" + s


def mangle_all(ids):
    """{id: variable name}: the id itself unless it is a reserved word of either language or of the API."""
    out, used = {}, set()
    for i in ids:
        v = ident(i)
        while v in RESERVED or v in used or v.startswith("_"):
            v = (v.lstrip("_") or "v") + "_"
        out[i] = v
        used.add(v)
    return out


def num_lit(v, lang):
    if isinstance(v, bool):
        return ("True" if v else "False") if lang == "py" else ("true" if v else "false")
    if isinstance(v, int):
        return str(v) if abs(v) < 2 ** 53 else repr(float(v))
    if isinstance(v, float):
        if v != v:
            return "nan"
        if v in (float("inf"), float("-inf")):
            return "inf" if v > 0 else "(-inf)"
        return repr(v)
    raise TwinCodeError(f"constant {v!r} not allowed")


def emit(src, names, lang, x_ok=False, portable=False):
    """One whitelisted expression as Python or JS source. `names`: {id: variable}. portable=True (what generate()
    uses): sin cos exp log pow tanh asin acos atan and `^` become the script's own bit-identical helpers (twinmath),
    which the script must then carry (generate adds them); False keeps the twin API names."""
    try:
        tree = ast.parse(str(src).replace("^", "**"), mode="eval")
    except SyntaxError as e:
        raise TwinCodeError(f"syntax error in {src!r}: {e.msg}")
    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED):
            raise TwinCodeError(f"{type(node).__name__} not allowed in {src!r}")

    def go(n):
        if isinstance(n, ast.Constant):
            return num_lit(n.value, lang)
        if isinstance(n, ast.Name):
            if n.id in ("t", "dt"):
                return n.id
            if n.id == "x" and x_ok:
                return "x"
            if n.id in names:
                return names[n.id]
            if n.id in API_CONSTS:
                return n.id
            raise TwinCodeError(f"unknown name {n.id!r} in {src!r}")
        if isinstance(n, ast.BinOp):
            a, b = go(n.left), go(n.right)
            if isinstance(n.op, ast.Add):
                return f"({a} + {b})"
            if isinstance(n.op, ast.Sub):
                return f"({a} - {b})"
            if isinstance(n.op, ast.Mult):
                return f"({a} * {b})"
            fn = {ast.Div: "_div", ast.FloorDiv: "_fdiv", ast.Mod: "_mod", ast.Pow: "_mpow" if portable else "pow"}[type(n.op)]
            return f"{fn}({a}, {b})"
        if isinstance(n, ast.UnaryOp):
            a = go(n.operand)
            if isinstance(n.op, ast.Not):
                return f"(not {a})" if lang == "py" else f"(!{a})"
            return f"({'-' if isinstance(n.op, ast.USub) else '+'}{a})"
        if isinstance(n, ast.BoolOp):
            op = {"py": (" and ", " or "), "js": (" && ", " || ")}[lang][isinstance(n.op, ast.Or)]
            return "(" + op.join(go(v) for v in n.values) + ")"
        if isinstance(n, ast.Compare):
            terms = [go(n.left)] + [go(c) for c in n.comparators]
            pairs = [f"{terms[i]} {CMP[type(o)]} {terms[i + 1]}" for i, o in enumerate(n.ops)]
            if lang == "py":
                return "(" + " and ".join(f"({p})" for p in pairs) + ")" if len(pairs) > 1 else f"({pairs[0]})"
            return "(" + " && ".join(f"({p})" for p in pairs) + ")" if len(pairs) > 1 else f"({pairs[0]})"
        if isinstance(n, ast.IfExp):
            c, a, b = go(n.test), go(n.body), go(n.orelse)
            return f"({a} if {c} else {b})" if lang == "py" else f"({c} ? {a} : {b})"
        if isinstance(n, ast.Call):
            f = n.func.id if isinstance(n.func, ast.Name) else ""
            f = {"step": "hstep", "hstep": "", "num": ""}.get(f, f)
            if f not in API_FUNCS or n.keywords:
                raise TwinCodeError(f"unknown function in {src!r}")
            return f"{_TM.MAP.get(f, f) if portable else f}(" + ", ".join(go(a) for a in n.args) + ")"      # portable math (twinmath)
        raise TwinCodeError(f"{type(n).__name__} not allowed in {src!r}")

    return go(tree.body)


def effect_names(spec):
    """The prim name of each effect, as build.py writes it."""
    return [f"e{k}_{ident(e['kind'])}_{ident(e['target'])}" for k, e in enumerate(spec.get("effects", []))]


PY_HELPERS = '''def _div(a, b):
    return a / b if b != 0 else nan


def _fdiv(a, b):
    return a // b if b != 0 else nan


def _mod(a, b):
    return a % b if b != 0 else nan
'''

JS_HELPERS = '''function _div(a, b) { return b == 0 ? nan : a / b; }
function _mod(a, b) {
  a = +a; b = +b;
  if (b == 0) { return nan; }
  let m = a % b;
  if (m != 0 && ((m < 0) != (b < 0))) { m += b; }
  return m;
}
function _fdiv(a, b) {
  a = +a; b = +b;
  if (b == 0) { return nan; }
  const m = a % b;
  let d = (a - m) / b;
  if (m != 0 && ((m < 0) != (b < 0))) { d -= 1; }
  if (d == 0) { return 0; }
  let f = floor(d);
  if (d - f > 0.5) { f += 1; }
  return f;
}
'''


def _pemit(src, names, lang, x_ok=False):
    return emit(src, names, lang, x_ok=x_ok, portable=True)


def generate(spec, effect_prims=None):
    """(python source, js source) of the spec's function model. Same arithmetic, same order."""
    controls = [c["id"] for c in spec.get("controls", [])]
    states = spec.get("state", [])
    sid = [s["id"] for s in states]
    smap = {s["id"]: s for s in states}
    names = mangle_all(controls + [i for i in sid if i not in controls])
    enames = effect_prims or effect_names(spec)
    q = json.dumps
    out = {}
    cab = None
    if spec.get("cables"):                     # deformable cables (fablib.cable): solver + forward kinematics in the script
        from . import cable as cab
    for lang in ("py", "js"):
        py = lang == "py"
        L = []
        cm = "#" if py else "//"
        L.append(f"{cm} twin:api {API_VERSION} -- {spec.get('id', '')}: {spec.get('name', '')}")
        L.append(f"{cm} generated by fablib.twincode from the Function graph (controls -> behaviors -> state -> effects)")
        L.append(f"{cm} init() -> state; step(state, controls, t, dt) -> state; effects(state, controls, t) -> values")
        L.append(PY_HELPERS if py else JS_HELPERS)
        at_math = len(L)                       # the portable math helpers go here when the script uses them
        if cab:
            L.append(cab.helpers(spec, lang))
        # init
        init = ", ".join(f"{q(i)}: {num_lit(float(smap[i].get('init', 0.0) or 0.0), lang)}" for i in sid)
        if cab:
            init += "".join(f", {q(k)}: {v}" for k, v in cab.init_entries(spec, lang))
        if py:
            L += ["", "def init():", f"    return {{{init}}}", "", ""]
        else:
            L += ["function init() {", f"  return {{{init}}};", "}", ""]
        ind = "    " if py else "  "
        end = "" if py else ";"

        def unpack():
            R = []
            for i in controls:
                R.append(f"{ind}{'' if py else 'const '}{names[i]} = c[{q(i)}]{end}")
            for i in sid:
                if i in controls:
                    continue
                R.append(f"{ind}{'' if py else 'let '}{names[i]} = s[{q(i)}]{end}")
            return R

        # step
        L.append("def step(s, c, t, dt):" if py else "function step(s, c, t, dt) {")
        L += unpack()
        for b in spec.get("behaviors", []):
            tgt = b.get("target")
            if tgt not in smap:
                raise TwinCodeError(f"behavior {b.get('id')}: target {tgt!r} is not a state")
            v = names[tgt]
            e = _pemit(b["expr"], names, lang)
            kind = b.get("kind", "set")
            desc = str(b.get("desc", "")).replace("\n", " ")
            L.append(f"{ind}{cm} {b.get('id', '')} ({kind}){': ' + desc if desc else ''}")
            if kind == "set":
                L.append(f"{ind}{v} = num({e}){end}")
            elif kind == "lag":
                tau = max(float(b.get("tau", 1.0)), 1e-6)
                tl = num_lit(tau, lang)
                if b.get("tau_off") is not None:      # asymmetric lag: tau_off when the target is below the state
                    to = num_lit(max(float(b["tau_off"]), 1e-6), lang)
                    tl = f"({to} if num({e}) < {v} else {tl})" if py else f"(num({e}) < {v} ? {to} : {tl})"
                L.append(f"{ind}{v} = {v} + (num({e}) - {v}) * (1 - _mexp(_div(-dt, {tl}))){end}")
            elif kind == "ode":
                L.append(f"{ind}{v} = {v} + num({e}) * dt{end}")
            else:
                raise TwinCodeError(f"behavior {b.get('id')}: unknown kind {kind!r}")
            lo, hi = smap[tgt].get("min"), smap[tgt].get("max")
            if lo is not None:
                L.append(f"{ind}{v} = max({v}, {num_lit(float(lo), lang)}){end}")
            if hi is not None:
                L.append(f"{ind}{v} = min({v}, {num_lit(float(hi), lang)}){end}")
        if cab:
            tail, extra = cab.step_tail(spec, names, lang, _pemit)
            L += tail
        ret = ", ".join(f"{q(i)}: {names[i] if i not in controls else 's[' + q(i) + ']'}" for i in sid)
        if cab:
            ret += "".join(f", {q(k)}: {v}" for k, v in extra)
        L.append(f"{ind}return {{{ret}}}{end}")
        L += ["", ""] if py else ["}", ""]
        # effects
        L.append("def effects(s, c, t):" if py else "function effects(s, c, t) {")
        L.append(f"{ind}{'' if py else 'const '}dt = 0.0{end}")
        L += unpack()
        L.append(f"{ind}{'' if py else 'const '}r = {{}}{end}")
        L.append(f"{ind}{'' if py else 'let '}x = 0.0{end}")
        for name, ef in zip(enames, spec.get("effects", [])):
            st = ef.get("state")
            L.append(f"{ind}x = {names[st] if st in names and st in smap else '0.0'}{end}")
            L.append(f"{ind}r[{q(name)}] = num({_pemit(ef.get('expr', 'x'), names, lang, x_ok=True)}){end}")
        L.append(f"{ind}return r{end}")
        if not py:
            L.append("}")
        if cab or any(re.search(r"\b_m[a-z]+\(", ln) for ln in L):
            L.insert(at_math, _TM.PY_MATH if py else _TM.JS_MATH)
        out[lang] = "\n".join(L) + "\n"
    return out["py"], out["js"]


def scripts(spec, handmade_dir=None, effect_prims=None):
    """(python, js, generated): the hand-written pair of the object when there is one, else the generated one."""
    if handmade_dir:
        d = os.path.join(handmade_dir, str(spec.get("id", "")))
        fp, fj = os.path.join(d, "function.py"), os.path.join(d, "function.js")
        if os.path.exists(fp) and os.path.exists(fj):
            return open(fp).read(), open(fj).read(), False
    py, js = generate(spec, effect_prims)
    return py, js, True


def sha256(py, js):
    return hashlib.sha256((py + "\n" + js).encode()).hexdigest()
