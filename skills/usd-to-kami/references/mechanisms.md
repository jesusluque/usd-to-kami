# Mechanisms: how real things work, as laws

A control wired straight to a joint ("slider: lid angle") is a puppet, not an object. Ask what a person really does
to the thing and what happens in between. Below, `c` is a control and the rest are states.

## Contents
Spring-return button · Latching switch · Linkage · Soft close · Latch that must be released first · Detents ·
Motor that spins · Motor that drives to a position · Lamp · Timer · Liquid level · Dependent parts · Things to avoid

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

## Things to avoid
- A slider per joint and nothing else, when the real thing has a button, a pedal or a motor.
- Instant jumps: real parts take time. A `lag` of a few hundredths of a second already reads as real.
- Invented figures presented as facts. A typical value is fine; write "typical" in `desc` and list it in `limits`.
- Functions the object does not have. If you cannot tell what a part does from the file and the user cannot say,
  leave it still and list it in `notes`.
