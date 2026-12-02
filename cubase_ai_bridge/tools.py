"""
MCP tool layer for the AI Bridge (tools prefixed `cubase_`).

All calls share one BridgeClient; blocking bridge work runs in a worker
thread so the MCP event loop stays responsive.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime
from typing import Any, Callable

from mcp.types import TextContent, Tool

from cubase_ai_bridge import commands as command_table
from cubase_ai_bridge.client import BridgeClient, BridgeError, BridgeNotConnected, BridgeTimeout
from cubase_ai_bridge.ops import BridgeOps, OpError

_CHANNEL = {
    "type": ["string", "integer"],
    "description": "Track name (exact or unique part, any language), 1-based MixConsole position, or 'master' for the main output.",
}
_INSERT = {
    "type": ["string", "integer"],
    "description": "Insert slot number 1-16, the plug-in name (exact or unique part), or 'instrument' for an instrument track's instrument.",
}
_POSITION = {"type": ["number", "string"], "description": "Bar number (2.5 = halfway through bar 2) or 'bar. beat. 16th. tick'."}
_VALUE = {"type": ["number", "string", "boolean"]}
_AUTOMATION_TARGET = {
    "parameter": {"type": "string", "enum": ["volume", "pan", "mute", "send_level", "send_on", "low_cut", "high_cut",
                                             "eq_gain", "eq_freq", "eq_q", "quick_control", "plugin"]},
    "send": {"type": "integer", "minimum": 1, "maximum": 8, "description": "For send_level / send_on."},
    "band": {"type": "integer", "minimum": 1, "maximum": 4, "description": "For eq_gain / eq_freq / eq_q."},
    "index": {"type": "integer", "minimum": 1, "maximum": 8, "description": "For quick_control."},
    "insert": {"type": ["string", "integer"], "description": "For plugin: insert slot 1-16 or the plug-in name."},
    "param": {"type": ["string", "integer"], "description": "For plugin: parameter name or 1-based index."},
    "display": {"type": "boolean", "default": False,
                "description": "For plugin: values are the plug-in's displayed numbers (e.g. Hz) instead of 0..1."},
}
_AUTOMATION_CURVE = {
    "points": {"type": "array", "items": {"type": "array", "items": {"type": ["number", "string", "boolean"]},
                                          "minItems": 2, "maxItems": 2},
               "description": "[[position, value], ...]: straight lines between (interpolation='hold': steps)."},
    "ramp": {"type": "object", "properties": {"from": _VALUE, "to": _VALUE,
                                              "shape": {"type": "string", "enum": ["linear", "ease_in", "ease_out", "s_curve"]}},
             "required": ["from", "to"], "additionalProperties": False},
    "lfo": {"type": "object", "properties": {
        "min": _VALUE, "max": _VALUE,
        "period": {"type": ["string", "number"], "description": "'1/4', '1/8T', '1/2.', '2 bars'."},
        "wave": {"type": "string", "enum": ["sine", "triangle", "square", "saw_up", "saw_down"]},
        "phase": {"type": "number", "minimum": 0, "maximum": 1}}, "required": ["min", "max"], "additionalProperties": False},
    "steps": {"type": "object", "properties": {"values": {"type": "array", "items": _VALUE},
                                               "every": {"type": ["string", "number"], "description": "'1/16', '1/8' ..."}},
              "required": ["values"], "additionalProperties": False},
    "interpolation": {"type": "string", "enum": ["linear", "hold"], "default": "linear"},
}


_DUCK = {"duck": {"type": "object", "properties": {
    "trigger": {"type": "string", "description": "Track whose notes (instrument / MIDI) or hits (audio) trigger the dips."},
    "from": {"type": "number"}, "to": {"type": "number"},
    "attack": {"type": ["string", "number"], "description": "'5ms' (default) or a note value before each hit."},
    "hold": {"type": ["string", "number"]}, "release": {"type": ["string", "number"], "description": "'1/8' default."},
    "keys": {"type": "array", "items": {"type": ["integer", "string"]}, "description": "Only these trigger pitches."},
    "band": {"type": "string", "enum": ["low", "mid", "high", "all"],
             "description": "Audio trigger tracks: the band whose hits count (low = kick, default)."},
    "mode": {"type": "string", "enum": ["hits", "follow"],
             "description": "hits (default): a dip at every hit / note. follow: the value follows the trigger's level "
                            "- `from` while it is quiet, `to` while it is loud (e.g. a pad's EQ band dipping under the "
                            "vocal: parameter eq_gain, from 0, to -4)."},
    "loud_db": {"type": "number", "description": "follow: the trigger level that gives `to` (default its 90th percentile)."},
    "quiet_db": {"type": "number", "description": "follow: the level that gives `from` (default 20 dB under loud)."}},
    "required": ["trigger", "from", "to"], "additionalProperties": False,
    "description": "Side-chain-style ducking without a side-chain: a dip from `from` to `to` at every trigger note."}}
_CONTROLLERS = {
    "type": "array",
    "items": {"type": "object", "properties": {
        "cc": {"type": ["integer", "string"], "description": "0..127 or mod, breath, volume, pan, expression, sustain, "
                                                            "sostenuto, soft, resonance, release, attack, cutoff."},
        "pitchbend": {"type": "boolean"}, "range": {"type": "number", "description": "Bend range in semitones (2)."},
        "aftertouch": {"type": "boolean"},
        **_AUTOMATION_CURVE, "from_bar": _POSITION, "to_bar": _POSITION}},
    "description": "MIDI controller lanes written into the part: {cc | pitchbend | aftertouch, points | ramp | lfo | "
                   "steps} with bar positions like the automation tools (values 0..127; pitch bend in semitones).",
}
_SUSTAIN = {"type": "string", "description": "Sustain pedal (CC64): 'chords' (re-pedal at each chord change), 'bar', "
                                             "'half', a note value like '1/2', or 'hold'."}


def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


BRIDGE_TOOLS: list[Tool] = [
    Tool(
        name="cubase_bridge_status",
        description=(
            "Checks the AI Bridge link to Cubase (MIDI Remote script 'CubaseAIBridge AIBridge' over loopMIDI "
            "ports AIBRIDGE_TO_CUBASE / AIBRIDGE_FROM_CUBASE): script version, command table, track count. "
            "Call first when another cubase_* tool fails. Read-only, zone=green."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_list_channels",
        description=(
            "Lists MixConsole channels with full names (any language) and Cubase's own displays: volume "
            "(e.g. '-6.02 dB'), pan, mute, solo, record enable, monitor, selected; plus output channels "
            "(main out = output 1). Up to 64 channels; with all 64 in use, beyond_bank lists the rest (name, type). "
            "Names Cubase never sends (tracks made by a MIDI import) come from the mixer tree. Read-only, zone=green."
        ),
        inputSchema=_schema({"include_empty": {"type": "boolean", "default": False}}),
    ),
    Tool(
        name="cubase_set_channel",
        description=(
            "Sets channel volume / pan / mute / solo / record enable / monitor / selection on a track or the "
            "main output. volume_db is reached by measuring Cubase's displayed value (precise to ~0.05 dB). "
            "pan: -100 (L) .. 100 (R). Returns before/after as Cubase displays them. "
            "Zone=yellow (mutates DAW state)."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "volume_db": {"type": "number", "description": "Target fader level in dB; <= -120 means -inf."},
            "volume": {"type": "number", "minimum": 0, "maximum": 1, "description": "Raw normalized fader value (alternative to volume_db)."},
            "pan": {"type": "number", "minimum": -100, "maximum": 100},
            "mute": {"type": "boolean"},
            "solo": {"type": "boolean"},
            "record_enable": {"type": "boolean"},
            "monitor": {"type": "boolean"},
            "select": {"type": "boolean", "description": "true selects the track in Cubase."},
        }, ["channel"]),
    ),
    Tool(
        name="cubase_get_meters",
        description=(
            "Snapshot of channel and output meters (Cubase's normalized meter value 0..1, its display, clip flag). "
            "Only meaningful while the project plays. Read-only, zone=green."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_list_inserts",
        description=(
            "Lists the insert plug-ins (slot 1-16, name, vendor, on, bypass) of a track or the main output. "
            "Cubase 15.0.20+ reads them directly; on Cubase 14 this selects the track and takes ~2-3 s. Read-only on Cubase 15."
        ),
        inputSchema=_schema({"channel": _CHANNEL}, ["channel"]),
    ),
    Tool(
        name="cubase_get_plugin_params",
        description=(
            "Lists every parameter of one insert plug-in with name, normalized value and Cubase's display text. "
            "Never opens plug-in editors. On Cubase 14 this selects the track first. Read-only on Cubase 15. "
            "query filters by parameter name (instruments can have thousands of parameters)."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL, "insert": _INSERT,
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 400},
        }, ["channel", "insert"]),
    ),
    Tool(
        name="cubase_set_plugin_param",
        description=(
            "Sets one parameter of an insert plug-in, addressed by parameter name or 1-based index. "
            "Give either value (normalized 0-1) or display: a number in the plug-in's display units "
            "(e.g. 2.5 for '2.50 dB', 1200 for '1200 Hz'; reached by measuring) or a text such as 'On' or 'Low Shelf' "
            "(found by sweeping the parameter once, audible during playback). Never opens plug-in editors. "
            "Zone=yellow (mutates DAW state)."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "insert": _INSERT,
            "param": {"type": ["string", "integer"], "description": "Parameter name (exact or unique part) or 1-based index."},
            "value": {"type": "number", "minimum": 0, "maximum": 1},
            "display": {"type": ["number", "string"]},
        }, ["channel", "insert", "param"]),
    ),
    Tool(
        name="cubase_set_insert_state",
        description="Switches an insert plug-in on/off (on) or bypasses it (bypass). Zone=yellow (mutates DAW state).",
        inputSchema=_schema({
            "channel": _CHANNEL, "insert": _INSERT,
            "on": {"type": "boolean"}, "bypass": {"type": "boolean"},
        }, ["channel", "insert"]),
    ),
    Tool(
        name="cubase_list_plugins",
        description=(
            "Searches the plug-ins installed in Cubase (its plug-in manager: name, vendor, category, format, UID), "
            "e.g. query='reverb', vendor='Valhalla', category='EQ'. Cubase 15.0.20+. Read-only, zone=green."
        ),
        inputSchema=_schema({
            "query": {"type": "string", "default": ""},
            "vendor": {"type": "string"},
            "category": {"type": "string", "description": "Part of the category path, e.g. 'EQ', 'Reverb', 'Dynamics'."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
        }),
    ),
    Tool(
        name="cubase_load_plugin",
        description=(
            "Loads an installed plug-in into an insert slot of a track or the main output (into the first empty "
            "slot unless slot is given), or an instrument into an instrument track (slot='instrument'), through "
            "Cubase's plug-in manager -- no GUI. plugin = exact or unique part of the name (or its UID); vendor "
            "narrows the match. Replacing an occupied slot needs replace=true (its settings are discarded). Then use "
            "cubase_set_plugin_param. Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "plugin": {"type": "string"},
            "vendor": {"type": "string"},
            "slot": {"type": ["integer", "string"], "description": "1-16, or 'instrument'."},
            "replace": {"type": "boolean", "default": False},
        }, ["channel", "plugin"]),
    ),
    Tool(
        name="cubase_remove_plugin",
        description=(
            "Removes the plug-in from an insert slot (slot number or plug-in name). Its settings are lost, so "
            "confirm=true is required. Cubase 15.0.20+. [DESTRUCTIVE] Zone=red."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "insert": _INSERT,
            "confirm": {"type": "boolean", "default": False},
        }, ["channel", "insert"]),
    ),
    Tool(
        name="cubase_get_channel_strip",
        description=(
            "Reads a channel's strip as Cubase displays it: pre-filter (low_cut = high-pass, high_cut = low-pass: on, "
            "frequency, slope; pre-gain, phase), channel EQ (4 bands: on, type, gain, frequency, Q), strip modules "
            "(slot 1-6: loaded module, on, bypass), sends (destination, on, level, pre-fader; free_sends = unrouted "
            "slots) and the output routing. Cubase 15.0.20+. Read-only, zone=green."
        ),
        inputSchema=_schema({"channel": _CHANNEL}, ["channel"]),
    ),
    Tool(
        name="cubase_set_channel_filter",
        description=(
            "Sets a channel's pre-filter. low_cut = high-pass filter (removes lows; 低切/高通), high_cut = low-pass "
            "filter (removes highs; 高切/低通). *_hz in Hz, *_slope 6/12/24/36/48 dB/oct. Giving a frequency or slope "
            "switches that filter on unless low_cut / high_cut is false. pre_gain_db sets the channel's input gain "
            "(before the inserts: gain staging); phase_invert flips the polarity. Returns before/after as displayed. "
            "Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "pre_gain_db": {"type": "number", "minimum": -50, "maximum": 24},
            "low_cut": {"type": "boolean"},
            "low_cut_hz": {"type": "number", "minimum": 20, "maximum": 20000},
            "low_cut_slope": {"type": "integer", "enum": [6, 12, 24, 36, 48]},
            "high_cut": {"type": "boolean"},
            "high_cut_hz": {"type": "number", "minimum": 20, "maximum": 20000},
            "high_cut_slope": {"type": "integer", "enum": [6, 12, 24, 36, 48]},
            "phase_invert": {"type": "boolean"},
        }, ["channel"]),
    ),
    Tool(
        name="cubase_set_channel_eq",
        description=(
            "Sets one band (1-4) of a channel's built-in EQ: gain_db, freq_hz, q, type (as Cubase names it, e.g. "
            "'Parametric II', 'Low Shelf II', 'High Shelf II'; an unknown type lists the available ones), on. Shaping "
            "a band switches it on unless on=false. Returns before/after as displayed. A channel whose strip section "
            "(where the EQ sits) is still inactive gets it switched on, but Cubase only hears it after the project "
            "loads again: the result says reload_needed (also on later changes until then) - pass reload=true on the "
            "last change (saves, closes and reopens the project once; a copy of the file is kept). Cubase 15.0.20+. "
            "Zone=yellow."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "band": {"type": "integer", "minimum": 1, "maximum": 4},
            "on": {"type": "boolean"},
            "type": {"type": "string"},
            "gain_db": {"type": "number", "minimum": -24, "maximum": 24},
            "freq_hz": {"type": "number", "minimum": 20, "maximum": 20000},
            "q": {"type": "number", "minimum": 0.1, "maximum": 12},
            "reload": {"type": "boolean", "default": False},
        }, ["channel", "band"]),
    ),
    Tool(
        name="cubase_set_strip_module",
        description=(
            "Controls a module loaded in a channel's strip: module = 'gate', 'compressor', 'eq', 'tools', "
            "'saturation', 'limiter' (or 门/压缩/均衡/饱和/限制), part of the module name, or strip slot 1-6; on, "
            "bypass, params = {parameter name: number in display units | text | true/false}. The API cannot load strip "
            "modules: for an empty slot use an insert plug-in (cubase_load_plugin). An inactive strip section is "
            "switched on, heard after the project loads again (reload=true, as cubase_set_channel_eq). Cubase "
            "15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "module": {"type": ["string", "integer"]},
            "on": {"type": "boolean"},
            "bypass": {"type": "boolean"},
            "params": {"type": "object", "additionalProperties": {"type": ["number", "string", "boolean"]}},
            "reload": {"type": "boolean", "default": False},
        }, ["channel", "module"]),
    ),
    Tool(
        name="cubase_set_send",
        description=(
            "Sets a send of a channel: send = slot 1-8 or (part of) its destination's name; level_db (<= -120 = -inf; "
            "a level switches the send on unless on=false), on, pre_fader. The API cannot change send destinations: "
            "for a new destination use cubase_create_bus type='fx', for an existing channel cubase_set_routing. "
            "Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "send": {"type": ["string", "integer"]},
            "level_db": {"type": "number", "maximum": 6},
            "on": {"type": "boolean"},
            "pre_fader": {"type": "boolean"},
        }, ["channel", "send"]),
    ),
    Tool(
        name="cubase_create_bus",
        description=(
            "Creates a channel routed from another one with Cubase's 'Add Track To Selected' commands: type='fx' adds "
            "an FX channel fed by a new send of channel (send on; level_db / pre_fader set it), type='group' adds a "
            "group channel and routes channel's output into it. name names the new channel; plugin swaps the effect "
            "in its slot 1 (an FX channel otherwise keeps what the Add FX Track dialog preselects, normally "
            "REVerence). Selects channel. Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "type": {"type": "string", "enum": ["fx", "group"], "default": "fx"},
            "name": {"type": "string"},
            "plugin": {"type": "string"},
            "vendor": {"type": "string"},
            "level_db": {"type": "number", "maximum": 6},
            "pre_fader": {"type": "boolean"},
        }, ["channel"]),
    ),
    Tool(
        name="cubase_import_audio",
        description=(
            "Imports an audio file (wav, aiff, mp3, flac ...) onto a track at a position: selects channel, moves the "
            "cursor to position (bar number, or a time string as cubase_get_transport shows it), runs File > Import "
            "Audio File and answers the file picker and import options. Checks the result through the track's next "
            "event boundary (event_end). Cubase copies the file into the project as its preferences say. Zone=yellow."
        ),
        inputSchema=_schema({
            "path": {"type": "string"},
            "channel": _CHANNEL,
            "position": {"type": ["integer", "string"], "description": "Bar number (bars+beats display) or a time string."},
        }, ["path"]),
    ),
    Tool(
        name="cubase_import_midi",
        description=(
            "Imports a MIDI file into the open project (File > Import MIDI File; answers 'create a new project?' with "
            "no). Its tracks become new MIDI tracks at the file's own timing (bar 1 = file start); name renames the "
            "new track when there is one. Returns the new tracks. Zone=yellow."
        ),
        inputSchema=_schema({"path": {"type": "string"}, "name": {"type": "string"}}, ["path"]),
    ),
    Tool(
        name="cubase_export_midi",
        description=(
            "Exports MIDI to a .mid file: Cubase's own MIDI export (the notes as they play, controllers, the tempo "
            "track - ramps as steps - and signatures), cut to `tracks` (names; default every MIDI / instrument track) "
            "and bars start..end (moved to start at 0; controller, tempo and signature values set before start carry "
            "over), then read back note by note. To bring a .mid in: cubase_write_midi midi_file=... (at any bar of a "
            "track) or cubase_import_midi (new tracks). ~3 s. Zone=green."
        ),
        inputSchema=_schema({
            "path": {"type": "string", "description": "Where to write the .mid file."},
            "tracks": {"type": ["string", "array"], "items": {"type": "string"}},
            "start": {"type": "integer", "minimum": 1, "description": "First bar (default 1)."},
            "end": {"type": "integer", "minimum": 1, "description": "Last bar, included (default: the end)."},
            "overwrite": {"type": "boolean", "default": False},
        }, ["path"]),
    ),
    Tool(
        name="cubase_deliver",
        description=(
            "A delivery folder in one call (<project>/Deliver/<time> unless folder): master_lufs (optional) first "
            "brings the main output to that loudness under ceiling_dbtp (like cubase_master_loudness), then the mix "
            "WAV, stems=true the stems (stems/), midi=true the MIDI file, all over bars start..end (default the "
            "whole song), and summary.json + 说明.md: tempo, metre, key and chords per bar, length, loudness / true "
            "peak / LRA, the form and its sections, every file. Files checked on disk. A minute or two. Zone=yellow "
            "(master_lufs changes the main output)."
        ),
        inputSchema=_schema({
            "folder": {"type": "string"},
            "start": {"type": "integer", "minimum": 1}, "end": {"type": "integer", "minimum": 1},
            "master_lufs": {"type": "number", "minimum": -40, "maximum": -3},
            "ceiling_dbtp": {"type": "number", "minimum": -12, "maximum": 0, "default": -1},
            "stems": {"type": "boolean", "default": True},
            "midi": {"type": "boolean", "default": True},
        }),
    ),
    Tool(
        name="cubase_export_mixdown",
        description=(
            "Exports the main mix (File > Export Audio Mixdown + Audio Export > Perform Audio Export) with the "
            "format set in that window, over start..end (bar numbers or time strings; default: the cycle locators, "
            "which start/end overwrite). name = file name; the file goes to <project>/Mixdown and is moved to folder "
            "when given. An existing file gets a unique name unless overwrite=true ([DESTRUCTIVE] replaces it). "
            "analyze=true adds the cubase_analyze_audio result. Zone=yellow."
        ),
        inputSchema=_schema({
            "name": {"type": "string"},
            "start": {"type": ["integer", "string"]},
            "end": {"type": ["integer", "string"]},
            "folder": {"type": "string"},
            "overwrite": {"type": "boolean", "default": False},
            "analyze": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_export_stems",
        description=(
            "Exports each track (tracks='all': audio / instrument / group tracks, or a list) soloed over start..end "
            "(bars or times; default the cycle locators) into one folder (<project>/Stems/<time>, or folder), files "
            "named after the tracks; mix=true adds the full mix. Sends play along with the soloed track (Cubase's "
            "solo): wet stems. analyze=true measures loudness and true peak. Solo states are put back. Takes one "
            "export per track. Zone=green for the song (writes files)."
        ),
        inputSchema=_schema({
            "tracks": {"type": ["string", "array"], "default": "all"},
            "start": _POSITION, "end": _POSITION,
            "folder": {"type": "string"},
            "analyze": {"type": "boolean", "default": True},
            "mix": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_master_loudness",
        description=(
            "Masters the mix to a loudness target: a limiter on the main output (an existing one, or Brickwall "
            "Limiter loaded into a free slot; threshold = ceiling_dbtp, intersample detection on), the output's input "
            "gain moved by the measured difference, and export (start..end, default the cycle) - measure - adjust "
            "until integrated loudness is within tolerance of target_lufs (default -14) and true peaks stay under the "
            "ceiling (default -1 dBTP). Reports every pass and the limiting it took (warns over 6 dB); the last "
            "export is the master file. One export per pass. Zone=yellow (changes the output's gain and inserts)."
        ),
        inputSchema=_schema({
            "target_lufs": {"type": "number", "minimum": -40, "maximum": -3, "default": -14},
            "ceiling_dbtp": {"type": "number", "minimum": -12, "maximum": 0, "default": -1},
            "start": _POSITION, "end": _POSITION,
            "limiter": {"type": "string", "default": "Brickwall Limiter"},
            "max_passes": {"type": "integer", "minimum": 1, "maximum": 8, "default": 5},
            "tolerance": {"type": "number", "minimum": 0.1, "maximum": 2, "default": 0.5},
        }),
    ),
    Tool(
        name="cubase_drum_loop",
        description=(
            "Builds a drum loop from one-shot samples (no drum plug-in) and imports it onto an audio track (created "
            "if missing) from bar `bar`: pattern={drum: 'x...x...'} as in cubase_write_midi (X accent, x hit, o soft, "
            "g ghost, . rest; `steps` per bar), kit={drum: file or words} (missing drums: the best one-shot in the "
            "sample index whose name carries the drum's name - kick, snare, hat, open_hat, clap, rim, perc ...), "
            "repeat, swing 50-75, humanize_ms / humanize_velocity (%) with seed, gain_db. Every hit is placed through "
            "the tempo map. The WAV goes to the project's Audio folder; the result names the samples used. "
            "dry_run=true only picks the kit. ~15 s. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            "bar": {"type": "integer", "minimum": 1, "default": 1},
            "pattern": {"type": "object", "additionalProperties": {"type": "string"}},
            "kit": {"type": "object", "additionalProperties": {"type": "string"}},
            "repeat": {"type": "integer", "minimum": 1, "maximum": 64, "default": 1},
            "steps": {"type": "integer", "minimum": 1, "default": 16},
            "swing": {"type": "number", "minimum": 50, "maximum": 75, "default": 50},
            "humanize_ms": {"type": "number", "minimum": 0, "maximum": 30, "default": 0},
            "humanize_velocity": {"type": "number", "minimum": 0, "maximum": 50, "default": 0},
            "seed": {"type": "integer", "default": 1},
            "gain_db": {"type": "number", "minimum": -24, "maximum": 12, "default": 0},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track", "pattern"]),
    ),
    Tool(
        name="cubase_project_check",
        description=(
            "Checks the project for settings that silently spoil a mix or an export, each with the tool that fixes "
            "it: solo / monitoring / record left on, outputs to no bus (silent channels), sends on to no bus or at "
            "-inf, faders above +6 dB or at -inf, plug-ins off or bypassed, instrument tracks without an instrument, "
            "extreme input gain, the main output fader off 0 dB. deep=true also reads the arrangement (empty tracks) "
            "and exports the mix (clipping, loudness). ~1 s per 10 channels (+ the exports). Read-only (zone=green)."
        ),
        inputSchema=_schema({"deep": {"type": "boolean", "default": False}}),
    ),
    Tool(
        name="cubase_fx_chain",
        description=(
            "Effect chains without Cubase's preset browser: action='save' (the channel's insert plug-ins with every "
            "parameter value -> a named template; strip=true adds the pre-filter and strip modules, instrument=true "
            "the instrument and its patch), 'apply' (the template's plug-ins loaded into free slots in order and their "
            "parameters written, then read back; replace=true clears the inserts first), 'copy' (from_channel -> "
            "channel directly), 'list'. Templates in %LOCALAPPDATA%/CubaseAIBridge/chains. Sound kept outside the "
            "parameters (samples, loaded files) does not travel. Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "action": {"type": "string", "enum": ["save", "apply", "copy", "list"]},
            "channel": _CHANNEL, "name": {"type": "string"}, "from_channel": _CHANNEL,
            "strip": {"type": "boolean", "default": False}, "instrument": {"type": "boolean", "default": False},
            "replace": {"type": "boolean", "default": False}, "overwrite": {"type": "boolean", "default": False},
        }, ["action"]),
    ),
    Tool(
        name="cubase_gain_stage",
        description=(
            "Gain staging: sets each track's input gain so the signal entering its inserts sits at `target` "
            "(measure='rms' dBFS, default -18 - what analogue-modelled plug-ins expect; 'peak' dBFS; 'lufs'), measured "
            "from solo exports over start..end with the fader at 0 dB, the inserts bypassed, the sends and automation "
            "read off (all put back); rms counts only the passages where the track plays. keep_balance (default) "
            "moves the fader the other way so the mix stays where it was (with automation read on, the result says by "
            "how much to move the volume automation instead). dry_run=true only measures. One export per track. "
            "Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": ["string", "array"], "default": "all"},
            "measure": {"type": "string", "enum": ["rms", "peak", "lufs"], "default": "rms"},
            "target": {"type": "number", "minimum": -60, "maximum": 0, "default": -18},
            "start": _POSITION, "end": _POSITION,
            "keep_balance": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_match_eq",
        description=(
            "Reference EQ matching: compares start..end of the mix (channel='master', default) or of one soloed track "
            "with a reference WAV in loudness-matched 1/3-octave bands and fits the channel EQ's four bands (low shelf, "
            "peaks, high shelf) to `amount` of the smoothed difference (0.7 default: a partial match keeps the mix's "
            "own character; gains within max_gain_db). Writes them, exports again and corrects the gains by what the "
            "EQ measurably did (passes=2). Reports the tonal error (dB, weighted RMS of the band differences) before "
            "and after, per region too, and the EQ as it was. An EQ already in use needs replace=true. dry_run=true "
            "measures and fits only. Two or three exports. Zone=yellow."
        ),
        inputSchema=_schema({
            "reference": {"type": "string", "description": "path of the reference WAV"},
            "channel": {**_CHANNEL, "default": "master"},
            "start": _POSITION, "end": _POSITION,
            "amount": {"type": "number", "minimum": 0.1, "maximum": 1, "default": 0.7},
            "max_gain_db": {"type": "number", "minimum": 1, "maximum": 12, "default": 6},
            "bands": {"type": "integer", "minimum": 1, "maximum": 4, "default": 4},
            "replace": {"type": "boolean", "default": False},
            "passes": {"type": "integer", "minimum": 1, "maximum": 3, "default": 2},
            "dry_run": {"type": "boolean", "default": False},
        }, ["reference"]),
    ),
    Tool(
        name="cubase_unmask",
        description=(
            "Makes room where tracks mask each other: each track (default: all audio / instrument / group tracks) "
            "is exported solo over start..end and measured in 1/3-octave bands; in each masking pair (both carry the "
            "same bands within 6 dB) one track yields - the later one in `priority` (most important first), else a "
            "vocal / lead never yields to another part, else the one the range matters less to - and gets a cut over "
            "the range on a free channel-EQ band (2-4.5 dB by width, at most max_cut_db; touching cuts merged, two "
            "per track; bands in use are left alone). pan=true also pans masking pairs apart (+-spread) when both sit "
            "in the middle and neither is a centre part (kick, bass, snare, vocal, lead, or mostly below 160 Hz). The "
            "cut tracks are exported again: the measured drop per range against the EQ model's prediction, and the "
            "masking left. dry_run=true measures and plans only. One export per track (+ one per cut track). "
            "Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "start": _POSITION, "end": _POSITION,
            "priority": {"type": "array", "items": {"type": "string"}, "description": "Most important first."},
            "max_cut_db": {"type": "number", "minimum": 1, "maximum": 9, "default": 4},
            "pan": {"type": "boolean", "default": False},
            "spread": {"type": "number", "minimum": 10, "maximum": 80, "default": 30},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_tame_resonances",
        description=(
            "Finds and cuts fixed resonances of tracks (a harsh 3 kHz ring in a vocal, a whistle in a guitar): each "
            "track exported solo over start..end; peaks of its spectral envelope - the floor between the notes' "
            "partials, which a resonance lifts and a partial does not - at least min_excess_db over the 1.5 octaves "
            "around them, 0.08+ octave wide, 500 Hz .. 10 kHz, in at least 3/4 of the loud stretches. Up to max_bands "
            "per track, each cut 1.5 x its excess (at most max_cut_db) with a Parametric II band of matching Q on a "
            "free EQ band; exported again and the excess measured at each frequency (verified when 2+ dB lower). "
            "Clean synth tones (no floor) and the low mids (crowded by fundamentals) are not judged. dry_run=true "
            "only finds. Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "start": _POSITION, "end": _POSITION,
            "min_excess_db": {"type": "number", "minimum": 3, "maximum": 15, "default": 5},
            "max_cut_db": {"type": "number", "minimum": 1, "maximum": 12, "default": 6},
            "max_bands": {"type": "integer", "minimum": 1, "maximum": 4, "default": 2},
            "dry_run": {"type": "boolean", "default": False},
        }, ["tracks"]),
    ),
    Tool(
        name="cubase_compress",
        description=(
            "A compressor set from measurements: the track is exported solo over start..end and its loud moments "
            "(95th percentile of the 10 ms levels) measured; Steinberg's Compressor (on a free insert, or the one "
            "already there) gets the threshold that turns those down by target_gr_db at the style's ratio, attack, "
            "release and detection (vocal 3:1 5/80 ms, drums 4:1 10/60 ms peak, bass 4:1 15/120 ms, bus 2:1 30/150 ms, "
            "gentle 2:1; ratio / attack_ms / release_ms override). Exported again: the measured reduction against "
            "the target, then the make-up set to the loudness the compression took. dry_run=true measures and plans "
            "only. Two exports. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "target_gr_db": {"type": "number", "minimum": 0.5, "maximum": 20, "default": 4},
            "style": {"type": "string", "enum": ["vocal", "drums", "bass", "bus", "gentle"], "default": "vocal"},
            "ratio": {"type": "number", "minimum": 1.1, "maximum": 20},
            "attack_ms": {"type": "number", "minimum": 0.1, "maximum": 100},
            "release_ms": {"type": "number", "minimum": 10, "maximum": 1000},
            "start": _POSITION, "end": _POSITION,
            "dry_run": {"type": "boolean", "default": False},
        }, ["track"]),
    ),
    Tool(
        name="cubase_align_phase",
        description=(
            "Aligns tracks that picked up the same source (kick in / out, snare top / bottom, a DI and its amp, two "
            "mics on a guitar) to a reference: each exported solo over start..end; the lag within +-max_ms and the "
            "sign of their largest cross-correlation say how many samples a track comes late and whether its "
            "polarity is reversed. Its audio events in the range are shifted by that (processed, length kept) and "
            "the polarity flipped on its pre-filter. Exported again: the lag left, the correlation, and the low end "
            "(<250 Hz) of the pair's sum before / after. Tracks that correlate below 0.3 are left (not the same "
            "source). dry_run=true only measures. Zone=yellow (Edit/Undo for the audio; the polarity switch stays)."
        ),
        inputSchema=_schema({
            "reference": _CHANNEL,
            "tracks": {"type": "array", "items": {"type": "string"}},
            "start": _POSITION, "end": _POSITION,
            "max_ms": {"type": "number", "minimum": 0.5, "maximum": 50, "default": 10},
            "dry_run": {"type": "boolean", "default": False},
        }, ["reference", "tracks"]),
    ),
    Tool(
        name="cubase_follow_tempo",
        description=(
            "Makes the project follow a recording played without a click - an audio track (its first event, or the "
            "one at `at`) or a MIDI / instrument track (a performance recorded without the click: its notes are "
            "moved onto the new grid keeping the time they were played at; controllers stay): the beats are tracked (bpm: about its tempo when the estimate is off; folded into "
            "70-140), the downbeat chosen by the kick (or downbeat = which beat of the first bar, 0-based), and the "
            "tempo track written so every bar line (resolution='beat': every beat) falls on the recording's; the "
            "event is moved so its first downbeat lands on a bar line (bars before it at the first tempo). Read back: "
            "each beat's distance to the grid (mean / max ms). MIDI added afterwards lines up with the playing. "
            "The tempo track is replaced (Edit/Undo). dry_run=true analyses only. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "at": _POSITION,
            "bpm": {"type": "number", "minimum": 30, "maximum": 300},
            "beats_per_bar": {"type": "integer", "minimum": 1, "maximum": 16},
            "downbeat": {"type": "integer", "minimum": 0, "maximum": 15},
            "resolution": {"type": "string", "enum": ["bar", "beat"], "default": "bar"},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track"]),
    ),
    Tool(
        name="cubase_drum_replace",
        description=(
            "Replaces or reinforces recorded drums with samples: the kick / snare / hat hits of an audio drum track "
            "(its first event, or the one at `at`) found, and each drum played again with a one-shot onto a new audio "
            "track ('<track> Kick' ...): kit={kick: file, ...}, or from the sample index - match='similar' (default: "
            "the one-shot closest to the recording's own loudest hit, among files named after the drum) or 'name'. "
            "Each hit's gain follows its strength; each is moved (+-6 ms) to where the sample's attack lines up with "
            "the recording in the drum's band, so blending adds instead of cancelling. Lower the original to replace, "
            "keep it to reinforce. dry_run=true finds hits and samples only. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "drums": {"type": "array", "items": {"type": "string", "enum": ["kick", "snare", "hat"]}},
            "kit": {"type": "object", "additionalProperties": {"type": "string"}},
            "at": _POSITION,
            "match": {"type": "string", "enum": ["similar", "name"], "default": "similar"},
            "align": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track"]),
    ),
    Tool(
        name="cubase_comp_takes",
        description=(
            "Comps takes: audio tracks each holding a take of the same part (their first events, lined up by time) "
            "are cut into phrases (where any take sounds; cuts in the middle of the gaps), each phrase scored in "
            "every take - mean cents off `scale` (or the nearest semitone), + 100 per % clipped, a take 15 dB under "
            "the loudest there counts as missing - and the best take of each phrase joined (20 ms crossfades in the "
            "gaps) onto a new track ('<first take> Comp', or name). Returns per phrase its bars, the take chosen and "
            "every take's score, and the mean score of the comp and of each take. mute_takes=true mutes the take "
            "tracks. dry_run=true scores only. Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}, "minItems": 2},
            "scale": {"type": "string", "description": "e.g. 'A minor' (default: the nearest semitone)."},
            "name": {"type": "string"},
            "mute_takes": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": False},
        }, ["tracks"]),
    ),
    Tool(
        name="cubase_mono_check",
        description=(
            "Mono compatibility: the mix over start..end exported and summed to mono ((L+R)/2) against the channels' "
            "average per 1/3 octave - 0 dB = nothing lost, -3 dB = wide uncorrelated sound (a reverb: normal), lower "
            "= cancelling. Ranges losing more than 4.5 dB are flagged with the overall loss and the correlation. "
            "stems=true (or track names) exports every track solo too and names the culprits, each with a fix "
            "(mono_bass for the low end, width for a too-wide top, polarity / align_phase when it cancels). "
            "Read-only apart from the exports. Zone=green."
        ),
        inputSchema=_schema({
            "start": _POSITION, "end": _POSITION,
            "stems": {"type": ["boolean", "array"], "items": {"type": "string"}, "default": False},
        }),
    ),
    Tool(
        name="cubase_export_loop",
        description=(
            "Exports bars start..end-1 as a seamless loop file: the mix (or one track, solo) rendered with tail_bars "
            "more, the tail - reverb and delays ringing past the end - added back onto the start, so the file plays "
            "round without a click or a gap, as the bars do when they repeat; a 24-bit WAV with loop points (a "
            "'smpl' chunk: samplers loop it as it is) named with the tempo and bars, in <project>/Loops or `folder`. "
            "The seam is measured; a tail that gets louder (the song goes on after the loop) is reported - then "
            "tail_bars=0, or loop bars that end the song. Zone=green (writes a file)."
        ),
        inputSchema=_schema({
            "start": {"type": "integer", "minimum": 1},
            "end": {"type": "integer", "minimum": 2, "description": "The bar after the loop's last bar."},
            "tail_bars": {"type": "integer", "minimum": 0, "maximum": 4, "default": 1},
            "track": _CHANNEL,
            "name": {"type": "string"},
            "folder": {"type": "string"},
        }, ["start", "end"]),
    ),
    Tool(
        name="cubase_check_harmony",
        description=(
            "Checks the written parts for harmony problems, beat by beat over the instrument / MIDI tracks (drum "
            "tracks by name are left out unless named): clashes - two parts a semitone apart (minor 2nd / major 7th "
            "/ minor 9th) where one of them starts on that beat and both last an eighth or more, 'strong' on beat 1 "
            "and mid-bar; the bass part's note outside the chord the parts above make; out-of-key notes (key, or "
            "the one the notes suggest); parallels=true adds parallel fifths / octaves between the bass and the top "
            "part. Positions as bars+beats. Read-only, zone=green."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "from_bar": {"type": "integer", "minimum": 1},
            "to_bar": {"type": "integer", "minimum": 1},
            "key": {"type": "string"},
            "parallels": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_chords_from_audio",
        description=(
            "Writes the chords of a recording onto Cubase's chord track: an audio track (a guitar, a piano, a whole "
            "mix) exported solo over from_bar..to_bar (default: its events), each bar's chord found from the harmonic "
            "part of the spectrum (drums filtered out), bars without a clear chord carrying the one before, names "
            "the chord track cannot take simplified (Fadd9 -> F); then cubase_write_chords at from_bar (MIDI set to "
            "follow the chord track plays along). Returns the chord per bar and the progression. write=false or "
            "dry_run=true: find only. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "from_bar": {"type": "integer", "minimum": 1},
            "to_bar": {"type": "integer", "minimum": 1},
            "write": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track"]),
    ),
    Tool(
        name="cubase_sync_delay",
        description=(
            "Puts a delay (or a reverb's pre-delay) in time with the song: note = '1/8.' (dotted), '1/4', '1/8T' "
            "(triplet) ... on the track's delay / reverb insert (the first one, or `insert` by slot or name) - "
            "through the plug-in's own tempo sync where it has one (Steinberg StereoDelay / PingPongDelay / "
            "MonoDelay, ValhallaDelay), else as milliseconds at the project tempo on its delay-time / pre-delay "
            "parameter; right_note for a second (right) delay; feedback_pct / mix_pct too. Every value read back. "
            "Zone=yellow."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "note": {"type": "string", "default": "1/8."},
            "right_note": {"type": "string"},
            "insert": {"type": ["integer", "string"]},
            "feedback_pct": {"type": "number", "minimum": 0, "maximum": 100},
            "mix_pct": {"type": "number", "minimum": 0, "maximum": 100},
            "bar": {"type": "integer", "minimum": 1, "default": 1, "description": "Where the tempo is read."},
        }, ["track"]),
    ),
    Tool(
        name="cubase_click_track",
        description=(
            "Renders a click track along the project's tempo track and signatures (tempo changes, ramps, a followed "
            "tempo map) for from_bar..to_bar (default: to the last event): 1500 Hz on each bar's first beat, 1000 Hz "
            "on the others (accent_db), onto a new audio track (name, default 'Click'). For stems someone records "
            "to, or to hear a followed tempo against the playing. Zone=yellow."
        ),
        inputSchema=_schema({
            "from_bar": {"type": "integer", "minimum": 1, "default": 1},
            "to_bar": {"type": "integer", "minimum": 1},
            "name": {"type": "string", "default": "Click"},
            "accent_db": {"type": "number", "minimum": 0, "maximum": 24, "default": 6},
        }),
    ),
    Tool(
        name="cubase_clean_lows",
        description=(
            "Cleans the low end: every track (default: all audio / instrument / group tracks except low parts - "
            "kick, bass, sub, 808 by name, or mostly below 120 Hz) exported solo over start..end; where only "
            "keep_pct (0.5 %) of its energy lies below a frequency, its pre-filter low cut goes to 0.8 x that "
            "(40-400 Hz, 24 dB/oct) - the rumble and mud it adds under the kick and bass goes, what it plays stays. "
            "Exported again: the energy below the cut and the level above it, before / after. dry_run=true plans "
            "only. Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "start": _POSITION, "end": _POSITION,
            "keep_pct": {"type": "number", "minimum": 0.05, "maximum": 5, "default": 0.5},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_gain_match",
        description=(
            "Level-matches an insert so switching it compares sound, not loudness: the track exported solo with the "
            "insert bypassed and active, the loudness difference measured (LUFS), and the plug-in's own output / "
            "gain parameter (in dB) moved by minus that; exported again (within 0.5 dB). apply=false measures only; "
            "a plug-in without an output parameter gets the difference reported. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "insert": _INSERT,
            "start": _POSITION, "end": _POSITION,
            "apply": {"type": "boolean", "default": True},
        }, ["track", "insert"]),
    ),
    Tool(
        name="cubase_master_qc",
        description=(
            "Delivery QC of the master: start..end exported (or `file`, a WAV) and checked - format (44.1 kHz+, 24-bit "
            "or float), clipping and true peak (-1 dBTP), DC offset, dropouts (digital silence of 30 ms+ inside the "
            "music), clicks, mono compatibility, loudness against Spotify / YouTube / Amazon / Tidal (-14) and Apple "
            "Music (-16: how much each turns it down), dynamics (PLR under 6 dB: squashed). Each check pass / warn / "
            "fail with its number, and a verdict. Read-only apart from the export. Zone=green."
        ),
        inputSchema=_schema({
            "start": _POSITION, "end": _POSITION,
            "file": {"type": "string", "description": "A WAV to check instead of exporting the mix."},
        }),
    ),
    Tool(
        name="cubase_project_report",
        description=(
            "Writes the session up as a Markdown file in the project folder (or `path`) - a hand-over to a mixing "
            "engineer, a collaborator or the next session: tempo and signature (and changes), sections (cycle "
            "markers), the chord track (chords=true, ~10 s), every track (type, events and the bars they span, fader, "
            "pan, mute / solo, inserts with off / bypassed, sends, the channel EQ bands in use, low / high cut), the "
            "outputs, and with mix=true the mix's loudness, true peak and tonal balance over start..end. Returns the "
            "file. Read-only apart from the file. Zone=green."
        ),
        inputSchema=_schema({
            "chords": {"type": "boolean", "default": True},
            "mix": {"type": "boolean", "default": False},
            "start": _POSITION, "end": _POSITION,
            "path": {"type": "string", "description": "Where to write the .md (default: the project folder)."},
        }),
    ),
    Tool(
        name="cubase_export_chops",
        description=(
            "Cuts an audio event (the first on `track`, or the one at `at`) at its silences into its phrases / hits "
            "and writes each as its own WAV in <project>/Chops (or `folder`): from 5 ms before its attack to 20 ms "
            "after its sound, 5 ms fades, named with its number and - pitched material - its main note in Cubase's "
            "naming (C3 = middle C): 'Vox_chop_03_A2.wav'. For a sampler: vocal chops, one-shots from a drum take. "
            "min_silence_s (0.25) is the gap that separates, threshold_db the silence level (default: between the "
            "noise floor and the material), min_len_s (0.12) drops shorter bits. Returns each chop's bar position, "
            "length and note. The project is not changed. Zone=green."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "at": _POSITION,
            "min_silence_s": {"type": "number", "minimum": 0.05, "maximum": 5, "default": 0.25},
            "threshold_db": {"type": "number", "maximum": 0},
            "min_len_s": {"type": "number", "minimum": 0.02, "maximum": 10, "default": 0.12},
            "folder": {"type": "string"},
            "name": {"type": "string", "description": "The file name prefix (default: the track's name)."},
        }, ["track"]),
    ),
    Tool(
        name="cubase_spread_pan",
        description=(
            "Spreads the mix across the stereo field the way a mixing engineer starts: every track exported solo "
            "once; centred stay the low end and the focus (kick, snare, bass, 808, lead vocal by name, anything with "
            "its energy low) and tracks already stereo (panning one narrows it); pairs named alike (Gtr L / R, Keys "
            "1 / 2, BV + BV Dbl) mirrored out to width x 100; the rest, louder first, to the side holding less energy, "
            "further out the brighter they are (hats and percussion furthest). Only tracks still centred move unless "
            "overwrite=true. Pans read back; the left-right energy balance before / after. dry_run=true plans only. "
            "Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "start": _POSITION, "end": _POSITION,
            "width": {"type": "number", "minimum": 0.2, "maximum": 1, "default": 0.8},
            "overwrite": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_modulate",
        description=(
            "A key change: the song from from_bar (to to_bar, or its end) moved by `semitones` (-12..12) - the last "
            "chorus a step up. Every MIDI / instrument track's notes there transposed (drum tracks - by name or "
            "channel 10 - left alone); every audio event there pitch-shifted with its formants kept, an event running "
            "into from_bar (or past to_bar) split there first (audio=false: MIDI only; drum audio tracks by name left "
            "alone); the chord track's chords there renamed and written back (when they start at from_bar). "
            "`tracks` limits it. Each piece checked; a failing track does not stop the rest. dry_run=true lists what "
            "would move. ~20 s per audio event. Zone=yellow."
        ),
        inputSchema=_schema({
            "from_bar": {"type": "integer", "minimum": 1},
            "semitones": {"type": "integer", "minimum": -12, "maximum": 12},
            "to_bar": {"type": "integer", "minimum": 1},
            "tracks": {"type": "array", "items": {"type": "string"}},
            "audio": {"type": "boolean", "default": True},
            "chord_track": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["from_bar", "semitones"]),
    ),
    Tool(
        name="cubase_timing_check",
        description=(
            "How tight is it: every track's onsets over start..end (audio hits, note starts) against the grid - the "
            "signed mean (+ late: a player behind the beat), median distance, share within 10 ms, spread - and "
            "against a reference track (the kick by name, or `reference`): the mean offset of the onsets that land "
            "together (a bass 18 ms behind the kick, guitars flamming). A verdict per track (tight / loose / ahead / "
            "behind) and the edit that fixes it (quantize to the grid or to the reference). Read-only. Zone=green."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "start": _POSITION, "end": _POSITION,
            "grid": {"type": "string", "default": "1/16"},
            "reference": {"type": "string", "description": "The track the others are measured against (default: the kick)."},
        }),
    ),
    Tool(
        name="cubase_name_tracks",
        description=(
            "Names tracks by what they hold - those still called 'Audio 01', '音频 02', 'MIDI 03' ... (`tracks`, or "
            "overwrite=true for all): audio by its sound (hits that die away: Drums / Kick / Hats / Snare / Perc; "
            "noise: FX; one line on the harmonics of its pitch: Bass / Vocal (vibrato) / Lead; chords: Pad (slow "
            "attacks) / Keys), MIDI by its notes (Drums on channel 10, Bass, Pad, Chords, Melody). Names already "
            "there get a number. Each row says why; dry_run=true names nothing. Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "overwrite": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_reverb_depth",
        description=(
            "Front to back with one reverb: every audio / instrument track (or `tracks`) sent to it by its layer - "
            "dry (kick, bass, sub, 808: no send), front (lead vocal, snare, hats: -24 dB), middle (the rest: -16 "
            "dB), back (pads, strings, choirs, ambiences, FX: -9 dB); `layers` {track: dry | front | middle | back} "
            "and `levels` {layer: dB} override. The reverb is the FX channel already holding a reverb (or `reverb`), "
            "else a new FX channel 'Reverb' (`plugin`, or Cubase's default). Existing sends get their level; the "
            "others are routed in one go (project saved and reopened). Its pre-delay set to `predelay` ('1/64') at "
            "the song's tempo. Every send read back; dry_run=true plans only. Zone=yellow."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "layers": {"type": "object", "additionalProperties": {"type": "string", "enum": ["dry", "front", "middle", "back"]}},
            "levels": {"type": "object", "additionalProperties": {"type": "number"}},
            "reverb": {"type": "string"},
            "plugin": {"type": "string"},
            "predelay": {"type": "string", "default": "1/64"},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_find_loop",
        description=(
            "Where do N bars loop best: the mix (or one `track`, solo) over start..end (default the whole song) cut "
            "into bars and every start and length (`bars`, default 1, 2, 4, 8) scored - repeat (alike to the bars "
            "after it: a groove, not a transition), seam (its end like what comes before its start), steady (no "
            "build inside), presence (level against the loudest bars), a start on the phrase preferred. The best "
            "`top` (3), each other music; export=true writes the best with cubase_export_loop. Zone=green."
        ),
        inputSchema=_schema({
            "track": _CHANNEL,
            "start": {"type": "integer", "minimum": 1},
            "end": {"type": "integer", "minimum": 2, "description": "The bar after the last one searched."},
            "bars": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 16}},
            "top": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
            "export": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_batch",
        description=(
            "Runs several cubase_* tool calls in order in one call: steps=[{tool, args}]. Stops at the first step "
            "that fails (stop_on_error=false runs them all); each step's ok / verified / error and its result "
            "(brief=true: without the results). For a sequence whose steps do not depend on reading each other's "
            "results - e.g. setting several channels, writing several parts. No nesting. Zone: that of its steps."
        ),
        inputSchema=_schema({
            "steps": {"type": "array", "items": {"type": "object", "properties": {
                "tool": {"type": "string"}, "args": {"type": "object"}}, "required": ["tool"]}},
            "stop_on_error": {"type": "boolean", "default": True},
            "brief": {"type": "boolean", "default": False},
        }, ["steps"]),
    ),
    Tool(
        name="cubase_balance",
        description=(
            "Sets faders so each track, soloed, measures its target loudness: targets={track: LUFS} (e.g. {\"Kick\": "
            "-14, \"Bass\": -16, \"Pad\": -24} - plan the balance in LU, the tool hits it). Each track is exported "
            "solo over start..end with the main output's inserts bypassed, measured (integrated LUFS), its fader moved "
            "by the difference and measured again (passes=2: one correction). Tracks reading volume automation are "
            "left alone with the amount to move their automation; a fader past +6 dB asks for input gain. "
            "dry_run=true only measures. One export per track and pass. Zone=yellow."
        ),
        inputSchema=_schema({
            "targets": {"type": "object", "additionalProperties": {"type": "number"}},
            "start": _POSITION, "end": _POSITION,
            "passes": {"type": "integer", "minimum": 1, "maximum": 3, "default": 2},
            "dry_run": {"type": "boolean", "default": False},
        }, ["targets"]),
    ),
    Tool(
        name="cubase_list_sounds",
        description=(
            "Lists the sound choices a plug-in exposes as named parameters (kit, style, preset, program, patch, bank "
            "...), with every option and the current one, e.g. UJAM Beatmakers' 'Kit' and 'Style'; set one with "
            "cubase_set_plugin_param(param=..., display=<option>). Plug-ins that keep their presets only in their own "
            "window (Surge XT, EZkeys, XO, FabFilter ...) report none: the bridge never opens plug-in windows "
            "(.vstpreset files: cubase_list_presets / cubase_load_preset). "
            "Listing steps through the choices once (the value is put back). Cubase 15.0.20+. Zone=green."
        ),
        inputSchema=_schema({"channel": _CHANNEL, "insert": _INSERT}, ["channel"]),
    ),
    Tool(
        name="cubase_index_samples",
        description=(
            "Analyses the WAV / AIFF files below the given folders (no Cubase needed; tempo and key written in file names "
            "such as '86 BPM A Min' win over the estimate): tempo (BPM, snapped for loops cut "
            "to whole beats), key (or the note of a single-note sound), loop / one-shot / sustained, length, loudness "
            "(LUFS), brightness (spectral centroid), low end. Results are kept in %LOCALAPPDATA%\\CubaseAIBridge\\"
            "samples.json; unchanged files are not analysed again. max_seconds limits one call (call again to go on). "
            "Zone=green (writes the index only)."
        ),
        inputSchema=_schema({
            "folders": {"type": "array", "items": {"type": "string"}},
            "max_seconds": {"type": "number", "minimum": 5, "maximum": 600, "default": 120},
        }, ["folders"]),
    ),
    Tool(
        name="cubase_find_samples",
        description=(
            "Searches the sample index (cubase_index_samples): bpm (± bpm_tolerance, half / double time count unless "
            "half_double=false), key ('A minor', 'Am', 'F#'; the relative major / minor counts unless relative=false), "
            "kind (loop / one-shot / sustained), min_s / max_s length, brightness (dark / bright, against the rest of "
            "the index), words (all must appear in the path), folder. like=<a WAV / AIFF path>: the files that sound "
            "most like it instead (band levels 50 Hz .. 10 kHz and the attack / decay shape; the other filters narrow "
            "the files compared; a file's timbre is measured on first use and kept in the index). Best matches "
            "first; import one with cubase_import_audio. Read-only, zone=green."
        ),
        inputSchema=_schema({
            "bpm": {"type": "number"},
            "bpm_tolerance": {"type": "number", "default": 4},
            "half_double": {"type": "boolean", "default": True},
            "key": {"type": "string"},
            "relative": {"type": "boolean", "default": True},
            "kind": {"type": "string", "enum": ["loop", "one-shot", "sustained"]},
            "min_s": {"type": "number"},
            "max_s": {"type": "number"},
            "brightness": {"type": "string", "enum": ["dark", "bright"]},
            "words": {"type": "string"},
            "folder": {"type": "string"},
            "like": {"type": "string", "description": "A sound to match (WAV / AIFF path), e.g. an exported kick."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
        }),
    ),
    Tool(
        name="cubase_analyze_audio",
        description=(
            "Analyses a WAV file (no Cubase needed): integrated loudness (LUFS, ITU-R BS.1770-4 / EBU R128), "
            "momentary and short-term maxima, loudness range (LU), sample peak and true peak (dBTP, 4x oversampled, "
            "±0.1 dB), RMS, crest factor, DC offset, clipped samples, stereo correlation and side level, energy per "
            "band (sub .. air) and the gain to common loudness targets; musical=true (default) adds the tempo "
            "(with half / double alternatives), the loop length when the file is a whole number of bars (and the exact "
            "tempo for it) and the key. Read-only, zone=green."
        ),
        inputSchema=_schema({"path": {"type": "string"}, "musical": {"type": "boolean", "default": True}}, ["path"]),
    ),
    Tool(
        name="cubase_analyze_song",
        description=(
            "Maps a whole song in a WAV (no Cubase needed) - a reference to arrange after: tempo (or bpm=...), the "
            "bar grid (beat phase, downbeat, a pickup before bar 1), sections where the music changes (at least 4 "
            "bars) with letters for the ones that return - equal letter = same harmony, timbre and level, A' = A's "
            "harmony with another arrangement or level - and per section length, loudness (and vs the song), energy "
            "rank, brightness, low end, onsets per bar; the key; the form as a line ('A A' B A' B A'). Names like "
            "verse / chorus are left to you (the loudest recurring letter is usually the chorus). project=true maps "
            "this project's own mix instead (bars start..end exported once, on the project's grid: sections in "
            "project bars) - to set the song beside a reference. chords=true adds the chord of every bar and each "
            "section's progression ('Am F C G'). Read-only, zone=green."
        ),
        inputSchema=_schema({"path": {"type": "string"},
                             "bpm": {"type": "number", "minimum": 40, "maximum": 260,
                                     "description": "The tempo when it is known (or the detection gave half / double)."},
                             "project": {"type": "boolean", "default": False,
                                         "description": "Map this project's own mix (exported once) in project bars."},
                             "chords": {"type": "boolean", "default": False,
                                        "description": "Also the chord of every bar and each section's progression."},
                             "start": {"type": "integer", "minimum": 1}, "end": {"type": "integer", "minimum": 1}}),
    ),
    Tool(
        name="cubase_compare_song",
        description=(
            "This song against a reference WAV, as an arranger compares them: both mapped like cubase_analyze_song "
            "(the project's mix exported once, bars start..end), then side by side - form, section lengths, how far "
            "the sections spread in loudness, how much the main section (the loudest recurring letter) lifts over "
            "the one before it, how much the brightness moves, when the main section first arrives, overall level, "
            "tempo, key - with the differences worth acting on spelled out. reference_bpm when the reference's "
            "tempo is known. ~15 s + the export. Read-only, zone=green."
        ),
        inputSchema=_schema({"reference": {"type": "string"},
                             "reference_bpm": {"type": "number", "minimum": 40, "maximum": 260},
                             "start": {"type": "integer", "minimum": 1}, "end": {"type": "integer", "minimum": 1}},
                            ["reference"]),
    ),
    Tool(
        name="cubase_read_arrangement",
        description=(
            "Reads what is on the timeline: tempo (and changes), time signature, every audio / instrument / MIDI "
            "track with its clips (start, end, name, audio file, note count) and the notes (position, key, name with "
            "C3 = 60, length in quarters, velocity), plus position and cycle markers (IDs and positions; names only "
            "when 'Export Markers' is ticked in Cubase's MIDI export options). Positions as Cubase shows bars+beats. "
            "Exports DAWproject + a MIDI file to a temp folder and deletes them (the audio the project uses is copied "
            "into the export, so big projects take longer); ~10 s. tracks / from_bar / to_bar narrow it; notes='auto' "
            "lists notes up to max_notes. A MIDI track's parts come from stepping through its event edges (moves the "
            "cursor and selection, both put back). Read-only, zone=green."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}, "description": "Track names (exact or part)."},
            "from_bar": {"type": "integer", "minimum": 1},
            "to_bar": {"type": "integer", "minimum": 1},
            "notes": {"type": "string", "enum": ["auto", "all", "none"], "default": "auto"},
            "max_notes": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 400},
            "markers": {"type": "boolean", "default": True, "description": "Scan marker positions (~3-5 s)."},
        }),
    ),
    Tool(
        name="cubase_write_midi",
        description=(
            "Writes notes onto an instrument or MIDI track from bar `bar` on: a chord progression ('Fmaj7 Em7 | Dm7:2 "
            "G7:2 | %': one bar each unless ':<quarters>'; '%' repeats; maj7, m7, 7, m9, add9, sus4, m7b5, dim7, 13, "
            "slash chords ...) voiced smooth / root / spread from `octave` (C3 = 60) and played as block, arp, "
            "arp_down or pulse (every `rate` quarters); a bass line ('roots', 'root_fifth' or 'F1:4 E1:2 r:2'); drum "
            "patterns ({'kick': 'x...x...', 'snare': '....x...', 'hat': 'x.x.x.x.'}: one character per 16th, x hit, X "
            "accent, o soft, g ghost, . rest; GM drum keys); plain notes ([pitch, start, length, velocity] in quarters "
            "from the start bar). Drums and chords loop to the longest part, repeat repeats the block, swing 50-75 "
            "shifts off-beat 16ths (swing_unit=8: 8ths). controllers=[...] adds CC / pitch bend / aftertouch curves "
            "and sustain='chords' | 'bar' | 'half' | '1/2' | 'hold' pedals (CC64) into the part. midi_file=<.mid> "
            "writes a file's notes and controllers (midi_track: one of its tracks; midi_bars: some of its bars, looped "
            "exactly by repeat); bass_follow=<drum track> writes a bass on its kicks (the chords' roots; the chords "
            "are not played then); counter_to=<melody track> writes a counter-melody against it over the chords: "
            "guide tones (thirds, sevenths) voice-led smoothly, below the melody (counter_above=true: over it), no "
            "crossing, unisons, seconds against it or parallel fifths / octaves, walking in scale steps where the "
            "melody rests or holds - for strings, horns, a second synth. The notes are added "
            "as a new part (existing ones stay). new_track='instrument' / "
            "'midi' creates the track (+ instrument to load). Reads the track back and checks every note and "
            "controller event (verify). "
            "dry_run=true only returns the notes (and writes file= .mid). ~25 s. Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            "bar": {"type": "integer", "minimum": 1, "default": 1},
            "chords": {"type": ["string", "array"]},
            "style": {"type": "string", "enum": ["block", "arp", "arp_down", "pulse"], "default": "block"},
            "rate": {"type": "number", "default": 0.5, "description": "Quarters per arp / pulse step."},
            "voicing": {"type": "string", "enum": ["smooth", "root", "spread"], "default": "smooth"},
            "octave": {"type": "integer", "minimum": 0, "maximum": 6, "default": 3},
            "bass": {"type": ["string", "array"]},
            "play_chords": {"type": "boolean", "default": True, "description": "false: the chords only drive bass='roots' / 'root_fifth'."},
            "bass_octave": {"type": "integer", "minimum": 0, "maximum": 4, "default": 1},
            "drums": {"type": "object", "additionalProperties": {"type": "string"}},
            "steps": {"type": "integer", "minimum": 1, "default": 16, "description": "Drum steps per bar."},
            "notes": {"type": "array"},
            "swing": {"type": "number", "minimum": 50, "maximum": 75, "default": 50},
            "swing_unit": {"type": "integer", "enum": [16, 8], "default": 16, "description": "Swing 16th or 8th notes."},
            "repeat": {"type": "integer", "minimum": 1, "maximum": 64, "default": 1},
            "velocity": {"type": "integer", "minimum": 1, "maximum": 127},
            "new_track": {"type": "string", "enum": ["instrument", "midi"]},
            "instrument": {"type": "string"},
            "verify": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
            "file": {"type": "string", "description": "Also save the generated .mid here."},
            "controllers": _CONTROLLERS,
            "sustain": _SUSTAIN,
            "midi_file": {"type": "string", "description": "A .mid file whose notes (and CC / pitch bend / program events) "
                          "are written at bar - musical positions, the file's tempo does not matter."},
            "midi_track": {"type": ["string", "integer"], "description": "Which track of midi_file (name or 1-based number among "
                           "the tracks with notes); default all of them."},
            "bass_follow": {"type": "string", "description": "A drum track (MIDI kick notes, or an audio loop's low "
                            "hits): the bass plays the chords' roots on its kicks, each note to the next."},
            "counter_to": {"type": "string", "description": "A melody track (MIDI / instrument): write a counter-melody "
                           "against its notes over `chords` (repeat times)."},
            "counter_above": {"type": "boolean", "default": False, "description": "The counter-melody over the melody instead of under it."},
            "midi_bars": {"type": ["integer", "array"], "items": {"type": "integer"},
                          "description": "[first, last] bars of midi_file (its own signature); repeat then loops exactly that range."},
        }, ["track"]),
    ),
    Tool(
        name="cubase_drum_fill",
        description=(
            "Drum fills into section changes on a drum track (instrument / MIDI; GM notes unless drum_notes={kick, "
            "snare, crash, tom_high, tom_mid, tom_low, tom_floor}): the last `beats` (0.5-4) of the bar before each "
            "section start become a fill - style 'snare' (16ths rising), 'toms' (16ths down the toms), 'build' (8ths "
            "then 16ths, rising), 'stop' (the drums drop out) - with velocity [from, to]; the groove before the fill "
            "and the next bar stay, and crash=true (default) adds a crash on the new section's downbeat. at = bars "
            "where sections start, or 'markers' (default: the cycle and position markers, e.g. from cubase_song_form). "
            "Each fill is a cubase_edit_midi replace over two bars, read back note by note; dry_run=true plans only. "
            "~25 s per fill. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            "at": {"type": ["string", "array", "integer"], "items": {"type": "integer"}, "default": "markers"},
            "style": {"type": "string", "enum": ["snare", "toms", "build", "stop"], "default": "snare"},
            "beats": {"type": "number", "enum": [0.5, 1, 1.5, 2, 3, 4], "default": 1},
            "crash": {"type": "boolean", "default": True},
            "velocity": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 127}, "minItems": 2, "maxItems": 2},
            "drum_notes": {"type": "object", "additionalProperties": {"type": ["string", "integer"]}},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track"]),
    ),
    Tool(
        name="cubase_transition_fx",
        description=(
            "Transition effects synthesised to the project's tempo and placed at section starts on an audio track "
            "(`track`, made when missing; default 'Transitions'): kind 'riser' (noise sweeping up with a rising "
            "tone, ending exactly on the downbeat), 'reverse_cymbal' (into the downbeat), 'impact' (a boom on it), "
            "'downlifter' (sweeping down out of it); `bars` long (0.25-16), gain_db. at = bars where sections "
            "start, or 'markers'. The WAVs go into the project's Audio folder; each placement is checked against "
            "where it should end. dry_run=true plans only. ~5 s per effect. Zone=yellow."
        ),
        inputSchema=_schema({
            "kind": {"type": "string", "enum": ["riser", "reverse_cymbal", "impact", "downlifter"]},
            "at": {"type": ["string", "array", "integer"], "items": {"type": "integer"}, "default": "markers"},
            "bars": {"type": "number", "minimum": 0.25, "maximum": 16, "default": 2},
            "track": {"type": "string", "default": "Transitions"},
            "gain_db": {"type": "number", "minimum": -40, "maximum": 6, "default": 0},
            "dry_run": {"type": "boolean", "default": False},
        }, ["kind"]),
    ),
    Tool(
        name="cubase_edit_arrangement",
        description=(
            "Song structure on all tracks at once: action='insert_bars' (bar, bars: empty bars before `bar`, the "
            "rest moves right), 'delete_bars' (from_bar..to_bar removed, the rest moves left), 'copy_bars' (from_bar.."
            "to_bar copied to bar `to`; insert=true (default) first makes room there, false lays the copy over what is "
            "there), 'move_bars' (moved to before bar `to`, as numbered before the move), 'add_marker' (bar, name; "
            "to_bar makes a cycle marker). Markers move with inserted / deleted time. Copy / move split every track at "
            "the range edges; notes crossing them would be cut in two, so the edit stops and lists them unless "
            "allow_split=true. tracks=[...] (instrument / MIDI tracks) copies or moves notes only, without splitting "
            "or shifting anything. Reads the arrangement before and after and checks every note, audio event and "
            "marker (verify); dry_run=true only plans. ~30 s. Zone=yellow ([DESTRUCTIVE] for delete_bars / "
            "move_bars; Edit/Undo reverts step by step)."
        ),
        inputSchema=_schema({
            "action": {"type": "string", "enum": ["insert_bars", "delete_bars", "copy_bars", "move_bars", "add_marker"]},
            "bar": {"type": "integer", "minimum": 1},
            "bars": {"type": "integer", "minimum": 1},
            "from_bar": {"type": "integer", "minimum": 1},
            "to_bar": {"type": "integer", "minimum": 1},
            "to": {"type": "integer", "minimum": 1, "description": "Destination bar for copy / move."},
            "insert": {"type": "boolean", "default": True},
            "allow_split": {"type": "boolean", "default": False},
            "name": {"type": "string", "description": "Marker name."},
            "tracks": {"type": "array", "items": {"type": "string"}},
            "verify": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["action"]),
    ),
    Tool(
        name="cubase_song_form",
        description=(
            "Builds a song from sections already in the project: sections names bar ranges ({\"A\": [9, 12], "
            "\"B\": [13, 16]}), form lists them in order - a name, or {section, name, repeat, bars: [first, last] of the "
            "section, drop: [tracks muted in this entry, e.g. the drums of an intro]} - and each entry is copied (all "
            "tracks: notes, audio, parts) to the next free bar after the "
            "project's end (or from bar `at`, laid over what is there), with a named cycle marker per entry "
            "(markers=false: none). The source ranges are split at their edges first; notes crossing an edge stop "
            "the build unless allow_split=true. Reads the arrangement once before and once after and checks every "
            "note, audio event and marker; dry_run=true returns the plan (the bars each entry lands on). ~20 s + ~4 s "
            "per copy. Zone=yellow (Edit/Undo reverts step by step)."
        ),
        inputSchema=_schema({
            "sections": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "integer"}}},
            "form": {"type": "array", "items": {"type": ["string", "object"]}},
            "at": {"type": "integer", "minimum": 1, "description": "First bar of the song (default: after the project's end)."},
            "markers": {"type": "boolean", "default": True},
            "allow_split": {"type": "boolean", "default": False},
            "verify": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["sections", "form"]),
    ),
    Tool(
        name="cubase_energy_map",
        description=(
            "How the song moves: one export of bars start..end (default the whole project), per bar loudness "
            "(K-weighted, LUFS scale), brightness (spectral centroid), width (side vs mid, dB), low end (% below "
            "120 Hz), tracks playing and notes starting; per section (the cycle markers - e.g. from "
            "cubase_song_form -, else the position markers, else 8-bar blocks; or sections={name: [first, last]} / "
            "bars_per_section) the same averaged, the change from the section before, and flags where an ear would "
            "stop: 'no lift' (under 1 LU and no more tracks or brightness), drops of 4 LU+, jumps of 6 LU+. Plus the "
            "loudest / quietest section and the span. ~15 s + the export. Read-only, zone=green."
        ),
        inputSchema=_schema({
            "start": {"type": "integer", "minimum": 1}, "end": {"type": "integer", "minimum": 1},
            "sections": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "integer"}}},
            "bars_per_section": {"type": "integer", "minimum": 1, "maximum": 64},
        }),
    ),
    Tool(
        name="cubase_write_automation",
        description=(
            "Writes automation on a track by playing from_bar..to_bar (to_bar whole; points alone give the range) "
            "in real time with write on and streaming the curve like a moved control (direct-access values record "
            "nothing). parameter: volume (dB, '-inf'), pan (-100 L..100 R), mute (0/1), send_level (dB) / send_on "
            "with send 1-8, low_cut / high_cut (Hz; the filter is switched on), eq_gain (dB) / eq_freq (Hz) / eq_q "
            "with band 1-4, quick_control (0..1) with index 1-8 (instrument parameters assigned to it), plugin "
            "(insert + param; 0..1, display=true for its own numbers). Curve: points [[pos, value]...], ramp "
            "{from, to, shape}, lfo {min, max, period '1/4', wave, phase}, steps {values, every '1/8'} or duck "
            "{trigger: kick track, from, to, release} (a dip at every trigger note: side-chain-style pumping); straight "
            "lines run in the parameter's 0..1 range like Cubase's own. lanes=[{parameter, curve...}] writes several "
            "parameters of the track in one pass. Assumes Cubase's Touch mode (default); the automation outside the "
            "range stays. Each lane is read back where Cubase follows it (verify; one retry). quiet=true mutes the "
            "main output while playing. dry_run=true only plans. Takes the range's length + ~8 s. Cubase 15.0.20+, "
            "script 1.5. Zone=yellow (overwrites automation in the range; Edit/Undo reverts a pass)."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            **_AUTOMATION_TARGET,
            **_AUTOMATION_CURVE, **_DUCK,
            "lanes": {"type": "array", "items": {"type": "object", "properties": {**_AUTOMATION_TARGET, **_AUTOMATION_CURVE, **_DUCK},
                                                 "required": ["parameter"], "additionalProperties": False},
                      "description": "Several parameters of the track in one pass (instead of the single-lane fields)."},
            "from_bar": _POSITION,
            "to_bar": _POSITION,
            "quiet": {"type": "boolean", "default": True},
            "verify": {"type": "boolean", "default": True},
            "retry": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track"]),
    ),
    Tool(
        name="cubase_ride_volume",
        description=(
            "Rides a track's level like an engineer on the fader (a vocal rider): the track exported solo over bars "
            "start..end (its inserts kept, sends and automation read off), its loudness measured every `step` of a "
            "bar (400 ms windows), and volume automation written around the current fader that brings each step to "
            "target_lufs (default: the median of the passages where it plays) - within +-max_db, held through rests, "
            "smoothed. Then exported again with the automation to report how much the level spread shrank. Writes in "
            "real time (as long as the range plays). dry_run=true only measures and plans. Zone=yellow."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            "start": {"type": "integer", "minimum": 1}, "end": {"type": "integer", "minimum": 1},
            "target_lufs": {"type": "number", "minimum": -60, "maximum": 0},
            "max_db": {"type": "number", "minimum": 0.5, "maximum": 12, "default": 6},
            "step": {"type": "number", "enum": [0.0625, 0.125, 0.25, 0.5], "default": 0.125},
            "verify": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track", "start", "end"]),
    ),
    Tool(
        name="cubase_read_automation",
        description=(
            "Reads the automated values of one track parameter over from_bar..to_bar (to_bar whole, default "
            "from_bar's bar) every '1/4' (note value or '1 bar'; at most 128 positions): the cursor is moved there "
            "and the value Cubase follows is read (read automation is switched on meanwhile). Same parameter fields "
            "as cubase_write_automation. ~0.15 s per position + ~4 s. Cubase 15.0.20+, script 1.5. Read-only "
            "(zone=green); the cursor is put back."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            **_AUTOMATION_TARGET,
            "from_bar": _POSITION,
            "to_bar": _POSITION,
            "every": {"type": ["string", "number"], "default": "1/4"},
        }, ["track", "parameter", "from_bar"]),
    ),
    Tool(
        name="cubase_clear_automation",
        description=(
            "Deletes all automation of one track (every lane: volume, pan, sends, plug-ins ...) with Cubase's project "
            "logical editor; Cubase's range variants act on the whole track, so to clear a range overwrite it with "
            "cubase_write_automation. Lists the lanes removed (DAWproject export, before and after). ~15 s. "
            "Zone=red ([DESTRUCTIVE]: pass confirm=true; Edit/Undo brings it back)."
        ),
        inputSchema=_schema({"track": {"type": "string"}, "confirm": {"type": "boolean", "default": False}}, ["track"]),
    ),
    Tool(
        name="cubase_analyze_harmony",
        description=(
            "Analyses the notes already in the project (instrument / MIDI tracks; drum tracks left out by name, "
            "exclude=[...] for more): the key (Krumhansl profiles, with a runner-up), the chord per bar / half bar / "
            "beat (per) with Roman numerals in that key, and per track its range, notes per bar and polyphony. "
            "tracks / from_bar / to_bar narrow it. One arrangement read (~10 s). Read-only (zone=green)."
        ),
        inputSchema=_schema({
            "tracks": {"type": "array", "items": {"type": "string"}},
            "from_bar": {"type": "integer", "minimum": 1}, "to_bar": {"type": "integer", "minimum": 1},
            "per": {"type": "string", "enum": ["bar", "half", "beat"], "default": "bar"},
            "exclude": {"type": "array", "items": {"type": "string"}},
        }),
    ),
    Tool(
        name="cubase_read_tempo_map",
        description=(
            "Reads the tempo track (tempo changes, ramps) and time signatures through File > Export Master Track "
            "(~2 s). Read-only (zone=green)."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_set_tempo_map",
        description=(
            "Writes the tempo track and time signatures through File > Import Master Track. tempo: a number (one tempo "
            "for the whole song) or [{bar or position, bpm, ramp}] where ramp=true glides linearly from the previous "
            "change to this one; signature: 'n/d' or [{bar, signature}]. mode='replace' (the lists become the tracks; "
            "bar 1 keeps its value when not given) or 'merge' (added, replacing changes at the same place). Positions "
            "count bars with the new signatures. Parts, notes and automation keep their bars; audio on linear-time "
            "tracks keeps its seconds (not stretched). Read back and compared (verify); the old tempo track stays as "
            "an inactive track version. dry_run=true only plans. ~5 s. Zone=yellow (Edit/Undo reverts)."
        ),
        inputSchema=_schema({
            "tempo": {"type": ["number", "array"], "items": {"type": "object", "properties": {
                "bar": {"type": "number", "minimum": 1}, "position": {"type": "string"},
                "bpm": {"type": "number", "minimum": 20, "maximum": 300}, "ramp": {"type": "boolean"}},
                "required": ["bpm"]}},
            "signature": {"type": ["string", "array"], "items": {"type": "object", "properties": {
                "bar": {"type": "integer", "minimum": 1}, "signature": {"type": "string"}}, "required": ["signature"]}},
            "mode": {"type": "string", "enum": ["replace", "merge"], "default": "replace"},
            "verify": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_write_chords",
        description=(
            "Writes chord symbols onto Cubase's chord track (created when missing; chord events already in that range "
            "are replaced) from bar `bar`: chords like 'Fmaj7 Em7 | Dm7:2 G7:2 | C' (one bar each unless :quarters; "
            "'%' repeats). Done with Chords/Make Chords on a temporary MIDI track (removed afterwards), then read back "
            "with Chords to MIDI. Cubase names the chord from its notes and keeps no slash bass (C/E comes back as C: "
            "reported). Tracks set to follow the chord track change with it. dry_run=true only plans. ~20 s. "
            "Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "chords": {"type": ["string", "array"]},
            "bar": {"type": "integer", "minimum": 1, "default": 1},
            "verify": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["chords"]),
    ),
    Tool(
        name="cubase_read_chords",
        description=(
            "Reads the chord track: each chord event's position, symbol, length and the notes Cubase plays for it "
            "(Chords to MIDI onto a temporary MIDI track, removed afterwards). from_bar / to_bar narrow it. ~10 s. "
            "Cubase 15.0.20+. Read-only for the song (zone=green)."
        ),
        inputSchema=_schema({"from_bar": {"type": "integer", "minimum": 1}, "to_bar": {"type": "integer", "minimum": 1}}),
    ),
    Tool(
        name="cubase_render",
        description=(
            "Renders a track to audio with Render in Place: all its parts / events, or only the one at `bar`, onto a "
            "new audio track '<name> (R)'; Cubase mutes the source. The render settings are Cubase's Render Setup "
            "(a custom-drawn window the bridge cannot change; default: channel settings). Lists the new events. "
            "Takes about the material's length. Cubase 15.0.20+. Zone=yellow (Edit/Undo reverts)."
        ),
        inputSchema=_schema({"track": {"type": "string"}, "bar": _POSITION}, ["track"]),
    ),
    Tool(
        name="cubase_edit_audio",
        description=(
            "Edits one audio event: the event of `track` under position `at`. action='split_silence' cuts it at "
            "every silence of min_silence_s or more (and removes the silent pieces with delete=true), like Detect "
            "Silence. action='fade' (fade_in / fade_out "
            "lengths like '1/8', '1/2', '1 bar'; remove_fades=true; Cubase's own fades, read back), 'split' "
            "(positions inside the event), 'delete', or 'process': operations applied in order to the event's audio "
            "and imported in its place (replace=false puts it on a new track) - gain_db, normalize_db (peak), "
            "reverse, pitch (semitones, length kept), speed (tape: 0.5 = half speed, an octave down), stretch "
            "(length factor, pitch kept), lowpass_hz, highpass_hz, bitcrush (bits), downsample_hz (sample-and-hold), "
            "chop {grid: '1/8', pattern: '1 2 3 3 - r4'} (slices by number, '-' silence, r = reversed, '3*4' slice 3 fired 4 times in its step - a roll, '3^-12' an octave down), fit_bars "
            "(n or {bars, mode: 'stretch' | 'speed'}), fit_bpm (the audio's tempo, or {from, mode}: to the project "
            "tempo), tape_stop / tape_start (a length like '1/2'), quantize (a grid like '1/16', or {grid, swing 50-75, strength %, "
            "window: how far off an onset may be, 0-0.5 of a step}: slices at the onsets moved onto the project grid, "
            "the mean distance to the grid before / after reported; or {to_track, band, strength, window_ms (40)}: "
            "onto another track's onsets - a bass onto the kick - instead of the grid), to_key ('A minor': the "
            "audio's key is detected "
            "and shifted onto it, -6..+5 semitones, across modes through the relative major), tune ('A minor' or "
            "{scale, strength %}: pitch correction of one voice - each note moved toward the nearest scale pitch, "
            "the mean distance in cents before / after reported), denoise (true, amount_db, or {amount_db 3-40, "
            "sensitivity}: spectral gating with a noise profile learned from the quietest tenth - needs a pause), "
            "declick (true or {sensitivity}: short spikes bridged, onsets left alone; counted before / after), gate "
            "(true, threshold_db, or {threshold_db, floor_db, attack_ms, hold_ms, release_ms}: the quiet parts between "
            "phrases turned down; the threshold found between noise floor and material by default), harmony (an "
            "interval: 3 = a third up, -3 = a third down, 2..8; or {interval, scale: 'A minor' (default: detected), "
            "keep_between 0-1}: every note of one voice shifted onto the scale tone that far away, checked by "
            "detecting the result's notes), double (true or {delay_ms, depth_ms}: an artificial double through a "
            "wandering delay, a few cents of detune), deess (true, a frequency, or {freq (5500), threshold_db (-12 "
            "under the voice's loud level), reduction_db (8)}: the band above freq turned down where it pokes out), "
            "breaths (true or reduction_db (10): unvoiced noisy stretches of 0.12-1 s between phrases turned down), "
            "shift_ms (-100..100: the audio moved by that much, the length kept; phase alignment). Tone: width (0 "
            "mono .. 1 as is .. 3), mono_bass (Hz, default 120: the low end summed to mono), transient "
            "({attack_db, sustain_db}, each -12..12), saturate (drive_db, or {drive_db, type: tape | tube | hard}: "
            "level kept), reverse_reverb (seconds, default 1.5: a swell that ends where the sound starts - placed "
            "that much earlier), concert_pitch (A4 to tune to, default 440: the audio's own tuning found from its "
            "spectral peaks and shifted onto it, e.g. a sample at A = 432), loudness (target LUFS: the event's gain "
            "set so it measures that - takes / samples brought to one level), formant (semitones -12..12: the "
            "voice's colour - + smaller / brighter, - bigger / darker - with the pitch kept), dehum ('auto', 50 or "
            "60: mains hum and its harmonics found where they really sit - a buzz without its fundamental too - and "
            "notched out ~1.5 Hz wide, the notes between left alone; each line's level before / after), wobble "
            "(tape wow and flutter: wow_cents, or {wow_cents 15, wow_hz 0.6, flutter_cents 4, flutter_hz 8, drift "
            "0..1} - the pitch swaying, the length kept), pattern_gate ({grid: '1/16', pattern: 'x-x- xx-x', "
            "depth_db: -60, fade_ms: 3}: a rhythmic gate from the event's start, the muted steps down, no clicks), "
            "autopan (a cycle as a note length, '1/4' .. '2 bars', or {rate, depth 0..1 (0.6), shape sine | triangle, "
            "phase_deg}: equal-power panning back and forth in time with the song), break_edit (intensity 0..1, or {grid '1/16', intensity 0.5, seed, keep_downbeats}: a "
            "breakcore edit of a break - slices swapped with the same place in other bars or within their bar, "
            "reversed, pitched, gaps, every second bar ending in a rising snare roll; the pattern it made is reported "
            "as a chop pattern), deplosive (true, cut_hz, or "
            "{cut_hz 120, sensitivity 0.5..3}: the low thumps of 'p' / 'b' in a close-miked voice - 10-150 ms bursts "
            "below 150 Hz far over the voice's own low end - high-passed for just their length; each pop's time and "
            "how far its low band came down) pitch also takes "
            "{semitones, formant: "
            "true} (the voice's colour kept); harmony keeps "
            "the formants unless formant=false. harmony, double and reverse_reverb go to a new track unless "
            "replace=true. The "
            "processed WAV goes to the project's Audio folder; fades come along. Split and delete check that no other "
            "track changed (else Edit/Undo). dry_run=true only plans. 15-30 s. Cubase 15.0.20+. Zone=yellow "
            "([DESTRUCTIVE] for delete / process with replace: Edit/Undo reverts)."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            "at": _POSITION,
            "action": {"type": "string", "enum": ["fade", "split", "delete", "process", "split_silence"]},
            "silence": {"type": "object", "description": "split_silence: {threshold_db (default: between the floor "
                        "and the material), min_silence_s (0.3), pad_s (0.05: kept inside each silence), delete}"},
            "fade_in": {"type": ["string", "number"]},
            "fade_out": {"type": ["string", "number"]},
            "remove_fades": {"type": "boolean", "default": False},
            "positions": {"type": "array", "items": _POSITION},
            "operations": {"type": "array", "items": {"type": "object"},
                           "description": "e.g. [{'speed': 0.8}, {'lowpass_hz': 4000}, {'bitcrush': 10}]"},
            "replace": {"type": "boolean", "description": "Default true (in place), false for harmony / double "
                        "(a new track beside the original)."},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track", "at", "action"]),
    ),
    Tool(
        name="cubase_edit_event",
        description=(
            "One part or event on any track (the one under position `at`): action='mute' / 'unmute' (Cubase's event "
            "mute), 'duplicate' (count copies right after it, like Edit/Duplicate: a loop repeated), 'move' (to "
            "position `to`). Read back from the exports; other tracks are compared before and after (Edit/Undo if they "
            "changed). dry_run=true only plans. ~20 s. Cubase 15.0.20+. Zone=yellow (Edit/Undo reverts)."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            "at": _POSITION,
            "action": {"type": "string", "enum": ["mute", "unmute", "duplicate", "move"]},
            "to": _POSITION,
            "count": {"type": "integer", "minimum": 1, "maximum": 64, "default": 1},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track", "at", "action"]),
    ),
    Tool(
        name="cubase_audio_to_midi",
        description=(
            "Reads the notes out of one audio event (`track` at `at`): mode='melody' (one voice: YIN pitch tracking, "
            "notes with position, pitch, length, velocity; quantize='1/16' snaps them), 'chords' (per bar or half "
            "bar: chord symbol, fit, Roman numeral), plus the key, or 'drums' (kick / snare / hat hits of a drum loop "
            "with velocities, as GM notes C1 / D1 / F#1 unless drum_notes={kick, snare, hat}). write_to=<track> "
            "writes them there "
            "(new_track='instrument' / 'midi' + instrument to create it; through cubase_write_midi, read back). "
            "Polyphonic material in melody mode gives the strongest voice at best. WAV sources. ~15 s. Read-only "
            "unless write_to (zone=green / yellow)."
        ),
        inputSchema=_schema({
            "track": {"type": "string"}, "at": _POSITION,
            "mode": {"type": "string", "enum": ["melody", "chords", "drums"], "default": "melody"},
            "per": {"type": "string", "enum": ["bar", "half"], "default": "bar"},
            "quantize": {"type": "string"},
            "drum_notes": {"type": "object", "properties": {"kick": {"type": ["string", "integer"]},
                                                            "snare": {"type": ["string", "integer"]},
                                                            "hat": {"type": ["string", "integer"]}}},
            "write_to": {"type": "string"},
            "new_track": {"type": "string", "enum": ["instrument", "midi"]},
            "instrument": {"type": "string"},
        }, ["track", "at"]),
    ),
    Tool(
        name="cubase_set_routing",
        description=(
            "Routes sends or channel outputs to channels that already exist (the API cannot): changes=[{channel, "
            "send: 1-8, to: FX / group channel, on (default true), level_db} or {channel, output: true, to: group / FX "
            "/ output channel}; sidechain=<insert on `to`> feeds that plug-in's side-chain input instead (switch "
            "the side-chain on once in the plug-in window: the bridge cannot). Saves the project, closes it, sets the "
            "routing in the saved project file and opens it "
            "again (a copy of the file is kept in %LOCALAPPDATA%/CubaseAIBridge/backups and put back if the new routing "
            "does not show). dry_run=true lists the changes. ~10 s + the project's loading time. Cubase 15.0.20+. "
            "Zone=yellow ([DESTRUCTIVE]-like: pass confirm=true)."
        ),
        inputSchema=_schema({
            "changes": {"type": "array", "items": {"type": "object", "properties": {
                "channel": {"type": "string"}, "send": {"type": "integer", "minimum": 1, "maximum": 8},
                "output": {"type": "boolean"}, "to": {"type": "string"}, "on": {"type": "boolean"},
                "sidechain": {"type": ["integer", "string"], "description": "Insert (number / name) on `to` whose side-chain input the send feeds."},
                "level_db": {"type": "number", "maximum": 6}}, "required": ["channel", "to"]}},
            "confirm": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": False},
        }, ["changes"]),
    ),
    Tool(
        name="cubase_list_presets",
        description=(
            "Lists the .vstpreset files of the plug-in in a slot (insert number / name, or 'instrument') found in the "
            "standard VST3 preset folders (Documents, AppData, ProgramData), matched by the file's class ID; words "
            "filters by name. Plug-ins that keep presets in their own format (or Steinberg's .vstsound content) are not "
            "listed. Zone=green."
        ),
        inputSchema=_schema({"channel": _CHANNEL, "insert": _INSERT, "words": {"type": "string"}}, ["channel", "insert"]),
    ),
    Tool(
        name="cubase_save_preset",
        description=(
            "Saves the current state of the plug-in in a slot as a .vstpreset (from a DAWproject export; the project "
            "is not saved) into Documents/VST3 Presets/<vendor>/<plug-in>, where Cubase's preset browser finds it too "
            "(or folder). Zone=green for the song (writes a file)."
        ),
        inputSchema=_schema({"channel": _CHANNEL, "insert": _INSERT, "name": {"type": "string"},
                             "folder": {"type": "string"}, "overwrite": {"type": "boolean", "default": False}},
                            ["channel", "insert", "name"]),
    ),
    Tool(
        name="cubase_load_preset",
        description=(
            "Loads a .vstpreset (path, or a name from cubase_list_presets) into the plug-in in a slot. The preset must "
            "be of that plug-in (class ID) and its state as long as the plug-in's current one (plug-ins with a fixed "
            "parameter set; others are refused with nothing changed). Saves, closes, patches and reopens the project "
            "(backup kept and restored on failure) and compares the plug-in's state with the preset. ~10 s + loading "
            "time. Cubase 15.0.20+. Zone=yellow (pass confirm=true)."
        ),
        inputSchema=_schema({"channel": _CHANNEL, "insert": _INSERT, "preset": {"type": "string"},
                             "confirm": {"type": "boolean", "default": False},
                             "dry_run": {"type": "boolean", "default": False}}, ["channel", "insert", "preset"]),
    ),
    Tool(
        name="cubase_edit_midi",
        description=(
            "Edits the notes already on an instrument or MIDI track whose start lies in from_bar..to_bar (to_bar "
            "omitted: to the end; pitch_low / pitch_high narrow it): action='modify' with any of transpose "
            "(semitones), quantize ('1/16', '1/8T' ...; strength %, quantize_ends, swing 50-75 delays every second "
            "grid step, groove_from=<track> takes that track's timing and accents per grid step instead - an audio track gives its drum hits: the feel of a loop), velocity "
            "(set) / velocity_scale "
            "/ velocity_ramp {from, to}, scale (snap to it) / harmonize (scale degrees added), arpeggiate {rate, "
            "pattern, octaves}, double (semitone copies, e.g. [12] adds the octave above), thin {keep: 'beats' | "
            "'offbeats' | 'every' + n, min_velocity} (fewer notes, e.g. a sparser verse), fit_chords ('Am F | C G' from "
            "from_bar, 'chord_track', or {chords, on: 'beats' (default: the notes on the beat) | 'all'}: notes moved to "
            "the nearest tone of the chord sounding), fold_range ([low, high] like ['E0', 'G3'] (C3 = 60) / MIDI numbers, or an "
            "instrument or voice: 'bass', 'cello', 'violin', 'flute', 'trumpet', 'guitar', 'soprano', 'tenor' ...: "
            "notes outside moved by octaves into it, last), revoice ('smooth' | 'drop2' | 'drop3' | 'open', or {style, "
            "keep_bass (true), keep_top, range}: the chords already there - 3+ notes starting together - laid out "
            "again: smooth = the inversions nearest each other (a root-position block part becomes voice-led), drop2 "
            "/ drop3 / open = the jazz-guitar / big-band / pad spreads; the bass (and with keep_top the top note) "
            "stays), cleanup (true or {min_ticks 30, max_quarters}: first of all - doubled notes of one pitch "
            "removed, a note still sounding when its pitch starts again cut short, blips under min_ticks dropped, "
            "notes longer than max_quarters cut: MIDI played in or from cubase_audio_to_midi made clean), "
            "velocity_compress (1..100 %: every velocity pulled that far toward the mean), nudge_ms (-200..200: the "
            "notes moved that far - with pitch_low / pitch_high the snare laid back, the hats pushed), ghosts (true or "
            "{key 38, velocity 28, density 0.6, grid '1/16', seed}: soft ghost notes on the 16th before, the 16th after "
            "and the 8th after each main hit of that drum, where it does not play yet), strum (ticks) / "
            "(%) / velocity_add, humanize_timing (± ticks, 480 per quarter) / humanize_velocity (±) with seed, length "
            "('legato' or quarters) / length_scale; action='delete'; action='replace' with new={...} as for "
            "cubase_write_midi (chords, bass, drums, notes ...). controllers / sustain (as in cubase_write_midi) "
            "replace those controller lanes in the range - alone they leave the notes as they are (e.g. pedal an "
            "existing piano part). Only the parts holding those notes (or overlapping the range, for controllers) "
            "are rewritten (other controller data kept, automation untouched); each becomes a part from its first note to its last note's "
            "end. The track is read back and every note checked (verify). dry_run=true shows before/after without "
            "changing anything. ~20 s. Cubase 15.0.20+. Zone=yellow ([DESTRUCTIVE] for delete / replace; Edit/Undo "
            "reverts the steps)."
        ),
        inputSchema=_schema({
            "track": {"type": "string"},
            "from_bar": {"type": "integer", "minimum": 1},
            "to_bar": {"type": "integer", "minimum": 1},
            "action": {"type": "string", "enum": ["modify", "delete", "replace"], "default": "modify"},
            "pitch_low": {"type": ["string", "integer"]},
            "pitch_high": {"type": ["string", "integer"]},
            "transpose": {"type": "integer", "minimum": -48, "maximum": 48},
            "quantize": {"type": "string"},
            "strength": {"type": "number", "minimum": 0, "maximum": 100, "default": 100},
            "quantize_ends": {"type": "boolean", "default": False},
            "velocity": {"type": "integer", "minimum": 1, "maximum": 127},
            "velocity_scale": {"type": "number", "minimum": 1, "maximum": 400},
            "velocity_add": {"type": "integer", "minimum": -126, "maximum": 126},
            "humanize_timing": {"type": "integer", "minimum": 0, "maximum": 480},
            "humanize_velocity": {"type": "integer", "minimum": 0, "maximum": 64},
            "seed": {"type": "integer", "default": 1},
            "length": {"type": ["string", "number"], "description": "'legato' or quarters."},
            "length_scale": {"type": "number", "minimum": 0.05, "maximum": 8},
            "new": {"type": "object", "description": "For replace: chords, bass, drums, notes, style ... as in cubase_write_midi."},
            "swing": {"type": "number", "minimum": 50, "maximum": 75, "description": "With quantize."},
            "groove_from": {"type": "string", "description": "Track whose feel (timing off the quantize grid, accents) "
                                                            "the notes take, by strength %."},
            "groove_bars": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 2, "maxItems": 2},
            "groove_velocity": {"type": "boolean", "default": True},
            "scale": {"type": "string", "description": "'A minor', 'F# dorian', 'C minor pentatonic': notes outside snap "
                                                      "to the nearest scale tone (a tie goes down)."},
            "harmonize": {"type": "array", "items": {"type": "integer"},
                          "description": "Scale degrees to add to every note (with scale): [3] a third above, [-3] below, [3, 5], [6], [8]."},
            "velocity_ramp": {"type": "object", "properties": {"from": {"type": "integer"}, "to": {"type": "integer"}},
                              "description": "Velocities across the edited notes: a crescendo / fade."},
            "arpeggiate": {"type": "object", "properties": {
                "rate": {"type": "string"}, "pattern": {"type": "string", "enum": ["up", "down", "updown", "random"]},
                "octaves": {"type": "integer", "minimum": 1, "maximum": 4}},
                "description": "Chords (notes starting together) played as arpeggios over their length."},
            "strum": {"type": "integer", "minimum": 0, "maximum": 240, "description": "Ticks between a chord's notes."},
            "strum_direction": {"type": "string", "enum": ["up", "down", "alternate"], "default": "up"},
            "double": {"type": "array", "items": {"type": "integer", "minimum": -36, "maximum": 36}},
            "fit_chords": {"type": ["string", "object"]},
            "fold_range": {"type": ["string", "array"], "items": {"type": ["string", "integer"]}},
            "revoice": {"type": ["string", "object"]},
            "cleanup": {"type": ["boolean", "object"]},
            "velocity_compress": {"type": "number", "minimum": 1, "maximum": 100},
            "nudge_ms": {"type": "number", "minimum": -200, "maximum": 200},
            "ghosts": {"type": ["boolean", "object"]},
            "thin": {"type": "object", "properties": {"keep": {"type": "string", "enum": ["beats", "offbeats", "every"]},
                                                      "n": {"type": "integer", "minimum": 2},
                                                      "min_velocity": {"type": "integer", "minimum": 1, "maximum": 127}}},
            "controllers": _CONTROLLERS,
            "sustain": _SUSTAIN,
            "verify": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
        }, ["track", "from_bar"]),
    ),
    Tool(
        name="cubase_mix_check",
        description=(
            "Mix check over start..end (bar numbers or time strings; default the cycle locators): exports the "
            "section to <project>/.ai_mixchecks/audio and measures it (LUFS, true peak, PLR, LRA, crest, short-term "
            "loudness spread, width per region, 1/3-octave balance). reference=<wav> compares loudness-matched tonal "
            "balance, dynamics and width with that track and lists the main differences. Each check is saved; the "
            "next one reports what changed since. snapshot=<name> also saves a mix snapshot. stems='all' or a list "
            "of tracks: solos each one in turn, exports and measures it, and lists frequency ranges where two tracks "
            "mask each other (solo states are put back; stem files are deleted unless keep_stems). Export runs "
            "faster than real time (~4 s for 10 s of audio). Zone=yellow (writes files only)."
        ),
        inputSchema=_schema({
            "start": {"type": ["integer", "string"]},
            "end": {"type": ["integer", "string"]},
            "reference": {"type": "string", "description": "Path of a reference WAV."},
            "label": {"type": "string"},
            "snapshot": {"type": "string"},
            "stems": {"type": ["string", "array"], "description": "'all' or track names."},
            "keep_stems": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_snapshot_save",
        description=(
            "Saves the mix of the open project as a named snapshot (<project>/.ai_snapshots/<name>.json): for every "
            "channel (all of them, beyond 64 too) volume, mute, solo, panner, pre-filter, strip modules, sends "
            "(destination, on, level, pre-fader) and every insert / instrument plug-in with its UID and all parameters "
            "(value + display). Replacing an existing snapshot needs overwrite=true. Cubase 15.0.20+. Zone=green "
            "(writes only the snapshot file)."
        ),
        inputSchema=_schema({"name": {"type": "string"}, "overwrite": {"type": "boolean", "default": False}}, ["name"]),
    ),
    Tool(
        name="cubase_snapshot_list",
        description="Lists the mix snapshots saved for the open project. Read-only, zone=green.",
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_snapshot_diff",
        description=(
            "Compares two snapshots, or a snapshot with the current mix (b omitted): changed parameters as Cubase "
            "displays them (channel, where, parameter, from, to), plus channels / plug-ins added, removed or swapped. "
            "Read-only, zone=green."
        ),
        inputSchema=_schema({"a": {"type": "string"}, "b": {"type": "string"}}, ["a"]),
    ),
    Tool(
        name="cubase_snapshot_restore",
        description=(
            "Restores a snapshot's mix: writes the saved values (by parameter tag) wherever the current mix differs. "
            "Never changes routing, names or selection, and never loads or swaps plug-ins: slots holding another "
            "plug-in are listed in skipped. Without confirm=true it only reports what would change (dry run). "
            "Cubase 15.0.20+. [DESTRUCTIVE] with confirm (overwrites the current mix values). Zone=red."
        ),
        inputSchema=_schema({"name": {"type": "string"}, "confirm": {"type": "boolean", "default": False}}, ["name"]),
    ),
    Tool(
        name="cubase_direct_access",
        description=(
            "Low-level access to Cubase's object tree (Cubase 15.0.20+), for things the other tools do not cover. "
            "Never write routing parameters (channel output, send destination: their values are indexes). action=tree: objects below obj (default: mixer root) up to "
            "depth; action=params: every parameter of obj (tag, title, value, display); action=call: one "
            "whitelisted direct-access function fn with args (the active mapping is prepended), e.g. "
            "fn='setParameterDisplayValue', args=[obj, tag, '-3 dB']. Zone=yellow when it sets values."
        ),
        inputSchema=_schema({
            "action": {"type": "string", "enum": ["tree", "params", "call"]},
            "obj": {"type": "integer"},
            "depth": {"type": "integer", "minimum": 0, "maximum": 6, "default": 1},
            "fn": {"type": "string"},
            "args": {"type": "array"},
        }, ["action"]),
    ),
    Tool(
        name="cubase_setup_song",
        description=(
            "Sets a song up in one call: tempo and signature ('4/4'), sections laid end to end from bar 1 as named "
            "cycle markers ([{name, bars}] or ['Intro:4', 'Verse:8', ...]; added without reading the arrangement "
            "between them, checked together at the end), tracks ([{name, type: audio | instrument | midi | group | "
            "fx, instrument}] or names; existing ones are left), and reverb={from: [tracks], name, plugin, level_db} "
            "- an FX channel fed by the first track's send, the others routed to it in one project reopen. "
            "dry_run=true plans only. Zone=yellow."
        ),
        inputSchema=_schema({
            "tempo": {"type": "number", "minimum": 20, "maximum": 300},
            "signature": {"type": "string"},
            "sections": {"type": "array", "items": {"type": ["string", "object"]}},
            "tracks": {"type": "array", "items": {"type": ["string", "object"]}},
            "reverb": {"type": ["object", "array", "string"]},
            "dry_run": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_list_projects",
        description=(
            "Open Cubase projects (by window), whether the bridge is online (it only runs in the ACTIVE project) "
            "and any open Cubase dialog with its buttons. Read-only, zone=green. Windows only."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_open_project",
        description=(
            "Opens a .cpr (starting Cubase if needed) and answers the opening dialogs (project folder for templates, "
            "'activate new project'). sample_rate: 'ask' (default: stop and report when the project's rate differs "
            "from the audio device), 'adjust' or 'keep'. close_others (default true) closes the other open projects, "
            "because with several open Cubase sends commands to the front window but the bridge to the active one; "
            "their unsaved changes follow others: 'keep_if_unsaved' (leave such a project open), 'save' or 'discard' "
            "([DESTRUCTIVE] discard loses changes). Zone=yellow."
        ),
        inputSchema=_schema({
            "path": {"type": "string"},
            "close_others": {"type": "boolean", "default": True},
            "others": {"type": "string", "enum": ["keep_if_unsaved", "save", "discard"], "default": "keep_if_unsaved"},
            "sample_rate": {"type": "string", "enum": ["ask", "adjust", "keep"], "default": "ask"},
        }, ["path"]),
    ),
    Tool(
        name="cubase_new_project",
        description=(
            "Creates and opens a new empty project <folder>/<name>.cpr (default folder: Documents/Cubase Projects/<name>) "
            "from a blank project (made once from a factory template), or from template=<.cpr path>; saves it once. "
            "Open projects are closed first (listed in the result's closed); their unsaved changes follow others as in "
            "cubase_open_project. Zone=yellow."
        ),
        inputSchema=_schema({
            "name": {"type": "string"},
            "folder": {"type": "string"},
            "template": {"type": "string", "description": "Optional .cpr to start from (its tracks are kept)."},
            "others": {"type": "string", "enum": ["keep_if_unsaved", "save", "discard"], "default": "keep_if_unsaved"},
        }, ["name"]),
    ),
    Tool(
        name="cubase_save_project",
        description="Saves the active project (File > Save) over its file. Zone=yellow.",
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_close_project",
        description=(
            "Closes the active project. With unsaved changes it needs save=true or save=false ([DESTRUCTIVE] false "
            "discards them). Other open projects stay inactive afterwards (bridge offline) until one is opened again. Zone=yellow."
        ),
        inputSchema=_schema({"save": {"type": "boolean"}}),
    ),
    Tool(
        name="cubase_add_track",
        description=(
            "Adds tracks (type audio, audio_mono, instrument, midi, sampler, drum, group, fx, folder, vca, marker, chord, "
            "tempo) with Cubase's default settings and names them (count>1 appends a number). An instrument track "
            "starts empty: load the instrument with cubase_load_plugin slot='instrument'. An FX track starts empty too: "
            "the effect the Add FX Track dialog preselects is removed (Cubase 15; listed in removed_dialog_effects), "
            "so cubase_load_plugin fills slot 1. Zone=yellow."
        ),
        inputSchema=_schema({
            "type": {"type": "string", "enum": ["audio", "audio_mono", "instrument", "midi", "sampler", "drum", "group", "fx",
                                                "folder", "vca", "marker", "chord", "tempo"], "default": "audio"},
            "name": {"type": "string"},
            "count": {"type": "integer", "minimum": 1, "maximum": 16, "default": 1},
        }),
    ),
    Tool(
        name="cubase_rename_track",
        description=(
            "Renames a track (any language). Cubase 15 writes the channel's name directly; Cubase 14 selects the "
            "track and uses the name editor. Zone=yellow."
        ),
        inputSchema=_schema({"channel": _CHANNEL, "name": {"type": "string"}}, ["channel", "name"]),
    ),
    Tool(
        name="cubase_duplicate_track",
        description="Duplicates a track (events, inserts, settings) and optionally names the copy. Zone=yellow.",
        inputSchema=_schema({"channel": _CHANNEL, "name": {"type": "string"}}, ["channel"]),
    ),
    Tool(
        name="cubase_checkpoint",
        description=(
            "Named restore points of the whole project, for a run of edits that should be reversible in one step: "
            "action='save' (saves the project, then copies its .cpr to <project>/.ai_checkpoints/<name>.cpr), "
            "'list', 'restore' (closes the project WITHOUT saving, puts the checkpoint back and reopens it; the last "
            "saved state is kept in %LOCALAPPDATA%/CubaseAIBridge/backups; pass confirm=true). Audio written since "
            "stays on disk unused. Zone=yellow (restore: [DESTRUCTIVE] for the changes since)."
        ),
        inputSchema=_schema({
            "action": {"type": "string", "enum": ["save", "list", "restore"]},
            "name": {"type": "string"},
            "overwrite": {"type": "boolean", "default": False},
            "confirm": {"type": "boolean", "default": False},
        }, ["action"]),
    ),
    Tool(
        name="cubase_remove_track",
        description="Removes a track with its events and settings; needs confirm=true. [DESTRUCTIVE] Zone=red.",
        inputSchema=_schema({"channel": _CHANNEL, "confirm": {"type": "boolean", "default": False}}, ["channel"]),
    ),
    Tool(
        name="cubase_answer_dialog",
        description=(
            "Answers an open Cubase dialog by its button caption as listed by cubase_list_projects (e.g. '保存', "
            "'不保存', '激活'), or 'enter' / 'escape' for custom-drawn dialogs. Only when the user's intent is clear. Zone=yellow."
        ),
        inputSchema=_schema({"button": {"type": "string"}, "title": {"type": "string"}}, ["button"]),
    ),
    Tool(
        name="cubase_get_transport",
        description=(
            "Transport state: playing, recording, cycle, metronome, tempo (BPM), play position and cycle "
            "locators as Cubase displays them (with the display format). Read-only, zone=green."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_set_transport",
        description=(
            "Transport control: action play | stop | cycle_on | cycle_off | metronome_on | metronome_off | "
            "record | record_off; tempo_bpm sets the project tempo; position / cycle_left / cycle_right take a "
            "time string in the format shown by cubase_get_transport. record needs confirm_record=true "
            "([DESTRUCTIVE] can overwrite takes). Zone=yellow."
        ),
        inputSchema=_schema({
            "action": {"type": "string", "enum": ["play", "stop", "cycle_on", "cycle_off", "metronome_on", "metronome_off", "record", "record_off"]},
            "tempo_bpm": {"type": "number", "minimum": 20, "maximum": 300},
            "position": {"type": "string"},
            "cycle_left": {"type": "string"},
            "cycle_right": {"type": "string"},
            "confirm_record": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_search_commands",
        description=(
            "Searches the Cubase key commands available to cubase_run_command (from this Cubase's Key Commands.xml), "
            "e.g. 'duplicate track', 'render in place', 'export mixdown'. Read-only, zone=green."
        ),
        inputSchema=_schema({
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
        }, ["query"]),
    ),
    Tool(
        name="cubase_run_command",
        description=(
            "Runs one Cubase key command by name ('Category/Command', e.g. 'Project/Duplicate Tracks'), "
            "without keyboard simulation. Commands that may close, discard or delete (File/*, Delete, Remove, "
            "Save, Quit ...) need confirm=true. Commands that open dialogs still open them. Cubase gives no "
            "completion feedback. Zone=yellow; [DESTRUCTIVE] with confirm."
        ),
        inputSchema=_schema({
            "command": {"type": "string"},
            "confirm": {"type": "boolean", "default": False},
        }, ["command"]),
    ),
]

BRIDGE_TOOL_NAMES = {t.name for t in BRIDGE_TOOLS}

_client: BridgeClient | None = None
_client_lock = threading.Lock()


def _ops() -> BridgeOps:
    global _client
    with _client_lock:
        if _client is None:
            _client = BridgeClient()
        client = _client
    try:
        client.ensure()
    except BridgeError:
        with _client_lock:
            if _client is client:
                client.close()
                _client = None
        raise
    return BridgeOps(client)


PROJECT_TOOLS = {
    "cubase_list_projects", "cubase_open_project", "cubase_new_project", "cubase_save_project", "cubase_close_project",
    "cubase_add_track", "cubase_rename_track", "cubase_duplicate_track", "cubase_remove_track", "cubase_answer_dialog",
    "cubase_create_bus", "cubase_import_audio", "cubase_import_midi", "cubase_export_mixdown",
    "cubase_snapshot_save", "cubase_snapshot_list", "cubase_snapshot_diff", "cubase_snapshot_restore",
    "cubase_read_arrangement", "cubase_write_midi", "cubase_export_midi", "cubase_song_form", "cubase_energy_map", "cubase_drum_fill", "cubase_transition_fx", "cubase_compare_song", "cubase_deliver", "cubase_ride_volume", "cubase_setup_song", "cubase_mix_check", "cubase_edit_midi", "cubase_edit_arrangement",
    "cubase_write_automation", "cubase_read_automation", "cubase_clear_automation",
    "cubase_read_tempo_map", "cubase_set_tempo_map", "cubase_write_chords", "cubase_read_chords",
    "cubase_render", "cubase_edit_audio", "cubase_edit_event", "cubase_set_routing",
    "cubase_list_presets", "cubase_save_preset", "cubase_load_preset", "cubase_export_stems",
    "cubase_analyze_harmony", "cubase_audio_to_midi", "cubase_master_loudness", "cubase_drum_loop", "cubase_checkpoint", "cubase_project_check",
    "cubase_fx_chain", "cubase_gain_stage", "cubase_match_eq", "cubase_balance", "cubase_unmask",
    "cubase_tame_resonances", "cubase_compress", "cubase_align_phase", "cubase_follow_tempo", "cubase_drum_replace",
    "cubase_comp_takes", "cubase_mono_check", "cubase_export_loop", "cubase_check_harmony",
    "cubase_chords_from_audio", "cubase_sync_delay", "cubase_click_track", "cubase_clean_lows", "cubase_gain_match",
    "cubase_master_qc", "cubase_project_report", "cubase_export_chops", "cubase_spread_pan", "cubase_modulate", "cubase_timing_check", "cubase_name_tracks", "cubase_reverb_depth", "cubase_find_loop",
}


def _shared_client() -> BridgeClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = BridgeClient()
        return _client


def _run_project(name: str, args: dict[str, Any]) -> Any:
    try:
        from cubase_ai_bridge.project import ProjectOps
    except ImportError as e:  # desktop helpers need Windows (pywin32)
        raise BridgeError(f"project and track management needs Windows: {e}") from e
    client = _shared_client()
    pm = ProjectOps(client)
    with client.lock:
        if name == "cubase_list_projects":
            return pm.list_projects()
        if name == "cubase_open_project":
            return pm.open_project(str(args["path"]), bool(args.get("close_others", True)),
                                   str(args.get("others", "keep_if_unsaved")), str(args.get("sample_rate", "ask")))
        if name == "cubase_new_project":
            return pm.new_project(str(args["name"]), args.get("folder"), args.get("template"),
                                  str(args.get("others", "keep_if_unsaved")))
        if name == "cubase_save_project":
            return pm.save_project()
        if name == "cubase_close_project":
            return pm.close_project(args.get("save"))
        if name == "cubase_add_track":
            return pm.add_track(str(args.get("type", "audio")), args.get("name"), int(args.get("count", 1)))
        if name == "cubase_rename_track":
            return pm.rename_track(args["channel"], str(args["name"]))
        if name == "cubase_duplicate_track":
            return pm.duplicate_track(args["channel"], args.get("name"))
        if name == "cubase_remove_track":
            return pm.remove_track(args["channel"], bool(args.get("confirm", False)))
        if name == "cubase_answer_dialog":
            return pm.answer_dialog(str(args["button"]), args.get("title"))
        if name == "cubase_create_bus":
            return pm.create_bus(args["channel"], str(args.get("type", "fx")), args.get("name"), args.get("plugin"),
                                 args.get("vendor"), args.get("level_db"), args.get("pre_fader"))
        if name.startswith("cubase_snapshot_"):
            from cubase_ai_bridge.snapshot import SnapshotOps

            snaps = SnapshotOps(pm)
            if name == "cubase_snapshot_save":
                return snaps.save(str(args["name"]), bool(args.get("overwrite", False)))
            if name == "cubase_snapshot_list":
                return snaps.list_snapshots()
            if name == "cubase_snapshot_diff":
                return snaps.diff(str(args["a"]), args.get("b"))
            if name == "cubase_snapshot_restore":
                return snaps.restore(str(args["name"]), bool(args.get("confirm", False)))
        if name == "cubase_edit_arrangement":
            from cubase_ai_bridge.structure import StructureOps

            keys = ("bar", "bars", "from_bar", "to_bar", "to", "insert", "allow_split", "name", "tracks", "verify", "dry_run")
            return StructureOps(pm).edit(str(args["action"]), **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_edit_midi":
            from cubase_ai_bridge.midiedit import MidiEditOps

            keys = ("to_bar", "action", "pitch_low", "pitch_high", "transpose", "quantize", "strength", "quantize_ends",
                    "velocity", "velocity_scale", "velocity_add", "humanize_timing", "humanize_velocity", "seed",
                    "length", "length_scale", "new", "verify", "dry_run", "controllers", "sustain", "swing",
                    "groove_from", "groove_bars", "groove_velocity", "scale", "harmonize", "velocity_ramp", "arpeggiate",
                    "strum", "strum_direction", "double", "thin", "fit_chords", "fold_range", "revoice",
                    "cleanup", "velocity_compress", "nudge_ms", "ghosts")
            return MidiEditOps(pm).edit(str(args["track"]), int(args["from_bar"]),
                                        **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_clear_automation":
            from cubase_ai_bridge.automation import AutomationOps

            return AutomationOps(pm).clear(str(args["track"]), bool(args.get("confirm", False)))
        if name in ("cubase_read_tempo_map", "cubase_set_tempo_map"):
            from cubase_ai_bridge.mastertrack import MasterTrackOps

            if name == "cubase_read_tempo_map":
                return MasterTrackOps(pm).read()
            return MasterTrackOps(pm).write(args.get("tempo"), args.get("signature"), str(args.get("mode", "replace")),
                                            bool(args.get("dry_run", False)), bool(args.get("verify", True)))
        if name in ("cubase_write_chords", "cubase_read_chords"):
            from cubase_ai_bridge.chords import ChordTrackOps

            if name == "cubase_read_chords":
                return ChordTrackOps(pm).read(args.get("from_bar"), args.get("to_bar"))
            return ChordTrackOps(pm).write(args["chords"], int(args.get("bar", 1)), bool(args.get("verify", True)),
                                           bool(args.get("dry_run", False)))
        if name in ("cubase_render", "cubase_edit_audio", "cubase_edit_event"):
            from cubase_ai_bridge.audioedit import AudioEditOps

            if name == "cubase_render":
                return AudioEditOps(pm).render(str(args["track"]), args.get("bar"))
            if name == "cubase_edit_event":
                return AudioEditOps(pm).event(str(args["track"]), args["at"], str(args["action"]), args.get("to"),
                                              int(args.get("count", 1)), bool(args.get("dry_run", False)))
            keys = ("fade_in", "fade_out", "remove_fades", "positions", "operations", "replace", "dry_run", "silence")
            return AudioEditOps(pm).edit(str(args["track"]), args["at"], str(args["action"]),
                                         **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_set_routing":
            from cubase_ai_bridge.projectfile import RoutingOps

            return RoutingOps(pm).route(list(args["changes"]), bool(args.get("confirm", False)),
                                        bool(args.get("dry_run", False)))
        if name in ("cubase_list_presets", "cubase_save_preset", "cubase_load_preset"):
            from cubase_ai_bridge.presets import PresetOps

            presets = PresetOps(pm)
            if name == "cubase_list_presets":
                return presets.list_presets(args["channel"], args["insert"], args.get("words"))
            if name == "cubase_save_preset":
                return presets.save(args["channel"], args["insert"], str(args["name"]), args.get("folder"),
                                    bool(args.get("overwrite", False)))
            return presets.load(args["channel"], args["insert"], str(args["preset"]), bool(args.get("confirm", False)),
                                bool(args.get("dry_run", False)))
        if name in ("cubase_write_automation", "cubase_read_automation"):
            from cubase_ai_bridge.automation import AutomationOps

            target = ("parameter", "send", "band", "index", "insert", "param", "display")
            curve = ("points", "ramp", "lfo", "steps", "interpolation", "duck")
            lane = {k: args[k] for k in target + curve if args.get(k) is not None}
            if name == "cubase_read_automation":
                return AutomationOps(pm).read(str(args["track"]), args["from_bar"], args.get("to_bar"),
                                              args.get("every", "1/4"), **lane)
            keys = ("lanes", "from_bar", "to_bar", "quiet", "verify", "retry", "dry_run")
            return AutomationOps(pm).write(str(args["track"]), **{k: args[k] for k in keys if args.get(k) is not None},
                                           **lane)
        if name == "cubase_audio_to_midi":
            from cubase_ai_bridge.audiomidi import AudioMidiOps

            return AudioMidiOps(pm).run(str(args["track"]), args["at"], str(args.get("mode", "melody")),
                                        str(args.get("per", "bar")), args.get("write_to"), args.get("new_track"),
                                        args.get("instrument"), args.get("quantize"), args.get("drum_notes"))
        if name == "cubase_analyze_harmony":
            from cubase_ai_bridge.harmony import HarmonyOps

            return HarmonyOps(pm).analyze(args.get("tracks"), args.get("from_bar"), args.get("to_bar"),
                                          str(args.get("per", "bar")), args.get("exclude"))
        if name == "cubase_match_eq":
            from cubase_ai_bridge.eqmatch import EqMatchOps
            from cubase_ai_bridge.mixcheck import MixCheckOps

            keys = ("reference", "channel", "start", "end", "amount", "max_gain_db", "bands", "replace", "passes", "dry_run")
            return EqMatchOps(MixCheckOps(pm)).run(**{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_find_loop":
            from cubase_ai_bridge.loopfind import LoopFindOps
            from cubase_ai_bridge.mixcheck import MixCheckOps

            return LoopFindOps(MixCheckOps(pm)).run(args.get("track"), args.get("start"), args.get("end"), args.get("bars"),
                                                    int(args.get("top", 3)), bool(args.get("export", False)))
        if name == "cubase_reverb_depth":
            from cubase_ai_bridge.depth import DepthOps

            return DepthOps(pm).run(args.get("tracks"), args.get("layers"), args.get("levels"), args.get("reverb"),
                                    args.get("plugin"), args.get("predelay", "1/64"), bool(args.get("dry_run", False)))
        if name == "cubase_name_tracks":
            from cubase_ai_bridge.naming import NamingOps

            return NamingOps(pm).run(args.get("tracks"), bool(args.get("overwrite", False)), bool(args.get("dry_run", False)))
        if name == "cubase_timing_check":
            from cubase_ai_bridge.timing import TimingOps

            return TimingOps(pm).run(args.get("tracks"), args.get("start"), args.get("end"), args.get("grid", "1/16"),
                                     args.get("reference"))
        if name == "cubase_modulate":
            from cubase_ai_bridge.modulate import ModulateOps

            return ModulateOps(pm).run(int(args["from_bar"]), int(args["semitones"]),
                                       None if args.get("to_bar") is None else int(args["to_bar"]), args.get("tracks"),
                                       bool(args.get("audio", True)), bool(args.get("chord_track", True)),
                                       bool(args.get("dry_run", False)))
        if name == "cubase_spread_pan":
            from cubase_ai_bridge.mixcheck import MixCheckOps
            from cubase_ai_bridge.stereo import SpreadOps

            return SpreadOps(MixCheckOps(pm)).run(args.get("tracks"), args.get("start"), args.get("end"),
                                                  float(args.get("width", 0.8)), bool(args.get("overwrite", False)),
                                                  bool(args.get("dry_run", False)))
        if name == "cubase_project_report":
            from cubase_ai_bridge.report import ReportOps

            return ReportOps(pm).run(bool(args.get("chords", True)), bool(args.get("mix", False)), args.get("start"),
                                     args.get("end"), args.get("path"))
        if name == "cubase_export_chops":
            from cubase_ai_bridge.chops import ChopOps

            thr = args.get("threshold_db")
            return ChopOps(pm).run(str(args["track"]), args.get("at"), float(args.get("min_silence_s", 0.25)),
                                   None if thr is None else float(thr), float(args.get("min_len_s", 0.12)),
                                   args.get("folder"), args.get("name"))
        if name == "cubase_master_qc":
            from cubase_ai_bridge.masterqc import MasterQcOps
            from cubase_ai_bridge.mixcheck import MixCheckOps

            return MasterQcOps(MixCheckOps(pm)).run(args.get("start"), args.get("end"), args.get("file"))
        if name in ("cubase_clean_lows", "cubase_gain_match"):
            from cubase_ai_bridge.mixcheck import MixCheckOps

            if name == "cubase_clean_lows":
                from cubase_ai_bridge.lowclean import LowCleanOps

                return LowCleanOps(MixCheckOps(pm)).run(args.get("tracks"), args.get("start"), args.get("end"),
                                                        float(args.get("keep_pct", 0.5)), bool(args.get("dry_run", False)))
            from cubase_ai_bridge.gainmatch import GainMatchOps

            return GainMatchOps(MixCheckOps(pm)).run(str(args["track"]), args["insert"], args.get("start"),
                                                     args.get("end"), bool(args.get("apply", True)))
        if name == "cubase_sync_delay":
            from cubase_ai_bridge.delaysync import DelaySyncOps

            keys = ("note", "insert", "right_note", "feedback_pct", "mix_pct", "bar")
            return DelaySyncOps(pm).run(str(args["track"]), **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_click_track":
            from cubase_ai_bridge.click import ClickOps

            return ClickOps(pm).run(int(args.get("from_bar", 1)), args.get("to_bar"), str(args.get("name", "Click")),
                                    float(args.get("accent_db", 6)))
        if name == "cubase_chords_from_audio":
            from cubase_ai_bridge.audiochords import AudioChordsOps

            return AudioChordsOps(pm).run(str(args["track"]), args.get("from_bar"), args.get("to_bar"),
                                          bool(args.get("write", True)), bool(args.get("dry_run", False)))
        if name == "cubase_export_loop":
            from cubase_ai_bridge.loops import LoopOps
            from cubase_ai_bridge.mixcheck import MixCheckOps

            return LoopOps(MixCheckOps(pm)).run(int(args["start"]), int(args["end"]), int(args.get("tail_bars", 1)),
                                                args.get("name"), args.get("folder"), args.get("track"))
        if name == "cubase_check_harmony":
            from cubase_ai_bridge.harmonycheck import HarmonyCheckOps

            return HarmonyCheckOps(pm).run(args.get("tracks"), args.get("from_bar"), args.get("to_bar"), args.get("key"),
                                           bool(args.get("parallels", False)))
        if name == "cubase_mono_check":
            from cubase_ai_bridge.mixcheck import MixCheckOps
            from cubase_ai_bridge.monocheck import MonoCheckOps

            return MonoCheckOps(MixCheckOps(pm)).run(args.get("start"), args.get("end"), args.get("stems") or False)
        if name == "cubase_comp_takes":
            from cubase_ai_bridge.comping import CompOps

            keys = ("scale", "name", "mute_takes", "dry_run")
            return CompOps(pm).run([str(t) for t in args["tracks"]], **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_drum_replace":
            from cubase_ai_bridge.drumreplace import DrumReplaceOps

            keys = ("drums", "kit", "at", "match", "align", "dry_run")
            return DrumReplaceOps(pm).run(str(args["track"]), **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_follow_tempo":
            from cubase_ai_bridge.beats import FollowOps

            keys = ("at", "bpm", "beats_per_bar", "downbeat", "resolution", "dry_run")
            return FollowOps(pm).run(str(args["track"]), **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_compress":
            from cubase_ai_bridge.dynamics import CompressOps

            keys = ("target_gr_db", "style", "ratio", "attack_ms", "release_ms", "start", "end", "dry_run")
            return CompressOps(pm).run(str(args["track"]), **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_align_phase":
            from cubase_ai_bridge.phase import PhaseOps

            keys = ("start", "end", "max_ms", "dry_run")
            return PhaseOps(pm).align(str(args["reference"]), [str(t) for t in args["tracks"]],
                                      **{k: args[k] for k in keys if args.get(k) is not None})
        if name in ("cubase_unmask", "cubase_tame_resonances"):
            from cubase_ai_bridge.eqcarve import EqCarveOps
            from cubase_ai_bridge.mixcheck import MixCheckOps

            carve = EqCarveOps(MixCheckOps(pm))
            if name == "cubase_unmask":
                keys = ("tracks", "start", "end", "priority", "max_cut_db", "pan", "spread", "dry_run")
                return carve.unmask(**{k: args[k] for k in keys if args.get(k) is not None})
            keys = ("start", "end", "min_excess_db", "max_cut_db", "max_bands", "dry_run")
            return carve.resonances(args["tracks"], **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_balance":
            from cubase_ai_bridge.balance import BalanceOps

            return BalanceOps(pm).run(args["targets"], args.get("start"), args.get("end"), bool(args.get("dry_run", False)),
                                      int(args.get("passes", 2)))
        if name == "cubase_gain_stage":
            from cubase_ai_bridge.mixcheck import MixCheckOps

            keys = ("tracks", "measure", "target", "start", "end", "keep_balance", "dry_run")
            return MixCheckOps(pm).gain_stage(**{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_fx_chain":
            from cubase_ai_bridge.chains import ChainOps

            keys = ("channel", "name", "from_channel", "strip", "instrument", "replace", "overwrite")
            return ChainOps(pm).run(str(args["action"]), **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_project_check":
            from cubase_ai_bridge.health import HealthOps

            return HealthOps(pm).check(bool(args.get("deep", False)))
        if name == "cubase_checkpoint":
            from cubase_ai_bridge.projectfile import CheckpointOps

            cp = CheckpointOps(pm)
            action = str(args["action"])
            if action == "list":
                return cp.list()
            if not args.get("name"):
                raise OpError("give the checkpoint's name")
            if action == "save":
                return cp.save(str(args["name"]), bool(args.get("overwrite", False)))
            if action == "restore":
                return cp.restore(str(args["name"]), bool(args.get("confirm", False)))
            raise OpError("action is save, list or restore")
        if name == "cubase_drum_loop":
            from cubase_ai_bridge.drumloop import DrumLoopOps

            keys = ("bar", "kit", "repeat", "steps", "swing", "humanize_ms", "humanize_velocity", "seed", "gain_db", "dry_run")
            return DrumLoopOps(pm).build(str(args["track"]), pattern=args["pattern"],
                                         **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_master_loudness":
            from cubase_ai_bridge.mixcheck import MixCheckOps

            keys = ("target_lufs", "ceiling_dbtp", "start", "end", "limiter", "max_passes", "tolerance")
            return MixCheckOps(pm).master(**{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_export_stems":
            from cubase_ai_bridge.mixcheck import MixCheckOps

            return MixCheckOps(pm).export_stems(args.get("tracks", "all"), args.get("start"), args.get("end"),
                                                args.get("folder"), bool(args.get("analyze", True)), bool(args.get("mix", False)))
        if name == "cubase_mix_check":
            from cubase_ai_bridge.mixcheck import MixCheckOps

            return MixCheckOps(pm).check(args.get("start"), args.get("end"), args.get("reference"), args.get("label"),
                                         args.get("snapshot"), args.get("stems"), bool(args.get("keep_stems", False)))
        if name == "cubase_write_midi":
            from cubase_ai_bridge.compose import ComposeOps

            keys = ("bar", "chords", "bass", "drums", "notes", "style", "rate", "voicing", "octave", "bass_octave",
                    "steps", "swing", "swing_unit", "repeat", "velocity", "play_chords", "new_track", "instrument",
                    "verify", "dry_run", "file", "controllers", "sustain", "midi_file", "midi_track", "midi_bars",
                    "bass_follow", "counter_to", "counter_above")
            return ComposeOps(pm).write(str(args["track"]), **{k: args[k] for k in keys if args.get(k) is not None})
        if name == "cubase_setup_song":
            from cubase_ai_bridge.songsetup import SetupOps

            return SetupOps(pm).run(args.get("tempo"), args.get("signature"), args.get("sections"), args.get("tracks"),
                                    args.get("reverb"), bool(args.get("dry_run", False)))
        if name == "cubase_ride_volume":
            from cubase_ai_bridge.rider import RiderOps

            return RiderOps(pm).run(str(args["track"]), int(args["start"]), int(args["end"]), args.get("target_lufs"),
                                    float(args.get("max_db", 6.0)), float(args.get("step", 0.125)),
                                    bool(args.get("verify", True)), bool(args.get("dry_run", False)))
        if name == "cubase_deliver":
            from cubase_ai_bridge.deliver import DeliverOps

            return DeliverOps(pm).run(args.get("folder"), args.get("start"), args.get("end"), args.get("master_lufs"),
                                      float(args.get("ceiling_dbtp", -1.0)), bool(args.get("stems", True)),
                                      bool(args.get("midi", True)))
        if name == "cubase_compare_song":
            from cubase_ai_bridge import songmap
            from cubase_ai_bridge.songcompare import compare

            try:
                ref = songmap.analyze(str(args["reference"]), args.get("reference_bpm"))
            except (OSError, ValueError, RuntimeError) as e:
                raise OpError(f"cannot map the reference: {e}") from None
            mine = songmap.analyze_project(pm, args.get("start"), args.get("end"))
            return {**compare(mine, ref), "ok": True, "reference_form": ref["form"], "this_form": mine["form"]}
        if name == "cubase_analyze_song":
            from cubase_ai_bridge.songmap import analyze_project

            return analyze_project(pm, args.get("start"), args.get("end"), bool(args.get("chords", False)))
        if name == "cubase_transition_fx":
            from cubase_ai_bridge.fxgen import TransitionOps

            return TransitionOps(pm).run(str(args["kind"]), args.get("at", "markers"), float(args.get("bars", 2)),
                                         str(args.get("track", "Transitions")), float(args.get("gain_db", 0)),
                                         bool(args.get("dry_run", False)))
        if name == "cubase_drum_fill":
            from cubase_ai_bridge.fills import FillOps

            return FillOps(pm).run(str(args["track"]), args.get("at", "markers"), str(args.get("style", "snare")),
                                   float(args.get("beats", 1)), bool(args.get("crash", True)), args.get("velocity"),
                                   args.get("drum_notes"), bool(args.get("dry_run", False)))
        if name == "cubase_energy_map":
            from cubase_ai_bridge.energy import EnergyOps

            return EnergyOps(pm).run(args.get("start"), args.get("end"), args.get("sections"), args.get("bars_per_section"))
        if name == "cubase_song_form":
            from cubase_ai_bridge.structure import StructureOps

            return StructureOps(pm).form(args["sections"], args["form"], args.get("at"), bool(args.get("markers", True)),
                                         bool(args.get("allow_split", False)), bool(args.get("dry_run", False)),
                                         bool(args.get("verify", True)))
        if name == "cubase_export_midi":
            from cubase_ai_bridge.midifile import MidiFileOps

            return MidiFileOps(pm).export(str(args["path"]), args.get("tracks"), args.get("start"), args.get("end"),
                                          bool(args.get("overwrite", False)))
        if name == "cubase_read_arrangement":
            from cubase_ai_bridge.arrangement import ArrangementOps

            return ArrangementOps(pm).read(args.get("tracks"), args.get("from_bar"), args.get("to_bar"),
                                           str(args.get("notes", "auto")), int(args.get("max_notes", 400)),
                                           bool(args.get("markers", True)))
        from cubase_ai_bridge.media import MediaOps

        media = MediaOps(pm)
        if name == "cubase_import_audio":
            return media.import_audio(str(args["path"]), args.get("channel"), args.get("position"))
        if name == "cubase_import_midi":
            return media.import_midi(str(args["path"]), args.get("name"))
        if name == "cubase_export_mixdown":
            result = media.export_mixdown(args.get("name"), args.get("start"), args.get("end"), args.get("folder"),
                                          bool(args.get("overwrite", False)))
            if args.get("analyze") and result.get("ok"):
                result["analysis"] = _analyze(result["file"])
            return result
    raise KeyError(name)


def _analyze(path: str, musical: bool = True) -> Any:
    from cubase_ai_bridge import analysis

    try:
        result = analysis.analyze(path)
        if musical:
            from cubase_ai_bridge import musical as mus

            x, rate, _ = analysis.read_wav(path)
            result["musical"] = mus.describe(x, rate)
        return result
    except (OSError, ValueError, RuntimeError) as e:
        raise OpError(f"cannot analyse {path}: {e}") from None


def _guard_commands() -> None:
    """Key commands act on the front project window; refuse while several projects are open."""
    try:
        from cubase_ai_bridge.project import ProjectOps
    except ImportError:  # not on Windows: no window information
        return
    ProjectOps(_shared_client()).guard_single_project()


def _run(name: str, args: dict[str, Any]) -> Any:
    if name in PROJECT_TOOLS:
        return _run_project(name, args)
    if name == "cubase_run_command":
        _guard_commands()
    if name == "cubase_search_commands":
        return {"commands": command_table.search(str(args["query"]), int(args.get("limit", 25)))}
    if name == "cubase_analyze_song":
        from cubase_ai_bridge import songmap

        if args.get("project"):
            return _run_project(name, args)
        if not args.get("path"):
            raise OpError("give path (a WAV) or project=true (this project's mix)")
        try:
            return songmap.analyze(str(args["path"]), args.get("bpm"), None, bool(args.get("chords", False)))
        except (OSError, ValueError, RuntimeError) as e:
            raise OpError(f"cannot map {args['path']}: {e}") from None
    if name == "cubase_analyze_audio":
        return _analyze(str(args["path"]), bool(args.get("musical", True)))
    if name in ("cubase_index_samples", "cubase_find_samples"):
        from cubase_ai_bridge import samples

        try:
            if name == "cubase_index_samples":
                return samples.index_folders([str(f) for f in args["folders"]], float(args.get("max_seconds", 120)))
            keys = ("bpm", "bpm_tolerance", "half_double", "key", "relative", "kind", "min_s", "max_s", "brightness",
                    "words", "folder", "limit", "like")
            return samples.find(**{k: args[k] for k in keys if args.get(k) is not None})
        except (OSError, ValueError, RuntimeError) as e:
            raise OpError(str(e)) from None
    if name == "cubase_remove_plugin" and not args.get("confirm"):
        raise OpError("removing a plug-in discards its settings; pass confirm=true if the user asked for it")
    ops = _ops()
    with ops.c.lock:
        if name == "cubase_bridge_status":
            return ops.status()
        if name == "cubase_list_channels":
            return ops.list_channels(bool(args.get("include_empty", False)))
        if name == "cubase_set_channel":
            fields = {k: args.get(k) for k in ("volume_db", "volume", "pan", "mute", "solo", "record_enable", "monitor", "select")}
            return ops.set_channel(args["channel"], **fields)
        if name == "cubase_get_meters":
            return ops.meters()
        if name == "cubase_list_inserts":
            return ops.list_inserts(args["channel"])
        if name == "cubase_get_plugin_params":
            return ops.plugin_params(args["channel"], args["insert"], args.get("query"), args.get("limit"))
        if name == "cubase_list_sounds":
            from cubase_ai_bridge.sounds import list_sounds

            return list_sounds(ops, args["channel"], args.get("insert", "instrument"))
        if name == "cubase_set_plugin_param":
            return ops.set_plugin_param(args["channel"], args["insert"], args["param"], args.get("value"), args.get("display"))
        if name == "cubase_set_insert_state":
            return ops.set_insert_state(args["channel"], args["insert"], args.get("on"), args.get("bypass"))
        if name == "cubase_list_plugins":
            return ops.list_plugins(str(args.get("query", "")), args.get("vendor"), args.get("category"), int(args.get("limit", 50)))
        if name == "cubase_load_plugin":
            return ops.load_plugin(args["channel"], str(args["plugin"]), args.get("slot"), args.get("vendor"), bool(args.get("replace", False)))
        if name == "cubase_remove_plugin":
            return ops.remove_plugin(args["channel"], args["insert"])
        if name == "cubase_get_channel_strip":
            return ops.strip.read(args["channel"])
        if name == "cubase_set_channel_filter":
            return ops.strip.set_filter(args["channel"], **{k: args.get(k) for k in (
                "low_cut", "low_cut_hz", "low_cut_slope", "high_cut", "high_cut_hz", "high_cut_slope", "pre_gain_db",
                "phase_invert")})
        if name in ("cubase_set_channel_eq", "cubase_set_strip_module"):
            if name == "cubase_set_channel_eq":
                out = ops.strip.set_eq(args["channel"], int(args["band"]), args.get("on"), args.get("type"),
                                       args.get("gain_db"), args.get("freq_hz"), args.get("q"))
            else:
                out = ops.strip.set_module(args["channel"], args["module"], args.get("on"), args.get("bypass"),
                                           args.get("params"))
            from cubase_ai_bridge.mixing import pending_reload

            if args.get("reload") and (out.get("reload_needed") or pending_reload()):
                from cubase_ai_bridge.project import ProjectOps

                out["reload"] = ProjectOps(ops.c).reload("strip section switched on")
                out["reload_needed"] = False
                out["note"] = "the strip section was switched on and the project reloaded: the change is heard now"
            return out
        if name == "cubase_set_send":
            return ops.strip.set_send(args["channel"], args["send"], args.get("on"), args.get("level_db"), args.get("pre_fader"))
        if name == "cubase_direct_access":
            return ops.direct_access(
                str(args["action"]), obj=args.get("obj"), depth=int(args.get("depth", 1)),
                fn=args.get("fn"), args=args.get("args"),
            )
        if name == "cubase_get_transport":
            return ops.transport()
        if name == "cubase_set_transport":
            return ops.set_transport(
                action=args.get("action"), tempo_bpm=args.get("tempo_bpm"), position=args.get("position"),
                cycle_left=args.get("cycle_left"), cycle_right=args.get("cycle_right"),
                confirm_record=bool(args.get("confirm_record", False)),
            )
        if name == "cubase_run_command":
            return ops.run_command(str(args["command"]), bool(args.get("confirm", False)))
    raise KeyError(name)


def _timestamp() -> str:
    """Local time with UTC offset, e.g. 2026-12-01T09:30:00+0800."""
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def _verified(observed: Any) -> bool:
    if not isinstance(observed, dict):
        return False
    changes = observed.get("changes")
    if isinstance(changes, dict) and changes:
        return all(isinstance(c, dict) and c.get("ok") for c in changes.values())
    return bool(observed.get("ok", True)) and not observed.get("sent")


async def _batch(env: dict[str, Any], args: dict[str, Any], run: Callable[[str, dict[str, Any]], Any]) -> list[TextContent]:
    """cubase_batch: the steps one after another, each as its own tool call would run."""
    steps = args.get("steps") or []
    stop = bool(args.get("stop_on_error", True))
    brief = bool(args.get("brief", False))
    rows: list[dict[str, Any]] = []
    stopped = None
    if any(isinstance(s, dict) and s.get("tool") == "cubase_batch" for s in steps):
        env.update(ok=False, verified=False, error="cubase_batch steps cannot be nested batches")
    elif not steps or not all(isinstance(s, dict) and s.get("tool") for s in steps):
        env.update(ok=False, verified=False, error="steps is a list of {tool, args}")
    else:
        for i, step in enumerate(steps, 1):
            row: dict[str, Any] = {"step": i, "tool": step["tool"]}
            try:
                observed = await asyncio.to_thread(run, str(step["tool"]), dict(step.get("args") or {}))
                row.update(ok=True, verified=_verified(observed))
                if not brief:
                    row["observed"] = observed
            except (OpError, BridgeNotConnected, BridgeTimeout, BridgeError) as e:
                row.update(ok=False, verified=False, error=str(e))
                if getattr(e, "details", None) is not None and not brief:
                    row["details"] = e.details
            except Exception as e:  # noqa: BLE001 - a step's unexpected failure is that step's error, not the batch's
                row.update(ok=False, verified=False, error=f"{type(e).__name__}: {e}")
            rows.append(row)
            if not row["ok"] and stop:
                stopped = i
                break
        all_ok = all(r["ok"] for r in rows) and len(rows) == len(steps)
        observed_all = {"ok": all_ok, "steps": rows, "done": len(rows), "of": len(steps)}
        if stopped is not None:
            observed_all["stopped_at"] = stopped
        env.update(ok=True, verified=all_ok and all(r["verified"] for r in rows), observed=observed_all)
    env["timestamp"] = _timestamp()
    return [TextContent(type="text", text=json.dumps(env, ensure_ascii=False, indent=2))]


async def handle_bridge_tool(name: str, args: dict[str, Any], run: Callable[[str, dict[str, Any]], Any] = _run) -> list[TextContent]:
    env: dict[str, Any] = {"tool": name, "target_daw": "cubase", "source": "ai_bridge", "requested": args or None}
    if name == "cubase_batch":
        return await _batch(env, args or {}, run)
    try:
        observed = await asyncio.to_thread(run, name, args)
        env.update(ok=True, verified=_verified(observed), observed=observed)
    except OpError as e:
        env.update(ok=False, verified=False, error=str(e))
        if e.details is not None:
            env["observed"] = {"details": e.details}
    except (BridgeNotConnected, BridgeTimeout, BridgeError) as e:
        env.update(ok=False, verified=False, error=str(e))
        if getattr(e, "details", None) is not None:
            env["observed"] = {"details": e.details}
    env["timestamp"] = _timestamp()
    body = json.dumps(env, ensure_ascii=False, indent=2)
    return [TextContent(type="text", text=body)]
