"""Cables: a generic deformable-cable element for fab twins (spec `cables`, effect kind `cable`).

A cable (handset cord, power cord, headphone lead, strap, pulley cable...) is simulated INSIDE the twin's function,
with the same arithmetic in the embedded Python and JS (twin:api 1, no imports): a discrete elastic rod of `nodes`
nodes along its centreline, solved by XPBD with fixed substeps and a fixed iteration count (deterministic):

  * gravity, velocity damping;
  * axial law per segment: closed-coil retractile spring  T = F0 + k (l - l0)  for l > l0 (k = G d^4 / (8 D^3 n) for
    a coil, EA / L for a straight cable), solid / inextensible (stiff) for l <= l0 and for l >= lmax (taut);
  * bending: the second difference x[i-1] - 2 x[i] + x[i+1] with its component along the local tangent removed (so
    unequal stretch is not bending), compliance l0 lbar^2 / EI (lbar = mean local segment: the bending rigidity of a coil
    grows in proportion to its axis length, EI_eff of the helix as a beam at rest);
  * contacts: the floor plane, boxes (rounded) on bodies, pulleys (cylinders) on bodies, all with Coulomb friction
    (position based: on a pulley this gives the capstan law T2 = T1 e^(mu theta)); cheap node-node self-collision;
  * ends pinned to an anchor on a body (forward kinematics over the spec joints, evaluated in the script) or to an
    external pose written into the state by a physics engine / another twin: s["cable:<id>:end<k>"] = [px, py, pz,
    dx, dy, dz] (m, world; anchor point and outward cable direction); `clamp` ends also pin the next node along the
    exit direction (rigid plug / strain relief).

Outputs (declared states, prefix = cable id): tension at each end (N), the force the cable exerts on each attached body
(N, world), centreline length / chord (mm), extension fraction, taut flag, end-1 position (mm), lowest node clearance
over the floor (mm), and per pulley the in/out tensions and wrap angle. The nodes themselves (m, flat xyz) stay in the
state under "cable:<id>:x" and the runtimes turn them into a deforming tube mesh with fixed topology
(tools/twin_runtime.py cable_mesh / twin_runtime.mjs cableMesh: a coil keeps its number of turns, so its turns open up
when stretched; parallel-transport frames, no twist artefacts) whose points are time-sampled in the USD.

    from fablib import cable
    spec["cables"] = [...]; cable.expand(spec)        # adds the output states and the `cable` effect
    cable.settle(spec)                               # optional: the rest shape at equilibrium (rest_nodes)
"""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "tools")
G = 9.81
MM = 0.001

OUT = [("T0", "N", "cable tension at end 0 ({e0})"), ("T1", "N", "cable tension at end 1 ({e1})"),
       ("F0x", "N", "force of the cable on {b0} at end 0, world x"), ("F0y", "N", "force on {b0}, world y"),
       ("F0z", "N", "force on {b0}, world z"),
       ("F1x", "N", "force of the cable on {b1} at end 1, world x"), ("F1y", "N", "force on {b1}, world y"),
       ("F1z", "N", "force on {b1}, world z"),
       ("len", "mm", "centreline length (rest {L0:.0f} mm, full extension {Lmax:.0f} mm)"),
       ("chord", "mm", "straight distance between the two ends"),
       ("ext", "", "extension fraction (len - rest) / (full - rest), 0..1"),
       ("taut", "bool", "the cable is at its maximum extension"),
       ("e1x", "mm", "end 1 anchor, world x"), ("e1y", "mm", "end 1 anchor, world y"), ("e1z", "mm", "end 1 anchor, world z"),
       ("clear", "mm", "lowest clearance of the cable surface over the floor (negative = penetration)")]
OUT_PULLEY = [("Tin", "N", "tension entering pulley {k}"), ("Tout", "N", "tension leaving pulley {k}"),
              ("wrap", "deg", "wrap angle on pulley {k}")]


def _tools():
    if TOOLS not in sys.path:
        sys.path.insert(0, TOOLS)
    import twin_runtime
    return twin_runtime


def state_ids(c):
    ids = [f"{c['id']}_{k}" for k, _, _ in OUT]
    for k, _ in enumerate((c.get("contact") or {}).get("pulleys", [])):
        ids += [f"{c['id']}_p{k}_{q}" for q, _, _ in OUT_PULLEY]
    return ids


# ------------------------------------------------------------------ declaration -> physical parameters (SI)
def physics(c):
    """The derived physical constants of a cable declaration (SI) and how they were obtained."""
    d = float(c["wire_d_mm"]) * MM
    rho_l = float(c.get("linear_density_g_m", 20.0)) * 1e-3            # kg per metre of cord (wire)
    coil = c.get("coil")
    out = {"d": d}
    E = float(c.get("E_MPa", 10.0)) * 1e6
    Gm = float(c.get("G_MPa", E / 3e6)) * 1e6
    I = math.pi * d ** 4 / 64.0
    J = 2 * I
    if coil:
        Dm = (float(coil["od_mm"]) * MM) - d                             # mean coil diameter
        n = float(coil["turns"])
        L0 = float(c.get("length_mm") or n * float(coil.get("pitch_mm", c["wire_d_mm"]))) * MM   # closed coil
        wire = n * math.sqrt((math.pi * Dm) ** 2 + (L0 / n) ** 2)
        k = float(coil["k_N_m"]) if coil.get("k_N_m") else Gm * d ** 4 / (8 * Dm ** 3 * n)
        EI = float(c["EI_Nm2"]) if c.get("EI_Nm2") else (2 * d / (math.pi * Dm)) / (1 / (E * I) + 1 / (Gm * J))
        Lmax = float(coil.get("max_length_mm", 0.8 * wire / MM)) * MM
        out.update(coil=True, Dm=Dm, turns=n, L0=L0, wire=wire, k=k, EI=EI, Lmax=Lmax, F0=float(coil.get("pretension_N", 0.0)),
                   mass=rho_l * wire, rc=float(coil["od_mm"]) * MM / 2)
    else:
        L0 = float(c["length_mm"]) * MM
        EA = float(c.get("EA_N", E * math.pi * d * d / 4))
        EI = float(c["EI_Nm2"]) if c.get("EI_Nm2") else E * I
        out.update(coil=False, L0=L0, wire=L0, k=EA / L0, EI=EI, Lmax=L0 * (1 + float(c.get("max_strain", 0.002))), F0=0.0,
                   mass=rho_l * L0, rc=d / 2)
    return out


def params(spec, c):
    """The solver's parameter block P (literal in both scripts) and the mesh block M (twin:cable:mesh)."""
    ph = physics(c)
    n = int(c.get("nodes", 48))
    nseg = n - 1
    l0 = ph["L0"] / nseg
    ends = c["ends"]
    clamp0, clamp1 = bool(ends[0].get("clamp", True)), bool(ends[1].get("clamp", True))
    mnode = ph["mass"] / n
    w = [1.0 / mnode] * n
    pins = [0, 1 if clamp0 else -1, n - 2 if clamp1 else -1, n - 1]
    for i in pins:
        if i >= 0:
            w[i] = 0.0
    con = c.get("contact") or {}
    sol = c.get("solver") or {}
    boxes = []
    for b in con.get("boxes", []):
        ctr = [float(v) * MM for v in b["center"]]
        half = [float(v) * MM / 2 for v in b["size"]]
        boxes.append(ctr + half + [float(b.get("radius", 0.0)) * MM])
    pulleys = []
    for p in con.get("pulleys", []):
        ax = [float(v) for v in p.get("axis", [0, 0, 1])]
        na = math.sqrt(sum(v * v for v in ax))
        pulleys.append([float(v) * MM for v in p["center"]] + [v / na for v in ax] +
                       [float(p["r_mm"]) * MM, float(p.get("width_mm", 10.0)) * MM / 2, float(p.get("mu", 0.3))])
    rn = c.get("rest_nodes")
    if rn and len(rn) == 3 * n:
        x0 = [round(float(v) * MM, 9) for v in rn]
    else:
        x0 = [round(v, 9) for v in resample(c["path"], n)]
    P = {"n": n, "l0": l0, "lmax": ph["Lmax"] / nseg, "kseg": ph["k"] * nseg, "F0": ph["F0"],
         "ahard": float(sol.get("hard_compliance", 1e-7)), "kb": ph["EI"] / l0 ** 3, "damp": float(c.get("damping", 2.0)),
         "g": G, "rc": ph["rc"], "mus": float(con.get("mu_s", 0.6)), "muk": float(con.get("mu_k", 0.5)),
         "floor": float(con.get("floor_z_mm", 0.0)) * MM if con.get("floor", True) else -1e9,
         "hmax": float(sol.get("h_max_s", 1.0 / 600.0)), "iters": int(sol.get("iterations", 4)),
         "self": int(sol.get("self_stride", 4)) if con.get("self", True) else 0,
         "w": w, "pins": pins, "boxes": boxes, "nb": len(boxes), "pulleys": pulleys, "npl": len(pulleys),
         "L0": ph["L0"], "Lmax": ph["Lmax"]}
    m = c.get("mesh") or {}
    M = {"n": n, "turns": ph["turns"] if ph["coil"] else 0, "spt": int(m.get("seg_per_turn", 8)) if ph["coil"] else int(m.get("seg_per_node", 3)),
         "rho": ph["Dm"] / 2 if ph["coil"] else 0.0, "rw": ph["d"] / 2, "sides": int(m.get("sides", 6)),
         "L0": ph["L0"], "Lmax": ph["Lmax"], "shrink": float((c.get("coil") or {}).get("shrink", 0.0)),
         "ramp": float(m.get("ramp_turns", 1.0)), "sample_every": int(m.get("sample_every", 1))}
    return P, M, x0, ph


