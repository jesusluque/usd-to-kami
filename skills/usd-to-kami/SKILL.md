---
name: usd-to-kami
description: Convert any USD file (.usd, .usda, .usdc, .usdz) into a Kami object - a USD that also carries how the thing works (bodies that move, joints, controls, states, laws, effects, documentation and an MCP manifest), so it can be operated in the Kami viewer, Blender, Unreal or by an AI agent. The geometry, materials and textures are carried as they are; only function is added. Use this skill whenever the user wants to make a USD or 3D asset interactive, functional, operable or "a kami", add logic/behaviour/controls/joints/articulation to a USD, import an asset (SimReady, Omniverse, Sketchfab, Blender export, scan) into Kami or thekamiproject, turn a static model into a digital twin, or asks why a converted Kami object does not move - even if they do not say "Kami" but have a USD and want it to do something.
compatibility: Python 3.9+ with usd-core, numpy and pillow (pip install usd-core numpy pillow); Node.js 18+. Runs anywhere those run (Claude Code, Cowork, OpenAI Codex, a code-execution sandbox with pip).
---

# USD to Kami

A Kami object is an ordinary USD package that, besides its shape, carries **its function**: what a person can
operate (controls), what it has inside (states), the laws that join them (behaviors) and how that shows (effects:
joints that turn, lamps that light). The function is stored in the file itself, as two equivalent scripts (Python
and JavaScript), with its documentation and an MCP manifest, so any reader - the web viewer, Blender, Unreal, an
agent - runs the same object.

This skill converts a USD somebody else made into one. Two rules shape everything:

1. **The look is not yours to improve.** Meshes, UVs, materials and textures go through as they are: no remodelling,
   no retexturing, no decimation, no "fixing" proportions. The user asked for function, and the asset usually has an
   author and a licence. The only changes allowed are the ones Kami needs to read the file, and each is written down
   (see "What the converter changes").
2. **The function must be true.** You work out how the real thing works and write that - a pedal that lifts a lid
   through a rod, not a slider called "lid angle". What you cannot know, you ask or leave out and say so.

## The three steps

Scripts are in `scripts/` (run them with a Python that has `pxr`; if `import pxr` fails, `pip install usd-core numpy
pillow` first, in a virtual environment if the system Python is managed).

### 1. Look at what the file holds

```bash
python scripts/inspect_usd.py FILE.usd --draft-plan plan.json --id my_object
```

It prints JSON, **everything in the frame Kami uses (metres, Z up)** whatever the file's own units and axis: size,
the tree of parts with their boxes and materials, lights, the physics the file already has (rigid bodies, joints with
anchor, axis and limits) and warnings. Read the warnings; they say what will not carry (skinned deformation,
animation, UDIM, MDL-only materials) and whether the object is one level down (`--root /World/Thing`).

The report is in the kami frame: metres, Z up, the root prim's origin at the origin. The root's own rotation and
scale are kept (they are how the object stands); if the object comes out lying down, the file's `upAxis` does not
say how the model was really built - fix that in the file or pick another `--root`.

