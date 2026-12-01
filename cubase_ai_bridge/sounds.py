"""
Sound choices a plug-in exposes as parameters (Cubase 15 direct access).

What was found on this machine: Cubase's own preset browsers are custom-drawn (Track Preset browser) or do nothing
through a key command (Load FX Chain Preset, Preset/Open Browser), and the MIDI Remote API has no preset calls. But
some plug-ins publish their sound choice as a discrete parameter with named steps - UJAM's Beatmakers 'Kit' (10) and
'Style' (20), for example - and those can be listed and set by name like any other parameter. Plug-ins that keep
their presets in their own window (Surge XT, EZkeys 2, XO, Kick 2, FabFilter ...) cannot be reached: the bridge never
opens plug-in windows. Arturia's 'Next / Previous Preset' parameters and the VST 'ProgramChange' parameters did not
change the sound when set.
"""

from __future__ import annotations

import re
from typing import Any

WORDS = re.compile(r"(?i)^\s*(kit|style|preset|program|patch|bank|sound|snapshot|pattern|groove|category|instrument|"
                   r"library|音色|预设|套鼓|风格)s?\b")
SKIP = re.compile(r"(?i)programchange|select preset|next preset|previous preset|timeout|level|volume|pitch|send")
MAX_OPTIONS = 400


def sound_parameters(params: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The discrete parameters whose title names a sound choice (kit, style, preset, program, patch, bank ...)."""
    return [p for p in params if p.get("type") == "discrete" and WORDS.search(p["title"]) and not SKIP.search(p["title"])]


def list_sounds(ops: Any, channel: Any, insert: Any = "instrument") -> dict[str, Any]:
    from cubase_ai_bridge.ops import OpError

    d = ops.direct
    if d is None:
        raise OpError("listing a plug-in's sound choices needs Cubase 15.0.20+ (direct access)")
    ref, slot, params = d._plugin_params(channel, insert)
    plug = slot["plugin_id"]
    found = []
    for p in sound_parameters(params)[:8]:
        steps = d.c.rows("dascan", d="mix", obj=plug, tag=p["tag"], timeout=60)  # Cubase restores the value afterwards
        options = [s["d"] for s in steps]
        found.append({"parameter": p["title"], "current": d.call("getParameterDisplayValue", plug, p["tag"]),
                      "count": len(options), "options": options[:MAX_OPTIONS]})
    result: dict[str, Any] = {"channel": ref.label(), "slot": slot["slot"], "plugin": slot.get("plugin"), "sounds": found}
    if found:
        result["how"] = ("set one with cubase_set_plugin_param(param=<parameter>, display=<option>); listing steps "
                         "through the choices once, so the plug-in may load each of them briefly")
    else:
        result["note"] = ("this plug-in exposes no sound-choice parameter: its presets live in its own window, which "
                          "the bridge does not open")
    return result