def resample(path_mm, n):
    """n points (m, flat) at equal arc length along a polyline given in mm."""
    P = [[float(v) * MM for v in q] for q in path_mm]
    S = [0.0]
    for a, b in zip(P, P[1:]):
        S.append(S[-1] + math.dist(a, b))
    out, j = [], 0
    for k in range(n):
        s = S[-1] * k / (n - 1)
        while j < len(P) - 2 and S[j + 1] < s:
            j += 1
        u = (s - S[j]) / max(S[j + 1] - S[j], 1e-12)
        out += [P[j][i] + (P[j + 1][i] - P[j][i]) * u for i in range(3)]
    return out


# ------------------------------------------------------------------ the spec: output states and the effect
def expand(spec):
    """Adds (idempotently) each cable's output states and its `cable` effect to the spec. Returns the spec."""
    st = {s["id"] for s in spec.get("state", [])}
    effs = spec.setdefault("effects", [])
    for c in spec.get("cables", []):
        ph = physics(c)
        e0, e1 = c["ends"]
        fmt = {"e0": e0.get("part") or e0.get("body") or "end 0", "e1": e1.get("part") or e1.get("body") or "end 1",
               "b0": e0.get("body", "end 0"), "b1": e1.get("body", "end 1"), "L0": ph["L0"] / MM, "Lmax": ph["Lmax"] / MM}
        for k, unit, desc in OUT:
            i = f"{c['id']}_{k}"
            if i not in st:
                spec.setdefault("state", []).append({"id": i, "unit": unit, "init": 0, "desc": f"{c['id']}: " + desc.format(**fmt)})
                st.add(i)
        for p, _ in enumerate((c.get("contact") or {}).get("pulleys", [])):
            for k, unit, desc in OUT_PULLEY:
                i = f"{c['id']}_p{p}_{k}"
                if i not in st:
                    spec["state"].append({"id": i, "unit": unit, "init": 0, "desc": f"{c['id']}: " + desc.format(k=p)})
                    st.add(i)
        if not any(e.get("kind") == "cable" and e.get("target") == c["id"] for e in effs):
            effs.append({"state": f"{c['id']}_len", "kind": "cable", "target": c["id"], "expr": "x",
                         "desc": "deforming cable mesh: the simulated centreline as a tube (a coil keeps its number of turns)"})
    return spec


def validate(spec):
    E = []
    bodies = {b["id"] for b in spec.get("bodies", [])}
    sids = {s["id"] for s in spec.get("state", [])}
    for c in spec.get("cables", []):
        if len(c.get("ends", [])) != 2:
            E.append(f"cable {c.get('id')}: needs two ends")
            continue
        for k, e in enumerate(c["ends"]):
            if e.get("body") not in bodies:
                E.append(f"cable {c['id']}: end {k} body {e.get('body')!r} does not exist")
        for b in (c.get("contact") or {}).get("boxes", []) + (c.get("contact") or {}).get("pulleys", []):
            if b.get("body", spec["bodies"][0]["id"]) not in bodies:
                E.append(f"cable {c['id']}: collider body {b.get('body')!r} does not exist")
        if not c.get("path") and not c.get("rest_nodes"):
            E.append(f"cable {c['id']}: needs a rest `path`")
        for i in state_ids(c):
            if i not in sids:
                E.append(f"cable {c['id']}: state {i} missing (call fablib.cable.expand(spec))")
    return E


