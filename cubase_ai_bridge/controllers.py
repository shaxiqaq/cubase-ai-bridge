"""
MIDI controller lanes for written / edited parts: CC curves (mod wheel, expression, sustain ...), pitch bend,
channel aftertouch, and sustain pedalling.

The curves are the automation tool's (points / ramp / lfo / steps over bar positions), sampled every 1/64 note
and written as MIDI events into the part (a value is only sent when it changes). They play wherever the part goes,
unlike track automation.
"""

from __future__ import annotations

from typing import Any

from cubase_ai_bridge.arrangement import PPQ, TempoMap
from cubase_ai_bridge.automation import AutomationError, length_ticks, make_curve, position_ticks
from cubase_ai_bridge.compose import ComposeError

CC_NAMES = {"mod": 1, "modulation": 1, "mod_wheel": 1, "breath": 2, "volume": 7, "pan": 10, "expression": 11,
            "sustain": 64, "pedal": 64, "sostenuto": 66, "soft": 67, "resonance": 71, "release": 72, "attack": 73,
            "cutoff": 74, "brightness": 74}
STEP = PPQ // 16          # curves are sampled every 1/64 note
PEDAL_LIFT = 20           # ticks the pedal is up at a change (re-pedalling just after the new chord sounds)
SUSTAIN_MODES = ("chords", "hold", "bar", "half")


def _message(kind: str, number: int, value: int) -> Any:
    import mido

    if kind == "pitchbend":
        return mido.Message("pitchwheel", channel=0, pitch=max(-8192, min(8191, value)))
    if kind == "aftertouch":
        return mido.Message("aftertouch", channel=0, value=max(0, min(127, value)))
    return mido.Message("control_change", channel=0, control=number, value=max(0, min(127, value)))


def lane_key(msg: Any) -> tuple[str, int]:
    """Which lane a MIDI event belongs to: ('cc', number), ('pitchbend', 0), ('aftertouch', 0) - else None."""
    if msg.type == "control_change":
        return ("cc", msg.control)
    if msg.type == "pitchwheel":
        return ("pitchbend", 0)
    if msg.type == "aftertouch":
        return ("aftertouch", 0)
    return ("other", -1)


def _target(spec: dict[str, Any]) -> tuple[str, int, Any, str]:
    """(kind, number, to01, label) of a controller lane spec."""
    if spec.get("pitchbend"):
        rng = float(spec.get("range", 2))
        if rng <= 0:
            raise ComposeError("pitchbend range is the synth's bend range in semitones (> 0, usually 2)")
        return "pitchbend", 0, lambda st: max(0.0, min(1.0, (float(st) / rng + 1) / 2)), f"pitch bend (±{rng:g} st)"
    if spec.get("aftertouch"):
        return "aftertouch", 0, lambda v: max(0.0, min(1.0, float(v) / 127)), "aftertouch"
    cc = spec.get("cc")
    if isinstance(cc, str):
        if cc.strip().isdigit():
            cc = int(cc)
        elif cc.strip().casefold() in CC_NAMES:
            cc = CC_NAMES[cc.strip().casefold()]
        else:
            raise ComposeError(f"cc {cc!r}: a number 0..127 or one of {', '.join(sorted(CC_NAMES))}")
    if not isinstance(cc, int) or not 0 <= cc <= 127:
        raise ComposeError("each controller lane needs cc (0..127 or a name like 'mod', 'expression'), "
                           "pitchbend: true or aftertouch: true")
    return "cc", cc, lambda v: max(0.0, min(1.0, float(v) / 127)), f"CC{cc}"


def _value(kind: str, x01: float) -> int:
    return round(x01 * 16383) - 8192 if kind == "pitchbend" else round(x01 * 127)