Each part also has an `origin` (where the prim's own origin sits) and any `customData` its author left. Modellers
often put a moving part's origin on its pivot and sometimes say the axis there: use them as the joint's anchor and
axis when they are given, then verify with `pose.py` as below - a stated axis can still be wrong.

Before planning, form a picture of the object: what is it, which parts would a person touch, which parts move as a
consequence. Part names and boxes usually tell (a thin wide box on top of a bin is its lid; a small box low at the
front is its pedal). If you can render or the user gave a picture, use it. If a part's role is unclear and it matters,
ask the user - a short question beats a wrong mechanism.

Also settle the **licence**: who made the file and under what terms. If the file or the user does not say, ask. Never
make one up; an unknown licence is written as unknown and the user is told the object cannot be published as is.

### 2. Write the plan

`--draft-plan` gives a starting `plan.json` with one control per joint the asset declares. That draft is a puppet:
your job is to turn it into the real mechanism. Read `references/plan.md` for every field, and
`references/mechanisms.md` for how common mechanisms are written as laws (spring-return button, latch, linkage, soft
close, motors, lamps, timers). Decide:

- **bodies**: the prims that move as one piece. Only what moves; the rest is the base.
- **joints**: keep the asset's own (carried automatically, kinematic). Add the ones it lacks, reading the anchor off
  the part boxes: a lid hinges at the back edge of its box, a door at the edge opposite its handle, a knob about its
  centre. Ranges are mechanical limits, in degrees or millimetres.
- **controls**: what a person operates - a `button` (held), a `toggle` (stays) or a `slider`. A door is pulled (a
  slider); a pedal is stepped on (a button); a switch is a toggle.
- **state, behaviors, effects**: the chain control → position → consequence. Parts take time (`lag`), motors have
  speed (`ode`), dependent parts follow the position of what drives them, not the control.
- **examples**: at least the ones that prove the mechanism ("does the lid open while I hold the pedal?"), with the
  values you expect.
- **limits**: what is not modelled and which figures are typical values rather than this object's own.

Why so much care: a converted object with one slider per joint looks finished and teaches nothing; worse, an agent
operating it learns a world where lids open by themselves. The value of a Kami object is that it behaves.

If the object has nothing to operate (a statue, a rock), say so: the plan has no controls, and the object carries
its size, origin and documentation only. Do not invent functions to fill it.

### 3. Convert, check, look

```bash
python scripts/convert.py FILE.usd --plan plan.json --out OUT [--root /World/Thing]
python scripts/check.py OUT/my_object --source FILE.usd [--root /World/Thing]
```

`convert.py` refuses to write an object whose examples do not give the same result in Python and JavaScript, or whose
rest pose moved. `check.py` then verifies the package: every control changes something, joints stay within limits,
effects point at real prims, the rest box and geometry count equal the source's, textures are inside the package.
Fix the plan until `check.py` passes with no FAIL, and read its WARNs.

Passing the checker means the object is consistent, not that it is right: a lid that swings down into the bin passes
every check. So look at it moving. Without a viewer:

```bash
python scripts/pose.py OUT/my_object --script "hold pedal 2" --duration 1.5
```

prints, for each body, the point that travelled farthest (where it was and how far it went: the free end of a lever,
the rim of a wheel), and the box of its points at rest and at the end. Read it against common sense:
the lid's top must go **up**, a door's free edge must come **forward** (towards -Y if that is the front), a pressed
pedal goes **down**, a drawer comes out of its cabinet, a child body follows its parent. The usual mistakes all show
here: an axis the wrong way round (flip it), an anchor in the middle of the part instead of at its hinge edge, a
handle left behind (add its prim to the body). A wheel or knob turning about its true axis keeps its box almost
unchanged; if the box swells, the axis is off. Do this for every control before calling the object done.
`--keep RUN` leaves the posed USD to open or render. If the user has the Kami viewer, it loads `OUT/my_object/`
served over HTTP, which is the best look of all.

## What to deliver

The folder `OUT/<id>/` (see `references/package.md` for each file): `<id>.usda` + `<id>_scene.usdc` + `textures/`,
`<id>.usdz` in one file, `spec.json`, `README_EN.txt`, `mcp.json` (run the object as an MCP server:
`python scripts/engine/twin_mcp.py OUT/<id>/<id>.usda`), `data/convert_report.json`.

The package carries nothing about the machine it was made on: no folders, no user name (`mcp.json` names its two
files only; the full command for this machine is the `mcp_command` that `convert.py` prints). Keep it that way: do
not put in the plan's `notes`, `desc` or `summary` how the object was made (tools, models, time, cost), and if the
source's prims carry such `customData`, say so to the user. `check.py` warns when it finds either.

Tell the user, briefly:
- what the object does now (controls and what each causes), in words, not a dump of the plan;
- what was changed in the file (from the report's `changes`) and that the look is otherwise the source's;
- what you assumed (typical figures, guessed roles) and what you left out;
- the licence it carries, and whether that allows publishing.

## What the converter changes (and nothing else)

- Units and axis: one matrix on `/<id>/Asset` brings the file to metres and Z up. No mesh point is touched.
- Composition: references, payloads, variants and instances are flattened into one layer; transform ops become one
  matrix per prim. Same picture, plainer file.
- Moving prims are re-homed under `/<id>/Bodies/<body>/`, each kept at its rest place, so the viewer can move them.
- The asset's physics joints are copied as kinematic joints under `/<id>/Joints`; the originals stay in the file.
- A material with no UsdPreviewSurface (MDL or MaterialX only) gets a plain one built from its own inputs, because
  the readers need one. This does simplify how that material looks outside its original renderer: tell the user.
- Animation is dropped (the default pose stays); what moved must come back as joints and laws.
- Textures are copied unchanged into `textures/` (`--max-texture N` shrinks them only if the user asks for a
  lighter package).

## When things go wrong

- *"the plan names /X, which is not in the file"*: use the paths `inspect_usd.py` printed (the source's, not the
  converted file's).
- *"examples failed"*: the message shows expected and obtained values. Either the law is wrong or the expectation
  was; work out which by hand before changing either. `duration` ends a run while a button is still held.
- *check: "X changes nothing"*: the control reaches no effect. A missing behavior, or an effect reading the wrong
  state.
- *check: joint out of range*: the law lets the state pass the joint's limits; give the state `min`/`max` or fix the
  expression.
- A part moves but its neighbour does not: add the neighbour's prim to the same body.
- The lid and the body are one mesh: it cannot be split without changing geometry. Tell the user; offer to convert
  with that part still, or ask for a file where it is a separate prim.
- Hundreds of parts and no names: group by box and material, propose the bodies to the user before converting.

## Reference files

- `references/plan.md` - every field of plan.json, the expression language, effects table, and `cables` (a cord
  that must follow two parts). Read before writing a plan.
- `references/mechanisms.md` - recipes for real mechanisms as laws. Read when the object has anything beyond a
  free-moving joint.
- `references/SPEC.md` - the kami object specification itself (package layout, the Function prim, the execution
  contract, ports, sound, MCP, scenes). The format the converter writes; read it when a question is about what a kami
  object is or must contain, or when the user wants something the plan does not cover (ports, sound, scenes) so you
  can say what it would take.
- `references/package.md` - what each file of the result is and how the object is laid out inside the USD. Read when
  the user asks about the output or something downstream cannot read it.