# ------------------------------------------------------------------ the solver, Python and JS (same arithmetic)
# Bit-identical in both runtimes: only + - * /, sqrt, min, max, abs, floor and the portable trig of fablib.twinmath
# (_msin, _mcos, _macos, added to every generated script by twincode): never the runtime's sin/cos/acos/pow.
PY_SIM = r'''
def _cab_I():
    return [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]


def _cab_mm(A, B):
    return [A[0] * B[0] + A[1] * B[3] + A[2] * B[6], A[0] * B[1] + A[1] * B[4] + A[2] * B[7], A[0] * B[2] + A[1] * B[5] + A[2] * B[8],
            A[3] * B[0] + A[4] * B[3] + A[5] * B[6], A[3] * B[1] + A[4] * B[4] + A[5] * B[7], A[3] * B[2] + A[4] * B[5] + A[5] * B[8],
            A[6] * B[0] + A[7] * B[3] + A[8] * B[6], A[6] * B[1] + A[7] * B[4] + A[8] * B[7], A[6] * B[2] + A[7] * B[5] + A[8] * B[8],
            A[0] * B[9] + A[1] * B[10] + A[2] * B[11] + A[9], A[3] * B[9] + A[4] * B[10] + A[5] * B[11] + A[10],
            A[6] * B[9] + A[7] * B[10] + A[8] * B[11] + A[11]]


def _cab_jrev(ax, ay, az, px, py, pz, deg):
    th = deg * pi / 180.0
    c = _mcos(th)
    s = _msin(th)
    k = 1.0 - c
    r0 = c + ax * ax * k
    r1 = ax * ay * k - az * s
    r2 = ax * az * k + ay * s
    r3 = ay * ax * k + az * s
    r4 = c + ay * ay * k
    r5 = ay * az * k - ax * s
    r6 = az * ax * k - ay * s
    r7 = az * ay * k + ax * s
    r8 = c + az * az * k
    return [r0, r1, r2, r3, r4, r5, r6, r7, r8, px - (r0 * px + r1 * py + r2 * pz), py - (r3 * px + r4 * py + r5 * pz),
            pz - (r6 * px + r7 * py + r8 * pz)]


def _cab_jpri(ax, ay, az, d):
    return [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, ax * d, ay * d, az * d]


def _cab_end(M, a, d, l0, o):
    px = M[0] * a[0] + M[1] * a[1] + M[2] * a[2] + M[9]
    py = M[3] * a[0] + M[4] * a[1] + M[5] * a[2] + M[10]
    pz = M[6] * a[0] + M[7] * a[1] + M[8] * a[2] + M[11]
    dx = M[0] * d[0] + M[1] * d[1] + M[2] * d[2]
    dy = M[3] * d[0] + M[4] * d[1] + M[5] * d[2]
    dz = M[6] * d[0] + M[7] * d[1] + M[8] * d[2]
    if o != None:
        px = o[0]
        py = o[1]
        pz = o[2]
        dx = o[3]
        dy = o[4]
        dz = o[5]
    dn = sqrt(dx * dx + dy * dy + dz * dz)
    if dn > 1e-12:
        dx = dx / dn
        dy = dy / dn
        dz = dz / dn
    return [px, py, pz, px + dx * l0, py + dy * l0, pz + dz * l0]


def _cab_fric(p, x, q, nx, ny, nz, d, mus, muk):
    tx = p[q] - x[q]
    ty = p[q + 1] - x[q + 1]
    tz = p[q + 2] - x[q + 2]
    dn = tx * nx + ty * ny + tz * nz
    tx = tx - dn * nx
    ty = ty - dn * ny
    tz = tz - dn * nz
    tl = sqrt(tx * tx + ty * ty + tz * tz)
    if tl < mus * d:
        p[q] = p[q] - tx
        p[q + 1] = p[q + 1] - ty
        p[q + 2] = p[q + 2] - tz
    elif tl > 1e-15:
        f = min(muk * d / tl, 1.0)
        p[q] = p[q] - tx * f
        p[q + 1] = p[q + 1] - ty * f
        p[q + 2] = p[q + 2] - tz * f
    return 0


def _cab_box(p, x, q, bx, M, rc, mus, muk):
    wx = p[q] - M[9]
    wy = p[q + 1] - M[10]
    wz = p[q + 2] - M[11]
    lx = M[0] * wx + M[3] * wy + M[6] * wz - bx[0]
    ly = M[1] * wx + M[4] * wy + M[7] * wz - bx[1]
    lz = M[2] * wx + M[5] * wy + M[8] * wz - bx[2]
    cx = min(max(lx, -bx[3]), bx[3])
    cy = min(max(ly, -bx[4]), bx[4])
    cz = min(max(lz, -bx[5]), bx[5])
    ex = lx - cx
    ey = ly - cy
    ez = lz - cz
    r = bx[6] + rc
    dd = ex * ex + ey * ey + ez * ez
    if dd >= r * r:
        return 0
    nx = 0.0
    ny = 0.0
    nz = 0.0
    if dd > 1e-24:
        e = sqrt(dd)
        nx = ex / e
        ny = ey / e
        nz = ez / e
        d = r - e
    else:
        gx = bx[3] - abs(lx)
        gy = bx[4] - abs(ly)
        gz = bx[5] - abs(lz)
        if gx <= gy and gx <= gz:
            nx = 1.0 if lx >= 0 else -1.0
            d = gx + r
        elif gy <= gz:
            ny = 1.0 if ly >= 0 else -1.0
            d = gy + r
        else:
            nz = 1.0 if lz >= 0 else -1.0
            d = gz + r
    gx = M[0] * nx + M[1] * ny + M[2] * nz
    gy = M[3] * nx + M[4] * ny + M[5] * nz
    gz = M[6] * nx + M[7] * ny + M[8] * nz
    p[q] = p[q] + gx * d
    p[q + 1] = p[q + 1] + gy * d
    p[q + 2] = p[q + 2] + gz * d
    _cab_fric(p, x, q, gx, gy, gz, d, mus, muk)
    return 1


def _cab_cyl(p, x, q, pl, M, rc):
    wx = p[q] - M[9]
    wy = p[q + 1] - M[10]
    wz = p[q + 2] - M[11]
    lx = M[0] * wx + M[3] * wy + M[6] * wz - pl[0]
    ly = M[1] * wx + M[4] * wy + M[7] * wz - pl[1]
    lz = M[2] * wx + M[5] * wy + M[8] * wz - pl[2]
    s = lx * pl[3] + ly * pl[4] + lz * pl[5]
    if abs(s) > pl[7]:
        return 0
    rx = lx - s * pl[3]
    ry = ly - s * pl[4]
    rz = lz - s * pl[5]
    rl = sqrt(rx * rx + ry * ry + rz * rz)
    r = pl[6] + rc
    if rl >= r * 1.02 or rl < 1e-15:
        return 0
    if rl >= r:
        return 1
    d = r - rl
    nx = rx / rl
    ny = ry / rl
    nz = rz / rl
    gx = M[0] * nx + M[1] * ny + M[2] * nz
    gy = M[3] * nx + M[4] * ny + M[5] * nz
    gz = M[6] * nx + M[7] * ny + M[8] * nz
    p[q] = p[q] + gx * d
    p[q + 1] = p[q + 1] + gy * d
    p[q + 2] = p[q + 2] + gz * d
    _cab_fric(p, x, q, gx, gy, gz, d, pl[8], pl[8])
    return 1


def _cab_sim(P, X, V, PIN0, PIN, CB, CP, K, dt):
    n = P["n"]
    w = P["w"]
    pins = P["pins"]
    nsub = floor(dt / P["hmax"] - 1e-9) + 1
    if nsub < 1:
        nsub = 1
    h = dt / nsub
    m3 = 3 * n
    x = X + []
    v = V + []
    p = [0.0] * m3
    if PIN0 == None:
        PIN0 = PIN
    l0 = P["l0"]
    lmax = P["lmax"]
    kseg = P["kseg"]
    F0 = P["F0"]
    ah = P["ahard"] / (h * h)
    asp = 1.0 / (kseg * h * h)
    ab = 1.0 / (P["kb"] * h * h)
    g = P["g"]
    dmp = 1.0 / (1.0 + P["damp"] * h)
    rc = P["rc"]
    mus = P["mus"]
    muk = P["muk"]
    fz = P["floor"] + rc
    nb = P["nb"]
    npl = P["npl"]
    lam = [0.0] * (n - 1)
    lamh = [0.0] * (n - 1)
    br = [-1.0] * (n - 1)
    lb = [0.0] * m3
    hit = [-1.0] * n
    j = 0
    while j < nsub:
        u = (j + 1.0) / nsub
        i = 0
        while i < n:
            q = 3 * i
            if w[i] > 0:
                v[q] = v[q] * dmp
                v[q + 1] = v[q + 1] * dmp
                v[q + 2] = (v[q + 2] - g * h) * dmp
            p[q] = x[q] + v[q] * h
            p[q + 1] = x[q + 1] + v[q + 1] * h
            p[q + 2] = x[q + 2] + v[q + 2] * h
            i += 1
        k = 0
        while k < 4:
            if pins[k] >= 0:
                q = 3 * pins[k]
                p[q] = PIN0[3 * k] + (PIN[3 * k] - PIN0[3 * k]) * u
                p[q + 1] = PIN0[3 * k + 1] + (PIN[3 * k + 1] - PIN0[3 * k + 1]) * u
                p[q + 2] = PIN0[3 * k + 2] + (PIN[3 * k + 2] - PIN0[3 * k + 2]) * u
            k += 1
        i = 0
        while i < n - 1:
            lam[i] = 0.0
            lamh[i] = 0.0
            br[i] = -1.0
            i += 1
        i = 0
        while i < m3:
            lb[i] = 0.0
            i += 1
        it = 0
        while it < P["iters"]:
            i = 0
            while i < n - 1:
                a = 3 * i
                b = a + 3
                wa = w[i]
                wb = w[i + 1]
                ws = wa + wb
                if ws > 0:
                    dx = p[b] - p[a]
                    dy = p[b + 1] - p[a + 1]
                    dz = p[b + 2] - p[a + 2]
                    l = sqrt(dx * dx + dy * dy + dz * dz)
                    if l > 1e-12:
                        nx = dx / l
                        ny = dy / l
                        nz = dz / l
                        if l > l0:
                            C = l - l0 + F0 / kseg
                            at = asp
                            bn = 1.0
                        else:
                            C = l - l0
                            at = ah
                            bn = 0.0
                        if bn != br[i]:
                            lam[i] = 0.0
                            br[i] = bn
                        dl = (-C - at * lam[i]) / (ws + at)
                        lam[i] = lam[i] + dl
                        l2 = l + ws * dl
                        if l2 > lmax:
                            C2 = l2 - lmax
                            d2 = (-C2 - ah * lamh[i]) / (ws + ah)
                            lamh[i] = lamh[i] + d2
                            dl = dl + d2
                        p[a] = p[a] - wa * dl * nx
                        p[a + 1] = p[a + 1] - wa * dl * ny
                        p[a + 2] = p[a + 2] - wa * dl * nz
                        p[b] = p[b] + wb * dl * nx
                        p[b + 1] = p[b + 1] + wb * dl * ny
                        p[b + 2] = p[b + 2] + wb * dl * nz
                i += 1
            i = 1
            while i < n - 1:
                wa = w[i - 1]
                wb = w[i]
                wc = w[i + 1]
                ws = wa + 4.0 * wb + wc
                if ws > 0:
                    a = 3 * (i - 1)
                    b = a + 3
                    c = b + 3
                    tx = p[c] - p[a]
                    ty = p[c + 1] - p[a + 1]
                    tz = p[c + 2] - p[a + 2]
                    tt = tx * tx + ty * ty + tz * tz
                    cx = p[a] - 2.0 * p[b] + p[c]
                    cy = p[a + 1] - 2.0 * p[b + 1] + p[c + 1]
                    cz = p[a + 2] - 2.0 * p[b + 2] + p[c + 2]
                    if tt > 1e-24:
                        f = (cx * tx + cy * ty + cz * tz) / tt
                        cx = cx - f * tx
                        cy = cy - f * ty
                        cz = cz - f * tz
                    abi = ab * tt * 0.25 / (l0 * l0)
                    cc = [cx, cy, cz]
                    k = 0
                    while k < 3:
                        C = cc[k]
                        dl = (-C - abi * lb[b + k]) / (ws + abi)
                        lb[b + k] = lb[b + k] + dl
                        p[a + k] = p[a + k] + wa * dl
                        p[b + k] = p[b + k] - 2.0 * wb * dl
                        p[c + k] = p[c + k] + wc * dl
                        k += 1
                i += 1
            i = 0
            while i < n:
                if w[i] > 0:
                    q = 3 * i
                    if p[q + 2] < fz:
                        d = fz - p[q + 2]
                        p[q + 2] = fz
                        _cab_fric(p, x, q, 0.0, 0.0, 1.0, d, mus, muk)
                    k = 0
                    while k < nb:
                        _cab_box(p, x, q, P["boxes"][k], CB[k], rc, mus, muk)
                        k += 1
                    hit[i] = -1.0
                    k = 0
                    while k < npl:
                        if _cab_cyl(p, x, q, P["pulleys"][k], CP[k], rc) > 0:
                            hit[i] = k
                        k += 1
                i += 1
            it += 1
        K = K + 1
        if P["self"] > 0 and K % P["self"] == 0:
            r2 = 4.0 * rc * rc
            r1 = 2.0 * rc
            i = 0
            while i < n - 3:
                q = 3 * i
                k = i + 3
                while k < n:
                    q2 = 3 * k
                    dx = p[q2] - p[q]
                    dy = p[q2 + 1] - p[q + 1]
                    dz = p[q2 + 2] - p[q + 2]
                    if dx * dx < r2 and dy * dy < r2 and dz * dz < r2:
                        dd = dx * dx + dy * dy + dz * dz
                        ws = w[i] + w[k]
                        if dd < r2 and dd > 1e-24 and ws > 0:
                            l = sqrt(dd)
                            f = (r1 - l) / (ws * l)
                            p[q] = p[q] - w[i] * f * dx
                            p[q + 1] = p[q + 1] - w[i] * f * dy
                            p[q + 2] = p[q + 2] - w[i] * f * dz
                            p[q2] = p[q2] + w[k] * f * dx
                            p[q2 + 1] = p[q2 + 1] + w[k] * f * dy
                            p[q2 + 2] = p[q2 + 2] + w[k] * f * dz
                    k += 1
                i += 1
        i = 0
        while i < m3:
            v[i] = (p[i] - x[i]) / h
            x[i] = p[i]
            i += 1
        j += 1
    T = [0.0] * (n - 1)
    fmax = F0 + kseg * (lmax - l0)
    i = 0
    while i < n - 1:
        dx = x[3 * i + 3] - x[3 * i]
        dy = x[3 * i + 4] - x[3 * i + 1]
        dz = x[3 * i + 5] - x[3 * i + 2]
        l = sqrt(dx * dx + dy * dy + dz * dz)
        if l > lmax:
            T[i] = fmax - lamh[i] / (h * h)
        elif l > l0:
            T[i] = F0 + kseg * (l - l0)
        else:
            T[i] = -lam[i] / (h * h)
        i += 1
    return [x, v, T, hit, K]


def _cab_out(P, x, T, hit, CP, e1):
    n = P["n"]
    pins = P["pins"]
    s0 = 1 if pins[1] >= 0 else 0
    s1 = n - 3 if pins[2] >= 0 else n - 2
    L = 0.0
    zmin = 1e9
    i = 0
    while i < n:
        if i > 0:
            dx = x[3 * i] - x[3 * i - 3]
            dy = x[3 * i + 1] - x[3 * i - 2]
            dz = x[3 * i + 2] - x[3 * i - 1]
            L = L + sqrt(dx * dx + dy * dy + dz * dz)
        if x[3 * i + 2] < zmin:
            zmin = x[3 * i + 2]
        i += 1
    a = 3 * s0
    dx = x[a + 3] - x[a]
    dy = x[a + 4] - x[a + 1]
    dz = x[a + 5] - x[a + 2]
    l = sqrt(dx * dx + dy * dy + dz * dz)
    if l < 1e-12:
        l = 1e-12
    T0 = T[s0]
    f0 = [T0 * dx / l, T0 * dy / l, T0 * dz / l]
    a = 3 * s1
    dx = x[a] - x[a + 3]
    dy = x[a + 1] - x[a + 4]
    dz = x[a + 2] - x[a + 5]
    l = sqrt(dx * dx + dy * dy + dz * dz)
    if l < 1e-12:
        l = 1e-12
    T1 = T[s1]
    f1 = [T1 * dx / l, T1 * dy / l, T1 * dz / l]
    q = 3 * (n - 1)
    dx = x[q] - x[0]
    dy = x[q + 1] - x[1]
    dz = x[q + 2] - x[2]
    chord = sqrt(dx * dx + dy * dy + dz * dz)
    ext = min(max((L - P["L0"]) / (P["Lmax"] - P["L0"]), 0.0), 1.0)
    taut = 0.0
    i = 0
    while i < n - 1:
        dx = x[3 * i + 3] - x[3 * i]
        dy = x[3 * i + 4] - x[3 * i + 1]
        dz = x[3 * i + 5] - x[3 * i + 2]
        if dx * dx + dy * dy + dz * dz >= P["lmax"] * P["lmax"] * 0.98:
            taut = 1.0
        i += 1
    out = [T0, T1, f0[0], f0[1], f0[2], f1[0], f1[1], f1[2], L * 1000.0, chord * 1000.0, ext, taut,
           e1[0] * 1000.0, e1[1] * 1000.0, e1[2] * 1000.0, (zmin - P["rc"] - P["floor"]) * 1000.0]
    k = 0
    while k < P["npl"]:
        a = -1
        b = -1
        i = 0
        while i < n:
            if hit[i] == k:
                if a < 0:
                    a = i
                b = i
            i += 1
        tin = 0.0
        tout = 0.0
        wrap = 0.0
        if a >= 0:
            tin = T[max(a - 1, 0)]
            tout = T[min(b, n - 2)]
            M = CP[k]
            pl = P["pulleys"][k]
            gx = M[0] * pl[3] + M[1] * pl[4] + M[2] * pl[5]
            gy = M[3] * pl[3] + M[4] * pl[4] + M[5] * pl[5]
            gz = M[6] * pl[3] + M[7] * pl[4] + M[8] * pl[5]
            i = max(a - 1, 0)
            while i < min(b + 1, n - 2):
                ux = x[3 * i + 3] - x[3 * i]
                uy = x[3 * i + 4] - x[3 * i + 1]
                uz = x[3 * i + 5] - x[3 * i + 2]
                vx = x[3 * i + 6] - x[3 * i + 3]
                vy = x[3 * i + 7] - x[3 * i + 4]
                vz = x[3 * i + 8] - x[3 * i + 5]
                du = ux * gx + uy * gy + uz * gz
                dv = vx * gx + vy * gy + vz * gz
                ux = ux - du * gx
                uy = uy - du * gy
                uz = uz - du * gz
                vx = vx - dv * gx
                vy = vy - dv * gy
                vz = vz - dv * gz
                nu = sqrt(ux * ux + uy * uy + uz * uz) * sqrt(vx * vx + vy * vy + vz * vz)
                if nu > 1e-18:
                    wrap = wrap + _macos((ux * vx + uy * vy + uz * vz) / nu) * 180.0 / pi
                i += 1
        out = out + [tin, tout, wrap]
        k += 1
    return out
'''

