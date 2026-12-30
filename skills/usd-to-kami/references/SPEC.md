<!-- Copy of thekamiproject's docs/SPEC.md (0.9.0), 2026-12-30. The source of truth is https://thekamiproject.org/SPEC.html -->
# kami object specification

Version: SPEC 0.9.0. Each package carries its own semver version.

A kami object is **a valid USD package**. Any USD tool that knows nothing about kami opens it and gets correct
geometry, materials, physics and finishes. kami only **adds** namespaced attributes (`twin:*`, `fab:*`) that readers
who don't know them ignore. Nothing USD already defines is redefined.

```mermaid
flowchart TB
    A["OpenUSD core<br/><small>prims, layers, composition, variants · usda / usdc / usdz</small>"]
    B["Standard schemas<br/><small>UsdGeom · UsdShade + MaterialX (OpenPBR) · UsdPhysics · UsdLux</small>"]
    C["kami profile<br/><small>Z-up, metres, defaultPrim · Looks / Bodies / Joints / Function · colorway variantSet</small>"]
    D["kami extension<br/><small>twin:* on Function (logic, docs, MCP, ports, sound) · fab:* (springs, friction, cables)</small>"]
    E["Players<br/><small>kami web viewer · node compositor · GPU renderer: read the package as is</small>"]
    A --> B --> C --> D --> E
```

## 1. Package layout

```
package/<id>/
  <id>.usda          root layer (Z-up, metres, front faces −Y)
  <id>.usdz          zipped with textures
  materials.mtlx     OpenPBR / MaterialX
  mcp.json           ready-to-use MCP client config
  spec.json          source specification and demo scenario
  renders/           reference photos against renders of the twin
```

Inside the USD, under the root prim `/<Obj>`:

| Prim | Contents |
|---|---|
| `Looks` | materials; alternative finishes are a `colorway` variant set |
| `Bodies/<body>` | rigid bodies (`RigidBodyAPI`, `MassAPI`) with their parts |
| `Joints` | revolute, prismatic, screw, ball, fixed |
| `Cables`, `PhysicsScene` | recorded cables (as a sublayer) and the physics scene |
| `Function` | **the behaviour**: controls, states, behaviors, effects, ports, documentation and MCP manifest |

## 2. The Function prim

| Attribute | What it holds |
|---|---|
| `twin:script:python`, `twin:script:js` | the logic, in both languages |
| `twin:script:sha256` | fingerprint of the logic, to check every player runs the same code |
| `twin:api` | contract version (1) |
| `twin:doc:*` | summary, how-to, states, laws with cited sources, limits, aliases; optional `twin:doc:view` = JSON `{look, from, fill}`: the part (under the root) a viewer opens on when the object is alone, seen from the direction `from` in the object's own axes |
| `twin:examples` | at least 3 examples checked in both languages |
| `twin:port:<id>` | each real connector of the object |
| `twin:sound` | synthesis of its own sound |
| `twin:compat` | predicates and actions compatible with robotics simulators (on, open, temperature…) |
| `twin:mcp:manifest` | the object's MCP tools (format 1.2), generated from the USD itself |
| `twin:version`, `twin:version_date`, `twin:content_sha256` | semver version and content fingerprint |
| `twin:emulator` | (optional) emulated core that runs third-party software, with its provenance |

### 2.1 Controls → State → Behaviors → Effects

- **Controls**: what can be operated (button, switch, wheel, slider), with range, default, label and the joint it
  moves.
- **State**: internal variables with unit and range.
- **Behaviors**: one law per state: `set` (assignment), `lag` (first-order lag with a time constant) or `ode` (time
  derivative).
- **Effects**: `emissive`, `material_param`, `visibility`, `joint`, `light`, `scale`, `polyline`, `cable`,
  `emulator_framebuffer`.

### 2.2 Execution contract

```
init()                         → initial state
step(state, controls, t, dt)   → next state
effects(state, controls, t)    → visible and audible effects
```

- Runs at **30 fps × 20 substeps** (1/600 s).
- **Python = JS**: relative error ≤ 1e‑9; history-sensitive objects are bit-identical (only `+ − × ÷ sqrt floor`,
  fdlibm-style maths).
- **Sandbox**: syntax whitelist: no imports, no attribute access, no dunders, empty builtins. A hostile script is
  rejected.
- **Frame 0**: a script starting at t = 0 recomputes frame 0 with the controls at t = 0.

### 2.3 Lights

Every light driven by a `light` effect carries its photometry, so a player can show it in real units:
`twin:light:lumens_per_unit`, `twin:light:lumens_rated`, `twin:light:kelvin` and `twin:light:source`. A luminaire may also
bind an IES profile that travels in the package.

