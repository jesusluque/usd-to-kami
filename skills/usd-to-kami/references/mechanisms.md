# Mechanisms: how real things work, as laws

A control wired straight to a joint ("slider: lid angle") is a puppet, not an object. Ask what a person really does
to the thing and what happens in between. Below, `c` is a control and the rest are states.

## Contents
Spring-return button · Latching switch · Linkage · Soft close · Latch that must be released first · Interlocks · Detents ·
Motor that spins · Motor that drives to a position · Lamp · Timer · Liquid level · Dependent parts ·
Part taken off that frees a sprung part · Rotary dial · Crank and connecting rod · Things to avoid

## Spring-return button (a key, a doorbell, a pedal)
```json
{"id": "key", "kind": "button", "range": [0, 1], "default": 0, "joint": "j_key"}
{"id": "b_key", "target": "key_mm", "kind": "lag", "tau": 0.02, "expr": "-3 * key"}        travel 3 mm
```

## Latching switch (a rocker, a push-on push-off)
A `toggle` control is already latched. For a push button that alternates, count its presses:
```json
{"id": "b_edge", "target": "was", "kind": "set", "expr": "btn"}                               put AFTER b_on
{"id": "b_on", "target": "on", "kind": "set", "expr": "1 - on if btn > 0.5 and was < 0.5 else on"}
```
(`was` is the button one step earlier, because laws run in order.)

## Linkage (pedal → lid, handle → latch, lever → damper)
The driven part is a function of the driving part's **position**, not of the control:
```json
{"target": "lid_deg", "kind": "set", "expr": "75 * clamp(-pedal_deg / 14, 0, 1)"}
```
With slack (the first 2 degrees of the pedal do nothing): `75 * clamp((-pedal_deg - 2) / 12, 0, 1)`.

## Soft close, gas strut, damper
`lag` with a different time constant each way: `"tau": 0.1, "tau_off": 0.9` (rises in 0.1 s, falls in 0.9 s).

## Latch that must be released first (a microwave door, a glove box)
```json
{"target": "latched", "kind": "set", "expr": "0 if release > 0.5 else (1 if door_deg < 1 else latched)"}
{"target": "door_deg", "kind": "lag", "tau": 0.25, "expr": "0 if latched > 0.5 else door"}
```
`door` is the slider the hand moves; the door only follows it once unlatched, and latches again when shut.

A button that pops the door (a microwave): the catch lets go and a spring leaves it ajar; the hand does the rest.
```json
{"target": "latched", "kind": "set", "expr": "0 if release > 0.5 else (1 if door_deg < 1 and door < 1 and ajar < 0.5 else latched)"}
{"target": "ajar", "kind": "set", "expr": "1 if release > 0.5 else (0 if door > 8 else ajar)"}
{"target": "door_deg", "kind": "lag", "tau": 0.2, "expr": "0 if latched > 0.5 else max(door, 8 * ajar)"}
```
`release` is the button, `door` the slider of the hand. Popped, it stays 8 degrees open; pushing it past that and back to
0 shuts it.