JS_SIM = r'''
function _cab_I() { return [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]; }

function _cab_mm(A, B) {
  return [A[0] * B[0] + A[1] * B[3] + A[2] * B[6], A[0] * B[1] + A[1] * B[4] + A[2] * B[7], A[0] * B[2] + A[1] * B[5] + A[2] * B[8],
    A[3] * B[0] + A[4] * B[3] + A[5] * B[6], A[3] * B[1] + A[4] * B[4] + A[5] * B[7], A[3] * B[2] + A[4] * B[5] + A[5] * B[8],
    A[6] * B[0] + A[7] * B[3] + A[8] * B[6], A[6] * B[1] + A[7] * B[4] + A[8] * B[7], A[6] * B[2] + A[7] * B[5] + A[8] * B[8],
    A[0] * B[9] + A[1] * B[10] + A[2] * B[11] + A[9], A[3] * B[9] + A[4] * B[10] + A[5] * B[11] + A[10],
    A[6] * B[9] + A[7] * B[10] + A[8] * B[11] + A[11]];
}

function _cab_jrev(ax, ay, az, px, py, pz, deg) {
  const th = deg * pi / 180.0;
  const c = _mcos(th);
  const s = _msin(th);
  const k = 1.0 - c;
  const r0 = c + ax * ax * k;
  const r1 = ax * ay * k - az * s;
  const r2 = ax * az * k + ay * s;
  const r3 = ay * ax * k + az * s;
  const r4 = c + ay * ay * k;
  const r5 = ay * az * k - ax * s;
  const r6 = az * ax * k - ay * s;
  const r7 = az * ay * k + ax * s;
  const r8 = c + az * az * k;
  return [r0, r1, r2, r3, r4, r5, r6, r7, r8, px - (r0 * px + r1 * py + r2 * pz), py - (r3 * px + r4 * py + r5 * pz),
    pz - (r6 * px + r7 * py + r8 * pz)];
}

function _cab_jpri(ax, ay, az, d) { return [1, 0, 0, 0, 1, 0, 0, 0, 1, ax * d, ay * d, az * d]; }

function _cab_end(M, a, d, l0, o) {
  let px = M[0] * a[0] + M[1] * a[1] + M[2] * a[2] + M[9];
  let py = M[3] * a[0] + M[4] * a[1] + M[5] * a[2] + M[10];
  let pz = M[6] * a[0] + M[7] * a[1] + M[8] * a[2] + M[11];
  let dx = M[0] * d[0] + M[1] * d[1] + M[2] * d[2];
  let dy = M[3] * d[0] + M[4] * d[1] + M[5] * d[2];
  let dz = M[6] * d[0] + M[7] * d[1] + M[8] * d[2];
  if (o != null) {
    px = o[0]; py = o[1]; pz = o[2]; dx = o[3]; dy = o[4]; dz = o[5];
  }
  const dn = sqrt(dx * dx + dy * dy + dz * dz);
  if (dn > 1e-12) {
    dx = dx / dn; dy = dy / dn; dz = dz / dn;
  }
  return [px, py, pz, px + dx * l0, py + dy * l0, pz + dz * l0];
}

function _cab_fric(p, x, q, nx, ny, nz, d, mus, muk) {
  let tx = p[q] - x[q];
  let ty = p[q + 1] - x[q + 1];
  let tz = p[q + 2] - x[q + 2];
  const dn = tx * nx + ty * ny + tz * nz;
  tx = tx - dn * nx;
  ty = ty - dn * ny;
  tz = tz - dn * nz;
  const tl = sqrt(tx * tx + ty * ty + tz * tz);
  if (tl < mus * d) {
    p[q] = p[q] - tx;
    p[q + 1] = p[q + 1] - ty;
    p[q + 2] = p[q + 2] - tz;
  } else if (tl > 1e-15) {
    const f = min(muk * d / tl, 1.0);
    p[q] = p[q] - tx * f;
    p[q + 1] = p[q + 1] - ty * f;
    p[q + 2] = p[q + 2] - tz * f;
  }
  return 0;
}

function _cab_box(p, x, q, bx, M, rc, mus, muk) {
  const wx = p[q] - M[9];
  const wy = p[q + 1] - M[10];
  const wz = p[q + 2] - M[11];
  const lx = M[0] * wx + M[3] * wy + M[6] * wz - bx[0];
  const ly = M[1] * wx + M[4] * wy + M[7] * wz - bx[1];
  const lz = M[2] * wx + M[5] * wy + M[8] * wz - bx[2];
  const cx = min(max(lx, -bx[3]), bx[3]);
  const cy = min(max(ly, -bx[4]), bx[4]);
  const cz = min(max(lz, -bx[5]), bx[5]);
  const ex = lx - cx;
  const ey = ly - cy;
  const ez = lz - cz;
  const r = bx[6] + rc;
  const dd = ex * ex + ey * ey + ez * ez;
  if (dd >= r * r) { return 0; }
  let nx = 0.0;
  let ny = 0.0;
  let nz = 0.0;
  let d = 0.0;
  if (dd > 1e-24) {
    const e = sqrt(dd);
    nx = ex / e;
    ny = ey / e;
    nz = ez / e;
    d = r - e;
  } else {
    const hx = bx[3] - abs(lx);
    const hy = bx[4] - abs(ly);
    const hz = bx[5] - abs(lz);
    if (hx <= hy && hx <= hz) {
      nx = lx >= 0 ? 1.0 : -1.0;
      d = hx + r;
    } else if (hy <= hz) {
      ny = ly >= 0 ? 1.0 : -1.0;
      d = hy + r;
    } else {
      nz = lz >= 0 ? 1.0 : -1.0;
      d = hz + r;
    }
  }
  const gx = M[0] * nx + M[1] * ny + M[2] * nz;
  const gy = M[3] * nx + M[4] * ny + M[5] * nz;
  const gz = M[6] * nx + M[7] * ny + M[8] * nz;
  p[q] = p[q] + gx * d;
  p[q + 1] = p[q + 1] + gy * d;
  p[q + 2] = p[q + 2] + gz * d;
  _cab_fric(p, x, q, gx, gy, gz, d, mus, muk);
  return 1;
}

function _cab_cyl(p, x, q, pl, M, rc) {
  const wx = p[q] - M[9];
  const wy = p[q + 1] - M[10];
  const wz = p[q + 2] - M[11];
  const lx = M[0] * wx + M[3] * wy + M[6] * wz - pl[0];
  const ly = M[1] * wx + M[4] * wy + M[7] * wz - pl[1];
  const lz = M[2] * wx + M[5] * wy + M[8] * wz - pl[2];
  const s = lx * pl[3] + ly * pl[4] + lz * pl[5];
  if (abs(s) > pl[7]) { return 0; }
  const rx = lx - s * pl[3];
  const ry = ly - s * pl[4];
  const rz = lz - s * pl[5];
  const rl = sqrt(rx * rx + ry * ry + rz * rz);
  const r = pl[6] + rc;
  if (rl >= r * 1.02 || rl < 1e-15) { return 0; }
  if (rl >= r) { return 1; }
  const d = r - rl;
  const nx = rx / rl;
  const ny = ry / rl;
  const nz = rz / rl;
  const gx = M[0] * nx + M[1] * ny + M[2] * nz;
  const gy = M[3] * nx + M[4] * ny + M[5] * nz;
  const gz = M[6] * nx + M[7] * ny + M[8] * nz;
  p[q] = p[q] + gx * d;
  p[q + 1] = p[q + 1] + gy * d;
  p[q + 2] = p[q + 2] + gz * d;
  _cab_fric(p, x, q, gx, gy, gz, d, pl[8], pl[8]);
  return 1;
}

function _cab_zeros(m, v) {
  const a = [];
  let i = 0;
  while (i < m) { a[i] = v; i += 1; }
  return a;
}

function _cab_sim(P, X, V, PIN0, PIN, CB, CP, K, dt) {
  const n = P["n"];
  const w = P["w"];
  const pins = P["pins"];
  let nsub = floor(dt / P["hmax"] - 1e-9) + 1;
  if (nsub < 1) { nsub = 1; }
  const h = dt / nsub;
  const m3 = 3 * n;
  const x = _cab_zeros(m3, 0.0);
  const v = _cab_zeros(m3, 0.0);
  const p = _cab_zeros(m3, 0.0);
  let i = 0;
  while (i < m3) { x[i] = X[i]; v[i] = V[i]; i += 1; }
  if (PIN0 == null) { PIN0 = PIN; }
  const l0 = P["l0"];
  const lmax = P["lmax"];
  const kseg = P["kseg"];
  const F0 = P["F0"];
  const ah = P["ahard"] / (h * h);
  const asp = 1.0 / (kseg * h * h);
  const ab = 1.0 / (P["kb"] * h * h);
  const g = P["g"];
  const dmp = 1.0 / (1.0 + P["damp"] * h);
  const rc = P["rc"];
  const mus = P["mus"];
  const muk = P["muk"];
  const fz = P["floor"] + rc;
  const nb = P["nb"];
  const npl = P["npl"];
  const lam = _cab_zeros(n - 1, 0.0);
  const lamh = _cab_zeros(n - 1, 0.0);
  const br = _cab_zeros(n - 1, -1.0);
  const lb = _cab_zeros(m3, 0.0);
  const hit = _cab_zeros(n, -1.0);
  let j = 0;
  while (j < nsub) {
    const u = (j + 1.0) / nsub;
    i = 0;
    while (i < n) {
      const q = 3 * i;
      if (w[i] > 0) {
        v[q] = v[q] * dmp;
        v[q + 1] = v[q + 1] * dmp;
        v[q + 2] = (v[q + 2] - g * h) * dmp;
      }
      p[q] = x[q] + v[q] * h;
      p[q + 1] = x[q + 1] + v[q + 1] * h;
      p[q + 2] = x[q + 2] + v[q + 2] * h;
      i += 1;
    }
    let k = 0;
    while (k < 4) {
      if (pins[k] >= 0) {
        const q = 3 * pins[k];
        p[q] = PIN0[3 * k] + (PIN[3 * k] - PIN0[3 * k]) * u;
        p[q + 1] = PIN0[3 * k + 1] + (PIN[3 * k + 1] - PIN0[3 * k + 1]) * u;
        p[q + 2] = PIN0[3 * k + 2] + (PIN[3 * k + 2] - PIN0[3 * k + 2]) * u;
      }
      k += 1;
    }
    i = 0;
    while (i < n - 1) { lam[i] = 0.0; lamh[i] = 0.0; br[i] = -1.0; i += 1; }
    i = 0;
    while (i < m3) { lb[i] = 0.0; i += 1; }
    let it = 0;
    while (it < P["iters"]) {
      i = 0;
      while (i < n - 1) {
        const a = 3 * i;
        const b = a + 3;
        const wa = w[i];
        const wb = w[i + 1];
        const ws = wa + wb;
        if (ws > 0) {
          const dx = p[b] - p[a];
          const dy = p[b + 1] - p[a + 1];
          const dz = p[b + 2] - p[a + 2];
          const l = sqrt(dx * dx + dy * dy + dz * dz);
          if (l > 1e-12) {
            const nx = dx / l;
            const ny = dy / l;
            const nz = dz / l;
            let C = 0.0;
            let at = 0.0;
            let bn = 0.0;
            if (l > l0) {
              C = l - l0 + F0 / kseg;
              at = asp;
              bn = 1.0;
            } else {
              C = l - l0;
              at = ah;
              bn = 0.0;
            }
            if (bn != br[i]) {
              lam[i] = 0.0;
              br[i] = bn;
            }
            let dl = (-C - at * lam[i]) / (ws + at);
            lam[i] = lam[i] + dl;
            const l2 = l + ws * dl;
            if (l2 > lmax) {
              const C2 = l2 - lmax;
              const d2 = (-C2 - ah * lamh[i]) / (ws + ah);
              lamh[i] = lamh[i] + d2;
              dl = dl + d2;
            }
            p[a] = p[a] - wa * dl * nx;
            p[a + 1] = p[a + 1] - wa * dl * ny;
            p[a + 2] = p[a + 2] - wa * dl * nz;
            p[b] = p[b] + wb * dl * nx;
            p[b + 1] = p[b + 1] + wb * dl * ny;
            p[b + 2] = p[b + 2] + wb * dl * nz;
          }
        }
        i += 1;
      }
      i = 1;
      while (i < n - 1) {
        const wa = w[i - 1];
        const wb = w[i];
        const wc = w[i + 1];
        const ws = wa + 4.0 * wb + wc;
        if (ws > 0) {
          const a = 3 * (i - 1);
          const b = a + 3;
          const c = b + 3;
          const tx = p[c] - p[a];
          const ty = p[c + 1] - p[a + 1];
          const tz = p[c + 2] - p[a + 2];
          const tt = tx * tx + ty * ty + tz * tz;
          let cx = p[a] - 2.0 * p[b] + p[c];
          let cy = p[a + 1] - 2.0 * p[b + 1] + p[c + 1];
          let cz = p[a + 2] - 2.0 * p[b + 2] + p[c + 2];
          if (tt > 1e-24) {
            const f = (cx * tx + cy * ty + cz * tz) / tt;
            cx = cx - f * tx;
            cy = cy - f * ty;
            cz = cz - f * tz;
          }
          const abi = ab * tt * 0.25 / (l0 * l0);
          const cc = [cx, cy, cz];
          k = 0;
          while (k < 3) {
            const C = cc[k];
            const dl = (-C - abi * lb[b + k]) / (ws + abi);
            lb[b + k] = lb[b + k] + dl;
            p[a + k] = p[a + k] + wa * dl;
            p[b + k] = p[b + k] - 2.0 * wb * dl;
            p[c + k] = p[c + k] + wc * dl;
            k += 1;
          }
        }
        i += 1;
      }
      i = 0;
      while (i < n) {
        if (w[i] > 0) {
          const q = 3 * i;
          if (p[q + 2] < fz) {
            const d = fz - p[q + 2];
            p[q + 2] = fz;
            _cab_fric(p, x, q, 0.0, 0.0, 1.0, d, mus, muk);
          }
          k = 0;
          while (k < nb) {
            _cab_box(p, x, q, P["boxes"][k], CB[k], rc, mus, muk);
            k += 1;
          }
          hit[i] = -1.0;
          k = 0;
          while (k < npl) {
            if (_cab_cyl(p, x, q, P["pulleys"][k], CP[k], rc) > 0) { hit[i] = k; }
            k += 1;
          }
        }
        i += 1;
      }
      it += 1;
    }
    K = K + 1;
    if (P["self"] > 0 && K % P["self"] == 0) {
      const r2 = 4.0 * rc * rc;
      const r1 = 2.0 * rc;
      i = 0;
      while (i < n - 3) {
        const q = 3 * i;
        k = i + 3;
        while (k < n) {
          const q2 = 3 * k;
          const dx = p[q2] - p[q];
          const dy = p[q2 + 1] - p[q + 1];
          const dz = p[q2 + 2] - p[q + 2];
          if (dx * dx < r2 && dy * dy < r2 && dz * dz < r2) {
            const dd = dx * dx + dy * dy + dz * dz;
            const ws = w[i] + w[k];
            if (dd < r2 && dd > 1e-24 && ws > 0) {
              const l = sqrt(dd);
              const f = (r1 - l) / (ws * l);
              p[q] = p[q] - w[i] * f * dx;
              p[q + 1] = p[q + 1] - w[i] * f * dy;
              p[q + 2] = p[q + 2] - w[i] * f * dz;
              p[q2] = p[q2] + w[k] * f * dx;
              p[q2 + 1] = p[q2 + 1] + w[k] * f * dy;
              p[q2 + 2] = p[q2 + 2] + w[k] * f * dz;
            }
          }
          k += 1;
        }
        i += 1;
      }
    }
    i = 0;
    while (i < m3) {
      v[i] = (p[i] - x[i]) / h;
      x[i] = p[i];
      i += 1;
    }
    j += 1;
  }
  const T = _cab_zeros(n - 1, 0.0);
  const fmax = F0 + kseg * (lmax - l0);
  i = 0;
  while (i < n - 1) {
    const dx = x[3 * i + 3] - x[3 * i];
    const dy = x[3 * i + 4] - x[3 * i + 1];
    const dz = x[3 * i + 5] - x[3 * i + 2];
    const l = sqrt(dx * dx + dy * dy + dz * dz);
    if (l > lmax) {
      T[i] = fmax - lamh[i] / (h * h);
    } else if (l > l0) {
      T[i] = F0 + kseg * (l - l0);
    } else {
      T[i] = -lam[i] / (h * h);
    }
    i += 1;
  }
  return [x, v, T, hit, K];
}

function _cab_out(P, x, T, hit, CP, e1) {
  const n = P["n"];
  const pins = P["pins"];
  const s0 = pins[1] >= 0 ? 1 : 0;
  const s1 = pins[2] >= 0 ? n - 3 : n - 2;
  let L = 0.0;
  let zmin = 1e9;
  let i = 0;
  let dx = 0.0;
  let dy = 0.0;
  let dz = 0.0;
  while (i < n) {
    if (i > 0) {
      dx = x[3 * i] - x[3 * i - 3];
      dy = x[3 * i + 1] - x[3 * i - 2];
      dz = x[3 * i + 2] - x[3 * i - 1];
      L = L + sqrt(dx * dx + dy * dy + dz * dz);
    }
    if (x[3 * i + 2] < zmin) { zmin = x[3 * i + 2]; }
    i += 1;
  }
  let a = 3 * s0;
  dx = x[a + 3] - x[a];
  dy = x[a + 4] - x[a + 1];
  dz = x[a + 5] - x[a + 2];
  let l = sqrt(dx * dx + dy * dy + dz * dz);
  if (l < 1e-12) { l = 1e-12; }
  const T0 = T[s0];
  const f0 = [T0 * dx / l, T0 * dy / l, T0 * dz / l];
  a = 3 * s1;
  dx = x[a] - x[a + 3];
  dy = x[a + 1] - x[a + 4];
  dz = x[a + 2] - x[a + 5];
  l = sqrt(dx * dx + dy * dy + dz * dz);
  if (l < 1e-12) { l = 1e-12; }
  const T1 = T[s1];
  const f1 = [T1 * dx / l, T1 * dy / l, T1 * dz / l];
  const q = 3 * (n - 1);
  dx = x[q] - x[0];
  dy = x[q + 1] - x[1];
  dz = x[q + 2] - x[2];
  const chord = sqrt(dx * dx + dy * dy + dz * dz);
  const ext = min(max((L - P["L0"]) / (P["Lmax"] - P["L0"]), 0.0), 1.0);
  let taut = 0.0;
  i = 0;
  while (i < n - 1) {
    dx = x[3 * i + 3] - x[3 * i];
    dy = x[3 * i + 4] - x[3 * i + 1];
    dz = x[3 * i + 5] - x[3 * i + 2];
    if (dx * dx + dy * dy + dz * dz >= P["lmax"] * P["lmax"] * 0.98) { taut = 1.0; }
    i += 1;
  }
  const out = [T0, T1, f0[0], f0[1], f0[2], f1[0], f1[1], f1[2], L * 1000.0, chord * 1000.0, ext, taut,
    e1[0] * 1000.0, e1[1] * 1000.0, e1[2] * 1000.0, (zmin - P["rc"] - P["floor"]) * 1000.0];
  let k = 0;
  while (k < P["npl"]) {
    let ia = -1;
    let ib = -1;
    i = 0;
    while (i < n) {
      if (hit[i] == k) {
        if (ia < 0) { ia = i; }
        ib = i;
      }
      i += 1;
    }
    let tin = 0.0;
    let tout = 0.0;
    let wrap = 0.0;
    if (ia >= 0) {
      tin = T[max(ia - 1, 0)];
      tout = T[min(ib, n - 2)];
      const M = CP[k];
      const pl = P["pulleys"][k];
      const gx = M[0] * pl[3] + M[1] * pl[4] + M[2] * pl[5];
      const gy = M[3] * pl[3] + M[4] * pl[4] + M[5] * pl[5];
      const gz = M[6] * pl[3] + M[7] * pl[4] + M[8] * pl[5];
      i = max(ia - 1, 0);
      while (i < min(ib + 1, n - 2)) {
        let ux = x[3 * i + 3] - x[3 * i];
        let uy = x[3 * i + 4] - x[3 * i + 1];
        let uz = x[3 * i + 5] - x[3 * i + 2];
        let vx = x[3 * i + 6] - x[3 * i + 3];
        let vy = x[3 * i + 7] - x[3 * i + 4];
        let vz = x[3 * i + 8] - x[3 * i + 5];
        const du = ux * gx + uy * gy + uz * gz;
        const dv = vx * gx + vy * gy + vz * gz;
        ux = ux - du * gx;
        uy = uy - du * gy;
        uz = uz - du * gz;
        vx = vx - dv * gx;
        vy = vy - dv * gy;
        vz = vz - dv * gz;
        const nu = sqrt(ux * ux + uy * uy + uz * uz) * sqrt(vx * vx + vy * vy + vz * vz);
        if (nu > 1e-18) { wrap = wrap + _macos((ux * vx + uy * vy + uz * vz) / nu) * 180.0 / pi; }
        i += 1;
      }
    }
    out[16 + 3 * k] = tin;
    out[17 + 3 * k] = tout;
    out[18 + 3 * k] = wrap;
    k += 1;
  }
  return out;
}
'''


