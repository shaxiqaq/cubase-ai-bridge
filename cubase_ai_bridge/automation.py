"""
Automation: writes curves for a track's mixer and insert plug-in parameters, and reads automation back
(Windows, Cubase 15.0.20+: direct access and bridge script 1.5+).

What Cubase does (tried in Cubase 15.0.30 first):
- A value set through direct access never records automation, not even while playing with write enabled. A value
  set through the script's host-value bindings does, like a moved fader. So the range is played with the track's
  write automation on (channel tag 4013) and the curve is streamed through the bindings: the channel bank for
  volume / pan / mute, the selected-track bindings (script 1.5) for sends, pre-filter, channel EQ and quick
  controls, the selected track's insert viewer for plug-in parameters.
- During playback the play position can be read about every 16 ms ('snap'). Each value sent is the curve 20 ms
  ahead of the position read, so the points land within ~10-20 ms of where they belong. Values go as 'put'
  (script 1.5: no ack, no feedback until 'loud'): with 'set' each value came back three times (ack, value,
  display), and at several hundred messages a second Cubase lost some of its outgoing ones.
- Cubase thins the points and draws straight lines between them in the parameter's 0..1 (fader) range - so do
  the curves here: a ramp or a pair of points is the line Cubase itself would draw.
- Cubase resets its MIDI outputs when it stops (the stop's ack is often lost: stop is checked by state) and stalls
  the script for ~0.5 s right after it starts playing (hence a 1.2 s pre-roll).
- Touch mode (Cubase's default; Auto-Latch and Cross-Over behave alike here): writing starts with the first value
  and ends when write is switched off just before the range end. Before the range nothing changes; after it the
  existing points go on (without later points the last written value holds, as when drawing). Trim mode would
  write trim automation instead - verify then fails.
- Stopped, Cubase follows the automation when the cursor moves - once the streamed controls count as released
  (~0.5 s after their last value; until then they hold it). Each lane is read back at sample positions (direct
  access; the bindings for quick controls) and compared with its curve (verify); a mismatch is written once more.
- Playback runs in real time (8 bars at 120 BPM = 16 s, plus the pre-roll); quiet=true mutes the main output
  meanwhile. The cursor, cycle and the main output's mute are put back afterwards; Edit/Undo reverts a pass.

Values are in the parameter's own units: volume / send level in dB ('-inf' = silence), pan -100 (left) .. 100
(right), low/high cut and EQ frequency in Hz, EQ gain in dB, EQ Q, mute / send on 0 or 1, quick controls 0..1,
plug-in parameters 0..1 (display=true: numbers as the plug-in shows them, e.g. Hz).
"""

from __future__ import annotations

import bisect
import math
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from cubase_ai_bridge.arrangement import BAR_FORMATS, PPQ, TempoMap
from cubase_ai_bridge.protocol import parse_number, parse_pan

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

WRITE_TAG, READ_TAG = 4013, 4014
VOLUME, MUTE = 1025, 1027
PAN = 4201
SEND_ON, SEND_LEVEL, SEND_DEST = 4096, 4097, 4099
FILTER = {"low_cut": (4203, 4204, "lc"), "high_cut": (4205, 4206, "hc")}  # on, frequency, binding prefix
EQ_ON, EQ_TAGS = 4224, {"eq_gain": (4232, "g"), "eq_freq": (4236, "f"), "eq_q": (4240, "q")}

LEAD_S = 0.02        # each value sent is the curve this far ahead of the play position read
EARLY_S = 0.03       # the stream ends this long before the range end (write off reaches Cubase ~40 ms later)
PREROLL_S = 1.2      # playback starts this long before the range: Cubase stalls the script ~0.5 s right after starting
SETTLE_S = 0.12      # Cubase has followed the automation this long after a locate
RELEASE_S = 0.8      # a streamed control counts as touched (holds its last value) this long after its last value
TOLERANCE = 0.02     # verify: deviation allowed in the parameter's 0..1 range
CURVED_TOLERANCE = 0.035  # curved ramps / sine and triangle LFOs: Cubase thins the points and draws chords
                          # between the rest, which sit up to ~3 % of the range off a bent curve (ease_in sweep
                          # written with no automation there before: 0.0234)
WINDOW_S = 0.04      # verify: timing deviation allowed
MAX_SECONDS = 300.0  # longest range one call plays
STALL_S = 1.5        # playback counts as stopped when the position stands still this long
SILENT_DB = -144.0   # volume / send level at or below: -inf

PARAMETERS = ("volume", "pan", "mute", "send_level", "send_on", "low_cut", "high_cut", "eq_gain", "eq_freq", "eq_q",
              "quick_control", "plugin")
CURVES = ("points", "ramp", "lfo", "steps")
SHAPES = ("linear", "ease_in", "ease_out", "s_curve")
WAVES = ("sine", "triangle", "square", "saw_up", "saw_down")
LENGTH = re.compile(r"^(\d+)/(\d+)([T.]?)$", re.IGNORECASE)
BARS = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:bar|bars|小节)$", re.IGNORECASE)
KILO = re.compile(r"\d\s*k(?:hz)?(?![a-z])", re.IGNORECASE)


class AutomationError(ValueError):
    pass


def display_number(text: Any) -> float | None:
    """A displayed number with its kilo prefix applied ('1.5 kHz' -> 1500)."""
    if not isinstance(text, str):
        return None if isinstance(text, bool) or not isinstance(text, (int, float)) else float(text)
    n = parse_number(text)
    if n is not None and math.isfinite(n) and KILO.search(text):
        n *= 1000
    return n


# --------------------------------------------------------------- positions --

def position_ticks(tempo: TempoMap, value: Any) -> int:
    """A position: a bar number (2.5 = halfway through bar 2) or bars+beats text ('2. 3. 1.  0')."""
    if isinstance(value, str):
        t = tempo.parse_position(value)
        if t is not None:
            return t
        try:
            value = float(value)
        except ValueError:
            raise AutomationError(f"position {value!r}: give a bar number (2.5 = halfway through bar 2) "
                                  "or 'bar. beat. sixteenth. tick'") from None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AutomationError(f"position {value!r} is not a bar number")
    b = float(value)
    if b < 1:
        raise AutomationError("positions start at bar 1")
    n = int(math.floor(b))
    a = tempo.bar_start(n)
    return round(a + (b - n) * (tempo.bar_start(n + 1) - a))


