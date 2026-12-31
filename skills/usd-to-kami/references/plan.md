# The plan (plan.json)

`convert.py` does what the plan says and nothing else. Paths of prims are always **the source file's paths**
(as `inspect_usd.py` prints them); positions are in the **kami frame** that `inspect_usd.py` reports: metres, Z up,
relative to the object's root prim.

## Contents
- [Top level](#top-level)
- [bodies](#bodies) · [joints](#joints)
- [controls](#controls) · [state](#state) · [behaviors](#behaviors) · [effects](#effects)
- [cables](#cables-optional): a cord that follows two parts
- [Expressions](#expressions)
- [examples, readout, limits, notes](#documentation)
- [A complete plan](#a-complete-plan)

## Top level

```json
{"id": "desk_lamp", "name": "Desk lamp",
 "summary": "One or two sentences: what it is and what it does.",
 "source": {"author": "", "url": "", "license": "CC-BY-4.0", "license_url": "", "attribution": "Desk lamp by X, CC BY 4.0"},
 "bodies": [], "joints": [], "controls": [], "state": [], "behaviors": [], "effects": [],
 "examples": [], "readout": [], "limits": [], "notes": [], "sources": []}
```

- `id`: lowercase letters, digits and `_`. It names the folder, the files and the root prim.
- `source`: whose the file is and under what licence. Ask the user when the file does not say; never invent a licence.
  It is written into the object (`twin:license`, `twin:attribution`) and the README.
- `asset_joints` (default `true`): carry the UsdPhysics revolute and prismatic joints the file already has. A plan
  joint with the same id overrides the asset's (to fix a range, for instance).
- `summary_es`: optional Spanish summary.

## bodies

A body is a group of prims that moves as one rigid piece.

```json
{"id": "lid", "prims": ["/World/Bin/lid", "/World/Bin/lid_handle"]}
```

- List only what **moves**. Everything else stays where it is and is the base (`parent: null` in a joint).
- A prim inside another body's prim can be its own body (an upper arm inside a lower arm): the converter takes it out,
  so the two no longer move together unless a joint chains them (`parent: "lower_arm"`).
- The smallest thing that can move is a prim. If the lid and the body are one mesh, it cannot be split here without
  changing the geometry: say so to the user instead of faking it.
- Bodies named by the asset's own joints are made automatically, named after the prim.

## joints

```json
{"id": "j_lid", "type": "revolute", "parent": null, "child": "lid",
 "anchor": [0, 0.12, 0.312], "axis": [1, 0, 0], "range": [0, 75], "rest": 0}
```

- `type`: `revolute` (range in degrees), `prismatic` (range in **millimetres**) or `fixed`.
- `anchor`: a point on the axis, metres, kami frame. Read it off the boxes `inspect_usd.py` prints: a lid hinges at
  the back edge of its box, a door at the side edge opposite its handle, a knob about the centre of its box.
- `axis`: direction; the sign decides which way positive values turn (right-hand rule about the axis). If a part
  moves the wrong way in the viewer, flip the axis or the sign in the effect's `expr`, not the geometry.
- `range`: mechanical limits. 0 is always the pose the file was modelled in (`rest` shifts what value that pose has,
  rarely needed).
- One moving joint per body. A chain is parent → child → grandchild.
- `pitch` (mm per turn) on a revolute makes a screw.

## controls

What a person touches.

```json
{"id": "power", "kind": "toggle", "label": "POWER", "range": [0, 1], "default": 0, "joint": "j_switch",
 "desc": "rocker switch on the base"}
```

- `kind`: `button` (held: 1 while pressed, back to default on release), `toggle` (stays where it is put) or
  `slider` (continuous; for a selector with steps, round it in the law: `floor(sel + 0.5)`).
- `joint` (optional): the joint whose part **is** this control; clicking that part in the viewer operates it.
- `label` is what is printed on the object, or the part's plain name.

## state

Every quantity the object has: positions, speeds, levels, on/off.

```json
{"id": "lid_deg", "unit": "deg", "init": 0, "min": 0, "max": 75, "desc": "lid opening"}
```

`min`/`max` clamp it at every step. `unit: "bool"` marks a 0/1 state.

## behaviors

One law per state, evaluated in order, 600 times a second.

| kind | meaning | fields |
|---|---|---|
| `set` | state = expr | `expr` |
| `lag` | state follows expr with a time constant (s); `tau_off` when falling | `expr`, `tau`, `tau_off` |
| `ode` | d(state)/dt = expr | `expr` |

```json
{"id": "b_lid", "target": "lid_deg", "kind": "lag", "tau": 0.1, "tau_off": 0.9,
 "expr": "75 * (-pedal_deg / 14)", "desc": "a rod links pedal and lid; a damper slows the closing"}
```

`desc` says **why** (the mechanism, and where the figure comes from). It ends up in the object's documentation.

## effects

How a state shows.

| kind | target | what it does | extra |
|---|---|---|---|
| `joint` | joint id | sets the joint (deg or mm) | |
| `emissive` | material prim path | emission = color × value | `color` "#rrggbb", `nits` |
| `color` | material prim path (untextured) | base colour = `color` × value | `color` |
| `visibility` | prim path | shown when value > 0.5 | |
| `light` | UsdLux light prim path | intensity × value | |
| `scale` | mesh prim path | height scaled by value (a liquid level) | |
| `material_param` | material prim path | a UsdPreviewSurface input = value | `param` e.g. "opacity" |

```json
{"kind": "emissive", "target": "/Lamp/Materials/bulb", "state": "light", "expr": "x", "color": "#ffd9a0", "nits": 4000}
```

`expr` maps the state (called `x`) to the value; it may use other states and controls by id.

## cables (optional)
A cord, a lead or a strap that hangs between two parts and must follow them (a handset cord, a lamp's flex). The
object simulates it itself, the same in Python and JavaScript, and draws it as a tube that is new geometry: the only
thing the conversion ever adds. Use it only when a cable has to follow a moving part.

```json
"cables": [{"id": "cord", "desc": "handset cord", "wire_d_mm": 2, "color": [0.75, 0.72, 0.6],
            "coil": {"od_mm": 12, "turns": 50},
            "ends": [{"body": null, "dir": [0, 1, 0]}, {"body": "handset", "dir": [0, 1, -0.3]}],
            "path": [[-0.02, 0.10, 0.03], [-0.06, 0.16, 0.01], [-0.14, 0.14, 0.01], [-0.115, 0.07, 0.02]],
            "hide": ["/Phone/cord_mesh"]}]
```
- `path`: the centreline at rest, metres, kami frame, first point at end 0 and last at end 1. Its length is the
  cable's length (give `length_mm` to say otherwise); it settles under gravity before the first frame.
- `ends`: the body each end is fixed to (`null` = the part that stands still) and the direction the cable leaves it.
- `wire_d_mm`: thickness. `coil` (`od_mm`, `turns`) makes it a retractile spiral whose turns open when pulled;
  leave it out for a straight cable. `"ramp_turns": 6` lets the spiral open gradually over six turns at each end
  (a real cord has plain ends); truly straight tails are not drawn yet.
- `settle_s` (default 4): seconds it is left to hang before the first frame. It is most of the conversion time
  (a few seconds per cable); `0` starts from `path` as given, right when the path already is the hanging shape.
- Keep each end at least half the coil's `od_mm` (or half `wire_d_mm`) above the floor: the two nodes at an end are
  fixed, so an end lower than that shows as a negative `<id>_clear`, not as a cable that sank.
- `hide`: the source's own prims that drew the cable and cannot follow; they are made invisible, not deleted. A
  cable baked into the body's mesh cannot be hidden: say so in `notes`.
- It adds states `<id>_len`, `<id>_chord`, `<id>_ext`, `<id>_taut`, `<id>_T0`, `<id>_T1` … (length, straight
  distance, extension 0..1, tension at each end), usable in laws and examples: `"expect": {"cord_taut": 0}`.

## Expressions

Arithmetic, comparisons, `a if cond else b`, `and`/`or`/`not`, state and control ids, `t` (s), `dt`, and:
`min max abs pow exp log sqrt sin cos tanh asin acos atan floor clamp(x, lo, hi) lerp(a, b, k) smoothstep(a, b, x)
step(x)` (1 when x > 0) and the constants `pi nan inf`. Trigonometry is in radians. Nothing else: no imports, no
attributes, no strings. The same expression is compiled to Python and to JavaScript and must give the same number.

## Documentation

```json
"examples": [{"question_en": "Does the lid open while I hold the pedal?", "script": "hold pedal 2", "duration": 1.5,
              "expect": {"open": 1}}],
"readout": [{"state": "light", "en": "Light at {light:.0%}.", "es": "Luz al {light:.0%}."}],
"limits": ["The closing time is a typical soft-close figure, not measured on this bin."],
"notes": ["Hold the pedal: the lid falls back when you let go."]
```

- An example is a question, a script of actions and the state values expected at the end (`tol` optional). Scripts:
  `press c [s]`, `hold c s`, `set c v [over s]`, `toggle c`, `release c`, `wait s`, separated by `;`. With `duration`
  the run ends there instead of after the script. Write the ones that prove the mechanism (pedal → lid), with the
  values you expect; the converter runs them in Python and JavaScript and refuses to write the object if they
  disagree. It adds automatic ones up to three.
- `limits`: what the object does not model, and every figure that is a typical value and not this object's own.

## A complete plan

`references/examples/simready_pedal_bin.plan.json` (a real NVIDIA SimReady asset: its own two loose joints are kept
and a law links them; bodies only name the prims the asset's joints move), `references/examples/pedal_bin.plan.json` (pedal → lid through a rod, soft close; the source has no physics and its
object is one level down, `--root /World/PedalBin`) and `references/examples/desk_lamp.plan.json` (three chained arm
joints, a rocker switch, a bulb that warms up, the file's own light).