# ------------------------------------------------------------------ code generation (called by twincode.generate)
def _lit(v, lang):
    if v is None:
        return "None" if lang == "py" else "null"
    if isinstance(v, bool):
        return ("True" if v else "False") if lang == "py" else ("true" if v else "false")
    if isinstance(v, (int, float)):
        return repr(float(v)) if isinstance(v, float) else str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_lit(x, lang) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{json.dumps(k)}: {_lit(x, lang)}" for k, x in v.items()) + "}"
    raise ValueError(f"literal {v!r}")


def keys(c):
    i = c["id"]
    return {"x": f"cable:{i}:x", "v": f"cable:{i}:v", "pin": f"cable:{i}:pin", "k": f"cable:{i}:k",
            "end0": f"cable:{i}:end0", "end1": f"cable:{i}:end1"}


def init_entries(spec, lang):
    """'key': literal pairs added to init()'s state (the hidden cable state)."""
    out = []
    for c in spec.get("cables", []):
        P, M, x0, ph = params(spec, c)
        K = keys(c)
        out += [(K["x"], _lit(x0, lang)), (K["v"], _lit([0.0] * len(x0), lang)), (K["pin"], _lit(None, lang)),
                (K["k"], "0"), (K["end0"], _lit(None, lang)), (K["end1"], _lit(None, lang))]
    return out


