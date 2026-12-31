# The package convert.py writes

```
<id>/
  <id>.usda            the function: /<id>/Function (open this file; it sublayers the scene)
  <id>_scene.usdc      the source flattened, in metres and Z up
  textures/            the textures the source's materials use
  <id>.usdz            the same object in one file
  spec.json            the plan as converted (controls, states, laws, effects, bodies, joints, origin, licence)
  README_EN.txt        origin, licence, changes, bodies, joints, controls, states, laws
  mcp.json             how to start this object as an MCP server (file names only: give twin_mcp.py its full path)
  data/convert_report.json   what was done, counts, the source's box
```

## Inside the USD

```
/<id>                         Xform, default prim, kind = component
  /Asset                      the source's prims, under ONE matrix (units and axis). Materials stay where they were.
  /Bodies/<body>              one Xform per moving body; the viewer writes its xformOp:transform
     /rest_<prim>             holds the prim at its rest place (its old parent's transform, in metres)
        /<prim>               the source's prim, untouched
  /Joints/<joint>             fab:type (revolute | prismatic | fixed), physics:body0 / body1 (relationships),
                              physics:localPos0 (anchor, m), physics:localRot0 (turns +X onto the axis),
                              physics:lowerLimit / upperLimit (deg; metres for prismatic), fab:rest
  /Function                   twin:api, twin:script:python, twin:script:js, twin:script:sha256,
                              twin:doc:* (summary, howto, laws, states, limits, sources), twin:examples,
                              twin:mcp:manifest, twin:version, twin:license, twin:attribution, twin:modified
     /Controls/<c>            fab:kind, fab:label, fab:range, fab:value, twin:default, fab:joint (rel)
     /State/<s>               fab:unit, fab:desc, twin:init, twin:min, twin:max
     /Behaviors/<b>           fab:kind (set | lag | ode), fab:expr, fab:tau, fab:target (rel)
     /Effects/<e>             fab:kind, fab:expr, fab:state (rel), fab:target (rel: a joint, material, light or prim)
```

A reader that knows nothing about Kami sees a normal USD: `twin:*` and `fab:*` are custom attributes it ignores.
A source path `/World/Thing/lid` is found at `/<id>/Asset/World/Thing/lid`, or under `/<id>/Bodies/...` if it moves.

## Running the object without a viewer

```bash
python scripts/engine/twin_runtime.py <id>.usda --list                     controls, states, effects
python scripts/engine/twin_runtime.py <id>.usda --out RUN --script "set door 90 over 1; wait 2"
                                                    RUN/twin_anim.usda (the motion), twin_final.usda, state.csv
python scripts/pose.py <dir> --script "..."         where each body ends up, as numbers
python scripts/engine/twin_mcp.py <id>.usda                                MCP server on stdio (tools: press_*, set_*,
                                                                           toggle_*, get_state, ask, describe, run_script)
```

## Using it elsewhere

- Kami web viewer: serve the folder over HTTP and open the object by its id.
- Blender and Unreal: the Kami plugins import the package and expose its controls.
- Any USD tool: opens as a static asset in its rest pose.
