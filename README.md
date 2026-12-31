# usd-to-kami

A Claude plugin, and a skill that also works in OpenAI Codex, that turns any USD file (`.usd`, `.usda`, `.usdc`, `.usdz`) into a **kami object**: a USD that also
carries how the thing works.

The look of the model is kept as it is. The skill adds the function:

- the bodies that move and the joints between them
- the controls a person can operate, and the states inside
- the laws that join them, and the effects you see (a lid that opens, a lamp that lights)
- the object's documentation and an MCP manifest, so an AI agent can operate it too

The function is stored in the file itself, as two equivalent scripts (Python and JavaScript). The same file then works
in the [kami viewer](https://viewer.thekamiproject.org/), in Blender, in Unreal Engine, or for an agent over MCP.

kami is a project of [Lucab Ltd](https://lucab.co.uk).

More on the project: [thekamiproject.org](https://thekamiproject.org) · how the skill works:
[thekamiproject.org/SKILL](https://thekamiproject.org/SKILL) · the format: [specification](https://thekamiproject.org/SPEC).

![A pedal bin from NVIDIA SimReady, converted with the skill: step on the pedal and the lid opens](assets/example_pedal_bin.jpg)

A pedal bin from NVIDIA SimReady, converted with the skill: step on the pedal and the lid opens. Same mesh, same
textures. *SimReady asset by NVIDIA, CC BY 4.0.*

## Install

In Claude Code:

```
/plugin marketplace add jesusluque/usd-to-kami
/plugin install usd-to-kami@thekamiproject
```

Or copy `skills/usd-to-kami` into `~/.claude/skills/`.

In OpenAI Codex, copy `skills/usd-to-kami` into `~/.codex/skills/` (or into `.agents/skills/` in your project).

## Requirements

- Python 3.9 or later with `usd-core`, `numpy` and `pillow` (`pip install usd-core numpy pillow`)
- Node.js 18 or later

## Use

Give Claude a USD file and say what the object should do, for example:

> Make this pedal bin a kami: stepping on the pedal lifts the lid.

The skill inspects the file, writes a plan (bodies, joints, controls, states, laws, effects), converts the package,
checks it, and can pose it to show the motion without a viewer.

## What is inside

| Path | What it is |
|---|---|
| `skills/usd-to-kami/SKILL.md` | The skill: when to use it and the steps |
| `skills/usd-to-kami/references/` | The plan format, common mechanisms, the package layout and the kami specification |
| `skills/usd-to-kami/scripts/` | `inspect_usd.py`, `convert.py`, `check.py`, `pose.py`, and the kami engine in `engine/` |
| `skills/usd-to-kami/evals/` | Three test cases: a pedal bin, a cabinet and a desk lamp |

## Licence

MIT, © 2026 Lucab Ltd. See [LICENSE](LICENSE).