def helpers(spec, lang):
    return (PY_SIM if lang == "py" else JS_SIM) if spec.get("cables") else ""


def step_tail(spec, names, lang, emit):
    """Lines at the end of step(): forward kinematics of the bodies the cables need, one solver call per cable,
    its outputs into the declared states. Returns (lines, extra return entries)."""
    py = lang == "py"
    ind = "    " if py else "  "
    end = "" if py else ";"
    let = "" if py else "let "
    q = json.dumps
    L, ret = [], []
    joints = {j["child"]: j for j in spec.get("joints", [])}
    jbyid = {j["id"]: j for j in spec.get("joints", [])}
    ctl = {c["joint"]: c for c in spec.get("controls", []) if c.get("joint")}
    eff = {}
    for e in spec.get("effects", []):
        if e.get("kind") == "joint":
            eff[e["target"]] = e
    done = {}

    def jval(jid):
        j = jbyid[jid]
        if jid in eff:
            e = eff[jid]
            nm = dict(names)
            nm["x"] = names[e["state"]]
            return emit(e.get("expr", "x"), nm, lang)
        if jid in ctl:
            c = ctl[jid]
            lo, hi = j["range"]
            r0, r1 = c.get("range", [0, 1])
            return f"({_lit(float(lo), lang)} + clamp(({names[c['id']]} - {_lit(float(r0), lang)}) / {_lit(float(r1 - r0) or 1.0, lang)}, 0.0, 1.0) * {_lit(float(hi - lo), lang)})"
        return _lit(float(j.get("rest", 0.0)), lang)

    def body(b):
        if b in done:
            return done[b]
        j = joints.get(b)
        v = f"_cab_B_{b}"
        if j is None:
            L.append(f"{ind}{let}{v} = _cab_I(){end}")
        else:
            par = body(j["parent"])
            ax = [float(a) for a in j.get("axis", [0, 0, 1])]
            na = math.sqrt(sum(a * a for a in ax)) or 1.0
            ax = [a / na for a in ax]
            rest = float(j.get("rest", 0.0))
            if j["type"] in ("revolute", "screw"):
                an = [float(a) * MM for a in j.get("anchor", [0, 0, 0])]
                Lj = f"_cab_jrev({', '.join(_lit(a, lang) for a in ax)}, {', '.join(_lit(a, lang) for a in an)}, {jval(j['id'])} - {_lit(rest, lang)})"
                if j["type"] == "screw":
                    pitch = float(j.get("pitch", 0.0)) * MM / 360.0
                    Lj = f"_cab_mm(_cab_jpri({', '.join(_lit(a, lang) for a in ax)}, ({jval(j['id'])} - {_lit(rest, lang)}) * {_lit(pitch, lang)}), {Lj})"
            elif j["type"] == "prismatic":
                Lj = f"_cab_jpri({', '.join(_lit(a, lang) for a in ax)}, ({jval(j['id'])} - {_lit(rest, lang)}) * {_lit(MM, lang)})"
            else:
                Lj = "_cab_I()"
            L.append(f"{ind}{let}{v} = _cab_mm({par}, {Lj}){end}")
        done[b] = v
        return v

    root = spec["bodies"][0]["id"]
    for c in spec.get("cables", []):
        P, M, x0, ph = params(spec, c)
        K = keys(c)
        cid = c["id"]
        L.append(f"{ind}{'#' if py else '//'} cable {cid}: XPBD rod, {P['n']} nodes (fablib.cable)")
        L.append(f"{ind}{let}_cab_P_{cid} = {_lit(P, lang)}{end}")
        ends = []
        for k, e in enumerate(c["ends"]):
            bv = body(e.get("body", root))
            a = [float(v) * MM for v in e["pos"]]
            dv = [float(v) for v in e.get("dir", [0, 0, 1])]
            ov = (f"(s[{q(K['end' + str(k)])}] if {q(K['end' + str(k)])} in s else None)" if py
                  else f"(s[{q(K['end' + str(k)])}] == null ? null : s[{q(K['end' + str(k)])}])")
            L.append(f"{ind}{let}_cab_e{k}_{cid} = _cab_end({bv}, {_lit(a, lang)}, {_lit(dv, lang)}, {_lit(P['l0'], lang)}, {ov}){end}")
            ends.append(f"_cab_e{k}_{cid}")
        e0, e1 = ends
        pin = f"[{e0}[0], {e0}[1], {e0}[2], {e0}[3], {e0}[4], {e0}[5], {e1}[3], {e1}[4], {e1}[5], {e1}[0], {e1}[1], {e1}[2]]"
        con = c.get("contact") or {}
        cb = "[" + ", ".join(body(b.get("body", root)) for b in con.get("boxes", [])) + "]"
        cp = "[" + ", ".join(body(b.get("body", root)) for b in con.get("pulleys", [])) + "]"
        L.append(f"{ind}{let}_cab_pin_{cid} = {pin}{end}")
        L.append(f"{ind}{let}_cab_CP_{cid} = {cp}{end}")
        L.append(f"{ind}{let}_cab_r_{cid} = _cab_sim(_cab_P_{cid}, s[{q(K['x'])}], s[{q(K['v'])}], s[{q(K['pin'])}], _cab_pin_{cid}, "
                 f"{cb}, _cab_CP_{cid}, s[{q(K['k'])}], dt){end}")
        L.append(f"{ind}{let}_cab_o_{cid} = _cab_out(_cab_P_{cid}, _cab_r_{cid}[0], _cab_r_{cid}[2], _cab_r_{cid}[3], _cab_CP_{cid}, {e1}){end}")
        for k, sid in enumerate(state_ids(c)):
            L.append(f"{ind}{names[sid]} = _cab_o_{cid}[{k}]{end}")
        ret += [(K["x"], f"_cab_r_{cid}[0]"), (K["v"], f"_cab_r_{cid}[1]"), (K["pin"], f"_cab_pin_{cid}"),
                (K["k"], f"_cab_r_{cid}[4]")]
        for k in ("end0", "end1"):
            ret.append((K[k], f"(s[{q(K[k])}] if {q(K[k])} in s else None)" if py else f"(s[{q(K[k])}] == null ? null : s[{q(K[k])}])"))
    return L, ret