def length_ticks(tempo: TempoMap, value: Any, at: int = 0) -> int:
    """A length: a note value ('1/4', '1/8T' triplet, '1/8.' dotted, '1/1' = a whole note) or bars ('2 bars', 2)."""
    s = str(value).strip().replace(" ", "")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        s = f"{value}bars"
    m = BARS.match(s)
    if m:
        n = tempo.position(at).split(".")[0].strip()
        bar = int(n) if n.lstrip("-").isdigit() else 1
        ticks = round(float(m.group(1)) * (tempo.bar_start(bar + 1) - tempo.bar_start(bar)))
    else:
        m = LENGTH.match(s)
        if not m or int(m.group(2)) not in (1, 2, 4, 8, 16, 32, 64):
            raise AutomationError(f"length {value!r}: use a note value like 1/4, 1/8, 1/16 (1/8T triplet, 1/8. dotted) "
                                  "or bars like '2 bars'")
        ticks = PPQ * 4 * int(m.group(1)) / int(m.group(2))
        ticks = round(ticks * 2 / 3 if m.group(3).upper() == "T" else ticks * 1.5 if m.group(3) == "." else ticks)
    if ticks <= 0:
        raise AutomationError(f"length {value!r} is zero")
    return int(ticks)


# ------------------------------------------------------------------ curves --

@dataclass
class Curve:
    """A curve in the parameter's 0..1 range over ticks [start, end]."""
    kind: str
    start: int
    end: int
    fn: Callable[[float], float]
    breakpoints: list[tuple[int, float]] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)

    def at(self, t: float) -> float:
        return min(1.0, max(0.0, self.fn(min(self.end, max(self.start, t)))))

    def span(self, a: float, b: float, n: int = 8) -> tuple[float, float]:
        """Lowest and highest value between a and b (sampled, plus the breakpoints inside)."""
        xs = [a + (b - a) * k / n for k in range(n + 1)] + [t for t, _ in self.breakpoints if a < t < b]
        for t, _ in self.breakpoints:  # both sides of a jump
            if a < t < b:
                xs += [t - 1, t + 1]
        vs = [self.at(x) for x in xs]
        return min(vs), max(vs)


def _shape(name: str) -> Callable[[float], float]:
    return {"linear": lambda x: x, "ease_in": lambda x: x * x, "ease_out": lambda x: 1 - (1 - x) ** 2,
            "s_curve": lambda x: x * x * (3 - 2 * x)}[name]


def _wave(name: str, phase: float) -> float:
    f = phase % 1.0
    if name == "sine":
        return 0.5 - 0.5 * math.cos(2 * math.pi * f)
    if name == "triangle":
        return 1 - abs(1 - 2 * f)
    if name == "square":
        return 1.0 if f < 0.5 else 0.0
    if name == "saw_up":
        return f
    return 1 - f