## Interlocks (what cannot be done while something else happens)
- Door locked while it runs (a washing machine): the button does nothing then. In the catch's law, `0 if release > 0.5 and
  running < 0.5 else …`, and `running` only starts when shut: `… and latched > 0.5`.
- Motor that stops when the door opens (a microwave, a dryer): `running` is multiplied by `latched`.
- Drawer behind a door: it only comes out with the door open, and the door does not shut on a drawer that is out.
  ```json
  {"target": "drawer_mm", "kind": "lag", "tau": 0.15, "expr": "drawer if door_deg > 80 else min(drawer, drawer_mm)"}
  {"target": "door_deg", "kind": "lag", "tau": 0.25, "expr": "door if drawer_mm < 5 else max(door, 85)"}
  ```
Give each interlock an example that shows both sides: what happens when it is allowed and when it is not. `check.py`
tries every control alone and after one other; a control that needs two steps before it is proved by an example.

## Detents (a selector with 4 positions)
A `slider` with `"range": [0, 3]`; `{"target": "knob_deg", "kind": "lag", "tau": 0.04, "expr": "30 * floor(sel + 0.5)"}`.

## Motor that spins (a fan, a turntable, a drill)
Speed follows the switch with inertia; angle integrates speed.
```json
{"id": "rpm", "init": 0, "min": 0, "max": 1300}
{"target": "rpm", "kind": "lag", "tau": 1.2, "tau_off": 3.5, "expr": "(400 + 300 * speed) * step(speed)"}
{"target": "blade_deg", "kind": "ode", "expr": "rpm * 6"}                                         360/60 = 6 deg/s per rpm
```
Give the joint an open range (`[-1e9, 1e9]`) and wrap in the effect: `"expr": "x % 360"`.

## Motor that drives to a position (a tray, a window, a garage door)
Constant speed towards the target, stopping at it:
```json
{"target": "tray_mm", "kind": "ode", "expr": "clamp((120 * open - tray_mm) * 20, -60, 60)"}        60 mm/s
```

## Lamp
Filament: `lag` with `tau` 0.05–0.15 s on, 0.2–0.4 s off. LED: `tau` 0.01. Fluorescent: add a delay with a helper state: `{"target": "warm", "kind": "lag", "tau": 0.6, "expr": "power"}` then `light = step(warm - 0.8)`.
Show it with `emissive` on the bulb's material and `light` on the file's own light, if it has one.

## Timer (a toaster, a microwave)
```json
{"id": "left_s", "init": 180, "min": 0}
{"target": "running", "kind": "set", "expr": "1 if on > 0.5 and left_s > 0 else 0"}
{"target": "left_s", "kind": "ode", "expr": "-1 if running > 0.5 else 0"}
```

## Liquid level (a tank, a kettle)
`ode` on the volume (`in_lps - out_lps`), level = volume / area, shown with a `scale` effect on the liquid's mesh.

## Dependent parts
Two doors that cannot both open, a drawer that only opens when the door is: put the condition in the `expr` of the
dependent part (`drawer if door_deg > 80 else 0`) and say it in `desc`.

## Part taken off that frees a sprung part (a handset and its hook, a lid and its switch, a pan on a scale)
The hand takes the part away (a `toggle`: 1 = in the hand, 0 = put back where it lay); the sprung part follows it
only as far as its own travel:
```json
{"id": "take", "kind": "toggle", "range": [0, 1], "default": 0, "joint": "j_handset"}
{"target": "handset_mm", "kind": "lag", "tau": 0.18, "expr": "120 * take"}                 lifted 120 mm
{"target": "plunger_mm", "kind": "lag", "tau": 0.03, "expr": "min(8, handset_mm)"}         its spring, 8 mm travel
{"target": "off_hook", "kind": "set", "expr": "step(plunger_mm - 4)"}                      the switch, mid travel
```
The handset is a `prismatic` joint along the way it comes off (range in millimetres), each plunger another one.

## Rotary dial (a telephone, a timer wound by a finger hole)
One `button` per hole (`n1` … `n9`, `n0`). The finger carries the wheel until its hole reaches the stop; let go and
the governor brings it back at a constant speed, sending one pulse per hole on the way. Measure on the model the
angle from hole 1 to the stop (`A1`) and between holes (`P`): they are rarely round numbers (84 and 28.8 on one).
```json
{"target": "hole",   "kind": "set", "expr": "1*n1 + 2*n2 + 3*n3 + 4*n4 + 5*n5 + 6*n6 + 7*n7 + 8*n8 + 9*n9 + 10*n0"}
{"target": "dial_deg", "kind": "ode",
 "expr": "clamp((P * (min(hole, 10) - 1) + A1 - dial_deg) * 25, 0, 700) if hole > 0.5 else (-10 * P if dial_deg > 0 else 0)"}
{"target": "wound",  "kind": "set", "expr": "max(wound, dial_deg) if hole > 0.5 else wound * step(dial_deg - 0.01)"}
{"target": "pulses", "kind": "set",
 "expr": "pulses if dial_deg <= 0.01 else (0 if hole > 0.5 else clamp(floor((wound - dial_deg) / P + 0.02), 0, max(0, floor((wound - A1) / P + 1.1))))"}
```
(`-10 * P` is ten holes a second, the usual governor speed; write the numbers in place of `A1` and `P`.) Give
`dial_deg` `"min": 0` so it stops at rest. Example to carry: `hold n7 0.8; wait 1.4` → `pulses` 7, `dial_deg` 0.

## Crank and connecting rod (a sewing machine, a piston, a treadle)
With crank radius `r` and rod length `l` (mm, measured between pin centres on the model) the slider and the rod
are functions of the crank's angle - no solver needed:
```json
{"target": "slider_mm", "kind": "set", "expr": "r * cos(crank_deg * pi / 180) + sqrt(l * l - pow(r * sin(crank_deg * pi / 180), 2)) - (r + l)"}
{"target": "rod_deg",   "kind": "set", "expr": "asin(r * sin(crank_deg * pi / 180) / l) * 180 / pi"}
```
`slider_mm` is 0 at the far end and `-2 r` half a turn later. Make the rod a body whose joint sits on the slider's
pin and whose `parent` is the slider, so it travels with it and only swings by `rod_deg`; its other end then stays
on the crank pin. Which way is positive depends on the axes: look at it with `pose.py` at a quarter turn.

## Things to avoid
- A slider per joint and nothing else, when the real thing has a button, a pedal or a motor.
- Instant jumps: real parts take time. A `lag` of a few hundredths of a second already reads as real.
- Invented figures presented as facts. A typical value is fine; write "typical" in `desc` and list it in `limits`.
- Functions the object does not have. If you cannot tell what a part does from the file and the user cannot say,
  leave it still and list it in `notes`.