# ------------------------------------------------------------------ build: bake the demo by running the script
def run_script(spec, py_src, fps=30, substeps=20, keys_=None, n=None, record=True):
    """The embedded Python, run exactly like tools/twin_runtime.run_python over the spec's scenario.
    Returns T, C {id: list}, X {id: list}, E {effect name: list}, K {cable effect name: [nodes per frame]}."""
    tr = _tools()
    from .twincode import effect_names
    init, step, effects = tr.load_python(py_src)
    ctl = [{"id": c["id"], "kind": c.get("kind", "slider"), "default": float(c.get("default", 0) or 0)} for c in spec.get("controls", [])]
    if keys_ is None:
        keys_ = {}
        for k in spec.get("scenario", []):
            keys_.setdefault(k["control"], []).append((float(k["t"]), float(k["value"])))
        keys_ = {c: sorted(v) for c, v in keys_.items()}
        end = max([t for v in keys_.values() for t, _ in v] + [0.0]) + 1.0
        n = tr.frames_for(end, fps) + 1                  # the shared frame-count convention
    enames = effect_names(spec)
    cab = [(nm, keys(next(c for c in spec["cables"] if c["id"] == e["target"]))["x"])
           for nm, e in zip(enames, spec.get("effects", [])) if e.get("kind") == "cable"]
    sids = [s["id"] for s in spec.get("state", [])]
    S = dict(init())
    dt = 1.0 / (fps * substeps)
    T, C, X, E, Kn = [], {c["id"]: [] for c in ctl}, {i: [] for i in sids}, {nm: [] for nm in enames}, {nm: [] for nm, _ in cab}
    kc = [(c, keys_.get(c["id"])) for c in ctl]
    t = 0.0
    for i in range(n):
        for _ in range(substeps if i else 1):
            S = step(S, {c["id"]: tr.control_at(c, k, t) for c, k in kc}, t, dt)
            if i:
                t += dt
        t = i / fps
        cv = {c["id"]: tr.control_at(c, k, t) for c, k in kc}
        T.append(t)
        for k, v in cv.items():
            C[k].append(v)
        for k in sids:
            X[k].append(float(S[k]))
        ev = effects(S, cv, t)
        for nm in enames:
            E[nm].append(float(ev.get(nm, 0.0)))
        if record:
            for nm, key in cab:
                Kn[nm].append([float(v) for v in S[key]])
    return T, C, X, E, Kn, S