## 3. Ports and links

A port is **the real connector at the point of connection**, with its gender.

| Field | What it is | Examples |
|---|---|---|
| Interface | standard connector | RCA (IEC 60130‑9), F (IEC 61169‑24), 3.5/6.35 mm jack, XLR, DIN, SCART, USB, IEC 60320, plugs, batteries (IEC 60086) |
| Signal | the standard it carries | `ntsc_m_rf`, `pal_i_rf`, `cvbs_pal`, `line_consumer`, `midi_1_0`, `mains_230v_50hz`, DC with volts and polarity |
| Fields | ISO 80000 quantities in canonical units | `mass` (kg), `illuminance` (lx), `sound_pressure_level` (dB re 20 µPa), `dc_voltage` (V) |

- Ids read like a wiring diagram: `<function>_<connector>`, e.g. `rf_out_rca`, `power_in_nema1_15`,
  `rom_in_gb_cart_slot_32`.
- **Mating rules**: plug into jack. Anything else needs a *utility twin* (a real adapter: `util_rca_to_f`,
  `util_psu_nes`, batteries…). A signal that isn't accepted is rejected with JSON‑RPC error −32602, which **names the
  adapter** needed.
- **Links**: values are copied on every substep (one substep of latency, independent of order). Objects cooperate
  through links and **are never nested**.
- **Power**: every powered object declares `power_in_<connector>` with an assumed supply, so it works alone; if a real
  supply (mains, power pack, batteries) is linked, an unsuitable one switches it off.

## 4. Objects that run software

An object that runs third-party software declares `twin:emulator` (a freely licensed core, with its provenance), which
provides the runtime and **is never embedded**. The whitelisted logic still governs power, boot and batteries, and
drives the core through `emu_run`, `emu_epoch` and `emu_frames`. Picture and sound obey *off means off*. The software
arrives through a port from a separate object (for example, a cartridge).

## 5. Sound

`twin:sound` describes `sine`, `square`, `saw`, `triangle`, `noise`, `pink`, `sample` or `stream` sources, with partials, ADSR envelope, position and
directivity. A player synthesises it at an absolute level (94 dB SPL = −18 dBFS).

## 6. Agents (MCP)

Every object is an MCP server. Its tools come from the USD manifest (`press_*`, `set_*`, `toggle_*`, `get_state`,
`describe`…). The web viewer adds world tools (`list_objects`, `operate`, `advance`, `run_script`, `twin_connect`,
`twin_view`…) and flow tools.

## 7. Scenes

A scene is a JSON file portable between players:

```json
{
  "objects": [
    {"package": "zx_spectrum",   "position": [-0.35, 0, 0], "yaw": 0},
    {"package": "util_rca_to_f", "position": [-0.05, 0, 0], "yaw": 0},
    {"package": "jvc_c1455",     "position": [ 0.25, 0, 0], "yaw": 0}
  ],
  "links": ["zx_spectrum.rf_out_rca -> util_rca_to_f.rf_in_rca",
            "util_rca_to_f.rf_out_f -> jvc_c1455.rf_in_f"],
  "script": ["zx_spectrum.toggle_power {\"on\": true}",
             "jvc_c1455.press_main_power {}",
             "jvc_c1455.set_tuning {\"value\": 0.28869, \"over\": 0.8}",
             "wait 6"]
}
```

Steps: `<id>.<tool> {json}` calls a tool; `<id>: <script>` uses the runtime grammar; `wait <s>` advances the world.

## 8. Quality and verification

| Check | What it guarantees |
|---|---|
| dimcheck | ±1 mm against the official dimensions |
| physics | no penetration at rest, no collisions when sweeping each joint, no tipping |
| twin_test | Python = JS, replay of the demo scenario, whitelist, sound |
| twin:examples | examples run in every player |
| parity | the same script gives the same final states (1e‑6 relative) in every player |
| links_check | permanent links work live in Python and JS |

## 9. Licence and trademarks

The products portrayed belong to their own brands. See [Licence and trademarks](https://thekamiproject.org/LICENSES.html).

<script type="module">
  import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";
  const blocks = [...document.querySelectorAll("code.language-mermaid")].map((c) => {
    const d = document.createElement("div"); d.textContent = c.textContent;
    (c.closest("div.language-mermaid") || c.closest("pre")).replaceWith(d); return d;
  });
  mermaid.initialize({ startOnLoad: false, theme: "neutral" });
  mermaid.run({ nodes: blocks });
</script>