def make_curve(spec: dict[str, Any], tempo: TempoMap, start: int, end: int, to01: Callable[[Any], float],
               discrete: bool = False) -> Curve:
    """The lane's curve from one of points / ramp / lfo / steps; to01 turns a value into the 0..1 range."""
    kinds = [k for k in CURVES if spec.get(k) is not None]
    if len(kinds) != 1:
        raise AutomationError(f"give exactly one of {', '.join(CURVES)}" + (f" (got {', '.join(kinds)})" if kinds else ""))
    kind = kinds[0]
    body = spec[kind]
    hold = discrete or spec.get("interpolation") == "hold"
    if kind == "points":
        if not isinstance(body, list) or not body:
            raise AutomationError("points is a list of [position, value] pairs, e.g. [[1, -20], [3, 0]]")
        pts = []
        for p in body:
            if not isinstance(p, (list, tuple)) or len(p) != 2:
                raise AutomationError(f"point {p!r}: use [position, value]")
            pts.append((position_ticks(tempo, p[0]), to01(p[1])))
        pts.sort(key=lambda p: p[0])
        times = [t for t, _ in pts]

        def fn(t: float) -> float:
            k = bisect.bisect_right(times, t)
            if k == 0:
                return pts[0][1]
            if k == len(pts):
                return pts[-1][1]
            (t0, v0), (t1, v1) = pts[k - 1], pts[k]
            return v0 if hold or t1 == t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)

        return Curve(kind, start, end, fn, pts, {"points": len(pts), "interpolation": "hold" if hold else "linear"})
    if not isinstance(body, dict):
        raise AutomationError(f"{kind} is an object, e.g. " + {
            "ramp": "{'from': -20, 'to': 0}", "lfo": "{'min': 200, 'max': 2000, 'period': '1/4'}",
            "steps": "{'values': [0, -12], 'every': '1/8'}"}[kind])
    if kind == "ramp":
        if discrete:
            raise AutomationError("an on/off parameter cannot ramp: use points or steps")
        if body.get("from") is None or body.get("to") is None:
            raise AutomationError("ramp needs from and to")
        shape = str(body.get("shape", "linear"))
        if shape not in SHAPES:
            raise AutomationError(f"ramp shape is one of {', '.join(SHAPES)}")
        a, b, s = to01(body["from"]), to01(body["to"]), _shape(shape)
        span = max(1, end - start)
        return Curve(kind, start, end, lambda t: a + (b - a) * s((t - start) / span), [(start, a), (end, b)],
                     {"shape": shape})
    if kind == "lfo":
        if body.get("min") is None or body.get("max") is None:
            raise AutomationError("lfo needs min and max")
        wave = str(body.get("wave", "sine"))
        if wave not in WAVES:
            raise AutomationError(f"lfo wave is one of {', '.join(WAVES)}")
        if discrete and wave != "square":
            raise AutomationError("an on/off parameter takes wave='square'")
        period = length_ticks(tempo, body.get("period", "1/4"), start)
        phase = float(body.get("phase", 0.0)) % 1.0
        lo, hi = to01(body["min"]), to01(body["max"])
        jumps: list[tuple[int, float]] = []
        if wave not in ("sine", "triangle"):  # where the wave jumps: phase 0 (and 0.5 for square)
            unit = period / 2 if wave == "square" else period
            m = 0
            while True:
                t = start + (m * unit / period - phase) * period
                if t >= end:
                    break
                if t > start:
                    jumps.append((round(t), 0.0))
                m += 1
        return Curve(kind, start, end, lambda t: lo + (hi - lo) * _wave(wave, (t - start) / period + phase), jumps,
                     {"wave": wave, "period_ticks": period, "phase": phase})
    values = body.get("values")
    if not isinstance(values, list) or not values:
        raise AutomationError("steps needs values, e.g. {'values': [0, -12], 'every': '1/8'}")
    every = length_ticks(tempo, body.get("every", "1/8"), start)
    levels = [to01(v) for v in values]

    def step(t: float) -> float:
        return levels[int((t - start) // every) % len(levels)]

    edges = [(start + k * every, 0.0) for k in range(1, int((end - start) // every) + 1)]
    return Curve(kind, start, end, step, [e for e in edges if e[0] < end], {"steps": len(levels), "every_ticks": every})


def sample_at(k: int, n: int) -> float:
    """Where the k-th of n read-back samples lies in the range (0..1): one per n-th, at a different spot in each
    (golden-ratio steps), so samples neither all meet an LFO at the same phase nor sit on the edges of steps."""
    return (k + 0.2 + 0.6 * ((k * 0.6180339887) % 1.0)) / n


# ------------------------------------------------------------------- lanes --

@dataclass
class Lane:
    parameter: str
    label: str
    g: str              # the binding the curve is streamed to
    i: int
    k: str
    discrete: bool = False
    obj: int | None = None   # direct-access object and tag holding the value (conversions, read-back)
    tag: int | None = None
    unit: str = ""
    display_table: list[tuple[float, float]] | None = None  # plug-in display values: (0..1, number)
    spec: dict[str, Any] = field(default_factory=dict)
    curve: Curve | None = None
    sent: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def selected_track(self) -> bool:
        return self.g not in ("ch", "out")


def _on(value: Any) -> float:
    if isinstance(value, str):
        low = value.strip().casefold()
        if low in ("1", "on", "true", "yes", "开"):
            return 1.0
        if low in ("0", "off", "false", "no", "关"):
            return 0.0
        raise AutomationError(f"{value!r} is not on / off")
    return 1.0 if value else 0.0


class AutomationOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.arr = ArrangementOps(pm)
        self.Error = ProjectError

    # ------------------------------------------------------------- set-up --

    def _ops(self) -> Any:
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("automation needs Cubase 15.0.20+ (direct access)")
        if _version((ops.c.hello or {}).get("ver")) < (1, 5):
            raise self.Error("automation needs bridge script 1.5+: run install_midi_remote_script.py and restart Cubase")
        return ops

    def _stopped(self, ops: Any) -> dict[str, Any]:
        tr = ops.transport()
        if tr.get("playing") or tr.get("recording"):
            raise self.Error("stop the transport first")
        if (tr.get("position_format") or "").casefold() not in BAR_FORMATS:
            raise self.Error(f"automation needs Cubase's time display in bars+beats (now {tr.get('position_format')!r})")
        return tr

    def _convert(self, ops: Any, lane: Lane, value: Any) -> float:
        """A value in the lane's units -> its 0..1 range (checked against the parameter's range)."""
        d = ops.direct
        if lane.discrete:
            return _on(value)
        if lane.parameter == "quick_control" or (lane.parameter == "plugin" and lane.display_table is None):
            v = parse_number(value) if isinstance(value, str) else value
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
                raise AutomationError(f"{lane.label}: values are 0..1 (got {value!r})"
                                      + ("; display=true takes the plug-in's own numbers" if lane.parameter == "plugin" else ""))
            return float(v)
        if lane.display_table is not None:
            return self._from_display(lane, value)
        if lane.parameter == "pan" and isinstance(value, str):
            number = parse_pan(value)
        else:
            number = parse_number(value) if isinstance(value, str) else value
        if isinstance(number, bool) or not isinstance(number, (int, float)) or math.isnan(number):
            raise AutomationError(f"{lane.label}: {value!r} is not a number in {lane.unit}")
        if lane.unit == "dB" and lane.parameter in ("volume", "send_level") and number <= SILENT_DB:
            return 0.0
        p = d.call("convertParameterPlainToProcessValue", lane.obj, lane.tag, float(number))
        if p is None:
            raise AutomationError(f"{lane.label}: {value!r} is outside its range")
        p = min(1.0, max(0.0, float(p)))
        back = d.call("convertParameterProcessValueToPlain", lane.obj, lane.tag, p)
        if back is not None and abs(float(back) - number) > max(abs(number) * 0.02, 0.05):
            lo = d.call("convertParameterProcessValueToPlain", lane.obj, lane.tag, 0.0)
            hi = d.call("convertParameterProcessValueToPlain", lane.obj, lane.tag, 1.0)
            raise AutomationError(f"{lane.label}: {value!r} is outside its range ({_num(lo)} .. {_num(hi)} {lane.unit})")
        return p

    @staticmethod
    def _from_display(lane: Lane, value: Any) -> float:
        number = display_number(value)
        if number is None:
            raise AutomationError(f"{lane.label}: {value!r} is not a number")
        table = lane.display_table or []
        for (p0, v0), (p1, v1) in zip(table, table[1:]):
            if min(v0, v1) <= number <= max(v0, v1):
                return p0 if v1 == v0 else p0 + (p1 - p0) * (number - v0) / (v1 - v0)
        lo, hi = min(v for _, v in table), max(v for _, v in table)
        raise AutomationError(f"{lane.label}: {value!r} is outside {_num(lo)} .. {_num(hi)}")

    def _display_table(self, ops: Any, obj: int, tag: int, label: str) -> list[tuple[float, float]]:
        """(0..1, display number) at 33 points through direct access (writes there record nothing), put back after."""
        d = ops.direct
        original = float(d.call("getParameterProcessValue", obj, tag))
        table, shown = [], []
        try:
            for n in range(33):
                p = n / 32
                d.call("setParameterProcessValue", obj, tag, p)
                text = d.call("getParameterDisplayValue", obj, tag)
                shown.append(text)
                v = display_number(text)
                if v is None or not math.isfinite(v):
                    continue
                table.append((p, v))
        finally:
            d.call("setParameterProcessValue", obj, tag, original)
        vs = [v for _, v in table]
        rising = all(b >= a for a, b in zip(vs, vs[1:]))
        falling = all(b <= a for a, b in zip(vs, vs[1:]))
        if len(table) < 2 or not (rising or falling):
            raise self.Error(f"{label} shows no steady numbers: give its values as 0..1 (display=false)",
                             {"displays": shown[::4]})
        return table

    def _lane(self, ops: Any, ref: Any, cid: int, layout: dict[str, Any], spec: dict[str, Any],
              for_write: bool) -> Lane:
        from cubase_ai_bridge.mixing import ChannelStrip

        d = ops.direct
        parameter = str(spec.get("parameter") or "")
        if parameter not in PARAMETERS:
            raise self.Error(f"parameter is one of {', '.join(PARAMETERS)}")
        if ref.g == "out" and parameter not in ("volume", "pan", "mute"):
            raise self.Error("output channels take volume, pan and mute automation only")

        def number(key: str, top: int) -> int:
            v = spec.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= int(v) <= top:
                raise self.Error(f"{parameter} needs {key} 1..{top}")
            return int(v)

        if parameter == "volume":
            return Lane(parameter, "volume", ref.g, ref.i, "vol", obj=cid, tag=VOLUME, unit="dB", spec=spec)
        if parameter == "mute":
            return Lane(parameter, "mute", ref.g, ref.i, "mute", discrete=True, obj=cid, tag=MUTE, spec=spec)
        if parameter == "pan":
            panner = next((r["id"] for r in d.tree(cid, depth=1) if r["tname"] == "Panner"), None)
            if panner is None:
                raise self.Error(f"{ref.name!r} has no panner")
            return Lane(parameter, "pan", ref.g, ref.i, "pan", obj=panner, tag=PAN, unit="-100 L .. 100 R", spec=spec)
        if parameter in ("send_level", "send_on"):
            n = number("send", 8)
            slots = layout["sends"]
            if n > len(slots):
                raise self.Error(f"{ref.name!r} has {len(slots)} sends")
            sid = slots[n - 1]["id"]
            if not float(d.call("getParameterProcessValue", sid, SEND_DEST)):
                raise self.Error(f"send {n} of {ref.name!r} goes nowhere: route it first (cubase_create_bus)")
            lane = Lane(parameter, f"send {n} " + ("level" if parameter == "send_level" else "on"), "sn", n - 1,
                        "lvl" if parameter == "send_level" else "on", discrete=parameter == "send_on", obj=sid,
                        tag=SEND_LEVEL if parameter == "send_level" else SEND_ON,
                        unit="dB" if parameter == "send_level" else "", spec=spec)
            if for_write and parameter == "send_level" and float(d.call("getParameterProcessValue", sid, SEND_ON)) < 0.5:
                d.call("setParameterProcessValue", sid, SEND_ON, 1.0)
                lane.notes.append(f"send {n} was off: switched on")
            return lane
        if parameter in FILTER:
            on_tag, tag, prefix = FILTER[parameter]
            if layout["filter"] is None:
                raise self.Error(f"{ref.name!r} has no pre-filter")
            lane = Lane(parameter, parameter.replace("_", " "), "pf", 0, f"{prefix}_f", obj=layout["filter"], tag=tag,
                        unit="Hz", spec=spec)
            if for_write and float(d.call("getParameterProcessValue", layout["filter"], on_tag)) < 0.5:
                d.call("setParameterProcessValue", layout["filter"], on_tag, 1.0)
                lane.notes.append(f"the {lane.label} filter was off: switched on")
            return lane
        if parameter in EQ_TAGS:
            b = number("band", 4)
            slot = ChannelStrip._eq_slot(layout)
            if slot is None:
                raise self.Error(f"{ref.name!r} has no channel EQ in its strip")
            base, key = EQ_TAGS[parameter]
            obj = slot["child"]["id"]
            lane = Lane(parameter, f"EQ band {b} " + parameter[3:], "eq", b - 1, key, obj=obj, tag=base + b - 1,
                        unit={"g": "dB", "f": "Hz", "q": ""}[key], spec=spec)
            if for_write and float(d.call("getParameterProcessValue", obj, EQ_ON + b - 1)) < 0.5:
                d.call("setParameterProcessValue", obj, EQ_ON + b - 1, 1.0)
                lane.notes.append(f"EQ band {b} was off: switched on")
            return lane
        if parameter == "quick_control":
            n = number("index", 8)
            lane = Lane(parameter, f"quick control {n}", "qc", n - 1, "v", unit="0..1", spec=spec)
            sel = ops.select(ref)  # the quick-control bindings follow the selected track
            if not sel["ok"]:
                raise self.Error(f"could not select {ref.name!r} in Cubase", sel)
            ops.c.dump(["qc"])
            rec = ops.st.value("qc", n - 1, "v")
            if rec is None or not (rec.vt or rec.d):
                raise self.Error(f"quick control {n} of {ref.name!r} has no parameter assigned (assign one in the "
                                 "track's Quick Controls first)")
            lane.label += f" ({rec.ot + ' ' if rec.ot else ''}{rec.vt or ''})".replace(" )", ")")
            return lane
        # plugin: an insert's parameter, found through direct access; streamed through the insert viewer
        if spec.get("insert") is None or spec.get("param") is None:
            raise self.Error("plugin needs insert (name or slot number) and param (name or index)")
        slots = d.insert_slots(cid)
        slot = d._pick_slot(slots, spec["insert"])
        if slot["slot"] == "instrument":
            raise self.Error("instrument parameters are written through a quick control assigned to them "
                             "(parameter='quick_control', index 1..8); plugin takes insert effects")
        pid = slot["plugin_id"]
        param = spec["param"]
        if isinstance(param, int) or (isinstance(param, str) and param.strip().isdigit()):
            n = int(param)
            if not 1 <= n <= slot["params"]:
                raise self.Error(f"param index must be 1..{slot['params']}")
            tag = int(d.call("getParameterTagByIndex", pid, n - 1))
            title = str(d.call("getParameterTitle", pid, tag, 128))
        else:
            target = d._find(d.params(pid, str(param).strip()), param)
            if target is None:
                raise self.Error(f"parameter {param!r} not found (or ambiguous) on {slot['plugin']}")
            tag, title = int(target["tag"]), str(target["title"])
        lane = Lane(parameter, f"{slot['plugin']} {title}", "isp", 0, "v", obj=pid, tag=tag,
                    unit="display" if spec.get("display") else "0..1", spec=spec)
        if spec.get("display"):
            lane.display_table = self._display_table(ops, pid, tag, lane.label)
        if for_write:
            lane.spec = dict(spec, _slot=int(slot["slot"]) - 1, _title=title, _plugin=slot["plugin"])
        return lane

    def _viewer(self, ops: Any, lane: Lane) -> None:
        """Put the selected track's insert viewer on the plug-in and on the page showing the parameter.

        The viewer shows the plug-in's remote-control pages, named unlike its parameters ('1 Freq' for StudioEQ's
        'FreqLFL') and some more than once. So the parameter is moved through direct access to a value far from
        its own, page by page, and the viewer slot that follows it is the one; the value is put back."""
        from cubase_ai_bridge.ops import MAX_PARAM_PAGES

        g, pg, c, d = "is", "isp", ops.c, ops.direct
        ops._goto_slot(g, lane.spec["_slot"])
        shown = ops._plug(g).get("name")
        if shown != lane.spec["_plugin"]:
            raise self.Error(f"{lane.label}: the insert viewer shows {shown!r} in slot {lane.spec['_slot'] + 1}")
        original = float(d.call("getParameterProcessValue", lane.obj, lane.tag))
        probe = 0.13 if original > 0.5 else 0.87
        s0 = ops.st.seq
        c.request("act", a=f"{pg}_reset")
        c.settle([pg], s0, first_ms=150)
        try:
            for page in range(MAX_PARAM_PAGES):
                if page:
                    s0 = ops.st.seq
                    c.request("act", a=f"{pg}_next")
                    if not c.settle([pg], s0, first_ms=220):
                        break  # no further page
                recs = [ops.st.value(pg, i, "v") for i in range(ops.npar)]
                before = [r.p if r is not None else None for r in recs]
                s1 = ops.st.seq
                d.call("setParameterProcessValue", lane.obj, lane.tag, probe)
                now = float(d.call("getParameterProcessValue", lane.obj, lane.tag))
                c.settle([pg], s1, first_ms=200)
                hits = [i for i in range(ops.npar)
                        if (r := ops.st.value(pg, i, "v")) is not None and r.p is not None and abs(r.p - now) < 1e-3
                        and (before[i] is None or abs(before[i] - now) >= 1e-3)]
                s2 = ops.st.seq
                d.call("setParameterProcessValue", lane.obj, lane.tag, original)
                c.settle([pg], s2, first_ms=150)
                if hits:
                    lane.i = hits[0]
                    return
                if sum(1 for r in recs if r is not None and r.vt) < ops.npar:
                    break  # the last page
        finally:
            d.call("setParameterProcessValue", lane.obj, lane.tag, original)
        raise self.Error(f"{lane.label}: not on the plug-in's remote-control pages, so it cannot be written "
                         "(Cubase records only values moved through a control)")

    def _resolve(self, ops: Any, track: str, specs: list[dict[str, Any]], for_write: bool) -> tuple[Any, int, list[Lane]]:
        from cubase_ai_bridge.mixing import ChannelStrip

        ref = ops.resolve(track)
        cid = ops.direct.channel_id(ref)
        layout = ChannelStrip(ops.direct)._layout(track) if ref.g == "ch" else {"sends": [], "filter": None, "strips": []}
        lanes = [self._lane(ops, ref, cid, layout, s, for_write) for s in specs]
        if len([ln for ln in lanes if ln.parameter == "plugin"]) > 1:
            raise self.Error("one plug-in parameter per call (the insert viewer shows one plug-in at a time)")
        keys = [(ln.g, ln.i, ln.k, ln.obj, ln.tag) for ln in lanes]
        if len(set(keys)) != len(keys):
            raise self.Error("the same parameter twice")
        return ref, cid, lanes

    # ------------------------------------------------------------- values --

    def _read(self, ops: Any, lane: Lane) -> float | None:
        if lane.obj is not None:
            return float(ops.direct.call("getParameterProcessValue", lane.obj, lane.tag))
        rec = ops.st.value(lane.g, lane.i, lane.k)
        return rec.p if rec is not None and rec.p is not None else None

    def _plain(self, ops: Any, lane: Lane, p: float | None) -> Any:
        """A 0..1 value in the lane's units (rounded) for the report."""
        if p is None:
            return None
        if lane.discrete:
            return 1 if p >= 0.5 else 0
        if lane.display_table is not None:
            table = lane.display_table
            for (p0, v0), (p1, v1) in zip(table, table[1:]):
                if p0 <= p <= p1:
                    return _num(v0 + (v1 - v0) * (p - p0) / (p1 - p0) if p1 > p0 else v0)
            return _num(table[-1][1])
        if lane.obj is None or lane.parameter == "plugin":
            return round(p, 3)
        v = ops.direct.call("convertParameterProcessValueToPlain", lane.obj, lane.tag, p)
        if v is None:
            return None
        v = float(v)
        if lane.parameter in ("volume", "send_level") and v <= SILENT_DB:
            return "-inf"
        return _num(v)

    @staticmethod
    def _locate(ops: Any, tempo: TempoMap, t: float) -> None:
        """Move the cursor and wait until Cubase shows it there (after a stop Cubase may still jump back to where
        playback started) and has followed the automation."""
        want = max(0, round(t))
        for _ in range(3):
            ops.c.request("time", which="pos", s=tempo.position(want))
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline:
                here = tempo.parse_position((ops.c.request("snap").get("tr") or {}).get("pos") or "")
                if here is not None and abs(here - want) <= 1:
                    time.sleep(SETTLE_S)
                    here = tempo.parse_position((ops.c.request("snap").get("tr") or {}).get("pos") or "")
                    if here is not None and abs(here - want) <= 1:
                        return
                    break
                time.sleep(0.02)
        from cubase_ai_bridge.project import ProjectError

        raise ProjectError(f"the cursor did not stay at {tempo.position(want)}")

    # -------------------------------------------------------------- write --

    def _stream(self, ops: Any, lanes: list[Lane], tempo: TempoMap, start: int, end: int,
                clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
        """Send each lane's value at the play position (+ LEAD_S) until just before the end."""
        c = ops.c
        stop_at = tempo.seconds_to_ticks(tempo.ticks_to_seconds(end) - EARLY_S)
        limit = clock() + tempo.ticks_to_seconds(end) - tempo.ticks_to_seconds(self._begin(tempo, start)) + 10.0
        last, since, first = None, clock(), None
        while True:
            tr = c.request("snap").get("tr") or {}
            pos = tempo.parse_position(tr.get("pos") or "")
            now = clock()
            if pos is not None and pos != last:
                last, since = pos, now
            elif now - since > STALL_S:
                raise self.Error("playback stopped before the end of the range"
                                 + (f" (at {tempo.position(last)})" if last is not None else ""))
            if now > limit:
                raise self.Error("playback took far longer than the range: stopped")
            if pos is None:
                continue
            if pos >= stop_at:
                break
            ahead = tempo.seconds_to_ticks(tempo.ticks_to_seconds(pos) + LEAD_S)
            if ahead < start:
                continue
            if first is None:
                first = pos
            for lane in lanes:
                c.send("put", g=lane.g, i=lane.i, k=lane.k, v=round(lane.curve.at(ahead), 6))
                lane.sent += 1
        for lane in lanes:  # the value at the end
            c.send("put", g=lane.g, i=lane.i, k=lane.k, v=round(lane.curve.at(end), 6))
            lane.sent += 1
        return {"first_value_at": tempo.position(first) if first is not None else None,
                "stopped_at": tempo.position(last) if last is not None else None}

    def _stop(self, ops: Any) -> None:
        for _ in range(3):
            if ops.set_transport(action="stop")["action"]["ok"]:
                return
            time.sleep(0.2)
        raise self.Error("Cubase did not stop playing: stop the transport")

    @staticmethod
    def _begin(tempo: TempoMap, start: int) -> int:
        lead = tempo.seconds_to_ticks(max(0.0, tempo.ticks_to_seconds(start) - PREROLL_S))
        return max(0, min(start - PPQ, round(lead)))

    def _pass(self, ops: Any, cid: int, lanes: list[Lane], tempo: TempoMap, start: int, end: int) -> dict[str, Any]:
        d = ops.direct
        for lane in lanes:
            lane.sent = 0
        ops.set_transport(position=tempo.position(self._begin(tempo, start)))
        d.call("setParameterProcessValue", cid, WRITE_TAG, 1.0)
        try:
            # No waiting for the play feedback (it can be late or lost): the stream follows the play position.
            ops.c.send("set", g="tr", i=0, k="play", v=1.0)
            return self._stream(ops, lanes, tempo, start, end)
        finally:
            try:
                d.call("setParameterProcessValue", cid, WRITE_TAG, 0.0)
            finally:
                self._stop(ops)
                ops.c.request("loud", keys=[f"{ln.g}:{ln.i}:{ln.k}" for ln in lanes])

    def _check(self, ops: Any, lanes: list[Lane], tempo: TempoMap, start: int, end: int,
               samples: int | None = None) -> dict[str, dict[str, Any]]:
        """Each lane read back where Cubase follows the automation, against its curve (±WINDOW_S)."""
        n = samples or int(min(24, max(8, (end - start) / PPQ)))
        rows: dict[int, list[list[Any]]] = {id(ln): [] for ln in lanes}
        errors: dict[int, list[float]] = {id(ln): [] for ln in lanes}
        for k in range(n):
            t = start + sample_at(k, n) * (end - start)
            self._locate(ops, tempo, t)
            sec = tempo.ticks_to_seconds(t)
            a, b = tempo.seconds_to_ticks(max(0.0, sec - WINDOW_S)), tempo.seconds_to_ticks(sec + WINDOW_S)
            for lane in lanes:
                got = self._read(ops, lane)
                lo, hi = lane.curve.span(a, b)
                err = None if got is None else max(0.0, lo - got, got - hi)
                errors[id(lane)].append(1.0 if err is None else err)
                want = lane.curve.at(t)
                rows[id(lane)].append([tempo.position(t), self._plain(ops, lane, want), self._plain(ops, lane, got)])
        out = {}
        for lane in lanes:
            errs = errors[id(lane)]
            info = lane.curve.info if lane.curve is not None else {}
            curved = info.get("shape", "linear") != "linear" or info.get("wave") in ("sine", "triangle")
            tol = 0.5 if lane.discrete else CURVED_TOLERANCE if curved else TOLERANCE
            bad = [r for r, e in zip(rows[id(lane)], errs) if e > tol]
            out[lane.label] = {"ok": not bad, "max_error": round(max(errs), 4), "samples": len(errs),
                               "mismatches": bad[:12], "table": [["position", "want", "got"]] + rows[id(lane)]}
        return out

    def _plan(self, specs: list[dict[str, Any]], tempo: TempoMap, from_bar: Any, to_bar: Any) -> tuple[int, int]:
        def point_positions() -> list[int]:
            if not all(isinstance(s.get("points"), list) and s["points"] for s in specs):
                raise AutomationError("give from_bar and to_bar (only points carry their own range)")
            return [position_ticks(tempo, p[0]) for s in specs for p in s["points"] if isinstance(p, (list, tuple)) and p]

        start = position_ticks(tempo, from_bar) if from_bar is not None else min(point_positions())
        if to_bar is None:
            end = max(point_positions())
        elif isinstance(to_bar, (int, float)) and not isinstance(to_bar, bool) and float(to_bar).is_integer():
            end = tempo.bar_start(int(to_bar) + 1)  # to_bar is the last bar written, whole
        else:
            end = position_ticks(tempo, to_bar)
        if end <= start:
            raise AutomationError("the range ends before it starts")
        seconds = tempo.ticks_to_seconds(end) - tempo.ticks_to_seconds(start)
        if seconds > MAX_SECONDS:
            raise AutomationError(f"the range plays {seconds:.0f} s; one call writes at most {MAX_SECONDS:.0f} s")
        return start, end

    def write(self, track: str, lanes: list[dict[str, Any]] | None = None, from_bar: Any = None, to_bar: Any = None,
              quiet: bool = True, verify: bool = True, dry_run: bool = False, retry: bool = True,
              **lane: Any) -> dict[str, Any]:
        """Write one or more lanes ([{parameter, points|ramp|lfo|steps, ...}], or one lane given inline) on a track
        over from_bar..to_bar (to_bar whole; points alone give the range)."""
        specs = [dict(s) for s in lanes] if lanes else [lane]
        if not specs or not all(isinstance(s, dict) for s in specs):
            raise self.Error("lanes is a list of objects")
        t0 = time.monotonic()
        ops = self._ops()
        tr0 = self._stopped(ops)
        tempo, tempo_source = self.arr.tempo_map(ops)
        try:
            for s in specs:
                if s.get("duck") is not None:
                    if from_bar is None or to_bar is None:
                        raise AutomationError("duck needs from_bar and to_bar")
                    a, b = self._plan([{"ramp": {}}], tempo, from_bar, to_bar)
                    s["points"] = self._duck_points(ops, s.pop("duck"), tempo, a, b)
            start, end = self._plan(specs, tempo, from_bar, to_bar)
            ref, cid, resolved = self._resolve(ops, track, specs, for_write=not dry_run)
            for ln in resolved:
                ln.curve = make_curve(ln.spec, tempo, start, end, lambda v, ln=ln: self._convert(ops, ln, v), ln.discrete)
        except AutomationError as e:
            raise self.Error(str(e)) from None
        seconds = round(tempo.ticks_to_seconds(end) - tempo.ticks_to_seconds(start), 2)
        result: dict[str, Any] = {
            "track": ref.name, "from": tempo.position(start), "to": tempo.position(end), "seconds": seconds,
            "tempo": tempo_source,
            "lanes": [{"parameter": ln.label, "unit": ln.unit, "curve": ln.curve.kind, **ln.curve.info,
                       "start_value": self._plain(ops, ln, ln.curve.at(start)),
                       "end_value": self._plain(ops, ln, ln.curve.at(end))} for ln in resolved],
        }
        notes = [n for ln in resolved for n in ln.notes]
        if dry_run:
            begin = self._begin(tempo, start)
            result.update(ok=True, dry_run=True,
                          plays_s=round(tempo.ticks_to_seconds(end) - tempo.ticks_to_seconds(begin) + 1, 1))
            return result
        out_id, out_muted = None, None
        if quiet and not (ref.g == "out" and any(ln.parameter == "mute" for ln in resolved)):
            root = int(ops.direct.call("getBaseObjectID"))
            out_id = next((r["id"] for r in ops.direct.tree(root, depth=1)[1:] if r["tname"] == "OutputChannel"), None)
            if out_id is not None:
                out_muted = float(ops.direct.call("getParameterProcessValue", out_id, MUTE)) >= 0.5
        cycle_was = bool(tr0.get("cycle"))
        passes, checks, stream = 0, None, {}
        try:
            if any(ln.selected_track for ln in resolved):
                sel = ops.select(ref)
                if not sel["ok"]:
                    raise self.Error(f"could not select {ref.name!r} in Cubase", sel)
                for ln in resolved:
                    if ln.parameter == "plugin":
                        self._viewer(ops, ln)
            if cycle_was:
                ops.set_transport(action="cycle_off")
            if out_id is not None and not out_muted:
                ops.direct.call("setParameterProcessValue", out_id, MUTE, 1.0)
            for passes in (1, 2):
                stream = self._pass(ops, cid, resolved, tempo, start, end)
                if float(ops.direct.call("getParameterProcessValue", cid, READ_TAG)) < 0.5:
                    ops.direct.call("setParameterProcessValue", cid, READ_TAG, 1.0)
                if not verify:
                    break
                time.sleep(RELEASE_S)  # until then the controls ignore the automation
                checks = self._check(ops, resolved, tempo, start, end)
                if all(v["ok"] for v in checks.values()) or not retry:
                    break
        finally:
            try:
                ops.direct.call("setParameterProcessValue", cid, WRITE_TAG, 0.0)
                if out_id is not None and not out_muted:
                    ops.direct.call("setParameterProcessValue", out_id, MUTE, 0.0)
                if cycle_was:
                    ops.set_transport(action="cycle_on")
                ops.set_transport(position=tr0.get("position") or tempo.position(0))
            except Exception:  # noqa: BLE001 - the original error matters more
                pass
        for ln, entry in zip(resolved, result["lanes"]):
            entry["values_sent"] = ln.sent
            if checks is not None:
                entry["verify"] = checks[ln.label]
        result.update(ok=checks is None or all(v["ok"] for v in checks.values()), passes=passes, **stream,
                      took_s=round(time.monotonic() - t0, 1))
        if checks is None:
            result["verified"] = False
        elif not result["ok"]:
            result["hint"] = ("the read-back differs from the curve: check Cubase's automation mode (Touch, Auto-Latch "
                              "or Cross-Over write like this; Trim writes trim) - Edit/Undo reverts the passes")
        if out_id is not None and not out_muted:
            notes.append("the main output was muted while playing")
        if notes:
            result["notes"] = notes
        return result

    # --------------------------------------------------------------- read --

    def read(self, track: str, from_bar: Any, to_bar: Any = None, every: Any = "1/4", **lane: Any) -> dict[str, Any]:
        """The automated values of one parameter over a range: Cubase follows the automation at each position."""
        t0 = time.monotonic()
        ops = self._ops()
        tr0 = self._stopped(ops)
        tempo, _ = self.arr.tempo_map(ops)
        try:
            start = position_ticks(tempo, from_bar)
            if to_bar is None:
                end = tempo.bar_start(int(math.floor(float(from_bar))) + 1)
            elif isinstance(to_bar, (int, float)) and not isinstance(to_bar, bool) and float(to_bar).is_integer():
                end = tempo.bar_start(int(to_bar) + 1)
            else:
                end = position_ticks(tempo, to_bar)
            step = length_ticks(tempo, every, start)
        except AutomationError as e:
            raise self.Error(str(e)) from None
        if end <= start:
            raise self.Error("the range ends before it starts")
        count = int((end - start + step - 1) // step)
        if count > 128:
            raise self.Error(f"{count} positions: at most 128 (a coarser every, or a shorter range)")
        ref, cid, lanes = self._resolve(ops, track, [lane], for_write=False)
        ln = lanes[0]
        if ln.obj is None and ln.selected_track:
            sel = ops.select(ref)
            if not sel["ok"]:
                raise self.Error(f"could not select {ref.name!r} in Cubase", sel)
        read_was = float(ops.direct.call("getParameterProcessValue", cid, READ_TAG)) >= 0.5
        rows = []
        try:
            if not read_was:
                ops.direct.call("setParameterProcessValue", cid, READ_TAG, 1.0)
            for k in range(count):
                t = start + k * step
                self._locate(ops, tempo, t)
                p = self._read(ops, ln)
                shown = ops.direct.call("getParameterDisplayValue", ln.obj, ln.tag) if ln.obj is not None else (
                    getattr(ops.st.value(ln.g, ln.i, ln.k), "d", None))
                rows.append([tempo.position(t), self._plain(ops, ln, p), shown])
        finally:
            if not read_was:
                ops.direct.call("setParameterProcessValue", cid, READ_TAG, 0.0)
            ops.set_transport(position=tr0.get("position") or tempo.position(0))
        values = [r[1] for r in rows]
        return {"ok": True, "track": ref.name, "parameter": ln.label, "unit": ln.unit, "every": str(every),
                "constant": len({str(v) for v in values}) == 1, "values": [["position", "value", "display"]] + rows,
                "read_was_on": read_was, "took_s": round(time.monotonic() - t0, 1)}

    def _duck_points(self, ops: Any, spec: Any, tempo: TempoMap, start: int, end: int) -> list[list[Any]]:
        """A side-chain-style dip at every note of a trigger track: {trigger, from (the normal value), to (the dip),
        attack ('5ms' or a note value; default 5 ms before the hit), hold (default 0), release ('1/8'), keys
        (pitches of the trigger to follow, e.g. [36] for the kick)}."""
        if not isinstance(spec, dict) or not spec.get("trigger") or spec.get("from") is None or spec.get("to") is None:
            raise AutomationError("duck is {trigger: <track with the hits>, from: <normal value>, to: <dipped value>, "
                                  "release: '1/8'}")
        from cubase_ai_bridge.compose import ComposeOps

        mixer = ComposeOps(self.pm)._mixer(ops)
        trig = ComposeOps(self.pm)._find(mixer, str(spec["trigger"]))
        if trig is None:
            raise AutomationError(f"duck trigger: no track {spec['trigger']!r}")
        mode = str(spec.get("mode", "hits"))
        if mode not in ("hits", "follow"):
            raise AutomationError("duck mode is 'hits' (a dip at every hit / note) or 'follow' (the trigger's level)")
        if mode == "follow":
            return follow_points(self._trigger_envelope(ops, trig, start, end), spec, tempo, start, end)
        if trig["type"] == "audio":  # hits detected in its audio (band: low for a kick, high for hats)
            from cubase_ai_bridge.audiomidi import BANDS, AudioMidiOps

            band = str(spec.get("band", "low"))
            if band not in BANDS:
                raise AutomationError(f"duck band is one of {', '.join(BANDS)}")
            hits = AudioMidiOps(self.pm).hits(ops, trig["name"], start, end, band)
        else:
            try:
                content = self.arr.track_content(ops, trig["name"], with_parts=False)
            except Exception as e:  # noqa: BLE001 - a note track that will not read
                raise AutomationError(f"duck trigger: {e}") from None
            keys = spec.get("keys")
            if keys is not None:
                from cubase_ai_bridge.compose import pitch

                want = {pitch(k) for k in (keys if isinstance(keys, list) else [keys])}
            hits = sorted({round(n["start"]) for n in content["notes"]
                           if start <= n["start"] < end and (keys is None or n["key"] in want)})
        return duck_points(hits, spec, tempo, start, end)

    def _trigger_envelope(self, ops: Any, trig: dict[str, Any], start: int, end: int) -> list[tuple[int, float]]:
        """The trigger's level over [start, end) every 50 ms as (tick, dB): an audio track's 10 ms RMS (the louder
        channel) smoothed 20 ms up / 200 ms down; a note track's notes as 0 dB while one sounds, -100 between."""
        from cubase_ai_bridge.analysis import _libs

        np = _libs()[0]
        tempo, _ = self.arr.tempo_map(ops)
        s0, s1 = tempo.ticks_to_seconds(start), tempo.ticks_to_seconds(end)
        grid = np.arange(s0, s1, 0.05)
        if trig["type"] == "audio":
            from cubase_ai_bridge.audiomidi import AudioMidiOps

            found = AudioMidiOps(self.pm)._clip_onsets(ops, trig["name"], start, end, level_envelope)
            if not found:
                raise AutomationError(f"duck trigger {trig['name']!r} has no audio in the range")
            secs = np.array([tempo.ticks_to_seconds(t) for t, _ in found])
            vals = np.array([v for _, v in found])
            order = np.argsort(secs)
            env = np.interp(grid, secs[order], vals[order], left=-100.0, right=-100.0)
        else:
            content = self.arr.track_content(ops, trig["name"], with_parts=False)
            env = np.full(len(grid), -100.0)
            for n in content["notes"]:
                a, b = tempo.ticks_to_seconds(n["start"]), tempo.ticks_to_seconds(n["end"])
                env[(grid >= a) & (grid < b)] = 0.0
        return [(round(tempo.seconds_to_ticks(float(t))), float(v)) for t, v in zip(grid, env)]

    def clear(self, track: str, confirm: bool = False) -> dict[str, Any]:
        """Delete all automation of one track (every parameter): the project logical editor preset 'Delete All
        Automation Data of Selected Tracks' with only that track selected. Its range variants (inside cycle, before /
        after the cursor) were tried in Cubase 15 and act on the whole track or not at all, so ranges are not offered
        (overwrite a range with cubase_write_automation instead). Checked through the DAWproject export."""
        from cubase_ai_bridge.compose import ComposeOps

        if not confirm:
            raise self.Error("this deletes every automation lane of the track; pass confirm=true if the user asked for it")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("clearing automation needs Cubase 15.0.20+ (the track is selected through its object)")
        t0 = time.monotonic()
        co = ComposeOps(self.pm)
        mixer = co._mixer(ops)
        ch = co._find(mixer, track)
        if ch is None or ch["type"] == "output":
            raise self.Error(f"no track {track!r}" if ch is None else "the main output has no track to clear")

        def lanes() -> dict[str, int]:
            exp = self.arr._exports(ops)
            t = next((t for t in exp["dp"].tracks if t["name"] == ch["name"]), None)
            return dict(t["automation"]) if t else {}

        before = lanes()
        ops.run_command("Edit/Select None")
        co._select(ops, ch, mixer)
        ops.run_command("Process Project Logical Editor/Delete All Automation Data of Selected Tracks", confirm=True)
        time.sleep(0.6)
        d = self.pm._dialog()
        if d is not None:
            raise self.pm._pending(d, "deleting automation")
        after = lanes()
        return {"ok": not after, "verified": not after, "track": ch["name"], "removed": before,
                **({"left": after} if after else {}),
                "note": "the DAWproject export lists volume / pan / mute / send / plug-in lanes; Edit/Undo brings them back",
                "took_s": round(time.monotonic() - t0, 1)}


def duck_points(hits: list[int], spec: dict[str, Any], tempo: TempoMap, start: int, end: int) -> list[list[Any]]:
    """Points of a side-chain-style dip at every hit (ticks): spec {from, to, attack, hold, release}."""
    if not hits:
        raise AutomationError(f"no hits of {spec.get('trigger')!r} in the range to duck to")

    def span(value: Any, at: int, default: str) -> int:
        v = default if value is None else value
        if str(v).strip().lower() in ("0", "0ms", "0.0"):
            return 0
        if isinstance(v, str) and v.strip().lower().endswith("ms"):
            sec = float(v.strip()[:-2]) / 1000
            return max(1, round(tempo.seconds_to_ticks(tempo.ticks_to_seconds(at) + sec) - at))
        return max(0, length_ticks(tempo, v, at))

    try:
        hi, lo = float(spec["from"]), float(spec["to"])
    except (TypeError, ValueError):
        raise AutomationError("duck from / to are numbers in the parameter's unit (dB for volume)") from None
    pts: list[tuple[int, float]] = [(start, hi)]
    recovering: tuple[int, int] | None = None  # (release start, release length) of a dip not back up yet

    def value_at(t: int) -> float:
        if recovering is None:
            return hi
        r0, rlen = recovering
        return lo + (hi - lo) * (min(1.0, max(0.0, (t - r0) / rlen)) if rlen else 1.0)

    for k, t in enumerate(hits):
        att = span(spec.get("attack"), t, "5ms")
        hold, rel = span(spec.get("hold"), t, "0"), span(spec.get("release"), t, "1/8")
        pre = t - att
        if pre > pts[-1][0]:
            pts.append((pre, value_at(pre)))
        pts.append((t, lo))
        if hold:
            pts.append((t + hold, lo))
        r0 = t + hold
        nxt = hits[k + 1] - att if k + 1 < len(hits) else end - 1
        if r0 + rel < nxt:
            pts.append((r0 + rel, hi))
            recovering = None
        else:
            recovering = (r0, rel)
    pts.append((end - 1, value_at(end - 1)))
    return [[tempo.position(t), round(v, 3)] for t, v in sorted(dict(pts).items())]


def level_envelope(x: Any, rate: int) -> list[tuple[float, float]]:
    """(seconds, dB) every 10 ms: the louder channel's RMS, smoothed 20 ms up and 200 ms down."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    hop = max(1, int(rate * 0.01))
    m = np.abs(x).max(axis=1) if x.ndim == 2 else np.abs(x)
    n = len(m) // hop
    db = 20 * np.log10(np.sqrt(np.mean(m[: n * hop].reshape(n, hop) ** 2, axis=1)) + 1e-9)
    up, down = math.exp(-0.01 / 0.02), math.exp(-0.01 / 0.2)
    out, cur = [], -100.0
    for k, v in enumerate(db):
        c = up if v > cur else down
        cur = c * cur + (1 - c) * float(v)
        out.append((k * 0.01, cur))
    return out


def follow_points(env: list[tuple[int, float]], spec: dict[str, Any], tempo: TempoMap, start: int,
                  end: int) -> list[list[Any]]:
    """A curve following the trigger's level: at quiet_db and below the value is `from`, at loud_db and above `to`,
    straight in between (defaults: loud = the trigger's 90th percentile, quiet = 20 dB under it). Points that change
    the value by less than 0.2 are dropped."""
    if not env:
        raise AutomationError(f"no level of {spec.get('trigger')!r} in the range to follow")
    try:
        hi, lo = float(spec["from"]), float(spec["to"])
    except (TypeError, ValueError):
        raise AutomationError("duck from / to are numbers in the parameter's unit") from None
    levels = sorted(v for _, v in env if v > -99)
    if not levels:
        raise AutomationError(f"{spec.get('trigger')!r} is silent in the range")
    loud = float(spec["loud_db"]) if spec.get("loud_db") is not None else levels[int(0.9 * (len(levels) - 1))]
    quiet = float(spec["quiet_db"]) if spec.get("quiet_db") is not None else loud - 20.0
    if loud <= quiet:
        raise AutomationError("duck loud_db must be above quiet_db")
    pts: list[tuple[int, float]] = []
    for t, v in env:
        if not start <= t < end:
            continue
        frac = min(1.0, max(0.0, (v - quiet) / (loud - quiet)))
        val = hi + (lo - hi) * frac
        if not pts or abs(val - pts[-1][1]) >= 0.2:
            pts.append((t, val))
    if not pts or pts[0][0] > start:
        pts.insert(0, (start, pts[0][1] if pts else hi))
    pts.append((end - 1, pts[-1][1]))
    return [[tempo.position(t), round(v, 2)] for t, v in sorted(dict(pts).items())]


def _version(text: Any) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in str(text).split(".")[:3])
    except ValueError:
        return (0,)


def _num(v: Any) -> Any:
    if v is None:
        return None
    v = float(v)
    if not math.isfinite(v):
        return "-inf" if v < 0 else "inf"
    return round(v, 2) if abs(v) >= 10 else round(v, 3)