def settle(spec, seconds=4.0, fps=30, substeps=20):
    """Runs the cables with every control at its default for `seconds` and stores the final nodes as each cable's
    `rest_nodes` (mm): init() then starts at equilibrium. Deterministic (the embedded Python)."""
    from . import twincode
    expand(spec)
    for c in spec.get("cables", []):
        c.pop("rest_nodes", None)
    py, _ = twincode.generate(spec)
    n = _tools().frames_for(seconds, fps) + 1
    *_, S = run_script(spec, py, fps, substeps, keys_={}, n=n, record=False)
    for c in spec.get("cables", []):
        c["rest_nodes"] = [round(v / MM, 4) for v in S[keys(c)["x"]]]
    return spec


def write_usd(stage, root, spec, looks, effect_prims, K, n_frames):
    """The cable meshes (/<Obj>/Cables/<id>): fixed topology in the main layer; the points (rest + one sample per
    `sample_every` frames and the last) in a binary replay sublayer <id>_cable_replay.usdc next to the main layer (keeps
    the usda small; the replay layer is the reference truth the runtimes reproduce). Rels and twin:cable:* on the effects."""
    from pxr import Gf, Sdf, Usd, UsdGeom, UsdShade, Vt
    tr = _tools()
    UsdGeom.Scope.Define(stage, f"{root}/Cables")
    by_id = {c["id"]: c for c in spec.get("cables", [])}
    rl = stage.GetRootLayer()
    rpath = os.path.join(os.path.dirname(rl.realPath), f"{spec['id']}_cable_replay.usdc")
    if os.path.exists(rpath):
        os.remove(rpath)
    rep = Sdf.Layer.CreateNew(rpath)
    fps = stage.GetTimeCodesPerSecond()        # same time codes as the main layer (a 24 tcps default would rescale)
    rep.timeCodesPerSecond = fps
    rep.framesPerSecond = stage.GetFramesPerSecond()
    rep.startTimeCode, rep.endTimeCode = 0, max(n_frames - 1, 0)
    rel = os.path.basename(rpath)
    if rel not in list(rl.subLayerPaths):
        rl.subLayerPaths.append(rel)
    todo = []
    for nm, e in zip(effect_prims, spec.get("effects", [])):
        if e.get("kind") != "cable":
            continue
        c = by_id[e["target"]]
        P, M, x0, ph = params(spec, c)
        mp = f"{root}/Cables/{c['id']}"
        mesh = UsdGeom.Mesh.Define(stage, mp)
        counts, idx = tr.cable_topology(M)
        mesh.CreateFaceVertexCountsAttr(Vt.IntArray(counts))
        mesh.CreateFaceVertexIndicesAttr(Vt.IntArray(idx))
        mesh.CreateSubdivisionSchemeAttr("none")
        mat = c.get("material")
        if mat and mat in looks:
            UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(looks[mat])
        pr = mesh.GetPrim()
        pr.CreateAttribute("fab:role", Sdf.ValueTypeNames.String).Set("cable")
        pr.CreateAttribute("fab:desc", Sdf.ValueTypeNames.String).Set(str(c.get("desc", "")))
        pr.CreateAttribute("fab:collide", Sdf.ValueTypeNames.Bool).Set(False)
        pr.CreateAttribute("fab:cable", Sdf.ValueTypeNames.String).Set(json.dumps(declaration(spec, c)))
        pr.CreateAttribute("fab:cable:replay", Sdf.ValueTypeNames.Asset).Set(Sdf.AssetPath(rel))
        ep = stage.GetPrimAtPath(f"{root}/Function/Effects/{nm}")
        if ep:
            ep.CreateRelationship("fab:target").SetTargets([Sdf.Path(mp)])
            meta(ep, spec, c)
        todo.append((mp, M, x0, K.get(nm) or []))
    with Usd.EditContext(stage, rep):
        for mp, M, x0, frames in todo:
            pa = UsdGeom.Mesh(stage.GetPrimAtPath(mp)).CreatePointsAttr()
            pa.Set(Vt.Vec3fArray([Gf.Vec3f(*q) for q in tr.cable_points(M, x0)]))
            every = max(int(M["sample_every"]), 1)
            for i, xs in enumerate(frames):
                if i % every == 0 or i == len(frames) - 1:
                    pa.Set(Vt.Vec3fArray([Gf.Vec3f(*q) for q in tr.cable_points(M, xs)]), i)
    rep.Save()


def declaration(spec, c):
    """What a physics engine / viewer needs about a cable, read from the USD (fab:cable on the mesh prim)."""
    P, M, x0, ph = params(spec, c)
    return {"id": c["id"], "ends": c["ends"], "nodes": P["n"], "keys": keys(c), "mesh": M,
            "physics": {"rest_length_m": ph["L0"], "max_length_m": ph["Lmax"], "segment_rest_m": P["l0"],
                        "segment_max_m": P["lmax"], "axial_k_N_m": ph["k"], "segment_k_N_m": P["kseg"],
                        "pretension_N": ph["F0"], "bending_EI_Nm2": ph["EI"], "mass_kg": ph["mass"],
                        "contact_radius_m": ph["rc"], "damping_1_s": P["damp"], "mu_s": P["mus"], "mu_k": P["muk"],
                        "substep_s": P["hmax"], "iterations": P["iters"]},
            "states": state_ids(c)}


def meta(ep, spec, c):
    """twin:cable:* on a cable effect prim (read by the runtimes)."""
    from pxr import Sdf
    P, M, x0, ph = params(spec, c)
    ep.CreateAttribute("twin:cable:key", Sdf.ValueTypeNames.String).Set(keys(c)["x"])
    ep.CreateAttribute("twin:cable:mesh", Sdf.ValueTypeNames.String).Set(json.dumps(M))
    ep.CreateAttribute("twin:cable:id", Sdf.ValueTypeNames.String).Set(c["id"])