def lane_events(spec: dict[str, Any], tempo: TempoMap, start: int, end: int) -> tuple[list[tuple[int, Any]], dict[str, Any]]:
    """Events of one lane over [start, end) (ticks); its own from_bar / to_bar narrow it."""
    kind, number, to01, label = _target(spec)
    try:
        a = position_ticks(tempo, spec["from_bar"]) if spec.get("from_bar") is not None else start
        if spec.get("to_bar") is None:
            b = end
        elif isinstance(spec["to_bar"], (int, float)) and float(spec["to_bar"]).is_integer():
            b = tempo.bar_start(int(spec["to_bar"]) + 1)
        else:
            b = position_ticks(tempo, spec["to_bar"])
        if spec.get("points") and spec.get("from_bar") is None:
            ticks = [position_ticks(tempo, p[0]) for p in spec["points"] if isinstance(p, (list, tuple)) and p]
            if ticks:
                a, b = min(ticks), max(max(ticks) + 1, b if spec.get("to_bar") is not None else max(ticks) + 1)
        if b <= a:
            raise ComposeError(f"{label}: the lane's range is empty")
        curve = make_curve(spec, tempo, a, b, to01, discrete=kind == "cc" and spec.get("interpolation") == "hold")
    except AutomationError as e:
        raise ComposeError(f"{label}: {e}") from None
    out: list[tuple[int, Any]] = []
    last = None
    marks = sorted({a, *range(a - a % STEP + STEP, b, STEP), *(t for t, _ in curve.breakpoints if a <= t < b)})
    for t in marks:
        v = _value(kind, curve.at(t))
        if v != last:
            out.append((t, _message(kind, number, v)))
            last = v
    end_v = _value(kind, curve.at(b - 1))
    if end_v != last:
        out.append((b - 1, _message(kind, number, end_v)))
    return out, {"lane": label, "from": tempo.position(a), "to": tempo.position(b), "events": len(out)}


def sustain_events(mode: Any, tempo: TempoMap, start: int, end: int, chord_starts: list[int] | None = None) -> list[tuple[int, Any]]:
    """Pedalling over [start, end): 'chords' (re-pedal just after each chord change), 'bar' / 'half' (each bar / half
    bar), a note value like '1/2', or 'hold' (down at the start, up at the end)."""
    if isinstance(mode, str) and mode not in SUSTAIN_MODES:
        try:
            every = length_ticks(tempo, mode, start)
        except AutomationError as e:
            raise ComposeError(f"sustain {mode!r}: {', '.join(SUSTAIN_MODES)} or a note value like '1/2' ({e})") from None
        changes = list(range(start + every, end, every))
    elif mode == "hold":
        changes = []
    elif mode == "chords":
        if not chord_starts:
            raise ComposeError("sustain='chords' follows the chords: give chords (or use 'bar', 'half', '1/2' ...)")
        changes = sorted({c for c in chord_starts if start < c < end})
    elif mode in ("bar", "half"):
        changes, t = [], start
        while True:
            pos = tempo.position(t)
            bar = int(pos.split(".")[0])
            nxt = tempo.bar_start(bar + 1)
            if mode == "half":
                half = t + (nxt - t) // 2
                if t < half < end:
                    changes.append(half)
            if nxt >= end:
                break
            changes.append(nxt)
            t = nxt
    else:
        raise ComposeError(f"sustain is one of {', '.join(SUSTAIN_MODES)} or a note value like '1/2'")
    out = [(start + 1, _message("cc", 64, 127))]
    for c in changes:
        out += [(c, _message("cc", 64, 0)), (c + PEDAL_LIFT, _message("cc", 64, 127))]
    out.append((max(start + 2, end - 1), _message("cc", 64, 0)))
    return out


def build_events(controllers: list[dict[str, Any]] | None, sustain: Any, tempo: TempoMap, start: int, end: int,
                 chord_starts: list[int] | None = None) -> tuple[list[tuple[int, Any]], list[dict[str, Any]]]:
    """All controller events for a part written / edited over [start, end), and a summary per lane."""
    events: list[tuple[int, Any]] = []
    summary: list[dict[str, Any]] = []
    if isinstance(controllers, dict):
        controllers = [controllers]
    for spec in controllers or []:
        if not isinstance(spec, dict):
            raise ComposeError("controllers is a list of lanes like {'cc': 'mod', 'ramp': {'from': 0, 'to': 100}}")
        ev, info = lane_events(spec, tempo, start, end)
        events += ev
        summary.append(info)
    if sustain:
        ev = sustain_events(sustain, tempo, start, end, chord_starts)
        events += ev
        summary.append({"lane": "sustain (CC64)", "mode": sustain, "pedal_changes": (len(ev) - 2) // 2})
    events.sort(key=lambda e: e[0])
    return events, summary


def same(a: Any, b: Any) -> bool:
    return lane_key(a) == lane_key(b) and getattr(a, "value", None) == getattr(b, "value", None) and \
        getattr(a, "pitch", None) == getattr(b, "pitch", None)


def missing_events(want: list[tuple[int, Any]], got: list[tuple[int, Any]]) -> list[tuple[int, Any]]:
    """Written events not found at their tick in the read-back."""
    by_tick: dict[int, list[Any]] = {}
    for t, m in got:
        by_tick.setdefault(round(t), []).append(m)
    return [(t, m) for t, m in want if not any(same(m, g) for g in by_tick.get(round(t), []))]
