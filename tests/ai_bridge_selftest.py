"""
Selftest for cubase_ai_bridge against a simulated Cubase.

FakeCubase speaks the same SysEx protocol as cubaseaibridge_aibridge.js and, like
Cubase, only reports values that actually changed. Covers framing, state
cache, channel resolution, dB/pan seeking, inserts and parameter paging,
transport, commands and the MCP tool layer -- without MIDI ports.

    python -m tests.ai_bridge_selftest
"""

from __future__ import annotations

import asyncio
import json
import math
import queue
import struct
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cubase_ai_bridge import commands as command_table  # noqa: E402
from cubase_ai_bridge import protocol  # noqa: E402
from cubase_ai_bridge.client import BridgeClient, BridgeTimeout  # noqa: E402
from cubase_ai_bridge.ops import BridgeOps, OpError  # noqa: E402
from cubase_ai_bridge.tools import handle_bridge_tool  # noqa: E402
from cubase_ai_bridge.arrangement import ArrangementOps  # noqa: E402
from cubase_ai_bridge import arrangement as _arrangement  # noqa: E402

# The fake desktop opens a supported save picker at once; where it opens none (the tempo track export) the real
# 20 s wait for a slow picker would only make every read 22 s longer.
_arrangement.PICKER_WAIT_S = 0.5
_arrangement.LATE_PICKER_WAIT_S = 0.1

# The simulated Cubase answers at once: no need to wait as long as for the real one.
ArrangementOps.STEADY_S, ArrangementOps.LOCATE_WAIT_S = 0.05, 0.03

NCH, NOUT, NPAR = 64, 4, 64


# ------------------------------------------------------------ fake host --

class Param:
    def __init__(self, name: str, kind: str, p: float = 0.5, options: list[str] | None = None) -> None:
        self.name, self.kind, self.p, self.options = name, kind, p, options or []

    def display(self) -> tuple[str, str]:
        if self.kind == "gain":
            return f"{-24 + 48 * self.p:.2f}", "dB"
        if self.kind == "freq":
            return f"{20 * (1000 ** self.p):.0f}", "Hz"
        if self.kind == "type":
            return self.options[min(len(self.options) - 1, int(self.p * len(self.options)))], ""
        return ("On" if self.p >= 0.5 else "Off"), ""


class Plugin:
    def __init__(self, name: str, vendor: str, params: list[Param]) -> None:
        self.name, self.vendor, self.params = name, vendor, params
        self.on, self.byp = 1.0, 0.0


def eq_plugin() -> Plugin:
    params = [Param("Gain 1", "gain"), Param("Freq 1", "freq", 0.3),
              Param("Type 1", "type", 0.0, ["Low Shelf", "Peak", "High Shelf"]), Param("Band 1 On", "switch", 1.0)]
    params += [Param(f"Aux {n}", "gain") for n in range(66)]          # 70 params -> two banks
    return Plugin("Frequency", "Steinberg Media Technologies", params)


class FakeCubase:
    """Mimics cubaseaibridge_aibridge.js + the host values it binds."""

    def __init__(self, da: bool = False) -> None:
        self.tracks = ["Bass", "钢琴 Piano", "Drums"]
        self.direct = FakeDirect(self) if da else None
        self.outs = ["Stereo Out"]
        self.v: dict[tuple[str, int, str], float] = {}
        for i in range(len(self.tracks)):
            for k, p in (("vol", 0.708), ("pan", 0.5), ("mute", 0), ("solo", 0), ("rec", 0), ("mon", 0), ("sel", 0), ("vu", 0.2), ("clip", 0)):
                self.v[("ch", i, k)] = p
        for k, p in (("vol", 0.708), ("pan", 0.5), ("mute", 0), ("vu", 0.4), ("clip", 0)):
            self.v[("out", 0, k)] = p
        self.v.update({("tr", 0, "play"): 0, ("tr", 0, "stop"): 0, ("tr", 0, "rec"): 0, ("tr", 0, "cycle"): 0, ("tr", 0, "metro"): 0})
        self.inserts = {0: [eq_plugin(), None, Plugin("Compressor", "Steinberg", [Param("Threshold", "gain")])] + [None] * 13,
                        1: [None] * 16, 2: [None] * 16}
        self.master_inserts = [Plugin("Maximizer", "Steinberg", [Param("Output", "gain")])] + [None] * 15
        self.selected = 0
        self.untitled: set[int] = set()  # like Cubase: channels made by a MIDI import never get a title event
        self.v[("ch", 0, "sel")] = 1
        self.pos = {"is": 0, "io": 0}
        self.bank = {"is": 0, "io": 0}
        self.tempo = 120.0
        self.times = {"pos": "1. 1. 1.   0", "cycL": "1. 1. 1.   0", "cycR": "5. 1. 1.   0"}
        self.fired: list[int] = []
        self.on_command = None
        self.inbox: "queue.Queue[tuple[int, ...] | None]" = queue.Queue()
        self.deliver = None
        self.view_cache: dict = {}
        threading.Thread(target=self._loop, daemon=True).start()

    # transport factory protocol
    def __call__(self, on_data):
        self.deliver = on_data
        self.ports = {"to_cubase": "fake", "from_cubase": "fake"}
        return self

    def send(self, data: tuple[int, ...]) -> None:
        self.inbox.put(data)

    def close(self) -> None:
        pass

    # helpers
    def emit(self, obj: dict) -> None:
        text = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
        self.deliver((0xF0,) + protocol.HEADER + tuple(text.encode("ascii")) + (0xF7,))

    def display(self, g: str, i: int, k: str, p: float) -> tuple[str, str]:
        if k == "vol":
            return ("-∞" if p <= 0 else f"{40 * math.log10(p) + 6:.2f}"), "dB"
        if k == "pan":
            x = round((p - 0.5) * 200)
            return ("C" if x == 0 else (f"L{-x}" if x < 0 else f"R{x}")), ""
        return ("On" if p >= 0.5 else "Off"), ""

    def view(self, g: str):
        slots = self.inserts.setdefault(self.selected, [None] * 16) if g == "is" else self.master_inserts
        return slots[self.pos[g]]

    def view_state(self, g: str) -> dict:
        plug = self.view(g)
        state = {"plug": (plug.name, plug.vendor) if plug else ("", ""),
                 "on": plug.on if plug else 0.0, "byp": plug.byp if plug else 0.0}
        params = plug.params[self.bank[g] * NPAR:(self.bank[g] + 1) * NPAR] if plug else []
        for idx in range(NPAR):
            if idx < len(params):
                d, u = params[idx].display()
                state[idx] = (params[idx].name, round(params[idx].p, 6), d, u)
            else:
                state[idx] = ("", 0.0, "", "")
        return state

    def refresh_view(self, g: str, old: dict) -> None:
        new = self.view_state(g)
        if new["plug"] != old["plug"]:
            self.emit({"t": "plug", "g": g, "name": new["plug"][0], "vendor": new["plug"][1], "ver": "1", "fmt": "VST3"})
        for k in ("on", "byp"):
            if new[k] != old[k]:
                d = "On" if new[k] >= 0.5 else "Off"
                self.emit({"t": "v", "g": g, "i": 0, "k": k, "c": "p", "p": new[k], "d": d, "u": "", "ot": "", "vt": k})
        for idx in range(NPAR):
            if new[idx] != old[idx]:
                name, p, d, u = new[idx]
                self.emit({"t": "v", "g": g + "p", "i": idx, "k": "v", "c": "t", "p": p, "d": d, "u": u, "ot": "", "vt": name})

    def value_event(self, g: str, i: int, k: str, cause: str) -> dict:
        p = self.v[(g, i, k)]
        d, u = self.display(g, i, k, p)
        return {"t": "v", "g": g, "i": i, "k": k, "c": cause, "p": round(p, 6), "d": d, "u": u, "ot": "", "vt": k}

    def set_value(self, g: str, i: int, k: str, p: float) -> None:
        if g in ("isp", "iop"):
            vg = g[:2]
            old = self.view_state(vg)
            plug = self.view(vg)
            if plug and self.bank[vg] * NPAR + i < len(plug.params):
                plug.params[self.bank[vg] * NPAR + i].p = p
            self.refresh_view(vg, old)
            return
        if g in ("is", "io"):
            old = self.view_state(g)
            plug = self.view(g)
            if plug:
                setattr(plug, k, p)
            self.refresh_view(g, old)
            return
        if k == "sel" and g == "ch" and p >= 0.5:
            old = self.view_state("is")
            prev = self.selected
            self.selected = i
            self.v[("ch", prev, "sel")] = 0
            self.emit(self.value_event("ch", prev, "sel", "p"))
            self.v[("ch", i, "sel")] = 1
            self.emit(self.value_event("ch", i, "sel", "p"))
            if i not in self.untitled:
                self.emit({"t": "title", "g": "sel", "i": 0, "name": self.tracks[i]})
            self.refresh_view("is", old)
            return
        if g == "tr" and k == "stop":
            if p >= 0.5:
                self.v[("tr", 0, "play")] = 0
                self.emit(self.value_event("tr", 0, "play", "p"))
            return
        before = self.display(g, i, k, self.v[(g, i, k)])
        self.v[(g, i, k)] = p
        self.emit(self.value_event(g, i, k, "p"))
        if self.display(g, i, k, p) != before:
            self.emit(self.value_event(g, i, k, "d"))

    def handle(self, req: dict) -> None:
        op, rid = req["op"], req["id"]
        ack = {"t": "ack", "id": rid, "ok": True}
        if self.direct is not None and self.direct.handle(req):
            return
        if op == "hello":
            ack.update(ver="1.2.0", nch=NCH, nout=NOUT, npar=NPAR, cmd_hash=command_table.table()["hash"],
                       ncmd=command_table.table()["count"], mapping=True, da=self.direct is not None)
            self.emit(ack)
        elif op == "dump":
            self.emit(ack)
            for i, name in enumerate(self.tracks):
                if i not in self.untitled:
                    self.emit({"t": "title", "g": "ch", "i": i, "name": name})
                for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel"):
                    self.emit(self.value_event("ch", i, k, "d"))
            self.emit({"t": "title", "g": "out", "i": 0, "name": "Stereo Out"})
            for k in ("vol", "pan", "mute"):
                self.emit(self.value_event("out", 0, k, "d"))
            self.emit({"t": "title", "g": "sel", "i": 0, "name": self.tracks[self.selected]})
            for k in ("play", "rec", "cycle", "metro"):
                self.emit(self.value_event("tr", 0, k, "d"))
            self.emit({"t": "tempo", "g": "tr", "bpm": self.tempo})
            for g in ("is", "io"):
                blank = {"plug": ("", ""), "on": -1, "byp": -1, **{n: None for n in range(NPAR)}}
                self.refresh_view(g, blank)
            self.emit({"t": "dump_end", "id": rid})
        elif op == "set":
            self.emit(ack)
            self.set_value(req["g"], req["i"], req["k"], float(req["v"]))
        elif op == "act":
            a = req["a"]
            n = req.get("n", 1)
            g = a[:2]
            old = self.view_state(g) if g in ("is", "io") else None
            for _ in range(n):
                if a.endswith("p_reset"):
                    self.bank[g] = 0
                elif a.endswith("p_next"):
                    plug = self.view(g)
                    if plug and (self.bank[g] + 1) * NPAR < len(plug.params):
                        self.bank[g] += 1
                elif a.endswith("_reset"):
                    self.pos[g], self.bank[g] = 0, 0
                elif a.endswith("_next"):
                    self.pos[g], self.bank[g] = min(15, self.pos[g] + 1), 0
            self.emit(ack)
            if old is not None:
                self.refresh_view(g, old)
        elif op == "cmd":
            if req["h"] != command_table.table()["hash"]:
                self.emit({"t": "ack", "id": rid, "ok": False, "err": "command table mismatch"})
                return
            self.fired.append(req["i"])
            self.emit(ack)
            if self.on_command:
                category, command = command_table.table()["commands"][req["i"]]
                self.on_command(f"{category}/{command}")
        elif op == "tempo":
            self.emit(ack)
            self.tempo = float(req["bpm"])
            self.emit({"t": "tempo", "g": "tr", "bpm": self.tempo})
        elif op == "time":
            self.times[req["which"]] = req["s"]
            self.emit(ack)
        elif op == "snap":
            ack["tr"] = {"tempo": self.tempo, "pos": self.times["pos"], "posFmt": "Bars+Beats",
                         "cycL": self.times["cycL"], "cycR": self.times["cycR"]}
            self.emit(ack)
        elif op == "meters":
            self.emit(ack)
            for g, count in (("ch", NCH), ("out", NOUT)):
                for o in range(0, count, 16):
                    vals = [[self.v.get((g, i, "vu")), self.v.get((g, i, "clip")), "-12.0"] for i in range(o, min(o + 16, count))]
                    self.emit({"t": "meters", "id": rid, "g": g, "o": o, "v": vals})
            self.emit({"t": "meters_end", "id": rid})
        else:
            self.emit({"t": "ack", "id": rid, "ok": False, "err": f"unknown op {op}"})

    def _loop(self) -> None:
        while True:
            data = self.inbox.get()
            if data is None:
                return
            req = protocol.decode(data)
            if req is not None:
                self.handle(req)


# ------------------------------------------------- fake direct access (C15) --

class FParam:
    """One direct-access parameter. Kinds and how Cubase 15 treats them:
    gain  StudioEQ-style gain, accepts display text      pct    ignores display text (Valhalla)
    type  option list, ignores text                      flag   insert/send switch (index-like, 开/关)
    hz    frequency 20..20000 Hz, accepts text           db     gain -24..24 dB, accepts text
    q     Q 0.1..12, accepts text                        onoff  On/Off switch, ignores 'On' text
    choice option list; the text parser picks the last option (like '24 dB/Oct' -> '48 dB/Oct')
    level send level (-inf..+6 dB, unit apart)          text   channel name (writable text)
    index routing: the value is a bus index; writes inside 0..1 fall to index 0 ('无总线'), others are ignored
    """

    def __init__(self, tag: int, title: str, kind: str, p: float = 0.5, options: list[str] | None = None,
                 units: str = "", show=None, rename=None) -> None:
        self.tag, self.title, self.kind, self.p, self.options = tag, title, kind, p, options or []
        self.units, self.show, self.rename = units, show, rename

    @staticmethod
    def _hz(p: float) -> float:
        return 20 * (1000 ** p)

    def display(self) -> tuple[str, str]:
        k = self.kind
        if k == "gain":
            return f"{-24 + 48 * self.p:.1f} dB", ""
        if k == "pct":
            return f"{100 * self.p:.2f} % ", ""
        if k == "hz":
            v = self._hz(self.p)
            return (f"{v:.1f}Hz" if v < 1000 else f"{v:.0f}Hz"), ""
        if k == "db":
            return f"{-24 + 48 * self.p:.1f}dB", ""
        if k == "q":
            return f"{0.1 + 11.9 * self.p:.1f}", ""
        if k == "onoff":
            return ("On" if self.p >= 0.5 else "Off"), ""
        if k == "flag":
            return ("开" if self.p >= 0.5 else "关"), ""
        if k == "level":
            return ("-∞" if self.p <= 0 else f"{-60 + 66 * self.p:.1f}"), self.units
        if k in ("text", "index"):
            return self.show(), ""
        idx = min(len(self.options) - 1, int(self.p * len(self.options)))
        return self.options[idx], ""

    def set_process(self, v: float) -> None:
        if self.kind == "index":
            if 0 <= v <= 1:
                self.p = 0.0  # Cubase: a 0..1 write lands on 'no bus'
            return
        if self.kind == "text":
            return
        self.p = min(1.0, max(0.0, float(v)))

    def set_text(self, text: str) -> bool:
        number = protocol.parse_number(text)
        k = self.kind
        if k == "text":
            self.rename(text)
            return True
        if k == "choice":
            self.p = 1.0  # the parser bug: always the last option
            return True
        if number is None:
            return False
        if k in ("gain", "db") and -24 <= number <= 24:
            self.p = (number + 24) / 48
        elif k == "hz" and 20 <= number <= 20000:
            self.p = math.log(number / 20, 1000)
        elif k == "q" and 0.1 <= number <= 12:
            self.p = (number - 0.1) / 11.9
        elif k == "level" and -60 <= number <= 6:
            self.p = (number + 60) / 66
        else:
            return False
        return True

    def convert(self, x: float):
        k = self.kind
        if k in ("index", "flag"):
            return x  # index parameters: plain == process
        if k in ("gain", "db"):
            return (x + 24) / 48 if -24 <= x <= 24 else None
        if k == "hz":
            return math.log(x / 20, 1000) if 20 <= x <= 20000 else None
        if k == "level":
            return (x + 60) / 66 if -60 <= x <= 6 else None
        if k in ("type", "choice"):
            return min(1.0, x / max(1, len(self.options) - 1))
        return min(1.0, max(0.0, x))  # pct, onoff, q: plain range 0..1 (useless for display units)


CATALOG = [
    {"name": "StudioEQ", "vendor": "Steinberg Media Technologies", "uid": "A" * 32, "sub": "Fx|EQ", "fmt": "VST 3.7", "path": "/EQ"},
    {"name": "Frequency", "vendor": "Steinberg Media Technologies", "uid": "B" * 32, "sub": "Fx|EQ", "fmt": "VST 3.7", "path": "/EQ"},
    {"name": "PAZ- Frequency Mono", "vendor": "Waves", "uid": "C" * 32, "sub": "Fx|Analyzer", "fmt": "VST 3.6", "path": "/Analyzer"},
    {"name": "ValhallaRoom", "vendor": "Valhalla DSP, LLC", "uid": "D" * 32, "sub": "Fx|Reverb", "fmt": "VST 3.6", "path": "/Reverb"},
]
MIDI_CATALOG = [{"name": "Arpache 5", "vendor": "Steinberg Media Technologies", "uid": "E" * 32, "sub": "MIDI", "fmt": "VST 3.7", "path": "/"}]
SLOPE_OPTIONS = ["6 dB/Oct", "12 dB/Oct", "24 dB/Oct", "36 dB/Oct", "48 dB/Oct"]
EQ_TYPES = [["Low Shelf I", "Low Shelf II", "Parametric I"], ["Parametric I", "Parametric II"],
            ["Parametric I", "Parametric II"], ["High Shelf I", "High Shelf II", "Parametric I"]]


def plugin_params(uid: str) -> list[FParam]:
    if uid == "D" * 32:
        return [FParam(1, "mix", "pct", 1.0), FParam(2, "decay", "pct", 0.2)]
    return [FParam(10, "Gain 1", "gain"), FParam(11, "Type 1", "type", 0.0, ["Shelf", "Peak", "Cut"])]


class FakeDirect:
    """The Cubase 15 object tree, parameters and plug-in manager behind the 'da*' ops.

    Channel cid (500 + 100 * track index; Stereo Out 9000): Inserts cid+1 (slots cid+2..17); audio-like channels
    also InputFilter cid+20, Strips cid+21 (slots cid+22..27, the EQ module cid+30 in slot 3), Sends cid+40
    (slots cid+41..48). Strip modules cannot be loaded, routing parameters ignore writes (see FParam 'index')."""

    def __init__(self, cubase: "FakeCubase") -> None:
        self.cubase = cubase
        self.nodes: dict[int, dict] = {199: {"uname": "VST Mixer", "tname": "VST Mixer", "title": "VST Mixer", "children": []}}
        self.instances: dict[int, dict] = {}     # insert slot id -> {uid, name, id, params, edited}
        self.slot_kind: dict[int, str] = {}
        self.pmap: dict[int, list[FParam]] = {}  # mixer objects with parameters (channels, filters, strips, sends)
        self.output: dict[int, int | None] = {}  # channel -> destination channel (None = Stereo Out)
        self.send_dest: dict[int, int | None] = {}
        self.next_obj = 5000
        for i, name in enumerate(cubase.tracks):
            kind = "MidiChannel" if name == "Drums" else "AudioChannel"
            self._channel(500 + i * 100, kind, name)
        self._channel(9000, "OutputChannel", "Stereo Out")  # tracks added later take 500 + i * 100

    def _node(self, obj: int, uname: str, tname: str, title: str, parent: int, params: list[FParam] | None = None) -> None:
        self.nodes[obj] = {"uname": uname, "tname": tname, "title": title, "children": []}
        self.nodes[parent]["children"].append(obj)
        if params is not None:
            self.pmap[obj] = params

    def _title(self, obj: int | None) -> str:
        return "无总线" if obj is None else self.nodes[obj]["title"]

    def _rename(self, cid: int, name: str) -> None:
        self.nodes[cid]["title"] = name
        i = (cid - 500) // 100
        cb = self.cubase
        if cid != 9000 and 0 <= i < len(cb.tracks):
            cb.tracks[i] = name
            cb.emit({"t": "title", "g": "ch", "i": i, "name": name})
            if cb.selected == i:
                cb.emit({"t": "title", "g": "sel", "i": 0, "name": name})

    def _channel(self, cid: int, kind: str, title: str) -> None:
        self._node(cid, kind, kind, title, 199, [
            FParam(1024, "名称", "text", 1.0, show=lambda: self.nodes[cid]["title"], rename=lambda n: self._rename(cid, n)),
            FParam(4102, "输出", "index", 49.0, show=lambda: self._title(self.output.get(cid)) if self.output.get(cid) else "Stereo Out"),
            FParam(4000, "选定", "flag", 0.0),
        ])
        self.nodes[cid + 1] = {"uname": "inserts" if kind == "MidiChannel" else "Inserts", "tname": "Inserts", "title": "Inserts",
                               "children": list(range(cid + 2, cid + 18))}
        self.nodes[cid]["children"].append(cid + 1)
        for n in range(16):
            sid = cid + 2 + n
            self.nodes[sid] = {"uname": "Slot" if n == 0 else f"Slot {n + 1}", "tname": "Slot", "title": str(n + 1), "children": []}
            self.slot_kind[sid] = kind
        if kind == "MidiChannel":
            return
        self._node(cid + 20, "InputFilter", "InputFilter", "InputFilter", cid, [
            FParam(4201, "PreGain", "db", 0.5), FParam(4202, "Phase", "onoff", 0.0),
            FParam(4203, "LC-On", "onoff", 0.0), FParam(4204, "LC-Freq", "hz", 0.0), FParam(4210, "LC-Slope", "choice", 0.25, SLOPE_OPTIONS),
            FParam(4205, "HC-On", "onoff", 0.0), FParam(4206, "HC-Freq", "hz", 1.0), FParam(4211, "HC-Slope", "choice", 0.25, SLOPE_OPTIONS),
        ])
        # the strip section's bypass / activate (active here; a fresh Cubase channel starts inactive)
        self._node(cid + 21, "Strips", "Strips", "Strips", cid, [FParam(4096, "旁通", "flag", 0.0), FParam(4097, "激活", "flag", 1.0)])
        modules = {3: ("EQ", "EQ")}
        if title == "钢琴 Piano":
            modules[2] = ("Compressor", "Standard Compressor")
        for n in range(6):
            sid = cid + 22 + n
            loaded = modules.get(n + 1)
            self._node(sid, "Slot" if n == 0 else f"Slot {n + 1}", "Slot", str(n + 1), cid + 21, [
                FParam(4098, "开", "flag", 1.0 if loaded else -1.0), FParam(4102, "旁通", "flag", 0.0 if loaded else -1.0),
                FParam(4125, "效果类型", "type", 0.0, [loaded[1] if loaded else "未加载"]),
            ])
            if loaded and loaded[0] == "EQ":
                params = [FParam(4204, "Bypass", "onoff", 0.0)]
                for b, (freq, opts) in enumerate(zip((100, 800, 2000, 12000), EQ_TYPES)):
                    params += [FParam(4224 + b, f"EQ {b + 1} On", "onoff", 0.0),
                               FParam(4228 + b, f"EQ {b + 1} Type", "choice", 0.5 if len(opts) == 3 else 0.75, opts),
                               FParam(4232 + b, f"EQ {b + 1} Gain", "db", 0.5),
                               FParam(4236 + b, f"EQ {b + 1} Freq", "hz", math.log(freq / 20, 1000)),
                               FParam(4240 + b, f"EQ {b + 1} Q", "q", 0.9 / 11.9)]
                self._node(cid + 30, "297BA567D83144E1AE921DEF07B41156-1", "EQ", "EQ", sid, params)
            elif loaded:
                self._node(cid + 31, "C0MP-1", loaded[0], loaded[1], sid,
                           [FParam(1, "Threshold", "db", 0.5), FParam(2, "Ratio", "q", 0.1), FParam(3, "Auto Make-Up", "onoff", 0.0)])
        self._node(cid + 40, "Sends", "Sends", "Sends", cid, [])
        for n in range(8):
            sid = cid + 41 + n
            self.send_dest[sid] = None
            self._node(sid, "Slot" if n == 0 else f"Slot {n + 1}", "Slot", str(n + 1), cid + 40, [
                FParam(4096, "开", "flag", 0.0), FParam(4097, "电平", "level", 60 / 66, units="dB"), FParam(4098, "前置", "flag", 0.0),
                FParam(4099, "输出", "index", 0.0, show=lambda sid=sid: self._title(self.send_dest[sid])),
            ])

    def select_channel(self, cid: int, on: bool) -> None:
        """Like Cubase 15: selecting a channel through its object deselects every other one."""
        for obj in self.nodes[199]["children"]:
            for p in self.pmap.get(obj, []):
                if p.tag == 4000:
                    p.p = 1.0 if (obj == cid and on) else 0.0
        if on and cid != 9000:
            cb = self.cubase
            i = (cid - 500) // 100
            if cb.selected != i:
                cb.v[("ch", cb.selected, "sel")] = 0
                cb.v[("ch", i, "sel")] = 1
            cb.selected = i

    def route_send(self, cid: int, dest: int) -> None:
        """What 'Add Track To Selected: FX Channel' does to the selected channel: its first free send feeds dest."""
        sid = next(s for s in range(cid + 41, cid + 49) if self.send_dest[s] is None)
        self.send_dest[sid] = dest
        params = {p.tag: p for p in self.pmap[sid]}
        params[4099].p, params[4096].p, params[4097].p = 10.0, 1.0, 60 / 66

    def rid(self, ref: str) -> int:
        g, i = ref.split(":")
        return 9000 if g == "out" else 500 + int(i) * 100

    def _children(self, obj: int) -> list[int]:
        if obj in self.slot_kind:
            inst = self.instances.get(obj)
            return [inst["id"]] if inst else []
        kids = self.nodes[obj]["children"] if obj in self.nodes else []
        if obj == 199 and getattr(self, "dup_last_child", False) and kids:
            return kids + kids[-1:]  # Cubase after a MIDI import: the newest channel listed twice
        return kids

    def _row(self, obj: int, parent: int, depth: int) -> dict:
        inst = next((v for v in self.instances.values() if v["id"] == obj), None)
        if inst:
            return {"id": obj, "parent": parent, "depth": depth, "uname": f"{inst['uid']}-0", "tname": "", "title": inst["name"],
                    "nchild": 0, "npar": len(inst["params"])}
        node = self.nodes[obj]
        npar = 8 if obj in self.slot_kind else len(self.pmap.get(obj, []))
        return {"id": obj, "parent": parent, "depth": depth, "uname": node["uname"], "tname": node["tname"], "title": node["title"],
                "nchild": len(self._children(obj)), "npar": npar}

    def _params(self, obj: int) -> list[FParam]:
        if obj in self.pmap:
            return self.pmap[obj]
        if obj in self.slot_kind:
            inst = self.instances.get(obj)
            slot = self.nodes[obj]
            slot.setdefault("flags", {4098: 1.0, 4102: 0.0})
            name = inst["name"] if inst else "无效果"
            return [FParam(4098, "开", "flag", slot["flags"][4098]), FParam(4101, "编辑", "flag", 0.0),
                    FParam(4102, "旁通", "flag", slot["flags"][4102]), FParam(4125, "效果类型", "type", 0.0, [name])]
        inst = next(v for v in self.instances.values() if v["id"] == obj)
        return inst["params"]

    def _param(self, obj: int, tag: int) -> FParam:
        return next(p for p in self._params(obj) if p.tag == tag)

    def _display(self, p: FParam) -> str:
        if p.kind == "flag" and p.p < 0:
            return ""
        return p.display()[0]

    def tree(self, obj: int, depth: int) -> list[dict]:
        out, queue = [self._row(obj, -1, 0)], [(obj, 0)]
        while queue:
            cur, d = queue.pop(0)
            if d >= depth:
                continue
            for child in self._children(cur):
                out.append(self._row(child, cur, d + 1))
                queue.append((child, d + 1))
        return out

    def params(self, obj: int) -> list[dict]:
        return [{"index": n, "tag": p.tag, "title": p.title, "p": p.p, "d": self._display(p), "u": p.units,
                 "type": "continuous" if p.kind in ("gain", "pct", "hz", "db", "q", "level") else "discrete", "auto": True}
                for n, p in enumerate(self._params(obj))]

    def catalog(self, slot: int) -> list[dict]:
        return [dict(e, coll=0, collName="Default") for e in (MIDI_CATALOG if self.slot_kind[slot] == "MidiChannel" else CATALOG)]

    def pack(self, objs: list[int], titles: bool) -> list[dict]:
        """'dapack': [tag, value, display(, title)] per parameter, one row per object."""
        out = []
        for o in objs:
            try:
                params = self._params(o)
            except StopIteration:
                params = []
            items = [[p.tag, p.p, self._display(p)] + ([p.title] if titles else []) for p in params]
            out.append({"o": o, "v": items, "n": len(items)})
        return out

    def scan(self, obj: int, tag: int) -> list[dict]:
        p = self._param(obj, tag)
        original, out, last = p.p, [], None
        for n in range(129):
            p.set_process(n / 128)
            text = self._display(p)
            if text != last:
                out.append({"p": n / 128, "d": text})
                last = text
        if p.kind != "index":
            p.p = original  # like Cubase, a routing scan leaves the channel on 'no bus'
        return out

    def _edited(self, obj: int) -> None:
        for inst in self.instances.values():
            if inst["id"] == obj:
                inst["edited"] = True

    def call(self, fn: str, a: list):
        if fn == "getParameterTagByIndex":
            return self._params(a[0])[a[1]].tag
        if fn == "getParameterProcessValue":
            return self._param(a[0], a[1]).p
        if fn == "getParameterDisplayValue":
            return self._display(self._param(a[0], a[1]))
        if fn == "getParameterDisplayUnits":
            return self._param(a[0], a[1]).units
        if fn == "getParameterTitle":
            return self._param(a[0], a[1]).title
        if fn == "getNumberOfChildObjects":
            return len(self._children(a[0]))
        if fn == "getBaseObjectID":
            return 199
        if fn == "setParameterProcessValue":
            obj, tag, v = a
            if tag == 4000 and obj in self.nodes[199]["children"]:  # a mixer channel
                self.select_channel(obj, float(v) >= 0.5)
                return None
            if obj in self.slot_kind:
                self.nodes[obj].setdefault("flags", {4098: 1.0, 4102: 0.0})[tag] = float(v)
            else:
                self._param(obj, tag).set_process(float(v))
                self._edited(obj)
            return None
        if fn == "setParameterDisplayValue":
            if self._param(a[0], a[1]).set_text(str(a[2])):
                self._edited(a[0])
            return None
        if fn == "convertParameterPlainToProcessValue":
            return self._param(a[0], a[1]).convert(float(a[2]))
        if fn == "convertParameterProcessValueToPlain":
            kind, v = self._param(a[0], a[1]).kind, float(a[2])
            return {"level": lambda: -60 + 66 * v, "hz": lambda: FParam._hz(v), "db": lambda: -24 + 48 * v,
                    "gain": lambda: -24 + 48 * v, "q": lambda: 0.1 + 11.9 * v}.get(kind, lambda: v)()
        if fn == "pm.trySetSlotPlugin":
            slot, uid, _dont_ask = a
            if slot not in self.slot_kind:
                return False  # strip slots take no plug-ins
            entry = next((e for e in self.catalog(slot) if e["uid"] == uid), None)
            if entry is None:
                return False
            self.next_obj += 1
            self.instances[slot] = {"uid": uid, "name": entry["name"], "id": self.next_obj, "params": plugin_params(uid), "edited": False}
            return True
        if fn == "pm.resetSlotPlugin":
            inst = self.instances.get(a[0])
            if inst and inst["edited"]:
                raise RuntimeError("would open the Discard/Keep dialog")
            self.instances.pop(a[0], None)
            return None
        raise RuntimeError(f"fake has no {fn}")

    def handle(self, req: dict) -> bool:
        op, rid = req["op"], req["id"]
        emit = self.cubase.emit
        try:
            if op == "rid":
                emit({"t": "ack", "id": rid, "ok": True, "rid": self.rid(req["ref"])})
            elif op == "da":
                emit({"t": "ack", "id": rid, "ok": True, "r": self.call(req["fn"], req.get("a") or [])})
            elif op in ("datree", "dapar", "daplug", "dascan", "dapack"):
                rows = {"datree": lambda: self.tree(req.get("obj", 199), req.get("depth", 1)),
                        "dapar": lambda: self.params(req["obj"]),
                        "daplug": lambda: self.catalog(req["slot"]),
                        "dascan": lambda: self.scan(req["obj"], req["tag"]),
                        "dapack": lambda: self.pack(req["objs"], bool(req.get("t")))}[op]()
                emit({"t": "ack", "id": rid, "ok": True, "n": len(rows)})
                if req.get("pk"):  # script 1.4+: several rows per message
                    for i in range(0, len(rows), 5):
                        emit({"t": "rows", "id": rid, "r": rows[i:i + 5]})
                else:
                    for r in rows:
                        emit({"t": "row", "id": rid, "r": r})
                emit({"t": "rows_end", "id": rid, "n": len(rows)})
            else:
                return False
        except RuntimeError as e:
            emit({"t": "ack", "id": rid, "ok": False, "err": str(e)})
        return True

class FakeAutomation:
    """Cubase 15's automation behind FakeCubase(da=True), as tried live: values moved through the script's bindings
    ('put', 'set') record while playing with the channel's write flag (4013) on, direct-access writes never do;
    a pass replaces the points it spans (Touch). Stopped, a locate makes the lanes of channels with read (4014)
    on follow their points. Stop returns the cursor to where playback started. 240 BPM: a bar a second."""

    BPM = 240.0

    def __init__(self, fake: "FakeCubase") -> None:
        from cubase_ai_bridge.arrangement import TempoMap

        self.fake, self.da = fake, fake.direct
        self.tm = TempoMap([(0, self.BPM)])
        self.points: dict[tuple[int, int], list[tuple[float, float]]] = {}
        self.take: dict[tuple[int, int], list[tuple[float, float]]] = {}
        self.records = True          # False: like Trim mode, nothing lands where verify looks
        self.since: float | None = None
        self.play_from = 0
        self.pos = 0
        self.puts = 0
        for cid in [500 + 100 * i for i in range(len(fake.tracks))] + [9000]:
            self.da.pmap[cid] += [FParam(1025, "音量", "level", 60 / 66, units="dB"), FParam(1027, "静音", "onoff", 0.0),
                                  FParam(4013, "写入自动化", "onoff", 0.0), FParam(4014, "读取自动化", "onoff", 0.0)]
        self._orig = fake.handle
        fake.handle = self.handle

    def now(self) -> float:
        if self.since is None:
            return self.pos
        return self.play_from + (time.monotonic() - self.since) * self.BPM / 60 * 480

    def link(self, g: str, i: int, k: str) -> tuple[int, int, int] | None:
        """(channel, object, tag) a binding moves."""
        sel = 500 + 100 * self.fake.selected
        if g == "ch":
            cid = 500 + 100 * i
            return {"vol": (cid, cid, 1025), "mute": (cid, cid, 1027)}.get(k)
        if g == "pf":
            return {"lc_f": (sel, sel + 20, 4204), "hc_f": (sel, sel + 20, 4206)}.get(k)
        if g == "sn" and k == "lvl":
            return sel, sel + 41 + i, 4097
        if g == "eq":
            return {"g": (sel, sel + 30, 4232 + i), "f": (sel, sel + 30, 4236 + i), "q": (sel, sel + 30, 4240 + i)}.get(k)
        return None

    def flag(self, cid: int, tag: int) -> bool:
        return self.da._param(cid, tag).p >= 0.5

    def chase(self) -> None:
        for (obj, tag), pts in self.points.items():
            cid = 9000 if obj == 9000 else 500 + 100 * ((obj - 500) // 100)
            if not pts or not self.flag(cid, 4014):
                continue
            t = self.pos
            v = pts[0][1] if t <= pts[0][0] else pts[-1][1]
            for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
                if t0 <= t <= t1:
                    v = v0 if t1 == t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)
                    break
            self.da._param(obj, tag).p = v

    def finish(self) -> None:
        for key, take in self.take.items():
            a, b = take[0][0], take[-1][0]
            self.points[key] = sorted([q for q in self.points.get(key, []) if not a <= q[0] <= b] + take)
        self.take = {}

    def handle(self, req: dict) -> None:
        op, rid, fk = req["op"], req["id"], self.fake
        if op == "hello":
            fk.emit({"t": "ack", "id": rid, "ok": True, "ver": "1.5.0", "nch": NCH, "nout": NOUT, "npar": NPAR,
                     "cmd_hash": command_table.table()["hash"], "ncmd": command_table.table()["count"],
                     "mapping": True, "da": True})
        elif op == "snap":
            fk.emit({"t": "ack", "id": rid, "ok": True, "tr": {"tempo": self.BPM, "pos": self.tm.position(round(self.now())),
                                                              "posFmt": "Bars+Beats", "cycL": "1. 1. 1.  0", "cycR": "5. 1. 1.  0"}})
        elif op == "time" and req["which"] == "pos":
            self.pos = self.tm.parse_position(req["s"])
            if self.since is None:
                self.chase()
            fk.emit({"t": "ack", "id": rid, "ok": True})
        elif op in ("put", "set") and self.link(req["g"], req["i"], req["k"]):
            cid, obj, tag = self.link(req["g"], req["i"], req["k"])
            v = min(1.0, max(0.0, float(req["v"])))
            self.da._param(obj, tag).p = v
            self.puts += op == "put"
            if self.since is not None and self.flag(cid, 4013) and self.records:
                self.take.setdefault((obj, tag), []).append((self.now(), v))
            if op == "set":
                fk.emit({"t": "ack", "id": rid, "ok": True})
        elif op == "loud":
            fk.emit({"t": "ack", "id": rid, "ok": True})
        else:
            if op == "set" and req["g"] == "tr" and float(req["v"]) >= 0.5:
                if req["k"] == "play" and self.since is None:
                    self.play_from, self.since = self.pos, time.monotonic()
                elif req["k"] == "stop" and self.since is not None:
                    self.since, self.pos = None, self.play_from
                    self.finish()
                    self.chase()
            self._orig(req)


class ViewerStubOps:
    """Just what AutomationOps._viewer touches: an insert viewer whose pages show remote-control slots, some of
    them a direct-access parameter (pages: [[tag or None per slot]]), and direct access to those parameters."""

    def __init__(self, pages: list[list[int | None]], plugin: str = "StudioEQ") -> None:
        from types import SimpleNamespace

        self.pages, self.page, self.npar = pages, 0, len(pages[0])
        self.values = {t: 0.25 for page in pages for t in page if t is not None}
        self.plugin = plugin
        stub = self

        class St:
            seq = 0

            @staticmethod
            def value(g, i, k):
                tag = stub.pages[stub.page][i] if i < len(stub.pages[stub.page]) else None
                return SimpleNamespace(p=stub.values.get(tag, 0.5), vt=f"slot {i}")

        class C:
            @staticmethod
            def request(op, **kw):
                if kw.get("a") == "isp_reset":
                    stub.page = 0
                elif kw.get("a") == "isp_next":
                    stub.page = min(len(stub.pages) - 1, stub.page + 1)
                return {"ok": True}

            @staticmethod
            def settle(groups, since, first_ms=200):
                return True

        class D:
            @staticmethod
            def call(fn, obj, tag, *rest):
                if fn == "setParameterProcessValue":
                    stub.values[tag] = rest[0]
                    return None
                return stub.values.get(tag, 0.5)

        self.st, self.c, self.direct = St, C, D

    def _goto_slot(self, g, slot0):
        pass

    def _plug(self, g):
        return {"name": self.plugin}


# ------------------------------------------------------------ fake desktop --

class FakeDialog:
    def __init__(self, hwnd: int, title: str, buttons: dict[str, int] | None = None, standard: bool = False) -> None:
        self.hwnd, self.title, self.buttons, self.standard, self.edits = hwnd, title, buttons or {}, standard, []

    def describe(self) -> dict:
        return {"hwnd": self.hwnd, "title": self.title, "standard": self.standard, "buttons": list(self.buttons)}


class FakeDesk:
    """Window side of Cubase: Add Track dialog, in-place rename editor, project windows."""

    PROJECT_WINDOW_WORDS = ("工程 - ",)
    SELECT_FOLDER = ("选择文件夹",)
    SAMPLE_RATE_ADJUST = ("调整工程设置",)
    SAMPLE_RATE_KEEP = ("允许不同采样率",)
    ADD_KINDS = {"AddTrack/Audio": "Audio", "AddTrack/FX Channel": "FX", "AddTrack/Instrument": "Instrument",
                 # '>': routed from the selected channel (a send into the FX channel, the output into the group)
                 "Mixer/Add Track To Selected: FX Channel": "FX>", "Mixer/Add Track To Selected: Group Channel": "Group>"}
    MIXER_TYPES = {"FX": "FxChannel", "Group": "GroupChannel"}

    def __init__(self, cubase: FakeCubase) -> None:
        self.cubase = cubase
        self.projects = ["AIBridge_Test"]
        self.dialog: FakeDialog | None = None
        self.edit_text: str | None = None
        self.counter = 0
        cubase.on_command = self.command

    # cubase side -------------------------------------------------------
    def _set_tracks(self, tracks: list[str], selected: int) -> None:
        cb = self.cubase
        old = list(cb.tracks)
        cb.tracks = tracks
        for i in range(max(len(old), len(tracks))):
            name = tracks[i] if i < len(tracks) else ""
            for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel"):
                cb.v.setdefault(("ch", i, k), 0.7 if k == "vol" else 0.0)
            if i >= len(old) or old[i] != name:
                cb.emit({"t": "title", "g": "ch", "i": i, "name": name})
        if tracks:
            cb.set_value("ch", selected, "sel", 1.0)

    def command(self, name: str) -> None:
        cb = self.cubase
        if name in self.ADD_KINDS:
            self.dialog = FakeDialog(4242, "添加轨道")
            self._pending_kind = self.ADD_KINDS[name]
        elif name == "Edit/Rename First Selected Track":
            self.edit_text = cb.tracks[cb.selected]
        elif name == "Project/Remove Selected Tracks":
            if cb.direct is not None and cb.selected == len(cb.tracks) - 1:  # like Cubase: the channel object goes too
                cid = 500 + cb.selected * 100
                if cid in cb.direct.nodes[199]["children"]:
                    cb.direct.nodes[199]["children"].remove(cid)
            tracks = [t for n, t in enumerate(cb.tracks) if n != cb.selected]
            self._set_tracks(tracks, 0)
        elif name == "Project/Duplicate Tracks":
            tracks = list(cb.tracks)
            tracks.insert(cb.selected + 1, cb.tracks[cb.selected] + " 2")
            self._set_tracks(tracks, cb.selected + 1)

    # desktop API used by ProjectOps --------------------------------------
    def project_windows(self) -> list[str]:
        return list(self.projects)

    def top_windows(self) -> list:
        return [(1000 + n, f"Cubase Pro 工程 - {p}", "Steinberg") for n, p in enumerate(self.projects)]

    def dialogs(self) -> list:
        return [self.dialog] if self.dialog else []

    def find_button(self, d, *captions):
        return next((d.buttons[c] for c in captions if c in d.buttons), None)

    def click(self, hwnd) -> None:
        self.dialog = None

    def press(self, hwnd: int, vk: int) -> None:
        if self.dialog and hwnd == self.dialog.hwnd and vk == 0x0D:
            self.dialog = None
            self.counter += 1
            cb = self.cubase
            base = self._pending_kind.rstrip(">")
            source = 500 + cb.selected * 100
            tracks = list(cb.tracks) + [f"{base} {self.counter:02d}"]
            if cb.direct is not None:
                cid = 500 + (len(tracks) - 1) * 100
                cb.direct._channel(cid, self.MIXER_TYPES.get(base, "AudioChannel"), tracks[-1])
                if base == "FX":
                    # Like Cubase: the Add FX Track dialog loads the effect it preselects into slot 1.
                    cb.direct.next_obj += 1
                    cb.direct.instances[cid + 2] = {"uid": "F" * 32, "name": "REVerence", "id": cb.direct.next_obj,
                                                    "params": [], "edited": False}
                if self._pending_kind == "FX>":
                    cb.direct.route_send(source, cid)
                elif self._pending_kind == "Group>":
                    cb.direct.output[source] = cid
            self._set_tracks(tracks, len(tracks) - 1)
        elif hwnd == 77 and vk == 0x0D and self.edit_text is not None:
            cb = self.cubase
            tracks = list(cb.tracks)
            tracks[cb.selected] = self.edit_text
            node = cb.direct.nodes.get(500 + cb.selected * 100) if cb.direct is not None else None
            if node is not None:  # like Cubase: the mixer object carries the new name too
                node["title"] = self.edit_text
            self.edit_text = None
            self._set_tracks(tracks, cb.selected)
            cb.emit({"t": "title", "g": "sel", "i": 0, "name": tracks[cb.selected]})

    def in_place_edit(self, project_hwnd=None):
        return 77 if self.edit_text is not None else None

    def set_text(self, hwnd: int, text: str) -> str:
        self.edit_text = text
        return text

    def wait_for(self, predicate, timeout, poll=0.05):
        deadline = time.monotonic() + timeout
        while True:
            value = predicate()
            if value or time.monotonic() > deadline:
                return value
            time.sleep(poll)

    def close_window(self, hwnd: int) -> None:
        n = hwnd - 1000  # project windows, see top_windows (no unsaved changes in this fake)
        if 0 <= n < len(self.projects):
            self.projects.pop(n)

    def launch_with(self, path: str) -> None:
        self.projects.append(Path(path).stem)

    def file_released(self, path) -> bool:
        return True


def _pos_key(pos: str) -> float:
    bar, beat, six, tick = (float(x) for x in pos.replace(" ", "").split("."))
    return bar + (beat - 1) / 4 + (six - 1) / 16 + tick / 7680


class FakeMediaDesk(FakeDesk):
    """Adds Cubase's import pickers, the 'already in the pool' and 'create a new project?' questions, the
    Export Audio Mixdown window (file name Edit until Enter) with its overwrite question, and the events
    that Transport/Locate Next Event steps through on the selected track."""

    PICKER, PICKER_EDIT, EXPORT, EXPORT_EDIT = 5200, 5203, 5300, 5301

    def __init__(self, cubase: FakeCubase, project_dir: Path) -> None:
        super().__init__(cubase)
        self.project_dir = project_dir
        self.extra: list[FakeDialog] = []
        self.picker_kind: str | None = None
        self.picked = ""
        self.pool: set[str] = set()
        self.events: dict[int, list[int]] = {}           # track index -> start bars (each event lasts 1 bar + 0.3 beat)
        self.export_open = self.export_hidden = False
        self.export_edit = False
        self.export_name = "AIBridge_Test"

    def command(self, name: str) -> None:
        cb = self.cubase
        if name == "File/Import Audio File":
            self._open_picker("audio")
        elif name == "File/Import MIDI File":
            self.extra.append(FakeDialog(5100, "Cubase Pro", {"创建": 5101, "否": 5102, "取消": 5103}))
        elif name == "File/Export Audio Mixdown":
            self.export_open, self.export_hidden, self.export_edit = True, False, True
        elif name == "Audio Export/Perform Audio Export" and self.export_open:
            target = self.project_dir / "Mixdown" / f"{self.export_name}.wav"
            if target.exists():
                self.export_hidden = True
                self.extra.append(FakeDialog(5500, "Cubase Pro", {"创建唯一文件名称": 5501, "覆盖": 5502, "取消": 5503}))
            else:
                self._write_mix(target)
        elif name == "Transport/Locate Next Event":
            now = _pos_key(cb.times["pos"])
            marks = sorted({p for b in self.events.get(cb.selected, []) for p in (f"{b}. 1. 1.  0", f"{b + 1}. 1. 2.104")},
                           key=_pos_key)
            cb.times["pos"] = next((p for p in marks if _pos_key(p) > now + 1e-9), cb.times["pos"])
        else:
            super().command(name)

    def _open_picker(self, kind: str) -> None:
        self.picker_kind = kind
        self.extra.append(FakeDialog(self.PICKER, "导入音频" if kind == "audio" else "Import MIDI File",
                                     {"打开(O)": 5201, "取消": 5202}, standard=True))

    def _drop(self, hwnd: int) -> None:
        self.extra = [d for d in self.extra if d.hwnd != hwnd]

    def _place_audio(self) -> None:
        self.progress = 3  # the copy progress window ('正在复制文件...', Abort only) shows for a few polls
        cb = self.cubase
        self.events.setdefault(cb.selected, []).append(int(_pos_key(cb.times["pos"])))
        self.pool.add(self.picked)

    def _import_midi(self) -> None:
        cb = self.cubase
        stem = Path(self.picked).stem
        i = len(cb.tracks)
        cb.direct._channel(500 + i * 100, "MidiChannel", stem)
        cb.tracks.append(stem)  # like Cubase: no title event for a channel created by a MIDI import
        cb.untitled.add(i)
        for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel"):
            cb.v.setdefault(("ch", i, k), 0.7 if k == "vol" else 0.0)

    def _write_mix(self, target: Path) -> None:
        import wave

        target.parent.mkdir(parents=True, exist_ok=True)
        amp = 10 ** (-23 / 20) * 32767
        frames = b"".join(struct.pack("<hh", s, s) for s in (int(amp * math.sin(2 * math.pi * 1000 * n / 48000)) for n in range(48000)))
        with wave.open(str(target), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(frames)
        self.export_open = self.export_hidden = False

    # desktop API ---------------------------------------------------------
    def top_windows(self) -> list:
        wins = super().top_windows()
        if self.export_open and not self.export_hidden:
            wins.append((self.EXPORT, "导出音频缩混", "Steinberg"))
        return wins

    def dialogs(self) -> list:
        out = super().dialogs() + list(self.extra)
        if getattr(self, "progress", 0) > 0:
            self.progress -= 1
            out.append(FakeDialog(5460, "正在复制文件...", {"中断": 5461}))
        if self.export_open and not self.export_hidden:
            out.append(FakeDialog(self.EXPORT, "导出音频缩混"))
        return out

    def child_edit(self, hwnd: int, ctrl_id: int | None = None):
        if hwnd == self.PICKER and any(d.hwnd == self.PICKER for d in self.extra) and ctrl_id in (None, 1148):
            return self.PICKER_EDIT
        if hwnd == self.EXPORT and self.export_open and self.export_edit:
            return self.EXPORT_EDIT
        return None

    def set_text(self, hwnd: int, text: str) -> str:
        if hwnd == self.PICKER_EDIT:
            self.picked = text
        elif hwnd == self.EXPORT_EDIT:
            self._typed_name = text
        else:
            return super().set_text(hwnd, text)
        return text

    def press(self, hwnd: int, vk: int) -> None:
        if hwnd == self.PICKER_EDIT and vk == 0x0D:
            self._drop(self.PICKER)
            if self.picker_kind == "midi":
                self._import_midi()
            elif self.picked in self.pool:
                self.extra.append(FakeDialog(5400, "Cubase Pro", {"新建": 5400, "重新使用": 5401, "取消": 5402}))
            else:
                self._place_audio()
        elif hwnd == self.EXPORT_EDIT and vk == 0x0D:
            self.export_name, self.export_edit = self._typed_name, False  # the Edit goes away once committed
        else:
            super().press(hwnd, vk)

    def post_click(self, hwnd: int) -> None:
        if hwnd == 5102:  # 'create a new project?' -> no
            self._drop(5100)
            self._open_picker("midi")
        elif hwnd == 5401:  # reuse the clip in the pool
            self._drop(5400)
            self._place_audio()
        elif hwnd in (5501, 5502):
            self._drop(5500)
            folder = self.project_dir / "Mixdown"
            target = folder / f"{self.export_name}.wav"
            n = 1
            while hwnd == 5501 and target.exists():
                target, n = folder / f"{self.export_name}-{n:02d}.wav", n + 1
            self._write_mix(target)
        else:
            raise AssertionError(f"unexpected click on {hwnd}")


class FakeArrangementDesk(FakeMediaDesk):
    """Adds the save pickers of Export/DAWproject and File/Export MIDI File (+ its 'Export Options' window, whose
    OK writes the file) and the marker commands of the transport (Locate Next Marker wraps around)."""

    SAVE, SAVE_BTN, SAVE_EDIT, OPTIONS, OPTIONS_OK = 5600, 5601, 5603, 5700, 5701

    def __init__(self, cubase: FakeCubase, project_dir: Path, dawproject: bytes, midi: bytes,
                 markers: list[str], cycles: list[tuple[str, str]], end: str) -> None:
        super().__init__(cubase, project_dir)
        self.dawproject, self.midi = dawproject, midi
        self.markers, self.cycles, self.end = markers, cycles, end
        self.save_kind: str | None = None
        self.save_path = ""

    def command(self, name: str) -> None:
        t = self.cubase.times
        if name == "File/Export MIDI File" and self.midi is None:  # nothing to export: a message, no picker
            self.extra.append(FakeDialog(5800, "Cubase Pro", {"OK": 5801}))
        elif name in ("Export/DAWproject", "File/Export MIDI File"):
            self.save_kind = "dawproject" if name.startswith("Export/") else "midi"
            title = "Save DAWproject File" if self.save_kind == "dawproject" else "导出 MIDI 文件"
            self.extra.append(FakeDialog(self.SAVE, title, {"保存(S)": self.SAVE_BTN, "取消": 5602}, standard=True))
        elif name == "Transport/Return to Zero":
            t["pos"] = "1. 1. 1.  0"
        elif name == "Transport/Goto End":
            t["pos"] = self.end
        elif name == "Transport/Locate Next Marker":
            spots = sorted({*self.markers, *(p for c in self.cycles for p in c)}, key=_pos_key)
            if spots:
                t["pos"] = next((p for p in spots if _pos_key(p) > _pos_key(t["pos"]) + 1e-9), spots[0])
        elif name.startswith("Transport/To Marker "):  # no position marker n: Cubase goes to cycle marker n's start
            n = int(name.rsplit(" ", 1)[1])
            if n <= len(self.markers):
                t["pos"] = self.markers[n - 1]
            elif n <= len(self.cycles):
                t["pos"] = self.cycles[n - 1][0]
        elif name.startswith("Transport/Recall Cycle Marker "):
            n = int(name.rsplit(" ", 1)[1])
            if n <= len(self.cycles):
                t["cycL"], t["cycR"] = self.cycles[n - 1]
        elif name == "Transport/Set Left Locator":
            t["cycL"] = t["pos"]
        elif name == "Transport/Set Right Locator":
            t["cycR"] = t["pos"]
        else:
            super().command(name)

    def child_edit(self, hwnd: int, ctrl_id: int | None = None):
        if hwnd == self.SAVE and any(d.hwnd == self.SAVE for d in self.extra) and ctrl_id in (None, 1001):
            return self.SAVE_EDIT
        return super().child_edit(hwnd, ctrl_id)

    def set_text(self, hwnd: int, text: str) -> str:
        if hwnd == self.SAVE_EDIT:
            self.save_path = text
            return text
        return super().set_text(hwnd, text)

    def post_click(self, hwnd: int) -> None:
        if hwnd == self.SAVE_BTN:
            self._drop(self.SAVE)
            if self.save_kind == "dawproject":
                Path(self.save_path).write_bytes(self.dawproject)
            else:
                self.extra.append(FakeDialog(self.OPTIONS, "导出选项", {"OK": self.OPTIONS_OK, "取消": 5702}))
        elif hwnd == 5801:
            self._drop(5800)
        elif hwnd == self.OPTIONS_OK:
            self._drop(self.OPTIONS)
            Path(self.save_path).write_bytes(self.midi)
        else:
            super().post_click(hwnd)


class FakeComposeDesk(FakeArrangementDesk):
    """What cubase_write_midi / cubase_edit_midi meet, with parts: an imported MIDI file becomes one new MIDI track
    per file track, holding one part (first note .. last note end, controllers included); Edit/Select None, Select
    All on Tracks, Select Events under Cursor (parts of the selected track at the cursor), Delete and Move to Selected
    Track work on parts; Locate Next Event steps through the part edges of the selected track; removing a track that
    still holds parts asks; the MIDI export writes every track's notes and controllers (none at all: Cubase's
    message instead of the picker)."""

    MIXER_TYPES = {**FakeArrangementDesk.MIXER_TYPES, "Instrument": "Synth"}

    def __init__(self, cubase: FakeCubase, project_dir: Path) -> None:
        from cubase_ai_bridge.arrangement import TempoMap

        xml = """<Project version="1.0"><Application name="Cubase" version="15.0.30" />
          <Transport><Tempo unit="bpm" value="120" /><TimeSignature numerator="4" denominator="4" /></Transport>
          <Structure><Track contentType="audio" id="t1" name="Bass" /><Track contentType="audio" id="t2" name="钢琴 Piano" /></Structure>
          <Arrangement><Lanes timeUnit="seconds" /></Arrangement></Project>"""
        super().__init__(cubase, project_dir, arrangement_zip(xml), b"", markers=[], cycles=[], end="1. 1. 1.  0")
        self.parts: dict[str, list[dict]] = {}
        self.chosen: list[tuple[str, dict]] = []
        self.tm = TempoMap([(0, 120)])

    def notes(self, track: str) -> list[tuple[int, int, int, int]]:
        return sorted(n for part in self.parts.get(track, []) for n in part["notes"])

    def _track(self) -> str:
        return self.cubase.tracks[self.cubase.selected]

    def _import_midi(self) -> None:
        import mido

        cb = self.cubase
        for tr in mido.MidiFile(self.picked).tracks[1:]:
            name = next(m.name for m in tr if m.type == "track_name")
            i = len(cb.tracks)
            cb.direct._channel(500 + i * 100, "MidiChannel", name)
            cb.tracks.append(name)  # like Cubase: no title event for a channel created by a MIDI import
            cb.untitled.add(i)
            for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel"):
                cb.v.setdefault(("ch", i, k), 0.7 if k == "vol" else 0.0)
            notes, events, now, open_ = [], [], 0, {}
            for msg in tr:
                now += msg.time
                if msg.type == "note_on" and msg.velocity:
                    open_[(msg.channel, msg.note)] = (now, msg.velocity)
                elif msg.type in ("note_on", "note_off") and (msg.channel, msg.note) in open_:
                    t0, vel = open_.pop((msg.channel, msg.note))
                    notes.append((t0, now - t0, msg.note, vel))
                elif msg.type == "control_change":
                    events.append((now, msg.control, msg.value))
            ticks = [t for t, _, _, _ in notes] + [t for t, _, _ in events]
            ends = [t + d for t, d, _, _ in notes] + [t + 1 for t, _, _ in events]
            self.parts[name] = [{"start": min(ticks), "end": max(ends), "notes": notes, "events": events}]

    def command(self, name: str) -> None:
        cb = self.cubase
        if name == "File/Export MIDI File":
            self.midi = self._midi_now()
            super().command(name)
        elif name == "Edit/Select None":
            self.chosen = []
        elif name == "Edit/Select All on Tracks":
            self.chosen = [(self._track(), part) for part in self.parts.get(self._track(), [])]
        elif name == "Edit/Select Events under Cursor":
            tick = self.tm.parse_position(cb.times["pos"])
            self.chosen = [(self._track(), part) for part in self.parts.get(self._track(), []) if part["start"] <= tick < part["end"]]
        elif name == "Edit/Delete":
            for track, part in self.chosen:
                self.parts[track].remove(part)
            self.chosen = []
        elif name == "Edit/Move to Selected Track":
            for track, part in self.chosen:
                if track != self._track():
                    self.parts[track].remove(part)
                    self.parts.setdefault(self._track(), []).append(part)
            self.chosen = []
        elif name == "Transport/Locate Next Event":
            now = self.tm.parse_position(cb.times["pos"])
            edges = sorted({x for part in self.parts.get(self._track(), []) for x in (part["start"], part["end"])})
            nxt = next((x for x in edges if x > now), None)
            if nxt is not None:
                cb.times["pos"] = self.tm.position(nxt)
        elif name == "Project/Remove Selected Tracks":
            i = cb.selected
            if self.parts.get(cb.tracks[i]):
                self.extra.append(FakeDialog(5900, "Cubase Pro", {"是": 5901, "否": 5902}))
                return
            assert i == len(cb.tracks) - 1, "the fake only removes the last track"
            cb.direct.nodes[199]["children"].remove(500 + i * 100)
            self.parts.pop(cb.tracks[i], None)
            self._set_tracks(cb.tracks[:i], 0)
        else:
            super().command(name)

    def post_click(self, hwnd: int) -> None:
        if hwnd in (5901, 5902):
            self._drop(5900)
        else:
            super().post_click(hwnd)

    def _midi_now(self) -> bytes | None:
        import io

        import mido

        if not any(self.parts.values()):
            return None
        mid = mido.MidiFile(ticks_per_beat=480, type=1)
        mid.tracks.append(mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=500000, time=0)]))
        for name, parts in self.parts.items():
            notes = [n for part in parts for n in part["notes"]]
            ccs = [e for part in parts for e in part["events"]]
            if not notes and not ccs:
                continue
            ev = sorted([(t, 2, mido.Message("note_on", note=k, velocity=v)) for t, _, k, v in notes] +
                        [(t + d, 0, mido.Message("note_off", note=k, velocity=0)) for t, d, k, _ in notes] +
                        [(t, 1, mido.Message("control_change", control=c, value=v)) for t, c, v in ccs], key=lambda e: (e[0], e[1]))
            tr = mido.MidiTrack([mido.MetaMessage("track_name", name=name.encode("gbk").decode("latin-1"), time=0)])
            now = 0
            for t, _, msg in ev:
                tr.append(msg.copy(time=t - now))
                now = t
            mid.tracks.append(tr)
        buf = io.BytesIO()
        mid.save(file=buf)
        return buf.getvalue()


class FakeStructureDesk(FakeComposeDesk):
    """Adds the time commands (as Cubase 15 does them, on every track): Insert Silence / Delete Time over the
    locators (markers move along), Split Loop (parts and notes across the locators cut), Select in Loop, Copy and
    Paste Relative to Cursor; markers added at the cursor / locators, named in the Markers window's Edit."""

    MARKERS, MARKER_EDIT = 5950, 5953

    def __init__(self, cubase: FakeCubase, project_dir: Path) -> None:
        super().__init__(cubase, project_dir)
        self.names: dict[str, str] = {}
        self.marker_window = False
        self.naming: str | None = None
        self.clipboard: tuple[int, list[tuple[str, dict]]] | None = None

    def _ticks(self, key: str) -> int:
        return self.tm.parse_position(self.cubase.times[key])

    def _shift_markers(self, fn) -> None:
        self.markers = [self.tm.position(fn(self.tm.parse_position(m))) for m in self.markers
                        if fn(self.tm.parse_position(m)) is not None]
        self.cycles = [(self.tm.position(fn(self.tm.parse_position(a))), self.tm.position(fn(self.tm.parse_position(b))))
                       for a, b in self.cycles if fn(self.tm.parse_position(a)) is not None and fn(self.tm.parse_position(b)) is not None]

    def command(self, name: str) -> None:
        import copy

        cb, t = self.cubase, self.cubase.times
        L, R = (self._ticks("cycL"), self._ticks("cycR")) if name.startswith("Edit/") else (0, 0)
        if name == "Transport/Goto End":
            ends = [p["end"] for parts in self.parts.values() for p in parts]
            t["pos"] = self.tm.position(max(ends) if ends else 0)
        elif name in ("Transport/Insert Marker", "Marker/Add and Edit Position Marker"):
            self.markers.append(t["pos"])
            if name.startswith("Marker/"):
                self.marker_window, self.naming = True, t["pos"]
        elif name in ("Transport/Insert Cycle Marker", "Marker/Add and Edit Cycle Marker"):
            self.cycles.append((t["cycL"], t["cycR"]))
            if name.startswith("Marker/"):
                self.marker_window, self.naming = True, t["cycL"]
        elif name == "Edit/Insert Silence":
            d = R - L
            for parts in self.parts.values():
                for part in list(parts):
                    if part["start"] < L < part["end"]:  # split there; notes stay with the left part
                        right = {"start": L + d, "end": part["end"] + d, "events": [],
                                 "notes": [(s + d, l, k, v) for s, l, k, v in part["notes"] if s >= L]}
                        part["notes"] = [n for n in part["notes"] if n[0] < L]
                        part["end"] = L
                        parts.append(right)
                    elif part["start"] >= L:
                        part["start"] += d
                        part["end"] += d
                        part["notes"] = [(s + d, l, k, v) for s, l, k, v in part["notes"]]
            self._shift_markers(lambda x: x + d if x >= L else x)
        elif name == "Edit/Delete Time":
            d = R - L
            for parts in self.parts.values():
                for part in list(parts):
                    part["notes"] = [(s if s < L else s - d, l, k, v) for s, l, k, v in part["notes"] if not L <= s < R]
                    part["start"] = part["start"] if part["start"] < L else max(L, part["start"] - d)
                    part["end"] = part["end"] if part["end"] <= L else max(L, part["end"] - d)
                    if part["end"] <= part["start"] or not part["notes"]:
                        parts.remove(part)
            self._shift_markers(lambda x: x if x < L else (None if x < R else x - d))
        elif name == "Edit/Split Loop":
            for parts in self.parts.values():
                for part in list(parts):
                    for cut in (L, R):
                        if part["start"] < cut < part["end"]:
                            notes = []
                            for s, l, k, v in part["notes"]:
                                notes += [(s, cut - s, k, v), (cut, s + l - cut, k, v)] if s < cut < s + l else [(s, l, k, v)]
                            right = {"start": cut, "end": part["end"], "events": [], "notes": [n for n in notes if n[0] >= cut]}
                            part["notes"], part["end"] = [n for n in notes if n[0] < cut], cut
                            parts.append(right)
                            part = right
        elif name == "Edit/Select in Loop":
            self.chosen = [(tr, part) for tr, parts in self.parts.items() for part in parts if part["start"] < R and part["end"] > L]
        elif name == "Edit/Copy":
            self.clipboard = (self.tm.parse_position(t["pos"]), [(tr, copy.deepcopy(part)) for tr, part in self.chosen])
        elif name == "Edit/Paste Relative to Cursor" and self.clipboard:
            off = self.tm.parse_position(t["pos"]) - self.clipboard[0]
            for tr, part in self.clipboard[1]:
                self.parts[tr].append({"start": part["start"] + off, "end": part["end"] + off, "events": [],
                                       "notes": [(s + off, l, k, v) for s, l, k, v in part["notes"]]})
        else:
            super().command(name)

    def top_windows(self) -> list:
        wins = super().top_windows()
        if self.marker_window:
            wins.append((self.MARKERS, "标记 - AIBridge_Test", "Steinberg"))
        return wins

    def child_edit(self, hwnd: int, ctrl_id: int | None = None):
        if hwnd == self.MARKERS and self.marker_window and self.naming is not None:
            return self.MARKER_EDIT
        return super().child_edit(hwnd, ctrl_id)

    def set_text(self, hwnd: int, text: str) -> str:
        if hwnd == self.MARKER_EDIT:
            self._typed = text
            return text
        return super().set_text(hwnd, text)

    def press(self, hwnd: int, vk: int) -> None:
        if hwnd == self.MARKER_EDIT and vk == 0x0D:
            self.names[self.naming], self.naming = self._typed, None
        else:
            super().press(hwnd, vk)

    def close_window(self, hwnd: int) -> None:
        if hwnd == self.MARKERS:
            self.marker_window = False
        else:
            super().close_window(hwnd)


ARRANGEMENT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Project version="1.0">
  <Application name="Cubase" version="15.0.30" />
  <Transport><Tempo unit="bpm" value="120" /><TimeSignature numerator="4" denominator="4" /></Transport>
  <Structure>
    <Track contentType="tracks" id="io" name="Input/Output" />
    <Track contentType="audio" id="t1" name="Bass"><Channel role="regular" id="c1" name="Bass"><Volume value="1" id="v1" name="Volume" /></Channel></Track>
    <Track contentType="notes" id="t2" name="钢琴 Piano"><Channel role="regular" id="c2" name="钢琴 Piano" /></Track>
    <Track contentType="tracks" id="t3" name="Folder"><Track contentType="audio" id="t4" name="Vox" /></Track>
    <Channel role="effect" id="fx" name="FX" />
  </Structure>
  <Arrangement>
    <Lanes timeUnit="seconds">
      <Lanes track="io" />
      <Lanes track="t1">
        <Clips><Clip time="2" duration="1" name="riff"><Clips><Clip contentTimeUnit="seconds" time="0" duration="1" playStart="0.25">
          <Audio sampleRate="48000" channels="2" duration="2"><File path="audio/riff.wav" external="false" /></Audio></Clip></Clips></Clip></Clips>
        <Points unit="linear"><Target parameter="v1" /><RealPoint time="0" value="1" /><RealPoint time="4" value="0.5" /></Points>
      </Lanes>
      <Lanes track="t2">
        <Clips>
          <Clip time="4" duration="4" playStart="1" contentTimeUnit="seconds" name="chords"><Notes>
            <Note time="0.5" duration="0.25" key="59" vel="0.5" />
            <Note time="1" duration="0.5" key="60" vel="0.787402" />
            <Note time="2" duration="1" key="64" vel="0.5" />
            <Note time="5.5" duration="1" key="72" vel="0.5" />
          </Notes></Clip>
          <Clip time="8" duration="4" contentTimeUnit="beats" loopStart="0" loopEnd="2" name="loop"><Notes>
            <Note time="0" duration="0.5" key="67" vel="1" />
            <Note time="1" duration="0.5" key="69" vel="0.5" />
          </Notes></Clip>
        </Clips>
      </Lanes>
      <Lanes track="t4"><Clips><Clip time="12" duration="2" name="vox"><Clips><Clip contentTimeUnit="seconds" time="0" duration="2">
        <Audio><File path="audio/vox.wav" /></Audio></Clip></Clips></Clip></Clips></Lanes>
    </Lanes>
  </Arrangement>
</Project>"""


def arrangement_midi() -> bytes:
    """Like Cubase's MIDI export: tempo map in track 0, names in the ANSI code page (cp936)."""
    import io

    import mido

    def ansi(text: str) -> str:
        return text.encode("gbk").decode("latin-1")  # mido writes meta text as latin-1 bytes

    mid = mido.MidiFile(ticks_per_beat=480, type=1)
    mid.tracks.append(mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=500000, time=0),
                                      mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0)]))
    for name, notes in (("Drums", [(0, 36, 100), (480, 38, 90), (960, 36, 100)]), ("钢琴 Piano", [(0, 60, 80)]),
                        ("新轨", [(1920, 72, 70)])):
        tr = mido.MidiTrack([mido.MetaMessage("track_name", name=ansi(name), time=0)])
        now = 0
        for start, key, vel in notes:
            tr.append(mido.Message("note_on", note=key, velocity=vel, time=start - now))
            tr.append(mido.Message("note_off", note=key, velocity=0, time=240))
            now = start + 240
        mid.tracks.append(tr)
    buf = io.BytesIO()
    mid.save(file=buf)
    return buf.getvalue()


def arrangement_zip(xml: str) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("project.xml", xml)
        z.writestr("metadata.xml", "<MetaData />")
        z.writestr("audio/riff.wav", b"RIFF" + bytes(996))
    return buf.getvalue()


# ----------------------------------------------------------------- tests --

def make(da: bool = False) -> tuple[FakeCubase, BridgeOps]:
    fake = FakeCubase(da=da)
    client = BridgeClient(transport_factory=fake)
    client.ensure()
    return fake, BridgeOps(client)


def test_protocol() -> None:
    frame = protocol.encode({"op": "x", "name": "钢琴"})
    assert all(b < 0x80 for b in frame)
    assert protocol.decode((0xF0,) + frame + (0xF7,)) == {"op": "x", "name": "钢琴"}
    assert protocol.decode((0xF0, 0x41, 0x10, 0xF7)) is None
    assert protocol.parse_number("-6.02") == -6.02 and protocol.parse_number("1,5 kHz") == 1.5
    assert protocol.parse_number("-∞") == -math.inf
    assert protocol.parse_pan("C") == 0 and protocol.parse_pan("L30") == -30 and protocol.parse_pan("25R") == 25
    print("  protocol OK")


def test_channels() -> None:
    _, ops = make()
    lst = ops.list_channels()
    assert [t["name"] for t in lst["tracks"]] == ["Bass", "钢琴 Piano", "Drums"], lst
    assert lst["outputs"][0]["name"] == "Stereo Out" and lst["selected_track"] == "Bass"
    assert lst["tracks"][0]["volume"] == "-0.00 dB" or lst["tracks"][0]["volume_db"] is not None
    assert ops.resolve("bass").i == 0 and ops.resolve("钢琴").i == 1 and ops.resolve(3).i == 2
    assert ops.resolve("master").g == "out" and ops.resolve("Stereo Out").g == "out"
    for bad in ("nothing", 9):
        try:
            ops.resolve(bad)
        except OpError:
            pass
        else:
            raise AssertionError(f"resolve({bad!r}) should fail")
    print("  channels + resolve OK")


def test_volume_pan_toggles() -> None:
    fake, ops = make()
    r = ops.set_channel("Bass", volume_db=-6)
    vol = r["changes"]["volume_db"]
    assert vol["ok"], r
    assert abs(40 * math.log10(fake.v[("ch", 0, "vol")]) + 6 - -6) <= 0.06
    assert vol["steps"] <= 12, vol
    r = ops.set_channel("master", volume_db=-6)
    assert r["changes"]["volume_db"]["ok"] and r["after"]["volume"].startswith("-6.0"), r
    r = ops.set_channel("Drums", volume_db=-144)
    assert fake.v[("ch", 2, "vol")] == 0 and r["after"]["volume"] == "-∞ dB", r
    r = ops.set_channel(2, pan=-30)
    assert r["changes"]["pan"]["ok"] and r["after"]["pan"] == "L30", r
    r = ops.set_channel("Bass", mute=True)
    assert r["changes"]["mute"]["ok"] and r["after"]["mute"] is True
    r = ops.set_channel("Bass", mute=True)
    assert r["changes"]["mute"].get("was_already")
    r = ops.set_channel("master", solo=True)
    assert r["changes"]["solo"]["ok"] is False
    print("  volume/pan/toggles OK")


def test_select_and_inserts() -> None:
    fake, ops = make()
    r = ops.set_channel("钢琴 Piano", select=True)
    assert r["changes"]["select"]["ok"] and fake.selected == 1
    ins = ops.list_inserts("Bass")
    assert fake.selected == 0
    assert [(s["slot"], s["plugin"]) for s in ins["inserts"]] == [(1, "Frequency"), (3, "Compressor")], ins
    assert 2 in ins["empty_slots"] and len(ins["empty_slots"]) == 14
    m = ops.list_inserts("master")
    assert m["inserts"][0]["plugin"] == "Maximizer"
    print("  select + inserts OK")


def test_plugin_params() -> None:
    fake, ops = make()
    pr = ops.plugin_params("Bass", 1)
    names = [p["name"] for p in pr["parameters"]]
    assert len(names) == 70 and names[0] == "Gain 1" and names[-1] == "Aux 65", len(names)
    r = ops.set_plugin_param("Bass", "Frequency", "Gain 1", display=2.5)
    assert r["ok"] and r["after"] == "2.50 dB", r
    r = ops.set_plugin_param("Bass", 1, "Freq 1", display="1200")
    assert r["ok"] and abs(float(r["after"].split()[0]) - 1200) <= 12, r
    r = ops.set_plugin_param("Bass", 1, "Type 1", display="High Shelf")
    assert r["after"] == "High Shelf", r
    from types import SimpleNamespace

    class _Direct:  # what the direct path is handed: a text value as a display value, a number text as a number
        def set_plugin_param(self, *a: Any) -> Any:
            return a

    got = BridgeOps.set_plugin_param(SimpleNamespace(direct=_Direct()), "Bass", 1, "Type 1", value="Off")
    assert got[3:] == (None, "Off"), got
    got = BridgeOps.set_plugin_param(SimpleNamespace(direct=_Direct()), "Bass", 1, "Gain 1", value="0.5")
    assert got[3:] == (0.5, None), got
    r = ops.set_plugin_param("Bass", 1, 70, value=1.0)
    assert r["parameter"] == "Aux 65" and r["after"] == "24.00 dB", r
    r = ops.set_plugin_param("master", "Maximizer", "Output", display=-1)
    assert r["ok"] and r["after"] == "-1.00 dB", r
    try:
        ops.set_plugin_param("Bass", 2, "Gain", value=0.5)
    except OpError as e:
        assert "empty" in str(e)
    else:
        raise AssertionError("empty slot should fail")
    r = ops.set_insert_state("Bass", "Compressor", bypass=True)
    assert r["changes"]["bypass"]["ok"] and r["bypass"] is True, r
    print("  plugin params OK")


def test_transport_and_commands() -> None:
    fake, ops = make()
    r = ops.set_transport(action="play")
    assert r["action"]["ok"] and r["state"]["playing"] is True
    r = ops.set_transport(action="stop", tempo_bpm=128)
    assert r["action"]["ok"] and r["tempo"]["ok"] and r["state"]["tempo_bpm"] == 128
    try:
        ops.set_transport(action="record")
    except OpError:
        pass
    else:
        raise AssertionError("record without confirm must fail")
    assert ops.transport()["position_format"] == "Bars+Beats"
    r = ops.run_command("Project/Duplicate Tracks")
    assert fake.fired[-1] == r["command"]["index"]
    try:
        ops.run_command("File/Save")
    except OpError as e:
        assert "confirm" in str(e)
    else:
        raise AssertionError("File/Save needs confirm")
    ops.c.hello["cmd_hash"] = "stale"
    try:
        ops.run_command("Project/Duplicate Tracks")
    except OpError as e:
        assert "differs" in str(e)
    else:
        raise AssertionError("stale script table must be refused")
    assert command_table.search("render in place")
    met = ops.meters()
    assert [t["name"] for t in met["tracks"]] == ["Bass", "钢琴 Piano", "Drums"] and met["outputs"][0]["level"] == 0.4
    print("  transport + commands + meters OK")


def test_direct_plugins() -> None:
    fake, ops = make(da=True)
    assert ops.direct is not None
    found = ops.list_plugins("valhalla")
    assert found["total_installed"] == 4 and [p["name"] for p in found["plugins"]] == ["ValhallaRoom"]
    assert len(ops.list_plugins(category="EQ")["plugins"]) == 2
    r = ops.load_plugin("Bass", "StudioEQ")
    assert r["ok"] and r["slot"] == 1 and r["vendor"].startswith("Steinberg"), r
    r = ops.load_plugin("Bass", "ValhallaRoom")
    assert r["ok"] and r["slot"] == 2, r
    for bad, needle in ((lambda: ops.load_plugin("Bass", "Frequency", slot=1), "replace=true"),
                        (lambda: ops.load_plugin("Bass", "Freq"), "several"),
                        (lambda: ops.load_plugin("Drums", "StudioEQ"), "MidiChannel")):
        try:
            bad()
        except OpError as e:
            assert needle in str(e), str(e)
        else:
            raise AssertionError(f"expected an error mentioning {needle}")
    assert ops.load_plugin("Bass", "Frequency", slot=1, replace=True)["replaced"] == "StudioEQ"
    ins = ops.list_inserts("Bass")
    assert [(s["slot"], s["plugin"], s["on"], s["bypass"]) for s in ins["inserts"]] == [(1, "Frequency", True, False), (2, "ValhallaRoom", True, False)]
    params = ops.plugin_params("Bass", "ValhallaRoom")["parameters"]
    assert [p["name"] for p in params] == ["mix", "decay"] and params[0]["display"] == "100.00 %"
    r = ops.set_plugin_param("Bass", "Frequency", "Gain 1", display="-4.5 dB")
    assert r["ok"] and r["method"] == "display_text" and r["after"] == "-4.5 dB", r
    r = ops.set_plugin_param("Bass", "ValhallaRoom", "mix", display=25)
    assert r["ok"] and r["method"] == "bisect" and r["after"].startswith("25.0"), r
    r = ops.set_plugin_param("Bass", 1, "Type 1", display="Cut")
    assert r["ok"] and r["method"] == "sweep" and r["after"] == "Cut", r
    r = ops.set_plugin_param("Bass", 1, "Type 1", display="pea")  # part of a name: the option containing it
    assert r["ok"] and r["after"] == "Peak", r
    try:
        ops.set_plugin_param("Bass", 1, "Type 1", display="Notch")
    except OpError as e:
        assert e.details["available"] == ["Shelf", "Peak", "Cut"], e.details
    else:
        raise AssertionError("unknown option must fail")
    r = ops.set_insert_state("Bass", "ValhallaRoom", bypass=True)
    assert r["bypass"] is True and r["changes"]["bypass"]["ok"]
    # ValhallaRoom was edited: a plain reset would open Cubase's Discard/Keep dialog (the fake refuses it).
    r = ops.remove_plugin("Bass", "ValhallaRoom")
    assert r["ok"] and r["removed"] == "ValhallaRoom", r
    assert [s["plugin"] for s in ops.list_inserts("Bass")["inserts"]] == ["Frequency"]
    assert ops.list_inserts("master")["empty_slots"] == list(range(1, 17))
    env = json.loads(asyncio.run(handle_bridge_tool("cubase_remove_plugin", {"channel": "Bass", "insert": 1}))[0].text)
    assert env["ok"] is False and "confirm" in env["error"]
    print("  direct access (Cubase 15 plug-in loading) OK")


def test_tracks() -> None:
    from cubase_ai_bridge.project import ProjectError, ProjectOps

    fake = FakeCubase()
    desk = FakeDesk(fake)
    client = BridgeClient(transport_factory=fake)
    pm = ProjectOps(client, desk=desk)
    r = pm.add_track("audio", "人声 Vocal")
    assert r["ok"] and r["added"][0]["name"] == "人声 Vocal" and r["added"][0]["position"] == 4, r
    r = pm.add_track("fx", "Reverb", count=2)
    assert [a["name"] for a in r["added"]] == ["Reverb 1", "Reverb 2"], r
    assert all("Cubase 14" in a["note"] for a in r["added"]), r  # no direct access: the dialog's effect stays
    assert pm.rename_track("Reverb 2", "Delay")["name"] == "Delay"
    r = pm.duplicate_track("Bass", "Bass DI")
    assert r["copy"] == "Bass DI" and fake.tracks[1] == "Bass DI", (r, fake.tracks)
    try:
        pm.remove_track("Bass DI")
    except ProjectError as e:
        assert "confirm" in str(e)
    else:
        raise AssertionError("remove without confirm must fail")
    r = pm.remove_track("Bass DI", confirm=True)
    assert "Bass DI" not in r["tracks"] and "Bass DI" not in fake.tracks, r
    desk.projects.append("Other")
    try:
        pm.add_track("audio")
    except ProjectError as e:
        assert "2 projects are open" in str(e) and e.details["open_projects"] == ["AIBridge_Test", "Other"]
    else:
        raise AssertionError("several open projects must block command-based track operations")
    print("  tracks (add / rename / duplicate / remove / several-projects guard) OK")


def test_fx_track_starts_empty() -> None:
    from cubase_ai_bridge.project import ProjectOps

    fake = FakeCubase(da=True)
    pm = ProjectOps(BridgeClient(transport_factory=fake), desk=FakeDesk(fake))
    r = pm.add_track("fx", "混响")
    entry = r["added"][0]
    assert r["ok"] and entry["name"] == "混响" and entry["position"] == 4, r
    assert entry["removed_dialog_effects"] == ["REVerence (slot 1)"] and "note" not in entry, r
    ops = BridgeOps(pm.c)
    assert ops.list_inserts("混响")["inserts"] == [], ops.list_inserts("混响")
    assert ops.load_plugin("混响", "ValhallaRoom")["slot"] == 1
    r = pm.add_track("audio", "人声")
    assert "removed_dialog_effects" not in r["added"][0], r  # only FX tracks are touched
    print("  FX track starts empty (dialog effect removed) OK")


def _fails(fn, needle: str):
    try:
        fn()
    except OpError as e:
        assert needle in str(e), str(e)
        return e
    raise AssertionError(f"expected an error mentioning {needle!r}")


def test_channel_strip() -> None:
    from cubase_ai_bridge.project import ProjectOps

    fake = FakeCubase(da=True)
    pm = ProjectOps(BridgeClient(transport_factory=fake), desk=FakeDesk(fake))
    ops = pm._ops()
    s = ops.strip
    r = s.read("Bass")
    assert r["type"] == "audio" and r["output"] == "Stereo Out", r
    assert r["pre_filter"]["low_cut"] == {"on": False, "freq": "20.0Hz", "slope": "12 dB/Oct"}, r["pre_filter"]
    assert [b["freq"] for b in r["eq"]["bands"]] == ["100.0Hz", "800.0Hz", "2000Hz", "12000Hz"] and r["eq"]["strip_slot"] == 3, r["eq"]
    assert [m["module"] for m in r["strip_modules"]] == [None, None, "EQ", None, None, None], r["strip_modules"]
    assert r["sends"] == [] and r["free_sends"] == list(range(1, 9)), r

    # pre-filter: a frequency switches the filter on; the slope list is swept (Cubase's text parser picks wrong)
    r = s.set_filter("Bass", low_cut_hz=100, low_cut_slope=24)
    assert r["after"]["low_cut"] == {"on": True, "freq": "100.0Hz", "slope": "24 dB/Oct"}, r
    assert r["changes"]["low_cut_slope"]["method"] == "sweep" and r["after"]["high_cut"]["on"] is False, r
    assert s.set_filter("Bass", low_cut=False)["after"]["low_cut"]["on"] is False
    _fails(lambda: s.set_filter("Bass", low_cut_slope=18), "slope must be one of")
    _fails(lambda: s.set_filter("Bass"), "nothing to set")
    _fails(lambda: s.set_filter("Drums", low_cut_hz=80), "no pre-filter")

    # channel EQ
    r = s.set_eq("Bass", 2, gain_db=-3, freq_hz=400, q=2)
    assert r["after"] == {"band": 2, "on": True, "type": "Parametric II", "gain": "-3.0dB", "freq": "400.0Hz", "q": "2.0"}, r
    assert s.set_eq("Bass", 2, type="Parametric I")["after"]["type"] == "Parametric I"
    e = _fails(lambda: s.set_eq("Bass", 2, type="Notch"), "no value displays")
    assert e.details["available"] == ["Parametric I", "Parametric II"], e.details
    _fails(lambda: s.set_eq("Bass", 5, gain_db=1), "band must be")

    # strip modules: loaded ones are controllable, empty slots cannot be filled through the API
    _fails(lambda: s.set_module("Bass", "compressor", on=True), "cannot load strip modules")
    r = s.set_module("钢琴 Piano", "压缩", on=True, params={"Threshold": -20, "Auto Make-Up": True})
    assert r["module"] == "Standard Compressor" and r["slot"] == 2, r
    assert r["changes"]["Threshold"]["now"] == "-20.0dB" and r["changes"]["Auto Make-Up"]["now"] == "On", r
    _fails(lambda: s.set_module("钢琴 Piano", "compressor", params={"Knee": 3}), "not found")
    assert s.set_module("Bass", "eq", bypass=True)["bypass"] is True
    assert "bypassed" in s.set_eq("Bass", 1, gain_db=2)["note"]

    # sends: unrouted slots and missing destinations explain the routing limit
    _fails(lambda: s.set_send("Bass", 1, level_db=-12), "cannot change send destinations")
    r = pm.create_bus("Bass", "fx", name="混响", level_db=-12)
    assert r["ok"] and r["bus"] == "混响" and r["effect"] == "REVerence", r
    assert r["send"] == {"send": 1, "destination": "混响", "on": True, "level": "-12.0 dB", "pre_fader": False}, r
    r = s.set_send("Bass", "混响", level_db=-6, pre_fader=True)
    assert r["after"]["level"] == "-6.0 dB" and r["after"]["pre_fader"] is True, r
    assert s.set_send("Bass", 1, level_db=-200)["after"]["level"] == "-∞ dB"
    assert pm.create_bus("钢琴 Piano", "fx", name="钢琴混响", plugin="ValhallaRoom")["effect"] == "ValhallaRoom"
    # '混响' is a channel of its own: it must not pick the piano's send to '钢琴混响'
    _fails(lambda: s.set_send("钢琴 Piano", "混响", level_db=-3), "no send of 钢琴 Piano goes to '混响'")
    try:
        pm.create_bus("Bass", "fx", name="混响")
    except Exception as e:  # noqa: BLE001
        assert "exists already" in str(e), e
    else:
        raise AssertionError("a duplicate bus name must be refused")

    # group: the source's output goes into the new group channel
    r = pm.create_bus("钢琴 Piano", "group", name="键盘组")
    assert r["ok"] and r["source_output"] == "键盘组", r
    assert s.read("钢琴 Piano")["output"] == "键盘组"

    # renaming through the name parameter; sends follow the new name
    r = pm.rename_track("混响", "大厅")
    assert r["ok"] and r["method"] == "name_parameter" and ops.resolve("大厅").name == "大厅", r
    assert s.sends("Bass")[0]["destination"] == "大厅"

    # routing parameters hold indexes: they are never swept (a sweep would leave the channel on 'no bus')
    d = ops.direct
    assert d.is_index_param(500, 4102) and not d.is_index_param(520, 4204)
    _fails(lambda: d._sweep(500, 4102, "Stereo Out", None), "holds an index")
    assert s.read("Bass")["output"] == "Stereo Out"

    _, ops14 = make()
    _fails(lambda: ops14.strip, "Cubase 15.0.20")
    print("  channel strip (filter / EQ / strip modules / sends / FX + group buses / rename) OK")


def test_untitled_channels() -> None:
    """A track made by a MIDI import never gets a name from Cubase: found, listed, selected and removed anyway."""
    import tempfile

    from cubase_ai_bridge.media import MediaOps
    from cubase_ai_bridge.project import ProjectOps

    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        desk = FakeMediaDesk(fake, project)
        notes = Path(tmp_name) / "Imported.mid"
        notes.write_bytes(b"MThd")
        MediaOps(ProjectOps(BridgeClient(transport_factory=fake), desk=desk)).import_midi(str(notes))
        client = BridgeClient(transport_factory=fake)  # a fresh connection: the bank has no name for it
        pm = ProjectOps(client, desk=desk)
        ops = pm._ops()
        assert not ops.st.title("ch", 3)
        listed = [t["name"] for t in ops.list_channels()["tracks"]]
        assert listed == ["Bass", "钢琴 Piano", "Drums", "Imported"], listed
        client2 = BridgeClient(transport_factory=fake)
        ops2 = ProjectOps(client2, desk=desk)._ops()
        assert ops2.resolve("Imported").i == 3  # filled in on the miss
        r = ops2.select(ops2.resolve("Imported"))
        assert r["ok"] and fake.selected == 3 and fake.direct.pmap[800][-1].p == 1.0, r
        r = ProjectOps(client2, desk=desk).remove_track("Imported", confirm=True)
        assert r["ok"] and "Imported" not in r["tracks"], r
    print("  channels without a name from Cubase (MIDI import): listed, resolved, selected, removed OK")


def test_media() -> None:
    import tempfile

    from cubase_ai_bridge.media import MediaOps
    from cubase_ai_bridge.project import ProjectError, ProjectOps

    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        project = tmp / "AIBridge_Test"
        project.mkdir()
        desk = FakeMediaDesk(fake, project)
        client = BridgeClient(transport_factory=fake)
        client.project_path = str(project / "AIBridge_Test.cpr")
        pm = ProjectOps(client, desk=desk)
        m = MediaOps(pm)
        tone, notes = tmp / "tone.wav", tmp / "Notes.mid"
        tone.write_bytes(b"RIFF")
        notes.write_bytes(b"MThd")

        # audio: onto the chosen track at the bar; the next event boundary proves where it landed
        r = m.import_audio(str(tone), "Bass", 3)
        assert r["ok"] and r["track"] == "Bass" and r["position"] == "3. 1. 1.  0" and r["event_end"] == "4. 1. 2.104", r
        assert "dialogs_answered" not in r and r["new_tracks"] == [], r
        r = m.import_audio(str(tone), "钢琴 Piano", 5)  # the file is in the pool now: Cubase asks, the clip is reused
        assert r["ok"] and r["event_end"] == "6. 1. 2.104" and r["dialogs_answered"] == ["file already in the pool: 重新使用"], r
        for bad, needle in ((lambda: m.import_audio(str(tmp / "nope.wav")), "no such file"),
                            (lambda: m.import_audio(str(notes)), "not an audio file")):
            try:
                bad()
            except ProjectError as e:
                assert needle in str(e), str(e)
            else:
                raise AssertionError(needle)

        # MIDI: 'create a new project?' -> no; the new channel's name comes from the mixer tree
        r = m.import_midi(str(notes))
        assert r["ok"] and r["new_tracks"] == ["Notes"] and r["dialogs_answered"] == ["create new project?: 否"], r
        ops = pm._ops()
        assert ops.resolve("Notes").i == 3
        r = m.import_midi(str(notes), name="旋律")
        assert r["new_tracks"] == ["旋律"] and ops.resolve("旋律").i == 4, r

        # export: name committed with Enter, range from bar numbers; existing files get a unique name or are replaced
        r = m.export_mixdown(name="mix", start=1, end=9)
        assert r["ok"] and Path(r["file"]) == project / "Mixdown" / "mix.wav" and r["range"] == ["1. 1. 1.  0", "9. 1. 1.  0"], r
        r = m.export_mixdown(name="mix")
        assert Path(r["file"]).name == "mix-01.wav" and r["existing_file"] == "unique_name", r
        r = m.export_mixdown(name="mix", overwrite=True)
        assert Path(r["file"]).name == "mix.wav" and r["existing_file"] == "overwrite", r
        r = m.export_mixdown(folder=str(tmp / "out"))  # the window keeps the last name: mix -> mix-02, then moved
        assert Path(r["file"]) == tmp / "out" / "mix-02.wav" and r["ok"], r
        try:
            m.export_mixdown(start=1)
        except ProjectError as e:
            assert "both start and end" in str(e)
        else:
            raise AssertionError("start without end must fail")
        from cubase_ai_bridge import analysis

        a = analysis.analyze(r["file"])
        assert a["loudness"]["integrated_lufs"] == -23.0 and a["format"]["bits"] == 16, a["loudness"]
    print("  import audio / MIDI + export mixdown OK")


def test_snapshots() -> None:
    import tempfile

    from cubase_ai_bridge.project import ProjectError, ProjectOps
    from cubase_ai_bridge.snapshot import SnapshotOps

    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        client = BridgeClient(transport_factory=fake)
        client.project_path = str(project / "AIBridge_Test.cpr")
        pm = ProjectOps(client, desk=FakeMediaDesk(fake, project))
        snaps = SnapshotOps(pm)
        ops = pm._ops()
        s = ops.strip
        ops.load_plugin("Bass", "StudioEQ")
        ops.load_plugin("钢琴 Piano", "ValhallaRoom")
        r = snaps.save("开头")
        assert r["ok"] and Path(r["file"]) == project / ".ai_snapshots" / "开头.json" and r["channels"] == 4 and r["plugins"] == 2, r
        try:
            snaps.save("开头")
        except ProjectError as e:
            assert "overwrite=true" in str(e)
        else:
            raise AssertionError("an existing snapshot must not be replaced silently")
        saved = json.loads((project / ".ai_snapshots" / "开头.json").read_text(encoding="utf-8"))
        bass = next(c for c in saved["channels"] if c["key"] == "Bass")
        assert bass["objects"]["insert/1/plugin"]["uid"] == "A" * 32 and "_id" not in bass["objects"]["insert/1/plugin"], bass["objects"].keys()

        # change the mix: EQ band, pre-filter, a plug-in parameter, the output routing, and swap a plug-in
        s.set_eq("Bass", 2, gain_db=-4)
        s.set_filter("Bass", low_cut_hz=120)
        ops.set_plugin_param("Bass", "StudioEQ", "Gain 1", display=6)
        fake.direct.output[500] = 600  # Bass -> another channel (routing is never restored)
        ops.load_plugin("钢琴 Piano", "Frequency", slot=1, replace=True)
        d = snaps.diff("开头")
        where = {(c["channel"], c["where"], c["param"]): (c["from"], c["to"]) for c in d["changes"]}
        assert where[("Bass", "strip/3/module EQ", "EQ 2 Gain")] == ("0.0dB", "-4.0dB"), where
        assert where[("Bass", "filter", "LC-Freq")] == ("20.0Hz", "120.0Hz"), where
        assert where[("Bass", "insert/1/plugin StudioEQ", "Gain 1")] == ("0.0 dB", "6.0 dB"), where
        assert ("Bass", "channel", "输出") in where, where  # shown in the diff ...
        assert "钢琴 Piano: insert/1/plugin ValhallaRoom -> Frequency" in d["structure"], d["structure"]
        snaps.save("改后")
        assert snaps.diff("开头", "改后")["changed_parameters"] == d["changed_parameters"]
        assert [x["name"] for x in snaps.list_snapshots()["snapshots"]] == ["开头", "改后"]

        dry = snaps.restore("开头")
        assert dry["dry_run"] and dry["would_change"] == 5, dry  # EQ gain + band on, LC freq + on, plug-in gain
        assert not any(c["param"] == "输出" for c in dry["changes"]), dry  # ... but routing is not written
        assert any("ValhallaRoom" in x and "not replaced" in x for x in dry["skipped"]), dry["skipped"]
        assert s.read("Bass")["eq"]["bands"][1]["gain"] == "-4.0dB"  # the dry run changed nothing
        r = snaps.restore("开头", confirm=True)
        assert r["ok"] and r["changed"] == 5, r
        assert s.read("Bass")["eq"]["bands"][1]["gain"] == "0.0dB" and s.read("Bass")["pre_filter"]["low_cut"]["on"] is False
        after = snaps.diff("开头")
        assert {(c["where"], c["param"]) for c in after["changes"]} == {("channel", "输出")}, after
        try:
            snaps.restore("没有这个")
        except ProjectError as e:
            assert e.details["snapshots"] == ["开头", "改后"], e.details
        else:
            raise AssertionError("unknown snapshot must fail")
    print("  mix snapshots (save / diff / restore, routing and plug-in swaps left alone) OK")


def test_arrangement() -> None:
    import glob
    import os
    import tempfile

    from cubase_ai_bridge import arrangement as AR
    from cubase_ai_bridge.project import ProjectOps

    # ticks <-> seconds <-> bars+beats as Cubase shows them (480 per quarter, 120 per sixteenth)
    t = AR.TempoMap([(0, 134)])
    assert round(t.seconds_to_ticks(3.5820896625518799)) == 3840 and t.position(3840) == "3. 1. 1.  0"
    assert t.position(3840 + 960 + 112) == "3. 3. 1.112" and t.parse_position("3. 3. 1.112") == 3840 + 960 + 112
    sig = AR.TempoMap([(0, 120)], [(0, 4, 4), (3840, 3, 4), (3840 + 2 * 1440, 6, 8)])
    assert sig.bar_start(3) == 3840 and sig.position(3840 + 1440) == "4. 1. 1.  0" and sig.bar_start(5) == 6720
    assert sig.position(6720 + 1080) == "5. 5. 2.  0" and sig.parse_position("5. 5. 2.  0") == 7800  # 6/8: beat = eighth
    assert sig.changes()["time_signature"] == [{"position": "3. 1. 1.  0", "signature": "3/4"},
                                               {"position": "5. 1. 1.  0", "signature": "6/8"}], sig.changes()
    slow = AR.TempoMap([(0, 120), (7680, 60)])
    assert slow.ticks_to_seconds(7680) == 8.0 and slow.seconds_to_ticks(12.0) == 9600 and slow.position(9600) == "6. 1. 1.  0"
    assert AR.note_name(60) == "C3" and AR.note_name(36) == "C1" and AR.note_name(61) == "C#3"

    # tempo automation and markers inside project.xml (Cubase 15 writes neither, other DAWs do)
    auto = ARRANGEMENT_XML.replace("<Arrangement>", """<Arrangement>
    <TempoAutomation unit="bpm"><RealPoint time="0" value="120" interpolation="hold" /><RealPoint time="8" value="60" interpolation="hold" /></TempoAutomation>
    <Markers><Marker time="12" name="Outro" /></Markers>""")
    dp = AR.DawProject(auto)
    assert round(dp.tempo.seconds_to_ticks(12.0)) == 9600 and dp.markers == [{"ticks": 9600.0, "name": "Outro"}], dp.markers

    # clips: nested audio, a play offset hiding a note, a looped clip in beats inside a seconds arrangement
    dp = AR.DawProject(ARRANGEMENT_XML)
    midi = AR.read_midi_file(arrangement_midi())
    assert [m["name"] for m in midi["tracks"]] == ["Drums", "钢琴 Piano", "新轨"] and midi["tempo"].bpm == 120
    mixer = [("Bass", "audio"), ("钢琴 Piano", "audio"), ("Drums", "midi"), ("Stereo Out", "output")]
    r = AR.summarize(dp, midi, midi["tempo"], mixer)
    assert [(x["name"], x["type"]) for x in r["tracks"]] == [("Bass", "audio"), ("钢琴 Piano", "instrument"), ("Drums", "midi"),
                                                            ("Vox", "audio"), ("新轨", "midi")], r["tracks"]
    bass, piano, drums, vox, new = r["tracks"]
    assert bass["clips"] == [{"start": "2. 1. 1.  0", "end": "2. 3. 1.  0", "name": "riff", "file": "riff.wav",
                              "source_offset_s": 0.25}], bass
    assert bass["automation"] == [{"parameter": "Volume", "points": 2}], bass
    assert [c["start"] for c in piano["clips"]] == ["3. 1. 1.  0", "5. 1. 1.  0"] and piano["clips"][1]["end"] == "7. 1. 1.  0"
    assert piano["notes"][:2] == [["3. 1. 1.  0", 60, "C3", 1.0, 100], ["3. 3. 1.  0", 64, "E3", 2.0, 64]], piano["notes"]
    assert [n[0] for n in piano["notes"][2:]] == [f"{b}. {q}. 1.  0" for b in (5, 6) for q in (1, 2, 3, 4)], piano["notes"]
    assert piano["note_count"] == 10 and piano["range"] == "C3..A3"
    assert drums["parts"].startswith("not listed") and [n[2] for n in drums["notes"]] == ["C1", "D1", "C1"], drums
    assert vox["folder"] == "Folder" and vox["clips"][0]["start"] == "7. 1. 1.  0" and new["notes"][0][0] == "2. 1. 1.  0"
    assert r["notes_total"] == r["notes_shown"] == 14 and r["end"] == "8. 1. 1.  0" and r["tempo_bpm"] == 120.0, r
    # narrowing: by track, by bars, and too many notes for max_notes
    r = AR.summarize(dp, midi, midi["tempo"], mixer, tracks=["piano"], from_bar=5, to_bar=5)
    assert [x["name"] for x in r["tracks"]] == ["钢琴 Piano"] and r["notes_total"] == 4 and r["bars"] == [5, 5], r
    assert [c["name"] for c in r["tracks"][0]["clips"]] == ["loop"]
    r = AR.summarize(dp, midi, midi["tempo"], mixer, max_notes=5)
    assert r["notes_shown"] == 0 and "notes" not in r["tracks"][1] and "max_notes=5" in r["notes_hint"], r

    # the Cubase side: both exports through their pickers, temp files removed, markers scanned, transport restored
    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        desk = FakeArrangementDesk(fake, project, arrangement_zip(ARRANGEMENT_XML), arrangement_midi(),
                                   markers=["3. 1. 1.  0", "7. 1. 1.  0"], cycles=[("5. 1. 1.  0", "6. 1. 1.  0")],
                                   end="7. 1. 1.  0")  # a marker at the end of the last event: scanned from 1.1.1.1
        client = BridgeClient(transport_factory=fake)
        pm = ProjectOps(client, desk=desk)
        fake.times.update(pos="4. 2. 1.  0", cycL="2. 1. 1.  0", cycR="3. 1. 1.  0")
        r = AR.ArrangementOps(pm).read()
        assert [x["name"] for x in r["tracks"]] == ["Bass", "钢琴 Piano", "Drums", "Vox", "新轨"], r["tracks"]
        assert r["markers"] == [{"id": 1, "position": "3. 1. 1.  0"}, {"id": 2, "position": "7. 1. 1.  0"}], r
        assert r["cycle_markers"] == [{"id": 1, "start": "5. 1. 1.  0", "end": "6. 1. 1.  0"}] and "other_marker_positions" not in r, r
        assert r["dialogs_answered"] == ["导出选项: OK"] and "0.0 MB of audio" in r["source"], r
        assert (fake.times["pos"], fake.times["cycL"], fake.times["cycR"]) == ("4. 2. 1.  0", "2. 1. 1.  0", "3. 1. 1.  0")
        # sections as cycle markers only (as cubase_setup_song lays them): 'To Marker n' lands on their starts
        desk.markers, desk.cycles = [], [("1. 1. 1.  0", "5. 1. 1.  0"), ("5. 1. 1.  0", "13. 1. 1.  0"), ("13. 1. 1.  0", "21. 1. 1.  0")]
        desk.end = "1. 1. 1.  0"
        r = AR.ArrangementOps(pm).read(notes="none")
        assert r["markers"] == [] and [c["start"] for c in r["cycle_markers"]] == ["1. 1. 1.  0", "5. 1. 1.  0", "13. 1. 1.  0"], r
        desk.markers, desk.cycles, desk.end = ["3. 1. 1.  0", "7. 1. 1.  0"], [("5. 1. 1.  0", "6. 1. 1.  0")], "7. 1. 1.  0"
        left = glob.glob(os.path.join(tempfile.gettempdir(), "cubase_ai_bridge", f"read_{os.getpid()}_*"))
        assert not left, left
        r = AR.ArrangementOps(pm).read(tracks="Drums", markers=False, notes="none")
        assert [x["name"] for x in r["tracks"]] == ["Drums"] and "markers" not in r and r["notes_shown"] == 0, r
        desk.midi = None  # a project without MIDI / instrument data: Cubase says so instead of opening the picker
        r = AR.ArrangementOps(pm).read(markers=False)
        assert "no MIDI or instrument data" in r["midi_export"] and not desk.extra, r
        assert [x["name"] for x in r["tracks"]] == ["Bass", "钢琴 Piano", "Vox"] and r["tempo_bpm"] == 120.0, r["tracks"]
    print("  arrangement (DAWproject + MIDI export, bars+beats, loops, markers) OK")


def test_compose() -> None:
    import tempfile

    from cubase_ai_bridge import arrangement as AR
    from cubase_ai_bridge import compose as C
    from cubase_ai_bridge.project import ProjectError, ProjectOps

    # pitches (C3 = 60) and chord symbols
    assert [C.pitch(x) for x in ("C3", "c3", "F#2", "Bb1", "C-2", 61)] == [60, 60, 54, 46, 0, 61]
    for bad in ("H3", "C9", 128, True):
        try:
            C.pitch(bad)
        except C.ComposeError:
            pass
        else:
            raise AssertionError(bad)
    chord = C.parse_chord
    assert chord("Fmaj7") == {"name": "Fmaj7", "root": 5, "intervals": [0, 4, 7, 11]}
    assert chord("Bbm9")["intervals"] == [0, 3, 7, 10, 14] and chord("Bbm9")["root"] == 10
    assert chord("F#m7b5")["intervals"] == [0, 3, 6, 10] and chord("C/E")["bass"] == 4 and chord("Am(add9)")["intervals"] == [0, 3, 7, 14]
    assert chord("C6/9")["intervals"] == [0, 4, 7, 9, 14] and chord("G7sus4")["intervals"] == [0, 5, 7, 10]
    for bad in ("Fmaj8", "H7", "x"):
        try:
            chord(bad)
        except C.ComposeError:
            pass
        else:
            raise AssertionError(bad)
    prog = C.parse_progression("Am9:2 D9:2 | Gmaj7 | %", 4.0)
    assert [(c["name"], c["start"], c["length"]) for c in prog] == [("Am9", 0, 2), ("D9", 2, 2), ("Gmaj7", 4, 4), ("Gmaj7", 8, 4)]
    assert [c["start"] for c in C.parse_progression([{"chord": "C", "beats": 3}, "F"], 3.0)] == [0, 3]

    # voicings: smooth keeps the hand still, root stacks from the root, spread puts the root an octave down
    names = lambda keys: [AR.note_name(k) for k in keys]  # noqa: E731
    seq = C.parse_progression("Fmaj7 Em7 Dm7 Cmaj7/E", 4.0)
    smooth = C.voice(seq)
    assert [names(v) for v in smooth] == [["F3", "A3", "C4", "E4"], ["E3", "G3", "B3", "D4"], ["F3", "A3", "C4", "D4"],
                                          ["E2", "E3", "G3", "B3", "C4"]], smooth
    assert names(C.voice(seq, voicing="root")[2]) == ["D3", "F3", "A3", "C4"]
    assert names(C.voice(seq, voicing="spread")[0]) == ["F2", "F3", "A3", "C4", "E4"]

    # block chords + bass from the chords; root_fifth; a written bass line with rests and velocities
    plan = C.build(chords="Fmaj7 Em7", bass="roots")
    assert plan["length_q"] == 8 and plan["parts"]["bass"] == 2 and len(plan["notes"]) == 10
    assert (0.0, 4.0, 41, 95) in plan["notes"] and (4.0, 4.0, 40, 95) in plan["notes"], plan["notes"]  # F1, E1
    plan = C.build(chords="Dm7", bass="root_fifth", play_chords=False)
    assert plan["notes"] == [(0.0, 2.0, 50, 95), (2.0, 2.0, 45, 95)] and "not played" in plan["parts"]["chords"], plan
    plan = C.build(bass="F1:2 r:1 G1:1:110 | A1")
    assert plan["notes"] == [(0.0, 2.0, 41, 95), (3.0, 1.0, 43, 110), (4.0, 1.0, 45, 95)] and plan["length_q"] == 8
    # arpeggio and pulse every rate quarters
    plan = C.build(chords="C:2", style="arp", rate=0.5)
    assert [(s, k) for s, _, k, _ in plan["notes"]] == [(0.0, 60), (0.5, 64), (1.0, 67), (1.5, 60)], plan["notes"]
    assert len(C.build(chords="C:1", style="pulse", rate=0.5)["notes"]) == 6
    assert [k for _, _, k, _ in C.build(chords="C:1.5", style="arp_down", rate=0.5)["notes"]] == [67, 64, 60]

    # drums: one character per 16th, looped to the chords' length; accents and ghosts; swing on 16ths or 8ths
    plan = C.build(chords="Am7 | Dm7", drums={"kick": "x.......x.......", "snare": "....X.......g..."}, play_chords=False)
    kicks = [s for s, _, k, _ in plan["notes"] if k == 36]
    assert kicks == [0.0, 2.0, 4.0, 6.0] and plan["length_q"] == 8, plan
    assert {(s, v) for s, _, k, v in plan["notes"] if k == 38} == {(1.0, 120), (3.0, 45), (5.0, 120), (7.0, 45)}
    swung = C.build(drums={"hat": "xxxx"}, swing=60)
    assert [round(s, 3) for s, _, _, _ in swung["notes"]] == [0.0, 0.3, 0.5, 0.8], swung["notes"]
    swung8 = C.build(drums={"hat": "x.x.x.x."}, swing=60, swing_unit=8)
    assert [round(s, 3) for s, _, _, _ in swung8["notes"]] == [0.0, 0.6, 1.0, 1.6], swung8["notes"]
    assert len(C.build(drums={"kick": "x"}, repeat=3)["notes"]) == 3
    # plain notes, and what is refused
    plan = C.build(notes=[["C4", 0, 1, 90], {"pitch": 64, "start": 1.5, "length": 0.5}])
    assert plan["notes"] == [(0.0, 1.0, 72, 90), (1.5, 0.5, 64, 100)]
    for kw, needle in (({}, "nothing to write"), ({"drums": {"cowbel": "x"}}, "unknown drum"),
                       ({"drums": {"kick": "x?x"}}, "has ['?']"), ({"chords": "C", "swing": 80}, "swing is 50"),
                       ({"bass": "roots"}, "give chords too"), ({"chords": "C", "style": "strum"}, "style is one of")):
        try:
            C.build(**kw)
        except C.ComposeError as e:
            assert needle in str(e), (needle, str(e))
        else:
            raise AssertionError(needle)
    # the MIDI file: notes after the offset, read back the same
    data = C.midi_file([(0.0, 1.0, 60, 100), (2.5, 0.5, 67, 64)], offset_ticks=3840, track="ai_write_1")
    back = AR.read_midi_file(data)["tracks"][0]
    assert back["name"] == "ai_write_1" and [(n["start"], n["end"], n["key"], n["vel"]) for n in back["notes"]] == \
        [(3840, 4320, 60, 100), (5040, 5280, 67, 64)], back

    # the Cubase side: import into a new MIDI track, move its part onto the target, remove it, read the target back
    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        desk = FakeComposeDesk(fake, project)
        pm = ProjectOps(BridgeClient(transport_factory=fake), desk=desk)
        ops = C.ComposeOps(pm)
        fake.times["pos"] = "3. 1. 1.  0"
        r = ops.write("Drums", bar=5, chords="Fmaj7 Em7", bass="roots", file=str(Path(tmp_name) / "out.mid"))
        assert r["ok"] and r["verified"] and r["track"] == "Drums" and r["start"] == "5. 1. 1.  0" and r["end"] == "7. 1. 1.  0", r
        assert r["notes_written"] == 10 and r["read_back"] == {"notes_in_range": 10, "missing": []} and r["tempo_map"] == "DAWproject export", r
        assert r["steps"][1:] == ["moved its part onto 'Drums'", "removed the emptied track"], r["steps"]
        assert fake.tracks == ["Bass", "钢琴 Piano", "Drums"] and len(desk.notes("Drums")) == 10 and fake.times["pos"] == "3. 1. 1.  0"
        assert Path(r["file"]).is_file() and AR.read_midi_file(Path(r["file"]).read_bytes())["tracks"][0]["notes"][0]["start"] == 4 * 1920
        # a second write lands next to the first; the tempo map now comes from the MIDI export
        r = ops.write("Drums", bar=7, drums={"kick": "x...x...x...x..."}, verify=True)
        assert r["verified"] and r["tempo_map"] == "MIDI export" and r["notes"][0][0] == "7. 1. 1.  0" and len(desk.notes("Drums")) == 14, r
        # Cubase listing the imported track twice is still one new track
        fake.direct.dup_last_child = True
        r = ops.write("Drums", bar=9, notes=[[74, 0, 1, 40]], verify=True)
        assert r["ok"] and r["verified"] and len(desk.notes("Drums")) == 15 and "ai_write" not in " ".join(fake.tracks), r
        fake.direct.dup_last_child = False
        # a new instrument track
        r = ops.write("AI 鼓", new_track="instrument", drums={"hat": "x.x."}, verify=False)
        assert r["ok"] and r["steps"][0] == "added instrument track 'AI 鼓'" and "AI 鼓" in fake.tracks and "verified" not in r, r
        for kw, needle in ((dict(track="Bass", notes=[[60, 0, 1]]), "is a audio track"),
                           (dict(track="Nope", notes=[[60, 0, 1]]), "no track 'Nope'"),
                           (dict(track="Drums", bar=0, notes=[[60, 0, 1]]), "bar starts at 1"),
                           (dict(track="Drums", chords="Hmaj7"), "not a chord symbol")):
            try:
                ops.write(**kw)
            except ProjectError as e:
                assert needle in str(e), (needle, str(e))
            else:
                raise AssertionError(needle)
        dry = ops.write("Anything", chords="C", dry_run=True)
        assert dry["dry_run"] and dry["notes_written"] == 3 and dry["notes"][0][0] == "1. 1. 1.  0", dry
    print("  compose (chords / bass / drums / notes -> MIDI part on the target track, read back) OK")


def test_midiedit() -> None:
    import tempfile

    import mido

    from cubase_ai_bridge import arrangement as AR
    from cubase_ai_bridge import compose as C
    from cubase_ai_bridge import midiedit as E
    from cubase_ai_bridge.project import ProjectError, ProjectOps

    assert [E.grid_ticks(g) for g in ("1/16", "16", 16, "1/8T", "1/4", "1/32")] == [120, 120, 120, 160, 480, 60]
    for bad in ("1/12", "x"):
        try:
            E.grid_ticks(bad)
        except C.ComposeError:
            pass
        else:
            raise AssertionError(bad)

    def n(start, end, key=60, vel=100):
        return {"start": start, "end": end, "key": key, "vel": vel, "channel": 0}

    tr = E.transform
    assert [x["key"] for x in tr([n(0, 10), n(5, 10, 64)], transpose=2)] == [62, 66]
    q = tr([n(1926, 2406), n(2410, 2800, 64)], quantize="1/16")
    assert [(x["start"], x["end"]) for x in q] == [(1920, 2400), (2400, 2790)], q
    assert tr([n(1926, 2406)], quantize="1/16", strength=50)[0]["start"] == 1923
    assert tr([n(1926, 2350)], quantize="1/16", quantize_ends=True)[0]["end"] == 2400
    legato = tr([n(0, 100), n(480, 500, 64), n(960, 1000, 67)], length="legato")
    assert [x["end"] for x in legato] == [480, 960, 1000]
    assert tr([n(0, 100)], length=0.5)[0]["end"] == 240 and tr([n(0, 100)], length_scale=2)[0]["end"] == 200
    assert [x["vel"] for x in tr([n(0, 1, vel=100), n(1, 2, vel=1)], velocity_scale=50)] == [50, 1]
    assert tr([n(0, 1, vel=100)], velocity_add=100)[0]["vel"] == 127 and tr([n(0, 1)], velocity=30)[0]["vel"] == 30
    h1 = tr([n(480 * i, 480 * i + 100) for i in range(8)], humanize_timing=30, humanize_velocity=10, seed=3)
    h2 = tr([n(480 * i, 480 * i + 100) for i in range(8)], humanize_timing=30, humanize_velocity=10, seed=3)
    h3 = tr([n(480 * i, 480 * i + 100) for i in range(8)], humanize_timing=30, humanize_velocity=10, seed=4)
    assert h1 == h2 and h1 != h3 and all(abs(x["start"] - 480 * i) <= 30 and 90 <= x["vel"] <= 110 for i, x in enumerate(h1))
    try:
        tr([n(0, 1, key=120)], transpose=12)
    except C.ComposeError as e:
        assert "0..127" in str(e)
    else:
        raise AssertionError("out of range transpose must fail")

    # plans: only the parts holding chosen notes; edited notes stay inside their part; replace merges into one part
    cc = mido.Message("control_change", control=1, value=64)
    content = {"tempo": AR.TempoMap([(0, 120)]), "parts": [(1920, 3840), (3840, 5760)], "events": [(1930, cc), (4000, cc)],
               "notes": [n(1920, 2400), n(2880, 3840, 64), n(3840, 4320, 67), n(4800, 5760, 72)]}
    ops = E.MidiEditOps.__new__(E.MidiEditOps)
    p = ops.plan(content, 2, 2, "modify", mods={"transpose": 2})
    assert p["affected"] == [(1920, 3840)] and len(p["groups"]) == 1 and p["groups"][0]["events"] == [(1930, cc)], p
    assert sorted(x["key"] for x in p["groups"][0]["notes"]) == [62, 66] and len(p["expected"]) == 4
    p = ops.plan(content, 2, 2, "modify", pitch_low="E3", mods={"transpose": -1})
    assert sorted(x["key"] for x in p["expected"]) == [60, 63, 67, 72]
    p = ops.plan(content, 3, 3, "modify", mods={"humanize_timing": 400, "seed": 5, "length": 8})
    assert all(3840 <= x["start"] < 5760 and x["end"] <= 5760 for x in p["groups"][0]["notes"]), p["groups"]
    p = ops.plan(content, 3, 3, "delete", pitch_low="C4")
    assert p["affected"] == [(3840, 5760)] and [x["key"] for x in p["groups"][0]["notes"]] == [67], p
    p = ops.plan(content, 2, 3, "replace", new={"chords": "C:12"})
    assert len(p["groups"]) == 1 and p["groups"][0]["part"] == (1920, 5760) and len(p["chosen"]) == 4, p
    assert max(x["end"] for x in p["added"]) == 5760 and len(p["groups"][0]["events"]) == 2  # clipped to the range end
    assert ops.plan(content, 9, 9, "delete")["chosen"] == []
    assert E.MidiEditOps._free_point((0, 100), [(0, 100), (0, 40)]) == 70 and E.MidiEditOps._free_point((0, 100), [(0, 100), (0, 100)]) is None

    # the Cubase side: parts deleted under the cursor, rewritten through one import, the track read back
    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        desk = FakeComposeDesk(fake, project)
        pm = ProjectOps(BridgeClient(transport_factory=fake), desk=desk)
        composer, editor = C.ComposeOps(pm), E.MidiEditOps(pm)
        composer.write("Drums", bar=2, chords="C F G Am", verify=False)
        composer.write("Drums", bar=8, chords="Dm", verify=False)
        later = desk.parts["Drums"][1]
        r = AR.ArrangementOps(pm).read(tracks=["Drums"], markers=False, notes="none")
        assert [(c["start"], c["end"], c["notes"]) for c in r["tracks"][0]["clips"]] == \
            [("2. 1. 1.  0", "6. 1. 1.  0", 12), ("8. 1. 1.  0", "9. 1. 1.  0", 3)], r["tracks"][0]
        fake.times["pos"] = "4. 3. 1.  0"
        r = editor.edit("Drums", 3, 3, transpose=2)
        assert r["ok"] and r["verified"] and r["parts_rewritten"] == [["2. 1. 1.  0", "6. 1. 1.  0"]], r
        assert [x[1] for x in r["after"]] == [62, 67, 71] and r["read_back"] == {"notes_on_track": 15}, r
        assert desk.parts["Drums"][0] is later and len(desk.parts["Drums"]) == 2 and fake.times["pos"] == "4. 3. 1.  0"
        assert [t for t in fake.tracks] == ["Bass", "钢琴 Piano", "Drums"]  # the import track is gone
        r = editor.edit("Drums", 8, 8, action="delete")
        assert r["verified"] and r["read_back"] == {"notes_on_track": 12} and len(desk.parts["Drums"]) == 1, r
        dry = editor.edit("Drums", 4, 5, action="replace", new={"notes": [["C2", 0, 8, 90]]}, dry_run=True)
        assert dry["dry_run"] and len(dry["before"]) == 6 and dry["after"] == [["4. 1. 1.  0", 48, "C2", 8.0, 90]], dry
        r = editor.edit("Drums", 4, 5, action="replace", new={"notes": [["C2", 0, 8, 90]]})
        assert r["verified"] and r["read_back"] == {"notes_on_track": 7}, r
        # controller data in a rewritten part comes back with it
        steps: list[str] = []
        target = composer._find(composer._mixer(pm._ops()), "Drums")
        composer.place(pm._ops(), target, C.midi_file_tracks([{"name": "cc", "notes": [(19200, 19680, 60, 90, 0)],
                                                               "events": [(19210, mido.Message("control_change", control=1, value=99))]}]), 1, steps)
        r = editor.edit("Drums", 11, 11, transpose=12)
        assert r["verified"] and r["controller_events_kept"] == 1 and desk.parts["Drums"][-1]["events"] == [(19210, 1, 99)], r
        assert editor.edit("Drums", 30, 31, velocity=10)["changed"] == 0
        for kw, needle in ((dict(track="Drums", from_bar=2), "needs at least one change"),
                           (dict(track="Drums", from_bar=2, action="replace"), "replace needs new"),
                           (dict(track="Bass", from_bar=2, transpose=1), "only instrument and MIDI tracks"),
                           (dict(track="Drums", from_bar=3, to_bar=2, transpose=1), "to_bar >= from_bar")):
            try:
                editor.edit(**kw)
            except ProjectError as e:
                assert needle in str(e), (needle, str(e))
            else:
                raise AssertionError(needle)
    print("  edit MIDI (transform, plans, parts rewritten under the cursor, controllers kept, read back) OK")


def test_structure() -> None:
    import tempfile

    from cubase_ai_bridge import arrangement as AR
    from cubase_ai_bridge import compose as C
    from cubase_ai_bridge import structure as S
    from cubase_ai_bridge.project import ProjectError, ProjectOps

    tm = AR.TempoMap([(0, 120)])
    bar = lambda n: tm.bar_start(n)  # noqa: E731
    state = {"tracks": {"keys": {"notes": [(bar(2), bar(3), 60), (bar(3), bar(4) + 960, 64), (bar(5), bar(6), 67)], "clips": []},
                        "audio": {"notes": [], "clips": [(bar(2), bar(4), "loop.wav")]}},
             "markers": [bar(3), bar(6)], "cycles": [(bar(5), bar(7))]}
    ins = S.expect_insert(state, bar(3), 1920)
    assert [n[0] for n in ins["tracks"]["keys"]["notes"]] == [bar(2), bar(4), bar(6)] and ins["markers"] == [bar(4), bar(7)]
    assert ins["tracks"]["audio"]["clips"] == [(bar(2), bar(3), "loop.wav"), (bar(4), bar(5), "loop.wav")] and ins["cycles"] == [(bar(6), bar(8))]
    dele = S.expect_delete(state, bar(3), bar(4))
    assert [n[0] for n in dele["tracks"]["keys"]["notes"]] == [bar(2), bar(4)] and dele["markers"] == [bar(5)], dele
    assert dele["tracks"]["audio"]["clips"] == [(bar(2), bar(3), "loop.wav")], dele
    assert S.crossing_notes(state, [bar(4)]) == [("keys", bar(3), bar(4) + 960, 64)]
    cp = S.expect_copy(state, bar(3), bar(4), bar(9))
    starts = sorted(n[0] for n in cp["tracks"]["keys"]["notes"])
    assert starts == [bar(2), bar(3), bar(4), bar(5), bar(9)], starts  # the note across bar 4 is cut there
    assert S.compare(cp, cp, tm) == [] and "keys: missing note E3 at 9. 1. 1.  0" in S.compare(cp, state, tm)

    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        desk = FakeStructureDesk(fake, project)
        pm = ProjectOps(BridgeClient(transport_factory=fake), desk=desk)
        C.ComposeOps(pm).write("Drums", bar=2, chords="C F G Am", verify=False)
        st = S.StructureOps(pm)
        fake.times.update(pos="4. 2. 1.  0", cycL="1. 1. 1.  0", cycR="3. 1. 1.  0")
        r = st.edit("add_marker", bar=3, name="主歌")
        assert r["ok"] and r["verified"] and desk.names == {"3. 1. 1.  0": "主歌"} and not desk.marker_window, r
        r = st.edit("add_marker", bar=6, to_bar=7)
        assert r["verified"] and r["cycle_marker"] == ["6. 1. 1.  0", "8. 1. 1.  0"], r
        assert (fake.times["pos"], fake.times["cycL"], fake.times["cycR"]) == ("4. 2. 1.  0", "1. 1. 1.  0", "3. 1. 1.  0")
        r = st.edit("insert_bars", bar=3, bars=2)
        assert r["verified"] and desk.markers == ["5. 1. 1.  0"] and desk.cycles == [("8. 1. 1.  0", "10. 1. 1.  0")], (r, desk.markers)
        assert sorted({n[0] // 1920 + 1 for n in desk.notes("Drums")}) == [2, 5, 6, 7], desk.notes("Drums")
        r = st.edit("delete_bars", from_bar=3, to_bar=4)
        assert r["verified"] and desk.markers == ["3. 1. 1.  0"] and sorted({n[0] // 1920 + 1 for n in desk.notes("Drums")}) == [2, 3, 4, 5]
        r = st.edit("copy_bars", from_bar=2, to_bar=3, to=8, insert=False)
        assert r["verified"] and sorted({n[0] // 1920 + 1 for n in desk.notes("Drums")}) == [2, 3, 4, 5, 8, 9], r
        r = st.edit("move_bars", from_bar=8, to_bar=9, to=2)
        assert r["verified"], r
        assert sorted({n[0] // 1920 + 1 for n in desk.notes("Drums")}) == [2, 3, 4, 5, 6, 7], desk.notes("Drums")
        count = len(desk.notes("Drums"))
        r = st.edit("copy_bars", from_bar=2, to_bar=2, to=12, tracks=["Drums"])
        assert r["verified"] and r["notes"] == {"Drums": 3} and len(desk.notes("Drums")) == count + 3, r
        dry = st.edit("delete_bars", from_bar=2, to_bar=3, dry_run=True)
        assert dry["dry_run"] and dry["notes_removed"] == 6 and len(desk.notes("Drums")) == count + 3
        long = C.ComposeOps(pm)
        long.write("Drums", bar=20, notes=[["C4", 2, 4, 90]], verify=False)  # bar 20 beat 3 .. bar 21 beat 3
        for kw, needle in ((dict(action="copy_bars", from_bar=21, to_bar=21, to=30), "cross the range edges"),
                           (dict(action="move_bars", from_bar=2, to_bar=5, to=3), "inside the bars to move"),
                           (dict(action="insert_bars", bar=2), "needs bar and bars"),
                           (dict(action="copy_bars", from_bar=2, to_bar=2, to=12, tracks=["Bass"]), "copies notes only"),
                           (dict(action="spin"), "action is one of")):
            try:
                st.edit(**kw)
            except ProjectError as e:
                assert needle in str(e), (needle, str(e))
            else:
                raise AssertionError(needle)
        r = st.edit("copy_bars", from_bar=21, to_bar=21, to=30, allow_split=True, insert=False)
        assert r["verified"] and r["notes_split"] == 1, r
    print("  song structure (insert / delete / copy / move bars, named markers, checked) OK")


def test_mixcheck() -> None:
    import tempfile

    import numpy as np
    from scipy import signal
    from scipy.io import wavfile

    from cubase_ai_bridge import mixcheck as M
    from cubase_ai_bridge.project import ProjectError, ProjectOps

    fs = 48000
    t = np.arange(fs * 4) / fs
    rng = np.random.default_rng(3)
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)

        def wav(name: str, x) -> Path:
            path = tmp / name
            wavfile.write(path, fs, np.stack([x, x], axis=1).astype(np.float32))
            return path

        # a 1 kHz sine lands in the 1 kHz third-octave band; PLR = true peak - loudness
        p = M.profile(wav("sine.wav", 0.5 * np.sin(2 * np.pi * 1000 * t)))
        assert max(range(len(M.CENTERS)), key=lambda i: p["bands_db"][i] or -999) == M.CENTERS.index(1000), p["bands_db"]
        assert p["plr_db"] == round(p["true_peak_dbtp"] - p["lufs"], 1) and p["correlation"] == 1.0
        # tonal balance: +6 dB in 60-250 Hz against the same noise is the main difference
        ref = signal.lfilter([0.049922035, -0.095993537, 0.050612699, -0.004408786],
                             [1, -2.494956002, 2.017265875, -0.522189400], rng.standard_normal(t.size))
        ref = 0.2 * ref / np.max(np.abs(ref))
        mix = ref + 2.0 * signal.sosfilt(signal.butter(2, [60, 250], "band", fs=fs, output="sos"), ref)
        c = M.compare(M.profile(wav("mix.wav", mix)), M.profile(wav("ref.wav", ref)))
        assert c["main_differences"][0].startswith("bass +") and c["tonal_balance"]["by_region_vs_rest_db"]["bass"] > 6, c
        assert abs(c["tonal_balance"]["by_region_vs_rest_db"]["presence"]) < 2 and c["loudness_lufs"]["difference"] > 0, c
        same = M.compare(M.profile(tmp / "ref.wav"), M.profile(tmp / "ref.wav"))
        assert same["main_differences"] == [] and same["loudness_lufs"]["difference"] == 0.0
        # masking: kick and bass share 63 Hz at similar levels; the hat lives elsewhere; a quiet overlap does not count
        lv = {n: [-95.0] * len(M.CENTERS) for n in ("kick", "bass", "hat", "pad")}
        for n, k, v in (("kick", 3, -10), ("kick", 4, -9), ("bass", 4, -12), ("bass", 5, -11), ("bass", 6, -10),
                        ("hat", 26, -20), ("hat", 27, -18), ("pad", 4, -40), ("pad", 15, -20)):
            lv[n][k] = v
        m = M.masking(lv)
        assert [(x["tracks"], x["from_hz"], x["to_hz"]) for x in m] == [(["kick", "bass"], 56, 71)], m

    # the Cubase side: export into .ai_mixchecks, history, reference, snapshot, stems with solo put back
    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        client = BridgeClient(transport_factory=fake)
        client.project_path = str(project / "AIBridge_Test.cpr")
        pm = ProjectOps(client, desk=FakeMediaDesk(fake, project))
        ops = pm._ops()
        checks = M.MixCheckOps(pm)
        refwav = Path(tmp_name) / "ref.wav"
        wavfile.write(refwav, fs, np.stack([0.1 * np.sin(2 * np.pi * 100 * t)] * 2, axis=1).astype(np.float32))
        r = checks.check(1, 3, reference=str(refwav), label="vorher")
        assert Path(r["file"]).parent == project / ".ai_mixchecks" / "audio" and r["mix"]["lufs"] == -23.0, r
        assert "vs_previous" not in r and r["vs_reference"]["loudness_lufs"]["reference"] is not None, r
        assert Path(r["saved"]).name.endswith("_vorher.json")
        ops.set_channel("Drums", solo=True)
        r = checks.check(1, 3, label="nachher", snapshot="mc1", stems=["Bass", "钢琴 Piano"])
        assert r["vs_previous"]["previous"] == "vorher" and r["vs_previous"]["lufs"] == 0.0, r["vs_previous"]
        assert Path(r["snapshot"]) == project / ".ai_snapshots" / "mc1.json", r
        tracks = r["stems"]["tracks"]
        assert set(tracks) == {"Bass", "钢琴 Piano"} and tracks["Bass"]["strongest_band"] == "1 kHz", tracks
        assert r["stems"]["masking"][0]["tracks"] == ["Bass", "钢琴 Piano"], r["stems"]["masking"]
        assert [x["name"] for x in ops.list_channels()["tracks"] if x["solo"]] == ["Drums"]  # solos put back
        left = sorted(f.name for f in (project / ".ai_mixchecks" / "audio").iterdir())
        assert len(left) == 2 and all(f.startswith("mixcheck_") for f in left), left  # stem files removed
        try:
            checks.check(1, None)
        except ProjectError as e:
            assert "both start and end" in str(e)
        else:
            raise AssertionError("start without end must fail")
    print("  mix check (balance vs reference, history, stems + masking) OK")


def test_samples_and_sounds() -> None:
    import tempfile

    import numpy as np
    from scipy.io import wavfile

    from cubase_ai_bridge import samples as SM
    from cubase_ai_bridge import sounds as SO

    fs = 44100
    rng = np.random.default_rng(5)

    def beat(bpm: float, beats: int) -> "np.ndarray":
        n = int(round(beats * 60 / bpm * fs))
        x = np.zeros(n)
        for b in range(beats * 2):
            i = int(b * 30 / bpm * fs)
            k = np.arange(min(3000, n - i))
            x[i:i + k.size] += (1.0 if b % 2 == 0 else 0.3) * np.exp(-k / 400) * np.sin(2 * np.pi * (55 if b % 4 == 0 else 1800) * k / fs)
        return 0.5 * x / np.max(np.abs(x))

    def chords(prog: list[list[int]], secs: float = 2.0) -> "np.ndarray":
        t = np.arange(int(secs * fs)) / fs
        x = np.concatenate([sum(np.sin(2 * np.pi * 440 * 2 ** ((m - 69) / 12) * t) for m in c) * np.exp(-t * 0.5) for c in prog])
        return 0.3 * x / np.max(np.abs(x))

    with tempfile.TemporaryDirectory() as tmp_name:
        root = Path(tmp_name) / "样本"
        (root / "Loops").mkdir(parents=True)
        files = {"Loops/dusty_85.wav": beat(85, 8), "Loops/fast_120.wav": beat(120, 16),
                 "am_keys.wav": chords([[57, 60, 64], [62, 65, 69], [64, 68, 71], [57, 60, 64]]),
                 "c_pad.wav": chords([[60, 64, 67], [65, 69, 72]], 3.0), "hit.wav": beat(120, 1)[: fs // 3],
                 "noise.wav": 0.2 * rng.standard_normal(fs * 3)}
        for rel, x in files.items():
            wavfile.write(root / rel, fs, np.stack([x, x], axis=1).astype(np.float32))
        (root / "notes.txt").write_text("not audio")
        a = SM.analyse(root / "Loops/dusty_85.wav")
        assert a["bpm"] == 85.0 and a["kind"] == "loop" and a["key"] is None, a
        assert SM.analyse(root / "Loops/fast_120.wav")["bpm"] == 120.0
        k = SM.analyse(root / "am_keys.wav")
        assert k["key"] == "A minor" and k["bpm"] is None and k["kind"] == "sustained", k
        assert SM.analyse(root / "c_pad.wav")["key"] == "C major"
        h = SM.analyse(root / "hit.wav")
        assert h["kind"] == "one-shot" and h["key"] is None and h["bpm"] is None, h
        n = SM.analyse(root / "noise.wav")
        assert n["bpm"] is None and n["key"] is None and n["centroid_hz"] > 3000, n
        assert SM.name_hints("Cymatics - 86 BPM A Min Piano") == {"bpm": 86.0, "key": "A minor"}
        assert SM.name_hints("170BPM_切片") == {"bpm": 170.0} and SM.name_hints("Kick Garage 2 V1") == {}
        assert SM.name_hints("Pad - C#") == {}  # no mode written: no key guessed
        assert [SM.drum_named(x) for x in ("D:/Drums/Cymbal/Cymbal Gothik 2.wav", "D:/Kick/Kick Davis 2.wav", "D:/鼓/底鼓 1.wav",
                                           "D:/Keys/Rhodes Am.wav", "D:/Loops/Tomorrow.wav")] == [True, True, True, False, False]
        wavfile.write(root / "Loops/flat_beat 100 BPM F#m.wav", fs, np.stack([beat(100, 8)] * 2, axis=1).astype(np.float32))
        named = SM.analyse(root / "Loops/flat_beat 100 BPM F#m.wav")
        assert named["bpm"] == 100.0 and named["bpm_source"] == "name" and named["key"] == "F# minor", named
        tail = 0.002 * np.sin(2 * np.pi * 55 * np.arange(fs * 3) / fs)
        long_kick = np.concatenate([beat(120, 1)[: fs // 3], tail])
        wavfile.write(root / "long_kick.wav", fs, np.stack([long_kick] * 2, axis=1).astype(np.float32))
        lk = SM.analyse(root / "long_kick.wav")
        assert lk["kind"] == "one-shot" and lk["key"] is None, lk  # a hit with a long, quiet tail
        assert [SM.parse_key(x) for x in ("Am", "A minor", "f#m", "Bb", "Eb major")] == \
            [(9, "minor"), (9, "minor"), (6, "minor"), (10, "major"), (3, "major")]

        idx = Path(tmp_name) / "samples.json"
        r = SM.index_folders([str(root)], path=idx)
        assert r["analysed"] == 8 and r["failed"] == 0 and r["files_in_index"] == 8, r
        assert SM.index_folders([str(root)], path=idx)["analysed"] == 0  # nothing changed: nothing analysed again
        (root / "noise.wav").unlink()
        assert SM.index_folders([str(root)], path=idx)["removed"] == 1

        def names(**kw):
            return [Path(x["file"]).name for x in SM.find(path=idx, **kw)["results"]]

        assert names(key="F#m", relative=False) == ["flat_beat 100 BPM F#m.wav"]
        assert names(bpm=84) == ["dusty_85.wav"] and names(bpm=60, bpm_tolerance=1) == ["fast_120.wav"]  # half time
        assert names(bpm=60, bpm_tolerance=1, half_double=False) == []
        assert names(key="C major") == ["c_pad.wav", "am_keys.wav"] and names(key="Am", relative=False) == ["am_keys.wav"]
        assert names(kind="one-shot") == ["hit.wav", "long_kick.wav"] and names(words="loops dusty") == ["dusty_85.wav"]
        assert names(max_s=4) == ["hit.wav", "long_kick.wav"]
        try:
            SM.index_folders([str(root / "nope")], path=idx)
        except ValueError as e:
            assert "not a folder" in str(e)
        else:
            raise AssertionError("a missing folder must fail")
        assert SM.find(path=Path(tmp_name) / "empty.json")["results"] == []

    # sound choices: named discrete parameters only
    params = [{"title": "Kit", "type": "discrete", "tag": 1}, {"title": "Style", "type": "discrete", "tag": 2},
              {"title": "Filter 1 Style", "type": "discrete", "tag": 3}, {"title": "VST_ProgramChange_0", "type": "discrete", "tag": 4},
              {"title": "Select Preset", "type": "continuous", "tag": 5}, {"title": "Kit Level", "type": "continuous", "tag": 6},
              {"title": "Preset", "type": "discrete", "tag": 7}]
    assert [p["title"] for p in SO.sound_parameters(params)] == ["Kit", "Style", "Preset"]

    class StubClient:
        def rows(self, op, **kw):
            return [{"d": d, "p": i / 3} for i, d in enumerate(("Dusty", "Velvet", "Phono"))] if kw["tag"] == 1 else []

    class StubDirect:
        c = StubClient()

        def _plugin_params(self, channel, insert):
            ref = type("Ref", (), {"label": lambda self: {"name": channel}})()
            return ref, {"slot": "instrument", "plugin_id": 9, "plugin": "BM-COZY"}, params[:1]

        def call(self, fn, *a):
            return "Velvet"

    r = SO.list_sounds(type("Ops", (), {"direct": StubDirect()})(), "Drums")
    assert r["sounds"] == [{"parameter": "Kit", "current": "Velvet", "count": 3, "options": ["Dusty", "Velvet", "Phono"]}], r
    assert "cubase_set_plugin_param" in r["how"]
    print("  samples (tempo / key / kind, index, search) + plug-in sound choices OK")


def test_analysis() -> None:
    import tempfile

    import numpy as np
    from scipy.io import wavfile

    from cubase_ai_bridge import analysis as A

    # the K-weighting filters at 48 kHz are the coefficient table of ITU-R BS.1770-4
    (b1, a1), (b2, a2) = A.k_weighting(48000)
    table = ([1.53512485958697, -2.69169618940638, 1.19839281085285], [1.0, -1.69065929318241, 0.73248077421585],
             [1.0, -2.0, 1.0], [1.0, -1.99004745483398, 0.99007225036621])
    for got, want in zip((b1, a1, b2, a2), table):
        assert all(abs(g - w) < 1e-8 for g, w in zip(got, want)), (got, want)

    def sine(db: float, secs: float, fs: int = 48000, f: float = 1000.0, phase: float = 0.0):
        t = np.arange(int(secs * fs)) / fs
        return 10 ** (db / 20) * np.sin(2 * np.pi * f * t + phase)

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)

        def stereo(name: str, x, fs: int = 48000, dtype=np.float32) -> str:
            path = tmp / name
            data = np.stack([x, x], axis=1)
            wavfile.write(path, fs, (data * 32767).astype(np.int16) if dtype == np.int16 else data.astype(dtype))
            return str(path)

        # EBU Tech 3341 case 1/2: stereo 1 kHz at -23 / -33 dBFS -> -23.0 / -33.0 LUFS (also at 44.1 kHz, int16)
        r = A.analyze(stereo("a.wav", sine(-23, 10)))
        assert r["loudness"]["integrated_lufs"] == -23.0 and r["loudness"]["loudness_range_lu"] == 0.0, r["loudness"]
        r = A.analyze(stereo("b.wav", sine(-33, 10, 44100), 44100, np.int16))
        assert r["loudness"]["integrated_lufs"] == -33.0 and r["format"] == {"encoding": "pcm", "channels": 2,
                                                                             "sample_rate": 44100, "bits": 16, "duration_s": 10.0}, r
        assert r["vs_targets"]["streaming (-14 LUFS, -1 dBTP)"]["gain_to_target_db"] == 19.0
        # EBU Tech 3342 case 1: 20 s at -20 dBFS then 20 s at -30 dBFS -> LRA 10 LU
        r = A.analyze(stereo("c.wav", np.concatenate([sine(-20, 20), sine(-30, 20)])))
        assert abs(r["loudness"]["loudness_range_lu"] - 10.0) <= 0.1, r["loudness"]
        # inter-sample peak: fs/4 sine at 45 degrees -> samples at -9.03 dBFS, true peak -6.02 dBTP
        r = A.analyze(stereo("d.wav", sine(-6.0206, 2, f=12000, phase=math.pi / 4)))
        assert r["peak"]["sample_peak_dbfs"] == -9.03 and abs(r["peak"]["true_peak_dbtp"] + 6.02) <= 0.2, r["peak"]
        assert r["stereo"]["correlation"] == 1.0 and r["stereo"]["side_to_mid_db"] is None
        # the band energy follows the tone; silence has no loudness
        r = A.analyze(stereo("e.wav", sine(-20, 3, f=100)))
        assert max(r["spectrum"]["bands"], key=lambda b: b["share_pct"])["band"] == "bass", r["spectrum"]
        r = A.analyze(stereo("f.wav", np.zeros(48000)))
        assert r["loudness"]["integrated_lufs"] is None and "vs_targets" not in r and r["peak"]["sample_peak_dbfs"] is None
        try:
            (tmp / "g.wav").write_bytes(b"not audio")
            A.analyze(tmp / "g.wav")
        except ValueError as e:
            assert "not a WAV" in str(e)
        else:
            raise AssertionError("garbage must fail")
    print("  audio analysis (BS.1770 / EBU test signals) OK")


def test_new_project_reports_closed() -> None:
    import tempfile

    from cubase_ai_bridge.project import ProjectOps

    fake = FakeCubase()
    desk = FakeDesk(fake)
    pm = ProjectOps(BridgeClient(transport_factory=fake), desk=desk)
    with tempfile.TemporaryDirectory() as tmp:
        template = Path(tmp) / "template.cpr"
        template.write_bytes(b"cpr")
        r = pm.new_project("测试曲01", folder=str(Path(tmp) / "测试曲01"), template=str(template))
        assert (Path(tmp) / "测试曲01" / "测试曲01.cpr").is_file()
    assert r["closed"] == [{"project": "AIBridge_Test", "closed": True, "unsaved_changes": None}], r
    assert r["steps"][0] == "closed: AIBridge_Test" and r["open_projects"] == ["测试曲01"], r
    print("  new project lists the projects it closed OK")


def test_reload_and_timeout() -> None:
    fake, ops = make()
    fake.tracks.append("Strings")
    fake.v.update({("ch", 3, k): 0 for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel")})
    fake.emit({"t": "online", "ver": "1.0.0"})
    ops.c.ensure()
    assert ops.resolve("Strings").i == 3
    silent = BridgeClient(transport_factory=lambda on_data: type("T", (), {"send": lambda s, d: None, "close": lambda s: None})())
    try:
        silent.ensure()
    except BridgeTimeout as e:
        assert "did not answer" in str(e)
    else:
        raise AssertionError("silent script must time out")
    print("  reload + timeout OK")


def test_tool_layer() -> None:
    env = json.loads(asyncio.run(handle_bridge_tool("cubase_search_commands", {"query": "duplicate tracks"}))[0].text)
    assert env["ok"] and any(c["name"] == "Project/Duplicate Tracks" for c in env["observed"]["commands"])

    def failing(name, args):
        raise OpError("nope", {"x": 1})

    env = json.loads(asyncio.run(handle_bridge_tool("cubase_list_channels", {}, run=failing))[0].text)
    assert env["ok"] is False and env["error"] == "nope" and env["observed"]["details"] == {"x": 1}

    # The stdio entry point, through the handlers it registered with the MCP SDK.
    from mcp import types

    from cubase_ai_bridge import server
    from cubase_ai_bridge.tools import BRIDGE_TOOLS

    async def list_and_call() -> tuple[list[str], types.CallToolResult, types.CallToolResult]:
        listed = (await server.app.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))).root
        call = server.app.request_handlers[types.CallToolRequest]

        def req(name: str, arguments: dict) -> types.CallToolRequest:
            return types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments))

        found = (await call(req("cubase_search_commands", {"query": "duplicate tracks"}))).root
        unknown = (await call(req("transport_play", {}))).root
        return [t.name for t in listed.tools], found, unknown

    names, found, unknown = asyncio.run(list_and_call())
    assert names == [t.name for t in BRIDGE_TOOLS] and len(set(names)) == len(names), names
    assert all(n.startswith("cubase_") for n in names), names
    assert {"cubase_set_channel", "cubase_set_plugin_param", "cubase_run_command"} <= set(names)
    env = json.loads(found.content[0].text)
    assert not found.isError and env["ok"] and env["observed"]["commands"], env
    assert unknown.isError and "unknown tool" in unknown.content[0].text, unknown
    print(f"  tool layer OK ({len(names)} tools in server)")


def test_automation() -> None:
    from cubase_ai_bridge import automation as A
    from cubase_ai_bridge.arrangement import PPQ, TempoMap
    from cubase_ai_bridge.project import ProjectError, ProjectOps

    tm = TempoMap([(0, 120)])
    bar = tm.bar_start
    assert A.position_ticks(tm, 2.5) == bar(2) + 2 * PPQ and A.position_ticks(tm, "3. 2. 1.  0") == bar(3) + PPQ
    assert A.position_ticks(tm, "2.25") == bar(2) + PPQ
    for bad in (0.5, "soon", True):
        try:
            A.position_ticks(tm, bad)
            raise AssertionError(bad)
        except A.AutomationError:
            pass
    assert [A.length_ticks(tm, x) for x in ("1/4", "1/8T", "1/8.", "1/1", "2 bars", 1)] == [480, 160, 360, 1920, 3840, 1920]
    assert A.display_number("1.50 kHz") == 1500 and A.display_number("100 Hz") == 100 and A.display_number("-6.0 dB") == -6
    spots = [A.sample_at(k, 8) for k in range(8)]
    assert all(k / 8 < x < (k + 1) / 8 for k, x in enumerate(spots)), spots
    assert len({round((x * 8) % 0.5, 3) for x in spots}) >= 6  # different phases against a two-beat LFO

    one = lambda v: float(v)  # noqa: E731 - values already 0..1
    a, b = bar(2), bar(4)
    ramp = A.make_curve({"ramp": {"from": 0.2, "to": 1.0}}, tm, a, b, one)
    assert ramp.at(a) == 0.2 and abs(ramp.at((a + b) / 2) - 0.6) < 1e-9 and ramp.at(b + 999) == 1.0
    ease = A.make_curve({"ramp": {"from": 0, "to": 1, "shape": "ease_in"}}, tm, a, b, one)
    assert abs(ease.at((a + b) / 2) - 0.25) < 1e-9
    lfo = A.make_curve({"lfo": {"min": 0.2, "max": 0.8, "period": "1/2"}}, tm, a, b, one)
    assert abs(lfo.at(a) - 0.2) < 1e-9 and abs(lfo.at(a + PPQ) - 0.8) < 1e-9 and abs(lfo.at(a + 2 * PPQ) - 0.2) < 1e-9
    sq = A.make_curve({"lfo": {"min": 0, "max": 1, "period": "1/4", "wave": "square"}}, tm, a, b, one)
    assert sq.at(a + 100) == 1.0 and sq.at(a + 300) == 0.0 and (a + 240, 0.0) in sq.breakpoints
    assert sq.span(a + 200, a + 280) == (0.0, 1.0)  # both sides of a jump
    steps = A.make_curve({"steps": {"values": [0, 1, 0.5], "every": "1/8"}}, tm, a, b, one)
    assert [steps.at(a + 240 * n + 10) for n in range(4)] == [0, 1, 0.5, 0]
    pts = A.make_curve({"points": [[2, 0], [3, 1], [3.5, 0.5]]}, tm, a, b, one)
    assert pts.at(a) == 0 and abs(pts.at(bar(2) + 960) - 0.5) < 1e-9 and pts.at(b) == 0.5
    held = A.make_curve({"points": [[2, 0], [3, 1]], "interpolation": "hold"}, tm, a, b, one)
    assert held.at(bar(3) - 1) == 0 and held.at(bar(3)) == 1
    for spec, discrete in (({"ramp": {"from": 0, "to": 1}}, True), ({"lfo": {"min": 0, "max": 1}}, True),
                           ({"ramp": {"from": 0, "to": 1}, "lfo": {"min": 0, "max": 1}}, False), ({}, False),
                           ({"points": [[2, 0, 1]]}, False), ({"steps": {"values": []}}, False)):
        try:
            A.make_curve(spec, tm, a, b, one, discrete)
            raise AssertionError(spec)
        except A.AutomationError:
            pass

    # The insert viewer slot that follows the parameter, whatever the slots are called.
    ops = ViewerStubOps([[None, 11, None, 12], [12, 13, 99, None], [None, None, None, None]])
    auto = A.AutomationOps.__new__(A.AutomationOps)
    auto.Error = ProjectError
    lane = A.Lane("plugin", "StudioEQ FreqML", "isp", 0, "v", obj=1, tag=13, spec={"_slot": 0, "_title": "FreqML", "_plugin": "StudioEQ"})
    auto._viewer(ops, lane)
    assert lane.i == 1 and ops.page == 1 and ops.values[13] == 0.25, (lane.i, ops.page, ops.values)
    lane.tag, lane.i = 77, 0
    try:
        auto._viewer(ops, lane)
        raise AssertionError("a parameter on no page")
    except ProjectError as e:
        assert "remote-control pages" in str(e)
    lane.tag, lane.spec = 12, dict(lane.spec, _plugin="Other")
    try:
        auto._viewer(ops, lane)
        raise AssertionError("another plug-in in the slot")
    except ProjectError as e:
        assert "shows 'StudioEQ'" in str(e)

    # Writing on a fake Cubase: real-time passes at 240 BPM (a bar a second), shortened waits.
    saved = (A.PREROLL_S, A.RELEASE_S, A.SETTLE_S)
    A.PREROLL_S, A.RELEASE_S, A.SETTLE_S = 0.25, 0.05, 0.01
    try:
        fake = FakeCubase(da=True)
        am = FakeAutomation(fake)
        pm = ProjectOps(BridgeClient(transport_factory=fake), desk=FakeDesk(fake))
        ao = A.AutomationOps(pm)
        ao.arr.tempo_map = lambda ops: (am.tm, "test")
        fake.times["pos"] = "1. 1. 1.  0"
        am.pos = am.tm.parse_position("5. 2. 1.  0")

        plan = ao.write("Bass", parameter="volume", ramp={"from": -40, "to": 0}, from_bar=2, to_bar=2, dry_run=True)
        assert plan["dry_run"] and plan["lanes"][0]["start_value"] == -40 and am.puts == 0, plan

        r = ao.write("Bass", parameter="volume", ramp={"from": -40, "to": 0}, from_bar=2, to_bar=2)
        lane = r["lanes"][0]
        assert r["ok"] and r["passes"] == 1 and lane["verify"]["ok"] and lane["values_sent"] > 20, r
        assert lane["start_value"] == -40 and lane["end_value"] == 0 and lane["verify"]["max_error"] < 0.02, lane
        assert am.tm.position(round(am.pos)) == "5. 2. 1.  0", "the cursor is put back"
        vol = am.points[(500, 1025)]
        assert bar(2) - 60 <= vol[0][0] < bar(2) + 30 and vol[-1][0] < bar(3) and am.da._param(500, 4013).p == 0, vol[:2]
        assert am.da._param(500, 4014).p == 1 and "the main output was muted while playing" in r["notes"]
        assert am.da._param(9000, 1027).p == 0, "the main output is unmuted again"

        r = ao.write("钢琴 Piano", lanes=[{"parameter": "high_cut", "points": [[3, 18000], [3.5, 600], [4, 18000]]},
                                         {"parameter": "mute", "steps": {"values": [0, 1], "every": "1/8"}}],
                     from_bar=3, to_bar=3)
        assert r["ok"] and [ln["verify"]["ok"] for ln in r["lanes"]] == [True, True], r
        assert "the high cut filter was off: switched on" in r["notes"] and fake.selected == 1, r
        hc = am.points[(620, 4206)]
        assert len(hc) > 10 and abs(hc[0][0] - bar(3)) < 60, hc[:2]

        rd = ao.read("Bass", 2, 2, "1/4", parameter="volume")
        vals = [row[1] for row in rd["values"][1:]]
        assert rd["ok"] and len(vals) == 4 and vals == sorted(vals) and vals[0] < -30 and rd["read_was_on"] is True, rd
        assert am.tm.position(round(am.pos)) == "5. 2. 1.  0"

        for kwargs, words in (
            ({"parameter": "send_level", "send": 1, "points": [[2, 0], [3, -6]]}, "goes nowhere"),
            ({"parameter": "quick_control", "index": 1, "ramp": {"from": 0, "to": 1}, "from_bar": 2, "to_bar": 2}, "no parameter assigned"),
            ({"parameter": "eq_gain", "points": [[2, 0], [3, 6]]}, "needs band"),
            ({"parameter": "volume", "ramp": {"from": 0, "to": -6}}, "from_bar and to_bar"),
            ({"parameter": "volume", "ramp": {"from": 0, "to": 99}, "from_bar": 2, "to_bar": 2}, "outside its range"),
            ({"parameter": "volume", "points": [[3, 0], [2, -6]], "from_bar": 3, "to_bar": 2}, "ends before it starts"),
            ({"parameter": "loudness", "ramp": {"from": 0, "to": 1}, "from_bar": 2, "to_bar": 2}, "parameter is one of"),
            ({"parameter": "plugin", "insert": 1, "ramp": {"from": 0, "to": 1}, "from_bar": 2, "to_bar": 2}, "insert"),
        ):
            try:
                ao.write("Bass", **kwargs)
                raise AssertionError(kwargs)
            except ProjectError as e:
                assert words in str(e), (kwargs, str(e))

        am.records = False  # e.g. Trim mode: nothing lands where verify looks; one retry, then a hint
        r = ao.write("Bass", parameter="volume", points=[[2, -6], [3, -6]])
        assert not r["ok"] and r["passes"] == 2 and "automation mode" in r["hint"] and r["lanes"][0]["verify"]["mismatches"], r
        am.records = True
        fake.v[("tr", 0, "play")] = 1
        fake.emit(fake.value_event("tr", 0, "play", "p"))
        time.sleep(0.05)
        try:
            ao.write("Bass", parameter="volume", points=[[2, -6], [3, -6]])
            raise AssertionError("writes while playing")
        except ProjectError as e:
            assert "stop the transport" in str(e)
    finally:
        A.PREROLL_S, A.RELEASE_S, A.SETTLE_S = saved
    print("  automation OK (curves, viewer slots, write + verify + retry, read, errors)")


def _cpr_member(name: str) -> bytes:
    raw = name.encode("ascii") + b"\x00"
    return struct.pack(">I", len(raw)) + raw


def _cpr_int(name: str, value: int) -> bytes:
    return _cpr_member(name) + b"\x00\x01" + struct.pack(">q", value)


def _cpr_bin(name: str, data: bytes) -> bytes:
    return _cpr_member(name) + b"\x00\x02\x00\x07" + struct.pack(">I", len(data)) + data


def _cpr_box(name: str, *children: bytes) -> bytes:
    return _cpr_member(name) + b"\x00\x02\x00\x06" + struct.pack(">I", len(children)) + b"".join(children)


def _cpr_str(name: str, text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    return _cpr_member(name) + b"\x00\x08" + struct.pack(">I", len(raw)) + raw


def _vstpreset(class_id: str, chunks: dict[str, bytes]) -> bytes:
    body = b"".join(chunks.values())
    head = b"VST3" + struct.pack("<i", 1) + class_id.encode("ascii") + struct.pack("<q", 48 + len(body))
    entries, off = b"", 48
    for tag, data in chunks.items():
        entries += tag.encode("ascii") + struct.pack("<qq", off, len(data))
        off += len(data)
    return head + body + b"List" + struct.pack("<i", len(chunks)) + entries


def test_round2() -> None:
    import numpy as np

    from cubase_ai_bridge import arrangement as AR
    from cubase_ai_bridge import audioedit as AE
    from cubase_ai_bridge import chords as CH
    from cubase_ai_bridge import mastertrack as MT
    from cubase_ai_bridge import presets as PR
    from cubase_ai_bridge.projectfile import CprPatch, ProjectFileError, int_values

    # tempo ramps: linear in ticks, exact seconds (Cubase: 134 -> 100 over 4 bars plays 8.2636 s)
    tm = AR.TempoMap([(0, 134), (7680, 100, True)])
    assert tm.bpm_at(3840) == 117.0 and tm.bpm_at(9000) == 100.0
    assert abs(tm.ticks_to_seconds(7680) - 8.263612629538) < 1e-9, tm.ticks_to_seconds(7680)
    for t in (0, 999, 3840, 7680, 12000):
        assert abs(tm.seconds_to_ticks(tm.ticks_to_seconds(t)) - t) < 1e-6
    assert tm.changes()["tempo"] == [{"position": "5. 1. 1.  0", "bpm": 100.0, "ramp": True}]
    assert AR.TempoMap([(0, 120), (0, 90)]).bpm == 90  # the later event at a tick wins

    # master track file: parse (active tracks only), write, plan
    smt = MT.master_xml([(0, 128.0, False), (7680, 90.0, True)], [(1, 4, 4), (7, 6, 8)])
    m = MT.parse_master(smt)
    assert m["tempos"] == [(0, 128.0, False), (7680, 90.0, True)] and m["signatures"] == [(1, 4, 4), (7, 6, 8)], m
    d = MT.describe(m)
    assert d["time_signature_changes"] == [{"position": "7. 1. 1.  0", "signature": "6/8"}], d
    cur = {"tempos": [(0, 134.0, False)], "signatures": [(1, 4, 4)]}
    p = MT.plan(cur, tempo=[{"bar": 1, "bpm": 90}, {"bar": 9, "bpm": 120, "ramp": True},
                            {"position": "17. 3. 1.  0", "bpm": 70}], signature=[{"bar": 5, "signature": "3/4"}])
    assert p["tempos"] == [(0, 90.0, False), (13440, 120.0, True), (25920, 70.0, False)], p  # bar 9 after 4 bars of 3/4
    assert p["signatures"] == [(1, 4, 4), (5, 3, 4)] and p["notes"] == ["bar 1 keeps 4/4"], p
    assert MT.plan(cur, tempo=100)["tempos"] == [(0, 100.0, False)]
    merged = MT.plan({"tempos": p["tempos"], "signatures": p["signatures"]}, tempo=[{"bar": 9, "bpm": 125}], mode="merge")
    assert merged["tempos"][1] == (13440, 125.0, False) and len(merged["tempos"]) == 3
    assert MT.plan(cur, signature="4/4", tempo=None)["signatures"] == [(1, 4, 4)]
    assert MT.plan(cur, signature=[{"bar": 3, "signature": "4/4"}])["signatures"] == [(1, 4, 4)]  # no change dropped
    assert MT.compare({"tempos": p["tempos"], "signatures": p["signatures"]}, {"tempos": p["tempos"], "signatures": p["signatures"]}) == []
    assert MT.compare({"tempos": [(0, 90.0, False)], "signatures": [(1, 4, 4)]},
                      {"tempos": [(0, 90.004, False)], "signatures": [(1, 4, 4)]}) == []
    assert MT.compare({"tempos": [(0, 90.0, False)], "signatures": [(1, 4, 4)]},
                      {"tempos": [(0, 91.0, False)], "signatures": [(1, 3, 4)]})
    for bad in (dict(tempo=500), dict(signature="5/3"), dict(tempo=[{"bar": 0, "bpm": 100}]), dict()):
        try:
            MT.plan(cur, **bad)
            raise AssertionError(bad)
        except MT.TempoError:
            pass

    # chord names from notes (lowest = bass), duplicates from Chords to MIDI dropped
    assert [CH.chord_name(k) for k in ([45, 52, 55, 60], [38, 54, 57, 60], [43, 54, 59, 62], [36, 53, 55, 60],
                                       [52, 60, 64, 67], [48, 52, 55, 59, 62], [47, 50, 53, 57], [48, 52, 58])] == \
        ["Am7", "D7", "Gmaj7", "Csus4", "C/E", "Cmaj9", "Bm7b5", "C7"]  # the last without its fifth
    assert CH.same_chord("D7/F#", "D7") and not CH.same_chord("Am7", "C6") and CH.chord_name([]) is None
    rows = CH.chords_from_notes([{"start": 0, "end": 1920, "key": k} for k in (36, 36, 52, 55, 60, 60)] +
                                [{"start": 1920, "end": 3840, "key": k} for k in (41, 57, 60, 65)])
    assert [(r["start"], r["keys"], r["name"]) for r in rows] == [(0, [36, 52, 55, 60], "C"), (1920, [41, 57, 60, 65], "F")], rows

    # audio processing: pitch / tape speed / stretch keep what they promise
    sr = 48000
    t = np.arange(sr * 2) / sr
    x = np.stack([0.5 * np.sin(2 * np.pi * 440 * t)] * 2, axis=1)

    def f0(y: Any) -> float:
        seg = y[len(y) // 4:len(y) // 4 + 32768, 0] * np.hanning(32768)
        return float(np.argmax(np.abs(np.fft.rfft(seg)))) * sr / 32768

    y = AE.pitch_shift(x, -3)
    assert len(y) == len(x) and abs(f0(y) - 440 * 2 ** (-3 / 12)) < 3, f0(y)
    y = AE.stretch(x, 1.5)
    assert len(y) == 3 * sr and abs(f0(y) - 440) < 3
    y = AE.resample(x, 2.0)
    assert len(y) == 4 * sr and abs(f0(y) - 220) < 3
    y, done = AE.process(x, sr, [{"speed": 0.8}, {"lowpass_hz": 3000}, {"bitcrush": 8}, {"downsample_hz": 11025},
                                 {"normalize_db": -1}, {"reverse": True}, {"gain_db": -6}])
    assert len(y) == round(len(x) / 0.8) and abs(20 * math.log10(np.max(np.abs(y))) + 7) < 0.01, done
    assert done[0].startswith("speed x0.8") and done[-1] == "gain -6.0 dB", done
    y, used = AE.chop(x, sr, [0, 24000, 48000, 72000, 96000], "1 1 r3 - 4")
    assert len(y) == 5 * 24000 and used == ["1", "1", "r3", "-", "4"] and np.max(np.abs(y[72000:96000])) == 0
    for bad in ([{"pitch": 30}], [{"speed": 9}], [{"lowpass_hz": 30000}], [{"what": 1}], [{"gain_db": 1, "reverse": 1}],
                [{"chop": {"pattern": "1 9"}}]):
        try:
            AE.process(x, sr, bad, lambda grid, n: [0, n // 2, n])
            raise AssertionError(bad)
        except AE.AudioEditError:
            pass

    # project file patching: runtime IDs locate send slots, outputs, own buses and plug-in states
    slot1 = _cpr_box("Slot", _cpr_int("RuntimeID", 102), _cpr_int("On", 0),
                     _cpr_box("Output", _cpr_int("Value", 0)), _cpr_box("Panner", _cpr_int("RuntimeID", 103)))
    slot2 = _cpr_box("Slot", _cpr_int("RuntimeID", 104), _cpr_box("Output", _cpr_int("Value", 7)))
    plugin = _cpr_box("Plugin", _cpr_box("Plugin UID", _cpr_str("GUID", "ABCDEF0123456789ABCDEF0123456789")),
                      _cpr_bin("audioComponent", b"STATE"), _cpr_bin("editController", b"CTL"),
                      _cpr_str("IDString", "ABCDEF0123456789ABCDEF0123456789-0"),
                      _cpr_box("Quick Control", _cpr_str("IDString", "Quick Controls"), _cpr_int("RuntimeID", 301)),
                      _cpr_int("RuntimeID", 300))
    ch1 = _cpr_box("DeviceAttributes", _cpr_int("RuntimeID", 100), plugin, _cpr_box("SendFolder", _cpr_int("RuntimeID", 101), slot1, slot2),
                   _cpr_box("OwnInputBus", _cpr_str("Name", "Lead"), _cpr_int("Bus UID", 40)),
                   _cpr_box("OutputBusValue", _cpr_int("Value", 31)))
    ch2 = _cpr_box("DeviceAttributes", _cpr_int("RuntimeID", 200),
                   _cpr_box("OwnInputBus", _cpr_str("Name", "Verb"), _cpr_int("Bus UID", 45)),
                   _cpr_box("OutputBusValue", _cpr_int("Value", 31)))
    data = b"RIFF\x00\x00\x00\x00NUND" + ch1 + ch1 + ch2  # instrument channels are stored twice
    patch = CprPatch(data, {100, 200})
    assert patch.own_bus(200) == 45 and patch.own_bus(100) == 40
    assert patch.set_send(102, {102, 104}, 45, "Lead send 1") == [0, 0]  # both copies
    assert patch.set_output(100, 45, "Lead output") == [31, 31]
    assert patch.set_send(104, {102, 104}, 45, "Lead send 2") == [7, 7]
    vals = int_values(patch.b, "Value")
    assert [v for _, v in vals].count(45) == 6 and len(patch.b) == len(data), vals
    try:
        patch.set_send(999, {102, 104}, 45, "nothing")
        raise AssertionError("an unknown slot was patched")
    except ProjectFileError:
        pass
    one = CprPatch(b"RIFF\x00\x00\x00\x00NUND" + ch1 + ch2, {100, 200})
    st = one.plugin_state(300, "abcdef0123456789abcdef0123456789")
    assert one.blob(st["audioComponent"]) == b"STATE" and one.blob(st["editController"]) == b"CTL"
    one.set_blob(st["audioComponent"], b"NEWST", "state")
    assert one.blob(st["audioComponent"]) == b"NEWST"
    try:
        one.set_blob(st["audioComponent"], b"LONGER STATE", "state")
        raise AssertionError("a longer state was written")
    except ProjectFileError:
        pass
    try:
        one.plugin_state(300, "00000000000000000000000000000000")
        raise AssertionError("another plug-in's state matched")
    except ProjectFileError:
        pass

    # .vstpreset files
    vp = _vstpreset("ABCDEF0123456789ABCDEF0123456789", {"Comp": b"STATE", "Cont": b"CTL"})
    info = PR.read_vstpreset(vp)
    assert info["class_id"] == "ABCDEF0123456789ABCDEF0123456789" and info["chunks"] == {"Comp": b"STATE", "Cont": b"CTL"}
    try:
        PR.read_vstpreset(b"nope" * 20)
        raise AssertionError("not a preset")
    except ProjectFileError:
        pass
    assert PR.safe_name('a/b:c?') == "a_b_c_"

    # DAWproject: a split audio event (inner clip placed earlier, outer playStart), fades, a MIDI track also in
    # the DAWproject file (its notes come once, from the MIDI file)
    xml = """<Project><Transport><Tempo value="120"/><TimeSignature numerator="4" denominator="4"/></Transport>
    <Structure><Track id="t1" name="Loop" contentType="audio"/><Track id="t2" name="Keys" contentType="notes"/></Structure>
    <Arrangement><Lanes timeUnit="seconds">
      <Lanes track="t1"><Clips>
        <Clip time="4" duration="2" playStart="2" fadeTimeUnit="seconds" fadeInTime="0.25" fadeOutTime="0.5" name="Loop">
          <Clips><Clip contentTimeUnit="seconds" time="0" duration="8"><Audio duration="8"><File path="audio/loop.wav"/></Audio></Clip></Clips>
        </Clip></Clips></Lanes>
      <Lanes track="t2"><Clips><Clip time="0" duration="2" name="Keys"><Notes><Note time="0" duration="0.5" key="60" vel="0.8"/></Notes></Clip></Clips></Lanes>
    </Lanes></Arrangement></Project>"""
    dp = AR.DawProject(xml)
    loop = next(t for t in dp.tracks if t["name"] == "Loop")["clips"][0]
    assert loop["source_offset_s"] == 2.0 and loop["audio_s"] == 2.0 and loop["fade_in_s"] == 0.25 and loop["fade_out_s"] == 0.5, loop
    midi = {"tempo": AR.TempoMap([(0, 120)]), "markers": [], "tracks": [
        {"name": "Keys", "notes": [{"start": 0, "end": 480, "key": 60, "vel": 100, "channel": 0}], "events": []}]}
    r = AR.summarize(dp, midi, dp.tempo, [("Loop", "audio"), ("Keys", "midi")], notes="all")
    keys = next(t for t in r["tracks"] if t["name"] == "Keys")
    assert keys["type"] == "midi" and keys["note_count"] == 1 and len([t for t in r["tracks"] if t["name"] == "Keys"]) == 1, r
    loop_row = next(t for t in r["tracks"] if t["name"] == "Loop")["clips"][0]
    assert loop_row["fade_in_s"] == 0.25 and loop_row["source_offset_s"] == 2.0, loop_row
    print("  round 2 OK (tempo ramps + tempo track, chord names, audio processing, project-file routing / plug-in "
          "states, presets, split audio events)")


def test_round3() -> None:
    import numpy as np

    from cubase_ai_bridge import arrangement as AR
    from cubase_ai_bridge import audioedit as AE
    from cubase_ai_bridge import controllers as CT
    from cubase_ai_bridge.compose import ComposeError
    from cubase_ai_bridge.midiedit import transform

    # controller lanes and pedalling (bar positions, 480 ticks per quarter)
    tm = AR.TempoMap([(0, 90)])
    ev, info = CT.build_events([{"cc": "mod", "ramp": {"from": 0, "to": 127}, "from_bar": 1, "to_bar": 2},
                                {"pitchbend": True, "points": [[1, 0], [1.5, 2], [2, 0]]}],
                               "chords", tm, 0, 7680, [0, 1920, 3840, 5760])
    pedal = [(t, m.value) for t, m in ev if m.type == "control_change" and m.control == 64]
    assert pedal == [(1, 127), (1920, 0), (1940, 127), (3840, 0), (3860, 127), (5760, 0), (5780, 127), (7679, 0)], pedal
    mod = [(t, m.value) for t, m in ev if m.type == "control_change" and m.control == 1]
    assert mod[0] == (0, 0) and mod[-1] == (3839, 127) and all(b[1] >= a[1] for a, b in zip(mod, mod[1:])), mod[-3:]
    bend = [m.pitch for _, m in ev if m.type == "pitchwheel"]
    assert max(bend) == 8191 and bend[0] == 0 and bend[-1] == 0, (max(bend), bend[0], bend[-1])
    assert [i["lane"] for i in info][0] == "CC1" and info[-1]["pedal_changes"] == 3
    bars = [(t, m.value) for t, m in CT.sustain_events("bar", AR.TempoMap([(0, 120)], [(0, 4, 4), (3840, 3, 4)]), 0, 6720)]
    assert [t for t, v in bars if v == 0] == [1920, 3840, 5280, 6719], bars
    assert CT.lane_key(ev[0][1])[0] in ("cc", "pitchbend")
    assert CT.missing_events(ev, ev) == [] and len(CT.missing_events(ev, ev[1:])) == 1
    for bad in ([{"cc": "nope", "ramp": {"from": 0, "to": 1}}], [{"ramp": {"from": 0, "to": 1}}], [{"cc": 1}]):
        try:
            CT.build_events(bad, None, tm, 0, 1920)
            raise AssertionError(bad)
        except ComposeError:
            pass
    try:
        CT.build_events(None, "chords", tm, 0, 1920, [])
        raise AssertionError("chord pedalling without chords")
    except ComposeError:
        pass

    # swing quantize: every second grid step moves late
    n = [{"start": s, "end": s + 100, "key": 60, "vel": 90, "channel": 0} for s in (0, 115, 250, 365, 480)]
    assert [x["start"] for x in transform(n, quantize="1/16")] == [0, 120, 240, 360, 480]
    assert [x["start"] for x in transform(n, quantize="1/16", swing=66)] == [0, 158, 240, 398, 480]

    # fitting, tape stop / start
    sr = 48000
    x = np.ones((sr, 2)) * 0.5
    timing = {"bars_s": lambda b: 2.0 * b, "length_s": lambda v: 0.5, "bpm": 120.0}
    y, done = AE.process(x, sr, [{"fit_bars": {"bars": 1, "mode": "speed"}}], None, timing)
    assert len(y) == 2 * sr and "tape speed x0.500" in done[0], done
    y, done = AE.process(x, sr, [{"fit_bpm": 90}], None, timing)
    assert len(y) == round(sr * 0.75) and "90 -> 120 BPM" in done[0], done
    y = AE.tape(np.arange(1000, dtype=float)[:, None].repeat(2, 1), 400, stop=True)
    assert len(y) == 1000 and y[599, 0] == 599 and abs(y[-1, 0] - 799) < 1.5, y[-1]  # half the tail is played
    y = AE.tape(np.arange(1000, dtype=float)[:, None].repeat(2, 1), 400, stop=False)
    assert len(y) == 1000 and y[0, 0] == 0 and abs(y[399, 0] - 199) < 1.5, y[399]
    try:
        AE.process(x, sr, [{"fit_bars": 1}])
        raise AssertionError("fit_bars without tempo")
    except AE.AudioEditError:
        pass
    # harmony of written notes: key, chords per window, Roman numerals, drum tracks left out
    from cubase_ai_bridge import harmony as HA
    from cubase_ai_bridge.compose import build

    def track(name: str, chords: str, bass: str | None = None, **kw: Any) -> dict[str, Any]:
        p = build(chords=chords, bass=bass, play_chords=bass is None, **kw)
        return {"name": name, "notes": [{"start": round(s * 480), "end": round((s + ln) * 480), "key": k, "vel": v,
                                         "channel": 0} for s, ln, k, v in p["notes"]]}

    r = HA.analyze([track("Keys", "C Am F G"), track("Bass", "C Am F G", bass="roots"),
                    {"name": "Drums", "notes": [{"start": 0, "end": 100, "key": 36, "vel": 100, "channel": 0}]}],
                   tm, 0, 7680)
    assert r["key"]["key"] == "C major" and r["excluded"] == ["Drums"], r["key"]
    assert [(c["chord"], c["roman"]) for c in r["chords"]] == [("C", "I"), ("Am", "vi"), ("F", "IV"), ("G", "V")], r["chords"]
    r = HA.analyze([track("Keys", "Am7 Fmaj7 Cmaj7 G", style="arp")], tm, 0, 7680)
    # without a bass track the lowest arpeggio note is the bass: inversions come out as slash chords
    assert [c["chord"] for c in r["chords"]] == ["Am7", "Fmaj7/A", "Cmaj7/B", "G/B"], r["chords"]
    r = HA.analyze([track("Keys", "Dm7:2 G7:2 Cmaj7")], tm, 0, 3840, per="half")
    assert [c.get("roman") for c in r["chords"]] == ["ii7", "V7", "Imaj7"], r["chords"]
    assert HA.key_of([0.0] * 12) is None and HA.roman("F#m", {"tonic": 0, "mode": "major"}) is None

    # audio -> MIDI on synthetic tones (5 harmonics): a legato melody and two chords
    from cubase_ai_bridge import audiomidi as AM

    def tone(m: int, dur: float, amp: float = 0.3) -> Any:
        f = 440 * 2 ** ((m - 69) / 12)
        tt = np.arange(int(sr * dur)) / sr
        return sum(amp / h * np.sin(2 * np.pi * f * h * tt) for h in range(1, 6)) * np.minimum(1, tt / 0.01)

    mel = np.concatenate([tone(m, 0.45) for m in (57, 60, 64, 62, 60)])
    found = AM.melody(np.stack([mel, mel], 1), sr)
    assert [n["key"] for n in found] == [57, 60, 64, 62, 60], found
    assert all(abs(n["start_s"] - 0.45 * k) < 0.03 for k, n in enumerate(found)), [round(n["start_s"], 3) for n in found]
    chords_audio = np.concatenate([sum(tone(m, 2.0, 0.15) for m in (45, 57, 60, 64, 67)),
                                   sum(tone(m, 2.0, 0.15) for m in (38, 62, 65, 69, 72))])
    rows = AM.chords_per_window(np.stack([chords_audio] * 2, 1), sr, [0, 2 * sr, 4 * sr])
    assert [r["chord"] for r in rows] == ["Am7", "Dm7"], rows
    assert HA.key_of(AM.weights_of_chords(rows, [1, 1]))["key"] in ("A minor", "C major", "D minor", "F major")
    # side-chain-style ducking: a dip at every hit, a dip that is not back up continues from where it is
    from cubase_ai_bridge.audiomidi import onsets
    from cubase_ai_bridge.automation import duck_points

    t120 = AR.TempoMap([(0, 120)])
    pts = duck_points([0, 480, 960, 1440], {"from": 0, "to": -12, "release": "1/8"}, t120, 0, 1920)
    ticks = [(t120.parse_position(p), v) for p, v in pts]
    assert (0, -12.0) in ticks and (240, 0.0) in ticks and (480, -12.0) in ticks and ticks[-1][0] == 1919, ticks
    assert (475, 0.0) in ticks, ticks  # 5 ms (4.8 ticks at 120 BPM) before the second hit, back up
    mid = [(t120.parse_position(p), v) for p, v in duck_points([0, 240, 480, 960, 1440], {"from": 0, "to": -12, "release": "1/2"},
                                                               t120, 0, 1920)]
    assert (235, -9.062) in mid and (955, -6.062) in mid, mid  # the next hit comes mid-recovery
    # onsets in audio: four kicks (decaying 60 Hz bursts) among hats (noise bursts)
    rng = np.random.default_rng(1)
    sig = np.zeros(sr * 2)
    for k in range(4):
        i0 = int(k * 0.5 * sr)
        tt = np.arange(int(0.2 * sr)) / sr
        sig[i0:i0 + len(tt)] += np.sin(2 * np.pi * 60 * tt) * np.exp(-tt * 20)
        j0 = i0 + int(0.25 * sr)
        sig[j0:j0 + 2400] += 0.3 * rng.standard_normal(2400) * np.exp(-np.arange(2400) / 300)
    kicks = onsets(sig, sr, "low")
    assert len(kicks) == 4 and all(abs(t - e) < 0.012 for t, e in zip(kicks, (0.0, 0.5, 1.0, 1.5))), kicks
    assert len(onsets(sig, sr, "high")) >= 4

    # drum loops from one-shots: picking by whole words, hits mixed at their sample positions
    from cubase_ai_bridge import drumloop as DL

    rows = [{"file": r"C:\S\Drums\Clap\Clap RepThat 1.wav", "duration_s": 0.3},
            {"file": r"C:\S\Drums\HiHat\OpenHH Argon 1.wav", "duration_s": 0.8},
            {"file": r"C:\S\Drums\HiHat\ClosedHH Argon 3.wav", "duration_s": 0.2},
            {"file": r"C:\S\Snare\RevSnare Neubauten.wav", "duration_s": 0.9},
            {"file": r"C:\S\Snare\Snare Davis 3.wav", "duration_s": 0.4}]
    assert DL.pick_sample(rows, [set(DL.ALIASES["hat"])], "hat").endswith("ClosedHH Argon 3.wav")
    assert DL.pick_sample(rows, [set(DL.ALIASES["open_hat"])], "open_hat").endswith("OpenHH Argon 1.wav")
    assert DL.pick_sample(rows, [set(DL.ALIASES["snare"])], "snare").endswith("Snare Davis 3.wav")
    click = np.zeros((100, 1))
    click[0] = 1.0
    y = DL.render({"k": (click, 48000)}, [("k", 0.0, 1.0), ("k", 0.5, 0.5)], 48000, 1.0)
    assert y.shape[1] == 2 and y[0, 0] == 1.0 and y[24000, 1] == 0.5 and abs(np.sum(np.abs(y[:, 0])) - 1.5) < 1e-9
    try:
        DL.parse_pattern({"kick": "x..z"})
        raise AssertionError("bad pattern accepted")
    except DL.DrumLoopError:
        pass
    # groove: the source's offsets and accents per 16th step laid onto straight notes
    from cubase_ai_bridge.midiedit import groove_template

    src = [{"start": i * 120 + (29 if i % 2 else 0), "end": i * 120 + 60, "key": 42, "vel": (120, 100, 70, 100)[i % 4],
            "channel": 0} for i in range(16)]
    gt = groove_template(src, 120, lambda t: (t // 1920) * 1920)
    assert gt["offsets"][1] == 29 and gt["offsets"][2] == 0 and abs(gt["velocity"][0] - 120 / 97.5) < 1e-9, gt["offsets"]
    straight = [{"start": i * 120, "end": i * 120 + 100, "key": 42, "vel": 100, "channel": 0} for i in range(32)]
    out = transform(straight, groove=gt)
    assert [n["start"] for n in out][:4] == [0, 149, 240, 389] and [n["vel"] for n in out][:4] == [123, 103, 72, 103], out[:4]
    half = transform(straight, groove=gt, strength=50)
    assert half[1]["start"] == 134 and half[17]["start"] == 1920 + 134, (half[1], half[17])  # every bar alike

    # scale snapping, harmony, velocity ramps, arpeggios, strums
    from cubase_ai_bridge.midiedit import parse_scale

    mel = [{"start": i * 480, "end": i * 480 + 400, "key": k, "vel": 100, "channel": 0} for i, k in enumerate([57, 61, 64, 66, 69])]
    assert [n["key"] for n in transform(mel, scale="A minor")] == [57, 60, 64, 65, 69]
    harm = transform(mel, scale="A minor", harmonize=[3])
    assert [(n["start"], n["key"]) for n in harm][:6] == [(0, 57), (0, 60), (480, 60), (480, 64), (960, 64), (960, 67)], harm[:6]
    chord = [{"start": 0, "end": 1920, "key": k, "vel": 90, "channel": 0} for k in (57, 60, 64)]
    arp = transform(chord, arpeggiate={"rate": "1/8", "pattern": "updown"})
    assert [(n["start"], n["key"]) for n in arp] == [(0, 57), (240, 60), (480, 64), (720, 60), (960, 57), (1200, 60),
                                                    (1440, 64), (1680, 60)], arp
    assert [(n["start"], n["key"]) for n in sorted(transform(chord, strum=20, strum_direction="down"), key=lambda n: n["start"])] == \
        [(0, 64), (20, 60), (40, 57)]
    assert [n["vel"] for n in transform(mel, velocity_ramp={"from": 40, "to": 120})] == [40, 60, 80, 100, 120]
    assert parse_scale("Bb minor pentatonic") == (10, (0, 3, 5, 7, 10)) and parse_scale("F#")[0] == 6
    try:
        transform(mel, harmonize=[3])
        raise AssertionError("harmony without a scale")
    except ComposeError:
        pass

    # effect chains: which parameters travel
    from cubase_ai_bridge.chains import writable

    assert writable("Threshold") and writable("FreqLFL") and writable("Output Volume")
    assert not any(writable(t) for t in ("Gain Reduction", "InVu 3", "Output Vu 1", "Gain Red Max", "Input Max", "Gain Red Reset"))

    # project check findings
    from cubase_ai_bridge.health import findings_for

    f = findings_for({"name": "Vox", "type": "audio", "volume_db": 7.5, "solo": True, "monitor": True},
                     {"output": "无总线", "sends": [{"send": 1, "destination": "无总线", "on": True, "level": "0.00 dB"},
                                                    {"send": 2, "destination": "Verb", "on": True, "level": "-∞"}],
                      "pre_filter": {"pre_gain": "0.0dB"}},
                     {"inserts": [{"slot": 2, "plugin": "EQ", "on": False}, {"slot": 3, "plugin": "Comp", "on": True, "bypass": True}]})
    issues = " | ".join(x["issue"] for x in f)
    for want in ("solo is on", "monitoring", "+7.5 dB", "no bus: this channel is silent", "send 1 is on but goes nowhere",
                 "send 2 to Verb is on at -inf", "insert 2 (EQ) is switched off", "insert 3 (Comp) is bypassed"):
        assert want in issues, (want, issues)
    assert findings_for({"name": "Keys", "type": "instrument", "volume_db": 0.0}, {"output": "Stereo Out", "sends": []},
                        {"inserts": [], "instrument": None})[0]["issue"].startswith("instrument track without")
    assert findings_for({"name": "Pad", "type": "audio", "volume_db": 0.0}, {"output": "Stereo Out", "sends": []},
                        {"inserts": []}) == []
    print("  round 3 OK (controller lanes + pedalling, swing quantize, fit to bars / tempo, tape stop / start, harmony, "
          "audio -> MIDI, ducking, drum loops, project check)")



def test_round4() -> None:
    import numpy as np

    from cubase_ai_bridge.chains import HOST_TAGS, ChainOps, safe
    from cubase_ai_bridge.mixcheck import active_rms_db

    # gain staging measures where the track plays: rests and silent bars do not lower the level
    rate = 48000
    t = np.arange(rate * 2) / rate
    tone = 0.5 * np.sin(2 * np.pi * 110 * t)  # rms -9.03 dBFS
    playing = np.stack([tone, tone], axis=1)
    gappy = np.concatenate([np.zeros((rate * 6, 2)), playing, np.zeros((rate * 8, 2))])
    for x in (playing, gappy):
        assert abs(active_rms_db(x, rate) - (-9.03)) < 0.1, active_rms_db(x, rate)
    quiet = np.concatenate([playing, 0.01 * playing])  # a 34 dB quieter tail is out of the 20 dB window
    assert abs(active_rms_db(quiet, rate) - (-9.03)) < 0.1
    louder_left = np.stack([tone, 0.5 * tone], axis=1)  # the louder channel counts
    assert abs(active_rms_db(louder_left, rate) - (-9.03)) < 0.1
    assert active_rms_db(np.zeros((rate, 2)), rate) is None
    assert abs(active_rms_db(playing[:4000], rate) - (-9.03)) < 0.3  # shorter than one block

    # effect chains: file names, and which parameters are written
    assert safe(' Bass: "Warm" ') == "Bass_ _Warm_"
    try:
        safe("..")
        raise AssertionError("empty chain name")
    except ValueError:
        pass

    class FakeDirect:
        def __init__(self) -> None:
            self.values = {1: 0.0, 2: 0.5, 3: 0.2, HOST_TAGS + 1: 0.0}
            self.writes: list[int] = []

        def pack(self, objs, titles=False):
            return {objs[0]: [{"tag": k, "p": v} for k, v in self.values.items()]}

        def call(self, name, obj, tag, value):
            self.writes.append(tag)
            self.values[tag] = 0.9 if tag == 3 else value  # tag 3 never takes the value

    fake = FakeDirect()
    res = ChainOps._write(None, fake, 7, {"1": [0.75, "Threshold"], "2": [0.5, "Ratio"], "3": [0.4, "Attack"],
                                         "4": [0.3, "Gain Reduction"], str(HOST_TAGS + 1): [1.0, "Internal"]})
    assert fake.values[1] == 0.75 and HOST_TAGS + 1 not in fake.writes and 2 not in fake.writes and 4 not in fake.writes
    assert res["parameters"] == 3 and res["differ"] == 1 and res["first_differences"][0]["tag"] == 3, res
    assert fake.writes.count(3) == 2  # written, read back, written again

    # choice options are written at k/(n-1): Cubase's EQ type shows floor(v*7) but plays round(v*7)
    from cubase_ai_bridge.direct import DirectOps

    eq_types = [("Parametric I", 0.0), ("Low Shelf I", 0.1484), ("High Pass I", 0.2891), ("High Pass II", 0.4297),
                ("Parametric II", 0.5781), ("Low Shelf II", 0.7188), ("Low Shelf III", 0.8594), ("Low Shelf IV", 1.0)]
    ranges = [(d, lo, hi) for (d, lo), hi in zip(eq_types, [p for _, p in eq_types[1:]] + [1.0])]
    for k, (d, lo, hi) in enumerate(ranges):
        v = DirectOps._step_value(ranges, lo, hi)[0]
        assert abs(v - k / 7) < 1e-9 and round(v * 7) == k, (d, v)
        assert int(v * 7 + 1e-9) == k  # and the display shows the same option
    sparse = [("a", 0.0, 0.3), ("b", 0.3, 0.4), ("c", 0.4, 1.0)]  # 1/2 lies in 'c': the scan missed options
    assert DirectOps._step_value(sparse, 0.3, 0.4) == [0.3]

    # reference EQ match: a known tilt is found again and fitted with Cubase's band types
    from cubase_ai_bridge import eqmatch as EM

    tilt = [{"kind": "low_shelf", "freq_hz": 160.0, "gain_db": -4.0, "q": 0.7},
            {"kind": "peak", "freq_hz": 2500.0, "gain_db": 3.0, "q": 1.4}]
    diff = EM.total_db(tilt)
    target, w = EM.target_curve(diff, 1.0, 6.0)
    assert abs(sum(t * x for t, x in zip(target, w))) < 1e-6  # centred: a level offset is not tonal
    plan = EM.assign_slots(EM.fit(target, w, 4, 6.0))
    after = [d + c for d, c in zip(diff, EM.total_db(plan))]
    assert EM.tonal_error(diff) > 1.5 and EM.tonal_error(after) < 0.4, (EM.tonal_error(diff), EM.tonal_error(after), plan)
    low = next(b for b in plan if b["band"] == 1)
    assert low["kind"] == "low_shelf" and low["gain_db"] > 2, plan  # the cut bass is lifted on band 1
    assert [b["band"] for b in plan] == sorted({b["band"] for b in plan}) and all(1 <= b["band"] <= 4 for b in plan)
    assert all(EM.type_name(b["kind"]) in ("Low Shelf II", "High Shelf I", "Parametric I", "Parametric II") for b in plan)
    assert all(b["q"] >= 1.0 for b in plan if b["kind"] == "peak")  # Parametric II does nothing below Q 1
    assert EM.fit([0.0] * len(target), w) == []  # nothing to correct, no band
    half, _ = EM.target_curve(diff, 0.5, 6.0)
    assert all(abs(h - t / 2) < 1e-9 for h, t in zip(half, target))
    clipped, _ = EM.target_curve([None if i % 2 else 20.0 * (i < 10) for i in range(len(diff))], 1.0, 3.0)
    assert max(abs(c) for c in clipped) <= 3.0
    peak = EM.band_db("peak", 1000.0, 6.0, 1.0)
    assert 4.5 < peak[EM.CENTERS.index(1000)] < 6.0 and abs(peak[0]) < 0.1  # band-averaged: under the peak gain

    # MIDI files: a range of one track in, looped exactly; a range of a file cut out with tempo / signature / CC carried
    import io
    import tempfile

    import mido

    from cubase_ai_bridge.arrangement import read_midi_file
    from cubase_ai_bridge.compose import build
    from cubase_ai_bridge.midifile import MidiFileError, crop, load

    mf = mido.MidiFile(type=1, ticks_per_beat=96)
    mf.tracks.append(mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(90)),
                                     mido.MetaMessage("time_signature", numerator=3, denominator=4)]))

    def midi_track(name, notes, ccs=()):
        ev = [(0, 0, mido.MetaMessage("track_name", name=name))]
        for t, k, ln, v in notes:
            ev += [(t, 1, mido.Message("note_on", note=k, velocity=v, channel=2)),
                   (t + ln, 0, mido.Message("note_off", note=k, velocity=0, channel=2))]
        ev += [(t, 1, mido.Message("control_change", control=c, value=v, channel=2)) for t, c, v in ccs]
        tr, last = mido.MidiTrack(), 0
        for t, _, m in sorted(ev, key=lambda e: (e[0], e[1])):
            tr.append(m.copy(time=t - last))
            last = t
        return tr

    bar = 3 * 96
    mf.tracks.append(midi_track("Piano", [(0, 60, 96, 100), (bar, 64, 96, 90), (2 * bar + 48, 67, 300, 80)],
                                [(10, 64, 127), (bar - 5, 1, 40), (2 * bar + 10, 1, 90)]))
    mf.tracks.append(midi_track("Bass", [(0, 36, 192, 110), (bar, 38, 192, 100)]))
    path = Path(tempfile.mkdtemp()) / "in.mid"
    mf.save(str(path))
    whole = load(path)
    assert whole["taken"]["tracks"] == ["Piano", "Bass"] and len(whole["notes"]) == 5 and whole["length_q"] is None
    assert whole["taken"]["signature"] == "3/4" and whole["taken"]["file_tempo_bpm"] == 90.0
    part = load(path, "pia", [2, 3])
    assert part["notes"] == [[64, 0.0, 1.0, 90], [67, 3.5, 2.5, 80]], part["notes"]  # the last note ends at the range end
    assert [(q, m.control, m.value, m.channel) for q, m in part["events"]] == [(0.0, 64, 127, 0), (0.0, 1, 40, 0), (3.104167, 1, 90, 0)]
    assert part["length_q"] == 6.0
    assert load(path, 2)["notes"] == [[36, 0.0, 2.0, 110], [38, 3.0, 2.0, 100]]
    for bad in (("Drums", None), (3, None), (None, [5, 4])):
        try:
            load(path, *bad)
            raise AssertionError(bad)
        except MidiFileError:
            pass
    looped = build(notes=part["notes"], length_q=part["length_q"], repeat=2, bar_q=4.0)
    assert [n[0] for n in looped["notes"]] == [0.0, 3.5, 6.0, 9.5] and looped["length_q"] == 12.0
    buf = io.BytesIO()
    crop(mf, {0, 1}, bar, 3 * bar).save(file=buf)
    cut = read_midi_file(buf.getvalue())
    assert [(n["start"], n["end"], n["key"]) for n in cut["tracks"][0]["notes"]] == [(0.0, 480.0, 64), (1680.0, 2880.0, 67)]
    assert [(t, m.value) for t, m in cut["tracks"][0]["events"]] == [(0.0, 127), (0.0, 40), (1490.0, 90)]
    assert round(cut["tempo"].bpm_at(0)) == 90 and cut["tempo"].bars[0][2:] == (3, 4) and len(cut["tracks"]) == 1

    # structure checks: lane entries of one track merge, the marker scan's stops at cycle markers are not markers,
    # every source range is split before a song form's copies
    from cubase_ai_bridge.arrangement import TempoMap
    from cubase_ai_bridge.structure import _state, expect_copy, expect_split

    tm = TempoMap([(0, 120)])
    read = {"tracks": [{"name": "Hats", "type": "instrument", "notes": [["1. 1. 1.  0", 42, "F#1", 0.25, 100]]},
                       {"name": "Hats", "type": "instrument", "notes": [["3. 1. 1.  0", 42, "F#1", 0.25, 100]]},
                       {"name": "Pad", "type": "audio", "clips": [{"start": "1. 1. 1.  0", "end": "5. 1. 1.  0", "file": "p.wav"}]}],
            "markers": [{"position": "2. 1. 1.  0"}, {"position": "5. 1. 1.  0"}, {"position": "9. 1. 1.  0"}],
            "cycle_markers": [{"start": "5. 1. 1.  0", "end": "7. 1. 1.  0"}]}
    st = _state(read, tm)
    assert [n[0] for n in st["tracks"]["Hats"]["notes"]] == [0, 3840], st["tracks"]["Hats"]
    assert st["markers"] == [1920, 7680, 15360] and st["cycles"] == [(7680, 11520)], st  # a marker may sit on a cycle start
    split = expect_split(st, [1920, 3840])
    assert [(s, e) for s, e, _ in split["tracks"]["Pad"]["clips"]] == [(0, 1920), (1920, 3840), (3840, 7680)]
    copied = expect_copy(split, 1920, 3840, 19200)
    assert [(s, e) for s, e, _ in copied["tracks"]["Pad"]["clips"]][-1] == (19200, 21120)

    # musical analysis: tempo and loop length of a drum loop, no tempo for pads, key only with harmony, drum hits
    from scipy import signal as sg

    from cubase_ai_bridge import musical as MU

    sr = 48000
    rng = np.random.default_rng(5)

    def drum_loop(bpm, bars):
        beat = 60 / bpm
        total = int(round(bars * 4 * beat * sr))
        y = np.zeros(total)
        truth = []
        for step in range(bars * 16):
            t = step * beat / 4
            i = int(round(t * sr))
            for name, on in (("kick", step % 16 in (0, 8, 10)), ("snare", step % 16 in (4, 12)), ("hat", step % 2 == 0)):
                if not on:
                    continue
                n = int(0.3 * sr)
                tt = np.arange(n) / sr
                if name == "kick":
                    sig = np.sin(2 * np.pi * (50 + 100 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 12)
                elif name == "snare":
                    noise = sg.sosfilt(sg.butter(2, [800, 8000], btype="bandpass", fs=sr, output="sos"), rng.standard_normal(n))
                    sig = (0.5 * np.sin(2 * np.pi * 190 * tt) + 0.6 * noise) * np.exp(-tt * 18)
                else:
                    noise = sg.sosfilt(sg.butter(4, 7000, btype="highpass", fs=sr, output="sos"), rng.standard_normal(n))
                    sig = 0.35 * noise * np.exp(-tt * 60)
                m = min(n, total - i)
                y[i:i + m] += sig[:m]
                truth.append((t, name))
        return np.stack([y, y], 1) * 0.5, truth

    def pads(bpm, prog):
        out = []
        for keys in prog:
            tt = np.arange(int(round(4 * 60 / bpm * sr))) / sr
            sig = sum((0.5 ** h) * np.sin(2 * np.pi * (h + 1) * 440 * 2 ** ((k - 69) / 12) * tt) for k in keys for h in range(4))
            out.append(sig * np.minimum(1, tt * 40) * np.exp(-tt * 0.8))
        y = np.concatenate(out)
        return np.stack([y, y], 1) * 0.2 / np.abs(y).max()

    loop, truth = drum_loop(97, 2)
    d = MU.describe(loop, sr)
    assert abs(d["tempo"]["bpm"] - 97) < 0.5 and d["loop"] == {"bars": 2, "bpm": 97.0, "beats_per_bar": 4}, d
    assert d["key"]["key"] is None and d["beats"] == 8.0, d  # drums have no key
    amfcg = pads(100, [[57, 60, 64], [53, 57, 60], [48, 52, 55], [55, 59, 62]])
    d = MU.describe(amfcg, sr)
    assert d["tempo"]["bpm"] is None and d["key"]["key"] == "C major", d  # pads: no pulse, a key
    d = MU.describe(np.concatenate([loop[:len(amfcg)], np.zeros((max(0, len(amfcg) - len(loop)), 2))]) + amfcg, sr)
    assert d["tempo"]["bpm"] is not None and d["key"]["key"] == "C major", d
    assert MU.loop_fit(4 * 4 * 60 / 128.0, 127.4) == {"bars": 4, "bpm": 128.0, "beats_per_bar": 4}
    assert MU.loop_fit(5.3, 97.0) is None  # 2.14 bars (1.07 at half, 4.28 at double): not a loop
    hits = MU.drum_hits(loop, sr)
    for drum in ("kick", "snare", "hat"):
        want = [t for t, n in truth if n == drum]
        got = [h["t"] for h in hits if h["drum"] == drum]
        found = sum(1 for t in want if any(abs(g - t) < 0.02 for g in got))
        extra = sum(1 for g in got if not any(abs(g - t) < 0.02 for t in want))
        assert found >= len(want) - (2 if drum == "hat" else 0) and extra == 0, (drum, found, len(want), extra)
    assert all(30 <= h["velocity"] <= 127 for h in hits)

    # energy map: per-bar loudness / brightness / width / low end, and the section flags
    from cubase_ai_bridge.energy import bar_metrics, sections_of

    tt = np.arange(sr * 2) / sr
    quiet_low = 0.05 * np.sin(2 * np.pi * 80 * tt)
    loud_bright = 0.4 * np.sin(2 * np.pi * 3000 * tt)
    wide = np.stack([loud_bright, -loud_bright * 0.5], 1)
    x = np.concatenate([np.stack([quiet_low, quiet_low], 1), np.stack([loud_bright, loud_bright], 1), wide, np.zeros((sr * 2, 2))])
    m = bar_metrics(x, sr, [0.0, 2.0, 4.0, 6.0, 8.0])
    assert m[0]["lufs"] < m[1]["lufs"] - 15 and m[0]["low_pct"] > 95 and m[1]["low_pct"] < 1, m
    assert abs(m[0]["centroid_hz"] - 80) < 10 and abs(m[1]["centroid_hz"] - 3000) < 50, m
    assert m[1]["side_db"] is None and m[2]["side_db"] > -1, m  # mono has no side; out of phase is wide
    assert m[3]["lufs"] is None
    rows = [{"bar": b, "lufs": v, "centroid_hz": c, "side_db": -10.0, "low_pct": 20.0, "tracks": n, "notes": 8}
            for b, v, c, n in ((1, -20.0, 1500, 3), (2, -20.0, 1500, 3), (3, -19.6, 1550, 3), (4, -19.6, 1550, 3),
                               (5, -12.0, 2500, 6), (6, -12.0, 2500, 6), (7, -18.0, 1500, 2), (8, -18.0, 1500, 2))]
    sec = sections_of(rows, [(1, 2, "intro"), (3, 4, "verse"), (5, 6, "chorus"), (7, 8, "break")])
    assert [x.get("flag") for x in sec] == [None, "no lift: about as loud, as full and as bright as the section before",
                                           "jumps 7.6 LU", "drops 6.0 LU"], sec
    assert sec[2]["vs_previous"] == {"lu": 7.6, "tracks": 3, "brightness_hz": 950} and sec[0]["lufs"] == -20.0
    print("  round 4 OK (gain staging level over active passages, effect chain names and parameter writes, choice "
          "values at k/(n-1), reference EQ fit, MIDI file ranges in and out, structure read-back, tempo / loop / key, "
          "drum hits, energy map)")


def _synth_song(bpm: float = 110.0, pickup_beats: int = 0) -> tuple[Any, int]:
    """Intro (pads, 4 bars) / verse (Am F C G + drums, 8) / chorus (Dm Bb F C + louder drums, 8) / verse / chorus /
    outro (pads, 4): a song of known form."""
    import numpy as np
    from scipy import signal as sg

    sr = 48000
    rng = np.random.default_rng(7)
    beat = 60 / bpm

    def pads(prog, bars, gain):
        out = []
        for i in range(bars):
            tt = np.arange(int(round(4 * beat * sr))) / sr
            keys = prog[i % len(prog)]
            sig = sum((0.5 ** h) * np.sin(2 * np.pi * (h + 1) * 440 * 2 ** ((k - 69) / 12) * tt) for k in keys for h in range(4))
            out.append(sig * np.minimum(1, tt * 40) * np.exp(-tt * 0.8))
        y = np.concatenate(out) * 0.05 * gain
        return np.stack([y, y], 1)

    def drums(bars, gain):
        total = int(round(bars * 4 * beat * sr))
        y = np.zeros(total)
        for step in range(bars * 16):
            i = int(round(step * beat / 4 * sr))
            n = int(0.3 * sr)
            tt = np.arange(n) / sr
            parts = []
            if step % 16 in (0, 8, 10):
                parts.append(np.sin(2 * np.pi * (50 + 100 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 12))
            if step % 16 in (4, 12):
                noise = sg.sosfilt(sg.butter(2, [800, 8000], btype="bandpass", fs=sr, output="sos"), rng.standard_normal(n))
                parts.append((0.5 * np.sin(2 * np.pi * 190 * tt) + 0.6 * noise) * np.exp(-tt * 18))
            if step % 2 == 0:
                noise = sg.sosfilt(sg.butter(4, 7000, btype="highpass", fs=sr, output="sos"), rng.standard_normal(n))
                parts.append(0.35 * noise * np.exp(-tt * 60))
            for sig in parts:
                m = min(n, total - i)
                y[i:i + m] += sig[:m]
        return np.stack([y, y], 1) * 0.4 * gain

    p1 = [[57, 60, 64], [53, 57, 60], [48, 52, 55], [55, 59, 62]]
    p2 = [[50, 53, 57], [46, 50, 53], [53, 57, 60], [48, 52, 55]]

    def both(a, b):
        n = min(len(a), len(b))
        return a[:n] + b[:n]

    y = np.concatenate([pads(p1, 4, 0.6), both(pads(p1, 8, 1.0), drums(8, 0.8)), both(pads(p2, 8, 1.4), drums(8, 1.6)),
                        both(pads(p1, 8, 1.0), drums(8, 0.8)), both(pads(p2, 8, 1.4), drums(8, 1.6)), pads(p1, 4, 0.6)])
    if pickup_beats:
        y = np.concatenate([np.zeros((int(pickup_beats * beat * sr), 2)), y])
    return y / np.abs(y).max() * 0.8, sr


def test_round5() -> None:
    import tempfile

    from scipy.io import wavfile

    from cubase_ai_bridge import songmap

    folder = Path(tempfile.mkdtemp())
    for pickup in (0, 1):
        y, sr = _synth_song(110.0, pickup)
        path = folder / f"song{pickup}.wav"
        wavfile.write(str(path), sr, y.astype("float32"))
        m = songmap.analyze(path)
        assert abs(m["tempo"]["bpm"] - 110) < 0.5 and m["bars"] == 40, m
        assert m["form"] == "A A' B A' B A", m["form"]
        assert [s["bars"] for s in m["sections"]] == [[1, 4], [5, 12], [13, 20], [21, 28], [29, 36], [37, 40]], m["sections"]
        assert abs(m["pickup_s"] - pickup * 60 / 110) < 0.06, m["pickup_s"]
        ranks: dict[str, int] = {}
        for sec in m["sections"]:
            ranks[sec["label"]] = min(ranks.get(sec["label"], 99), sec["energy_rank"])
        assert ranks["B"] == 1 and ranks["A"] > ranks["A'"], ranks  # the chorus is the loudest, the intro the quietest
        assert m["key"]["key"] in ("C major", "A minor", "F major", "D minor"), m["key"]
    silent = folder / "pads.wav"
    wavfile.write(str(silent), 48000, (_synth_song()[0][:48000 * 8] * 0).astype("float32"))
    try:
        songmap.analyze(silent)
        raise AssertionError("no pulse, no bars")
    except ValueError:
        pass

    # drum fills: the patterns
    from cubase_ai_bridge.fills import GM, fill_notes

    sn = fill_notes("snare", 1.0, GM)
    assert [(t, k) for t, _, k, _ in sn] == [(0.0, 38), (0.25, 38), (0.5, 38), (0.75, 38)] and [v for *_, v in sn] == [70, 87, 103, 120]
    assert [k for _, _, k, _ in fill_notes("toms", 1.0, GM)] == [50, 47, 45, 43]
    assert [k for _, _, k, _ in fill_notes("toms", 2.0, GM)] == [50, 50, 47, 47, 45, 45, 43, 43]
    b = fill_notes("build", 2.0, GM, 60, 127)
    assert [t for t, *_ in b] == [0.0, 0.5, 1.0, 1.25, 1.5, 1.75] and b[0][3] == 60 and b[-1][3] == 127
    assert all(t + ln <= 2.0 + 1e-9 for t, ln, _, _ in b) and fill_notes("stop", 2.0, GM) == []

    # audio quantize: a loose 16th-note loop onto the grid, length and level kept
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge.audioedit import grid_error_ms, quantize_slices

    sr, step = 48000, 60 / 120 / 4
    rng = np.random.default_rng(1)
    n = int(4 * 4 * 60 / 120 * sr)
    y = np.zeros(n)
    for k in range(32):
        t = k * step + (rng.uniform(-0.025, 0.025) if k else 0.0)
        i, m = int(t * sr), int(0.05 * sr)
        hit = sg.sosfilt(sg.butter(4, 6000, btype="highpass", fs=sr, output="sos"), rng.standard_normal(m))
        y[i:i + m] += (hit * np.exp(-np.arange(m) / sr * 70) * (0.6 if k % 4 == 0 else 0.3))[:max(0, min(m, n - i))]
    x = np.stack([y, y], 1)
    grid = [k * step for k in range(int(n / sr / step) + 1)]
    out, info = quantize_slices(x, sr, grid, 100, 0.5)
    assert out.shape == x.shape and info["onsets"] == 32 and info["moved"] >= 25, info
    assert info["grid_error_ms"][0] > 8 and info["grid_error_ms"][1] < 2, info
    half = quantize_slices(x, sr, grid, 50, 0.5)[1]["grid_error_ms"][1]
    assert info["grid_error_ms"][1] < half < info["grid_error_ms"][0], half
    assert abs(float(np.sqrt((out ** 2).mean())) / float(np.sqrt((x ** 2).mean())) - 1) < 0.05  # no energy added
    assert grid_error_ms([0.01, 0.124], [0.0, 0.125], 0.06) == 5.5

    # to_key: key names and the shortest shift, across modes through the relative major
    from cubase_ai_bridge.audioedit import AudioEditError, key_shift, parse_key

    assert [parse_key(k) for k in ("A minor", "Am", "F# major", "Bb", "Ebm", "db major", "g#min")] == [
        (9, "minor"), (9, "minor"), (6, "major"), (10, "major"), (3, "minor"), (1, "major"), (8, "minor")]
    assert key_shift(0, "major", 9, "minor") == 0 and key_shift(0, "major", 4, "minor") == -5
    assert key_shift(2, "major", 0, "major") == -2 and key_shift(0, "major", 6, "major") == -6
    try:
        parse_key("H dur")
        raise AssertionError("bad key")
    except AudioEditError:
        pass

    # song map letters: silence is no section
    from cubase_ai_bridge.songmap import letters

    one = {"chroma": np.eye(12)[0], "timbre": np.ones(10), "lufs": -20.0}
    assert letters([one, {**one, "lufs": None}, one]) == ["A", "-", "A"]

    # transition effects: risers swell into their end, impacts and downlifters fall from their start
    from cubase_ai_bridge.fxgen import KINDS, make

    for kind in KINDS:
        fx = make(kind, 2.0)
        q = len(fx) // 4
        rms = [float(np.sqrt((fx[i * q:(i + 1) * q] ** 2).mean())) for i in range(4)]
        assert fx.shape == (96000, 2) and abs(float(np.abs(fx).max()) - 0.7) < 1e-6, kind
        assert (rms[3] > 3 * rms[0]) if kind in ("riser", "reverse_cymbal") else (rms[0] > 3 * rms[3]), (kind, rms)
    tail = np.abs(make("riser", 1.0)[-240:]).max(axis=1)
    assert tail[-1] < 1e-3 and tail[-1] <= tail[0]  # faded to silence on the downbeat: no click

    # song against a reference: the main section, its lift, the spread, the findings
    from cubase_ai_bridge.songcompare import compare, main_letter

    def sec(label, bars, lufs, cent=1000):
        return {"label": label, "bars": bars, "length_bars": bars[1] - bars[0] + 1, "lufs": lufs, "centroid_hz": cent}

    ref = {"form": "A B C B", "bars": 32, "tempo": {"bpm": 120}, "key": {"key": "A minor"}, "song_lufs": -14.0,
           "sections": [sec("A", [1, 8], -24.0, 600), sec("B", [9, 16], -17.0, 900), sec("C", [17, 24], -11.0, 1800),
                        sec("C", [25, 32], -11.0, 1800)]}
    flat = {**ref, "song_lufs": -14.0, "sections": [sec("A", [1, 8], -15.0), sec("B", [9, 16], -14.5),
                                                    sec("C", [17, 24], -14.0), sec("C", [25, 32], -14.0)]}
    assert main_letter(ref["sections"]) == "C" and main_letter([sec("A", [1, 4], None), sec("B'", [5, 8], -9.0)]) == "B"
    out = compare(flat, ref)
    assert out["reference"]["lift_lu"] == 6.0 and out["this_song"]["lift_lu"] == 0.5 and out["reference"]["span_lu"] == 13.0
    text = " | ".join(out["findings"])
    for want in ("lifts +0.5 LU", "spread 1.0 LU", "changes brightness more"):
        assert want in text, (want, text)
    assert compare(ref, ref)["findings"] == ["no big difference in form or dynamics"]

    # MIDI double / thin
    from cubase_ai_bridge.midiedit import thin_notes, transform

    hats = [{"start": i * 240, "end": i * 240 + 100, "key": 42, "vel": 100 if i % 2 == 0 else 50, "channel": 0} for i in range(8)]
    assert [n["start"] for n in thin_notes(hats, {"keep": "beats"})] == [0, 480, 960, 1440]
    assert [n["start"] for n in thin_notes(hats, {"keep": "offbeats"})] == [240, 720, 1200, 1680]
    assert [n["start"] for n in thin_notes(hats, {"keep": "every", "n": 4})] == [0, 960]
    assert len(thin_notes(hats, {"min_velocity": 60})) == 4
    chord = [{"start": 0, "end": 480, "key": k, "vel": 80, "channel": 0} for k in (57, 60, 64)]
    assert [n["start"] for n in thin_notes(chord + hats[1:2], {"keep": "every", "n": 2})] == [0, 0, 0]  # a chord counts once
    doubled = transform(chord, double=[12, -12])
    assert sorted(n["key"] for n in doubled) == [45, 48, 52, 57, 60, 64, 69, 72, 76] and min(n["vel"] for n in doubled) == 68
    assert len(transform(chord, double=[12, 0])) == 6

    # tune: a detuned A minor line onto the scale
    from cubase_ai_bridge.audioedit import nearest_in_scale, tune_notes

    assert nearest_in_scale(60.4, 9, (0, 2, 3, 5, 7, 8, 10)) == 60 and nearest_in_scale(61.4, 9, (0, 2, 3, 5, 7, 8, 10)) == 62
    sr = 48000
    parts, ph0 = [], 0.0
    for k, c in zip([57, 60, 64, 62, 60, 59, 57], [-35, 30, 40, -25, 20, -40, 35]):
        tt = np.arange(int(0.4 * sr)) / sr
        ph = ph0 + 2 * np.pi * np.cumsum(440 * 2 ** ((k + c / 100 - 69) / 12) * (1 + 0.003 * np.sin(2 * np.pi * 5 * tt))) / sr
        ph0 = ph[-1]
        parts.append(sum((0.6 ** h) * np.sin((h + 1) * ph) for h in range(5)) * np.minimum(1, tt * 30) * np.minimum(1, (0.4 - tt) * 30))
    line = np.concatenate(parts) * 0.3
    tuned, info = tune_notes(np.stack([line, line], 1), sr, "A minor", 100)
    assert info["notes"] == 7 and info["shifted"] == 7 and info["mean_cents_off"][0] > 25 and info["mean_cents_off"][1] < 5, info
    assert tuned.shape == (len(line), 2)

    # volume riding: gains toward the median, limited, held through rests; the spread they leave
    from cubase_ai_bridge.rider import ride_gains, spread, step_loudness

    loud = [-10.0, -20.0, None, -14.0, -30.0, -12.0]
    g, goal = ride_gains(loud, None, 6.0)
    assert goal == -14.0 and len(g) == 6 and max(g) <= 6 and min(g) >= -6, (g, goal)
    raw_hold = ride_gains([-10.0, None, None], -14.0, 6.0)[0]
    assert raw_hold == [-4.0, -4.0, -4.0]  # held through the rest
    assert ride_gains([None, None], None, 6.0) == ([0.0, 0.0], None)
    assert spread([-10.0, -20.0]) == 5.0 and spread([-10.0, None]) is None
    sr = 48000
    tt = np.arange(sr) / sr
    two = np.concatenate([0.5 * np.sin(2 * np.pi * 440 * tt), 0.05 * np.sin(2 * np.pi * 440 * tt)])
    lv = step_loudness(np.stack([two, two], 1), sr, [0.5, 1.5])
    assert abs((lv[0] - lv[1]) - 20.0) < 0.5, lv

    # delivery README
    from cubase_ai_bridge.deliver import readme

    text = readme({"project": "Song", "made": "2026-12-02 18:00", "bars": [1, 40], "length_s": 87.3, "tempo_bpm": 110.0,
                   "time_signature": "4/4", "key": "A minor", "mix": {"lufs": -14.0, "true_peak_dbtp": -1.1},
                   "form": "A B A", "sections": [{"label": "A", "bars": [1, 8], "lufs": -18.0},
                                                 {"label": "-", "bars": [9, 12], "lufs": None}],
                   "chords": [{"bar": 1, "chord": "Am"}, {"bar": 2, "chord": "F"}],
                   "files": [{"file": "Song_mix.wav", "what": "混音"}, {"file": "说明.md"}],
                   "master": {"target_lufs": -14, "ceiling_dbtp": -1, "ok": True, "passes": 2},
                   "stems_note": "分轨导出时旁通了总输出上的插件（Limiter），混音文件里有"})
    for want in ("# Song", "| 速度 | 110.0 BPM |", "| 调性 | A minor |", "-14.0 LUFS，真峰值 -1.1 dBTP", "| - | 9–12 | 静音 |",
                 "1:Am 2:F", "- `Song_mix.wav`：混音", "达到（2 轮）", "旁通了总输出上的插件"):
        assert want in text, (want, text)
    print("  round 5 OK (song map: bars, downbeat and pickup, sections, letters, energy rank; drum fill patterns; "
          "audio quantize; to_key; transition effects; song vs reference; MIDI double / thin; tune; volume riding; delivery README)")


def test_round6() -> None:
    import tempfile

    from scipy.io import wavfile

    from cubase_ai_bridge import songmap

    # the chords of a song: per bar from the harmonic part of the spectrum, per section as a progression
    folder = Path(tempfile.mkdtemp())
    y, sr = _synth_song(110.0, 0)
    path = folder / "song.wav"
    wavfile.write(str(path), sr, y.astype("float32"))
    m = songmap.analyze(path, chords=True)
    prog = {sec["label"]: sec["chords"] for sec in m["sections"]}
    assert prog["A"] == "Am F C G" and prog["A'"] == "Am F C G Am F C G", prog
    assert prog["B"].startswith("Dm") and "F C" in prog["B"], prog
    assert len(m["chords_per_bar"]) == m["bars"]
    assert [songmap.simple_chord(c) for c in ("Am7", "Fadd9", "C/E", "Bdim", "F#m7b5", "Gsus4", "Cmaj7", None)] == [
        "Am", "F", "C", "Bdim", "F#dim", "Gsus4", "C", None]
    assert songmap.progression(["Am", "Am", None, "F", "F"]) == "Am ? F"

    # fit notes to chords: the beats onto the sounding chord's tones, the passing notes left
    from cubase_ai_bridge.midiedit import chord_timeline, fit_to_chords, transform

    tl = chord_timeline("Am F C G", 0, 4.0)
    assert [(a, b, sorted(pcs)) for a, b, pcs in tl] == [(0, 1920, [0, 4, 9]), (1920, 3840, [0, 5, 9]),
                                                           (3840, 5760, [0, 4, 7]), (5760, 7680, [2, 7, 11])]
    mel = [{"start": st, "end": st + 240, "key": k, "vel": 90, "channel": 0}
           for st, k in ((0, 71), (240, 74), (1920, 62), (3840, 65), (5760, 60), (9000, 61))]
    assert [n["key"] for n in fit_to_chords(mel, tl)] == [72, 74, 60, 64, 59, 61]  # the last is after every chord
    assert [n["key"] for n in transform(mel, chord_tones=tl, chords_on="all")][:2] == [72, 72]
    assert sorted(chord_timeline("C/E", 0, 4.0)[0][2]) == [0, 4, 7]

    # a bass on the kick: roots of the sounding chord, each note to the next hit (at most 2 quarters)
    from cubase_ai_bridge.compose import ComposeError, kick_bass

    line = kick_bass("Am F", [0, 2, 2.5, 4, 6, 6.5, 9, 12], 16.0, 4.0)  # the progression repeats over 16 quarters
    assert [(k, st) for k, st, _, _ in line] == [(45, 0), (45, 2), (45, 2.5), (41, 4), (41, 6), (41, 6.5), (45, 9), (41, 12)]  # bar 4 is F again
    assert [ln for _, _, ln, _ in line][:3] == [1.9, 0.475, 1.425] and line[-1][2] == 1.9
    assert kick_bass("C/E", [0], 4.0, 4.0)[0][0] == 40  # the slash bass
    try:
        kick_bass("", [0], 4.0, 4.0)
        raise AssertionError("no chords")
    except ComposeError:
        pass

    # song setup: sections end to end from bar 1
    from cubase_ai_bridge.songsetup import plan_sections

    secs = plan_sections(["Intro:4", {"name": "Verse", "bars": 8}, "Chorus:8", "Outro"])
    assert [(x["name"], x["from_bar"], x["to_bar"]) for x in secs] == [
        ("Intro", 1, 4), ("Verse", 5, 12), ("Chorus", 13, 20), ("Outro", 21, 24)]
    for bad in (["Verse:0"], [{"bars": 4}], ["Verse:x"]):
        try:
            plan_sections(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    print("  round 6 OK (song chords, fit to chords, bass on the kick, song setup plan)")


def _synth_voice(sr: int = 48000, keys: tuple[int, ...] = (57, 60, 64, 62)) -> Any:
    """One voice: a note every 0.9 s (0.6 s long, vibrato, three partials), pauses between; frames x 2."""
    import numpy as np

    t = np.arange(int((0.2 + 0.9 * len(keys)) * sr)) / sr
    x = np.zeros(len(t))
    for i, k in enumerate(keys):
        a, b = int((0.2 + i * 0.9) * sr), int((0.8 + i * 0.9) * sr)
        f = 440 * 2 ** ((k - 69) / 12)
        tt = t[a:b] - t[a]
        ph = 2 * np.pi * f * tt + 0.3 * np.sin(2 * np.pi * 5 * tt)
        env = np.minimum(1, tt / 0.03) * np.minimum(1, (tt[-1] - tt) / 0.05)
        x[a:b] = 0.3 * env * (np.sin(ph) + 0.5 * np.sin(2 * ph) + 0.25 * np.sin(3 * ph))
    return np.stack([x, x], axis=1)


def test_round7() -> None:
    import numpy as np

    from cubase_ai_bridge import audiofx as FX
    from cubase_ai_bridge.audioedit import AudioEditError, process
    from cubase_ai_bridge.audiomidi import melody

    sr = 48000
    rng = np.random.default_rng(1)
    clean = _synth_voice(sr)
    db = lambda v: 20 * np.log10(np.sqrt(np.mean(v ** 2)) + 1e-15)  # noqa: E731

    # denoise: hiss learned from the pauses; the notes come closer to the clean voice, the pauses go down
    noisy = clean + rng.normal(0, 0.003, clean.shape)
    y, info = FX.denoise(noisy, sr)
    assert info["noise_down_db"] > 10 and abs(info["loud_change_db"]) < 0.5, info
    notes = np.abs(clean[:, 0]) > 0
    assert db(y[notes] - clean[notes]) < db(noisy[notes] - clean[notes]) - 6, "denoise must not eat the voice"
    try:
        FX.denoise(rng.normal(0, 0.1, (sr * 2, 2)), sr)  # all noise: nothing quieter to learn from
        raise AssertionError("no pause")
    except FX.AudioFxError:
        pass

    # declick: spikes bridged, a drum-like onset left alone
    clicky = clean + rng.normal(0, 0.0005, clean.shape)
    spots = rng.integers(sr // 10, len(clean) - sr // 10, 12)
    for st in spots:
        clicky[st] += 0.4 * rng.choice([-1, 1])
        clicky[st + 1] -= 0.2
    d0 = len(clean) - sr // 5
    clicky[d0:d0 + 2000] += rng.normal(0, 0.4, (2000, 2)) * np.exp(-np.arange(2000) / 400)[:, None]
    found = FX.find_clicks(clicky, sr)
    assert all(any(a <= st < b for a, b in found) for st in spots), (found, sorted(spots))
    assert not any(a <= d0 + 5 < b for a, b in found), "an onset is not a click"
    y, info = FX.remove_clicks(clicky, sr)
    assert info["clicks_found"] == 12 and info["clicks_left"] == 0, info
    assert db(y[notes] - clean[notes]) < -45

    # gate: the pauses go down, the notes stay
    y, info = FX.gate(noisy, sr)
    pause = slice(int(0.85 * sr), int(1.05 * sr))
    assert db(y[pause]) < db(noisy[pause]) - 10 and info["gated_parts"] >= 4, info
    assert abs(db(y[notes]) - db(noisy[notes])) < 0.5
    try:
        FX.gate(rng.normal(0, 0.1, (sr, 2)), sr)  # steady: nothing quiet to take out
        raise AssertionError("steady")
    except FX.AudioFxError:
        pass

    # harmony: a third up in A minor, heard again on the target pitches; a third down
    y, info = FX.harmony(clean, sr, "A minor", 3)
    assert info["on_target"] == "4 of 4", info
    assert [round(m["pitch"]) for m in melody(y, sr)] == [60, 64, 67, 65]
    y, info = FX.harmony(clean, sr, "A minor", -3)
    assert [round(m["pitch"]) for m in melody(y, sr)] == [53, 57, 60, 59], info
    assert np.max(np.abs(y[int(0.85 * sr):int(1.05 * sr)])) < 1e-6  # nothing between the notes by default

    # double: a few ms of wandering delay, a few cents
    y, info = FX.double(clean, sr)
    assert 17 < info["delay_ms"][0] < info["delay_ms"][1] < 23 and 2 < info["detune_cents"] < 25, info
    lag = np.argmax(np.abs(y[:, 0]) > 1e-3) - np.argmax(np.abs(clean[:, 0]) > 1e-3)  # the first note comes later
    assert 0.017 * sr < lag < 0.023 * sr, lag

    # through process(): the operations and their reports
    y, done = process(noisy, sr, [{"denoise": True}, {"gate": True}, {"declick": 1.0}])
    assert done[0].startswith("denoised") and done[1].startswith("gated") and done[2].startswith("declicked"), done
    y, done = process(clean, sr, [{"harmony": {"interval": 3, "scale": "A minor"}}])
    assert "third up in A minor" in done[0] and "4 of 4" in done[0], done
    try:
        process(clean, sr, [{"harmony": 9}])
        raise AssertionError("interval 9")
    except AudioEditError:
        pass

    # resonances: a fixed 2.5 kHz peak in a voice is found (the partials of its notes are not), cut, and smaller after
    from scipy import signal as sg

    from cubase_ai_bridge import eqcarve as EC

    def peaking(x: Any, f0: float, g: float, q: float) -> Any:
        a_, w = 10 ** (g / 40), 2 * np.pi * f0 / sr
        al = np.sin(w) / (2 * q)
        return sg.lfilter([1 + al * a_, -2 * np.cos(w), 1 - al * a_], [1 + al / a_, -2 * np.cos(w), 1 - al / a_], x, axis=0)

    voice = _synth_voice(sr, (57, 60, 64, 62, 59, 65, 67, 64, 60, 57))
    breathy = voice + rng.normal(0, 0.02, voice.shape) * (np.abs(voice[:, :1]) > 0)
    assert EC.find_resonances(breathy, sr) == [], "a note's partials are not resonances"
    ringing = peaking(breathy, 2500, 12, 6)
    found = EC.find_resonances(ringing, sr)
    assert len(found) == 1 and abs(found[0]["freq_hz"] - 2500) < 40 and found[0]["share"] >= 0.75, found
    cut = EC.plan_resonance_cuts(found)[0]
    assert cut["type"] == "Parametric II" and -6.0 <= cut["gain_db"] < -4 and 3 < cut["q"] < 8, cut
    fixed = peaking(ringing, cut["freq_hz"], cut["gain_db"], 1.55 * cut["q"] ** 0.82)  # the measured EQ model
    assert EC.excess_at(fixed, sr, [cut["freq_hz"]])[0] <= found[0]["excess_db"] - 2.0
    assert [EC.display_q(o) for o in (1 / 3, 2 / 3, 1, 0.05)] == [3.5, 1.5, 1.0, 12.0]
    assert EC.free_bands([{"band": 1, "on": True, "gain": "3.0dB"}, {"band": 2, "on": False, "gain": "5dB"},
                          {"band": 3, "on": True, "gain": "0.0dB"}, {"band": 4, "on": True, "gain": "-2dB"}]) == [2, 3]

    # unmask: who yields (priority, a lead part, or the one the range matters less to), merged cuts, pan apart
    from cubase_ai_bridge.mixcheck import CENTERS

    def lv(peak_hz: float, top: float, width: float) -> list:
        return [top - 12 * abs(math.log2(fc / peak_hz)) / width for fc in CENTERS]

    levels = {"Pad": lv(400, -20, 1.5), "Keys": lv(630, -22, 1.2), "Bass": lv(80, -18, 0.8), "Vox": lv(1600, -19, 1.0)}
    cuts, pairs = EC.plan_unmask(levels)
    assert [(m["tracks"], m["yields"]) for m in pairs] == [(["Pad", "Keys"], "Pad"), (["Keys", "Vox"], "Keys")], pairs
    assert [(c["track"], c["type"], c["gain_db"]) for c in cuts] == [("Keys", "Parametric II", -2.8), ("Pad", "Parametric II", -4.0)], cuts
    assert 600 < cuts[1]["freq_hz"] < 660 and cuts[1]["q"] == 1.0 and cuts[1]["for"] == ["Keys"]
    cuts, pairs = EC.plan_unmask(levels, ["Keys", "Pad"])
    assert pairs[0]["yields"] == "Pad" and pairs[0]["why"] == "lower in priority"
    assert EC.plan_pan(pairs, {n: 0.0 for n in levels}, {"Pad": 400, "Keys": 630, "Bass": 80, "Vox": 1600}) == {
        "Pad": -30.0, "Keys": 30.0}  # the vocal and the bass stay in the middle
    assert EC.plan_pan(pairs, {"Pad": -40.0, "Keys": 0.0}, {}) == {}  # already placed: left alone
    assert EC.predicted_drop({"type": "Parametric II", "freq_hz": 632, "gain_db": -4.0, "q": 1.0,
                              "from_hz": 445, "to_hz": 898}) < -2.0

    # the Cubase side with the fakes (every export is the same 1 kHz tone: the two tracks mask each other there)
    import tempfile

    from cubase_ai_bridge.client import BridgeClient
    from cubase_ai_bridge.mixcheck import MixCheckOps
    from cubase_ai_bridge.project import ProjectOps

    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        client = BridgeClient(transport_factory=fake)
        client.project_path = str(project / "AIBridge_Test.cpr")
        pm = ProjectOps(client, desk=FakeMediaDesk(fake, project))
        ops = pm._ops()
        carve = EC.EqCarveOps(MixCheckOps(pm))
        ops.set_channel("Drums", solo=True)
        r = carve.unmask(["Bass", "钢琴 Piano"], 1, 3, dry_run=True)
        assert r["masking"][0]["tracks"] == ["Bass", "钢琴 Piano"] and r["cuts"][0]["freq_hz"] == 1000, r
        assert all(not b["on"] or abs(EC._num(b["gain"])) < 0.05 for b in ops.strip.read(r["cuts"][0]["track"])["eq"]["bands"])
        r = carve.unmask(["Bass", "钢琴 Piano"], 1, 3)
        band = next(b for b in ops.strip.read(r["cuts"][0]["track"])["eq"]["bands"] if b["band"] == r["checks"][0]["band"])
        assert band["on"] and band["type"] == "Parametric II" and abs(EC._num(band["gain"]) - r["cuts"][0]["gain_db"]) < 0.2, band
        assert r["checks"][0]["measured_db"] == 0.0 and r["verified"] is False, r  # the fake export ignores the EQ
        json.dumps(r)  # plain JSON types only (no numpy bools)
        assert [x["name"] for x in ops.list_channels()["tracks"] if x["solo"]] == ["Drums"]  # solos put back
        assert not list((project / ".ai_mixchecks" / "audio").iterdir())  # stem files removed
        r = carve.resonances(["Bass"], 1, 3)
        assert r["tracks"]["Bass"]["resonances"] == [] and "nothing to cut" in r["note"], r
        json.dumps(r)

    # fold into a range: by octaves, last in the chain (an octave double folded onto its original merges)
    from cubase_ai_bridge.compose import ComposeError
    from cubase_ai_bridge.midiedit import RANGES, fold_into, parse_range, transform

    line = [{"start": i * 480, "end": i * 480 + 400, "key": k, "vel": 90 + i, "channel": 0} for i, k in enumerate((20, 40, 60, 80))]
    got, moved = fold_into(line, *RANGES["bass"])
    assert [n["key"] for n in got] == [32, 40, 60, 56] and moved == 2, got
    assert parse_range(["E0", "G3"])[:2] == (28, 67) and parse_range("Cello")[:2] == (36, 76)  # C3 = 60
    for bad in ("kazoo", ["C3", "E3"], [1, 2, 3]):
        try:
            parse_range(bad)
            raise AssertionError(bad)
        except ComposeError:
            pass
    folded = transform(line[2:3], double=[12], fold_range=[48, 70])  # 60 and its double 72 -> 60 (one note)
    assert [(n["key"], n["vel"]) for n in folded] == [(60, 92)], folded

    # samples that sound like a given one: kicks find kicks, hats find hats; fingerprints kept in the index
    import json as _json

    from scipy.io import wavfile

    from cubase_ai_bridge import samples as SM

    fs = 44100

    def kick(f0: float, decay: float) -> Any:
        k = np.arange(int(fs * 0.6))
        sweep = f0 * (1 + 2 * np.exp(-k / (fs * 0.02)))
        return 0.8 * np.sin(2 * np.pi * np.cumsum(sweep) / fs) * np.exp(-k / (fs * decay))

    def noise_hit(lo: float, hi: float, decay: float, body: float = 0.0) -> Any:
        k = np.arange(int(fs * 0.4))
        sos = sg.butter(4, [lo, hi], btype="bandpass", fs=fs, output="sos")
        x = sg.sosfilt(sos, rng.normal(0, 1, k.size)) * np.exp(-k / (fs * decay))
        if body:
            x = x + body * np.sin(2 * np.pi * 190 * k / fs) * np.exp(-k / (fs * 0.05))
        return 0.5 * x / np.max(np.abs(x))

    with tempfile.TemporaryDirectory() as tmp_name:
        root = Path(tmp_name) / "kit"
        root.mkdir()
        sounds = {"k1.wav": kick(50, 0.15), "k2.wav": kick(55, 0.2), "k3.wav": kick(45, 0.12),
                  "s1.wav": noise_hit(1000, 8000, 0.08, 0.8), "s2.wav": noise_hit(900, 7000, 0.1, 0.6),
                  "h1.wav": noise_hit(7000, 16000, 0.02), "h2.wav": noise_hit(6000, 15000, 0.03),
                  "pad.wav": 0.2 * np.sin(2 * np.pi * 220 * np.arange(fs * 3) / fs)}
        for name, x in sounds.items():
            wavfile.write(root / name, fs, np.stack([x, x], axis=1).astype(np.float32))
        probe = Path(tmp_name) / "new_kick.wav"
        wavfile.write(probe, fs, np.stack([kick(52, 0.17)] * 2, axis=1).astype(np.float32))
        idx = Path(tmp_name) / "samples.json"
        SM.index_folders([str(root)], path=idx)
        r = SM.find(like=str(probe), path=idx, limit=8)
        order = [Path(x["file"]).name for x in r["results"]]
        assert set(order[:3]) == {"k1.wav", "k2.wav", "k3.wav"} and r["compared"] == 8, order
        assert r["results"][0]["similarity"] > r["results"][3]["similarity"]
        hats = [Path(x["file"]).name for x in SM.find(like=str(root / "h1.wav"), path=idx, limit=3)["results"]]
        assert hats[0] == "h2.wav", hats  # the file itself is left out
        assert all("fp" in v for v in _json.loads(idx.read_text(encoding="utf-8"))["files"].values())
        only = [Path(x["file"]).name for x in SM.find(like=str(probe), min_s=2, path=idx)["results"]]
        assert only == ["pad.wav"], only  # the other filters narrow what is compared

    # an inactive strip section: an EQ band switches it on and says the project must load again to be heard
    fake, ops = make(da=True)
    cid = ops.direct.channel_id(ops.resolve("Bass"))
    section = next(p for p in fake.direct.pmap[cid + 21] if p.tag == 4097)
    section.p = 0.0
    r = ops.strip.set_eq("Bass", 2, gain_db=-3.0)
    assert r["strip_activated"] and r["reload_needed"] and "project loads" in r["note"], r
    assert section.p == 1.0 and ops.strip.read("Bass")["strip_section"] == {"active": True, "bypass": False}
    r = ops.strip.set_eq("Bass", 2, gain_db=-4.0)
    assert "strip_activated" not in r and r["reload_needed"], r  # still not loaded since it was switched on
    r = ops.strip.set_eq("Bass", 3, on=False)
    assert "reload_needed" not in r  # switching a band off needs nothing
    from cubase_ai_bridge import mixing as MX

    assert MX.pending_reload()
    MX.clear_pending()  # what opening a project does
    r = ops.strip.set_eq("Bass", 2, gain_db=-5.0)
    assert "reload_needed" not in r, r
    print("  round 7 OK (denoise, declick, gate, harmony, double, resonances, unmask, fold range, similar samples, "
          "strip section)")


def test_round8() -> None:
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge import vocal as VO
    from cubase_ai_bridge.audioedit import process

    sr = 48000
    rng = np.random.default_rng(8)

    # de-ess: sibilant bursts (5-9 kHz noise) come down, the vowels stay
    t = np.arange(sr * 3) / sr
    vowel = sum((0.12 / k) * np.sin(2 * np.pi * 220 * k * t) for k in range(1, 10)) * (np.sin(2 * np.pi * t) > -0.3)
    sib = np.zeros_like(t)
    for s0 in (0.45, 1.45, 2.45):
        a, b = int(s0 * sr), int((s0 + 0.1) * sr)
        sib[a:b] = rng.normal(0, 0.25, b - a) * np.hanning(b - a)
    sib = sg.sosfilt(sg.butter(4, [5000, 9000], btype="band", fs=sr, output="sos"), sib)
    x = np.stack([vowel + sib] * 2, axis=1)
    y, info = VO.deess(x, sr)
    assert info["events"] == 3 and info["band_p99_db"][0] - info["band_p99_db"][1] > 4, info
    calm = np.abs(sib) < 1e-6
    assert abs(20 * np.log10(np.std(y[calm, 0]) / np.std(x[calm, 0]))) < 0.2
    for bad in ({"freq": 500}, {"threshold_db": 5}):
        try:
            VO.deess(x, sr, **bad)
            raise AssertionError(bad)
        except VO.VocalError:
            pass

    # breaths before phrases found and turned down; the 's' inside a phrase stays
    n = int(sr * 6.0)
    v = rng.normal(0, 0.001, n)
    truth = []
    for p0 in (0.6, 2.4, 4.2):
        b0 = p0 - 0.35
        br = sg.sosfilt(sg.butter(2, [300, 6000], btype="band", fs=sr, output="sos"), rng.normal(0, 0.05, int(0.3 * sr)))
        v[int(b0 * sr):int(b0 * sr) + br.size] += br * np.hanning(br.size)
        truth.append(b0)
        tt = np.arange(int(1.2 * sr)) / sr
        ph = sum((0.15 / k) * np.sin(2 * np.pi * 247 * k * tt) for k in range(1, 8))
        v[int(p0 * sr):int(p0 * sr) + tt.size] += ph * np.minimum(1, tt / 0.02) * np.minimum(1, (tt[-1] - tt) / 0.05)
        s = sg.sosfilt(sg.butter(4, [4000, 9000], btype="band", fs=sr, output="sos"), rng.normal(0, 0.15, int(0.08 * sr)))
        v[int((p0 + 0.6) * sr):int((p0 + 0.6) * sr) + s.size] += s
    v2 = np.stack([v, v], axis=1)
    found = VO.find_breaths(v2, sr)
    assert len(found) == 3 and all(abs(a - b0) < 0.05 for (a, _), b0 in zip(found, truth)), found
    y, info = VO.reduce_breaths(v2, sr, 12)
    a, b = int(2.1 * sr), int(2.3 * sr)
    assert info["breaths"] == 3 and 20 * np.log10(np.std(y[a:b, 0]) / np.std(v2[a:b, 0])) < -10, info
    a, b = int(3.0 * sr), int(3.2 * sr)  # inside a phrase, the 's' included
    assert abs(20 * np.log10(np.std(y[a:b, 0]) / np.std(v2[a:b, 0]))) < 0.1

    # through process(): deess, breaths, shift_ms
    y, done = process(x, sr, [{"deess": True}])
    assert done[0].startswith("de-essed") and "3 sibilant" in done[0], done
    y, done = process(v2, sr, [{"breaths": 12}])
    assert done[0].startswith("breaths: 3"), done
    y, done = process(x, sr, [{"shift_ms": 1.0}])
    assert np.allclose(y[48:, 0], x[:-48, 0]) and np.all(y[:48] == 0) and "later" in done[0], done

    # phase: a kick 'out' mic 66 samples late, low-passed and reversed: found, and the sum's low end comes back
    from cubase_ai_bridge import phase as PH

    k = np.arange(int(sr * 0.5))
    kick = np.sin(2 * np.pi * np.cumsum(50 * (1 + 2 * np.exp(-k / (sr * 0.02)))) / sr) * np.exp(-k / (sr * 0.15))
    kin = np.zeros(sr * 3)
    for t0 in (0.1, 0.6, 1.1, 1.6):
        kin[int(t0 * sr):int(t0 * sr) + kick.size] += kick
    kout = -PH.shifted(sg.sosfilt(sg.butter(2, 2000, fs=sr, output="sos"), kin)[:, None], 66)[:, 0] * 0.8
    rows = PH.plan(np.stack([kin] * 2, axis=1), {"Kick Out": np.stack([kout] * 2, axis=1),
                                                  "Hat": rng.normal(0, 0.05, (sr * 3, 2))}, sr, 10.0)
    out, hat = rows
    assert 66 <= out["late_samples"] <= 72 and out["polarity"] == "reversed" and out["shares_source"], out
    assert out["low_sum_db"][1] > out["low_sum_db"][0] + 6, out
    assert not hat["shares_source"], hat
    assert PH.shifted(np.arange(5.0)[:, None], -2)[:, 0].tolist() == [2, 3, 4, 0, 0]

    # compressor maths: the threshold that takes the loud moments down by the target
    from cubase_ai_bridge import dynamics as DY

    assert DY.threshold_for(-10.0, 4.0, 3.0) == -16.0 and DY.threshold_for(-10.0, 3.0, 2.0) == -16.0
    st = DY.level_stats(np.stack([np.r_[0.5 * np.ones(sr // 2), 0.05 * np.ones(sr // 2)]] * 2, axis=1), sr)
    assert abs(st["p95"] - 20 * np.log10(0.5)) < 0.1 and st["p50"] < st["p95"] - 5, st

    # polarity on the pre-filter; the alignment flow on the fakes (every export is the same tone: nothing to move)
    fake, ops = make(da=True)
    r = ops.strip.set_filter("Bass", phase_invert=True)
    assert r["changes"]["phase_invert"]["ok"] and r["after"]["phase_invert"] is True, r
    assert ops.strip.read("Bass")["pre_filter"]["phase_invert"] is True
    import tempfile

    from cubase_ai_bridge.project import ProjectOps

    fake = FakeCubase(da=True)
    with tempfile.TemporaryDirectory() as tmp_name:
        project = Path(tmp_name) / "AIBridge_Test"
        project.mkdir()
        client = BridgeClient(transport_factory=fake)
        client.project_path = str(project / "AIBridge_Test.cpr")
        pm = ProjectOps(client, desk=FakeMediaDesk(fake, project))
        r = PH.PhaseOps(pm).align("Bass", ["钢琴 Piano"], 1, 3, dry_run=True)
        row = r["tracks"][0]
        assert row["late_samples"] == 0 and row["polarity"] == "same" and row["correlation"] > 0.99, r
        json.dumps(r)
    print("  round 8 OK (de-ess, breaths, shift, phase alignment, polarity, compressor maths)")



def _drummer(sr: int, start_bpm: float, end_bpm: float, beats_n: int, rng: Any, lead_s: float = 0.4) -> tuple[Any, list]:
    """Kick on beats 1 (accented) / 3, snare on 2 / 4, hats on eighths; the tempo moving start -> end; +-8 ms jitter."""
    import numpy as np
    from scipy import signal as sg

    beats, t = [], lead_s
    for i in range(beats_n):
        beats.append(t + rng.normal(0, 0.008))
        t += 60 / (start_bpm + (end_bpm - start_bpm) * i / beats_n)
    x = np.zeros(int((t + 1.0) * sr))
    k = np.arange(int(sr * 0.3))
    kick = np.sin(2 * np.pi * np.cumsum(55 * (1 + 2 * np.exp(-k / (sr * 0.02)))) / sr) * np.exp(-k / (sr * 0.12))
    snare = sg.sosfilt(sg.butter(2, [200, 6000], btype="band", fs=sr, output="sos"), rng.normal(0, 1, k.size)) * np.exp(-k / (sr * 0.06)) * 0.6
    hat = sg.sosfilt(sg.butter(2, 7000, btype="high", fs=sr, output="sos"), rng.normal(0, 1, k.size)) * np.exp(-k / (sr * 0.015)) * 0.25

    def put(s: Any, at: float) -> None:
        a = int(at * sr)
        x[a:a + s.size] += s[: max(0, len(x) - a)]

    for i, b in enumerate(beats):
        put(kick * (1.0 if i % 4 == 0 else 0.55) if i % 2 == 0 else snare, b)  # the downbeat's kick accented
        put(hat, b)
        if i + 1 < len(beats):
            put(hat, (b + beats[i + 1]) / 2)
    return np.stack([x, x], axis=1), beats


def test_round9() -> None:
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge import shaping as SH
    from cubase_ai_bridge.audioedit import AudioEditError, pitch_shift, process

    sr = 48000
    rng = np.random.default_rng(9)
    t = np.arange(sr * 2) / sr

    # stereo width and a mono low end
    st = np.stack([np.sin(2 * np.pi * 220 * t), 0.6 * np.sin(2 * np.pi * 220 * t + 0.8)], axis=1) * 0.3
    y, info = SH.width(st, 0.0)
    assert np.allclose(y[:, 0], y[:, 1]) and info["side_to_mid_db"][1] < -100, info
    assert SH.width(st, 2.0)[1]["side_to_mid_db"][1] > info["side_to_mid_db"][0] + 5
    bassy = np.stack([np.sin(2 * np.pi * 60 * t), np.sin(2 * np.pi * 60 * t + 1.2)], axis=1) * 0.3
    y, info = SH.mono_bass(bassy, sr, 120)
    assert info["side_below_db"][1] < info["side_below_db"][0] - 30, info

    # transients: attacks up, or the sustain down, the other part left
    k = np.arange(int(sr * 0.5))
    hit = rng.normal(0, 1, k.size) * np.exp(-k / (sr * 0.08)) * 0.5
    drum = np.zeros(sr * 3)
    for t0 in (0.1, 0.6, 1.1, 1.6):
        drum[int(t0 * sr):int(t0 * sr) + k.size] += hit
    d2 = np.stack([drum] * 2, axis=1)
    _, info = SH.transient(d2, sr, 6, 0)
    assert info["attacks_db"][1] - info["attacks_db"][0] > 4 and abs(info["sustain_db"][1] - info["sustain_db"][0]) < 0.5, info
    _, info = SH.transient(d2, sr, 0, -6)
    assert info["sustain_db"][1] - info["sustain_db"][0] < -3 and abs(info["attacks_db"][1] - info["attacks_db"][0]) < 0.5, info

    # saturation: new harmonics, the level kept; a tube adds even harmonics (2nd), tape mostly odd
    y, info = SH.saturate(st, sr, 18, "tube")
    assert info["distortion_pct"] > 1 and abs(np.sqrt(np.mean(y ** 2)) - np.sqrt(np.mean(st ** 2))) < 1e-6, info
    f = np.fft.rfftfreq(len(y), 1 / sr)

    def harmonics(z: Any) -> tuple[float, float]:  # 2nd and 3rd against the fundamental, dB
        sp = np.abs(np.fft.rfft(z[:, 0] * np.hanning(len(z))))
        at = lambda hz: sp[np.argmin(np.abs(f - hz))]  # noqa: E731
        return 20 * np.log10(at(440) / at(220)), 20 * np.log10(at(660) / at(220))

    h2, _ = harmonics(y)
    assert h2 > -40, ("a tube adds a second harmonic", h2)
    h2, h3 = harmonics(SH.saturate(st, sr, 18, "tape")[0])
    assert h2 < -100 and h3 > -20, ("tape: odd harmonics only", h2, h3)

    # reverse reverb: longer by the swell, which ends where the sound starts
    y, info = SH.reverse_reverb(d2[: sr // 2], sr, 1.0)
    assert info["lead_s"] == 1.0 and len(y) == sr // 2 + sr - 1, info
    pre = y[: int(0.9 * sr)]
    assert np.argmax(np.abs(pre[:, 0])) > 0.7 * sr, "the swell grows toward the start of the sound"

    # pitch with the formants kept: a vowel up 4 semitones keeps its formants, a plain shift moves them
    src = sg.sawtooth(2 * np.pi * 200 * t)

    def formant(x: Any, fc: float, bw: float) -> Any:
        r, th = np.exp(-np.pi * bw / sr), 2 * np.pi * fc / sr
        return sg.lfilter([1 - r], [1, -2 * r * np.cos(th), r * r], x)

    vowel = np.stack([formant(src, 700, 80) + 0.7 * formant(src, 1200, 100)] * 2, axis=1) * 0.1
    f0 = SH.formant_peaks(vowel, sr)
    plain = SH.formant_peaks(pitch_shift(vowel, 4.0), sr)
    kept = SH.formant_peaks(SH.pitch_formant(vowel, sr, 4.0)[0], sr)
    assert all(abs(a - b) / a < 0.06 for a, b in zip(f0, kept)), (f0, kept)
    assert all(b / a > 1.15 for a, b in zip(f0, plain)), (f0, plain)

    # through process(): the new operations and the formant option of pitch
    _, done = process(st, sr, [{"width": 1.5}, {"mono_bass": 100}, {"saturate": {"drive_db": 6, "type": "tape"}}])
    assert done[0].startswith("width x1.5") and done[1].startswith("low end mono") and done[2].startswith("saturated"), done
    _, done = process(vowel, sr, [{"pitch": {"semitones": 3, "formant": True}}])
    assert "formants kept" in done[0], done
    timing: dict = {}
    y, done = process(d2[: sr // 2], sr, [{"reverse_reverb": 0.8}], timing=timing)
    assert abs(timing["lead_s"] - 0.8) < 0.01 and "earlier" in done[0], (timing, done)
    timing = {}
    process(d2[: sr // 2], sr, [{"reverse_reverb": 1.0}], timing=timing)
    assert abs(timing["lead_s"] - 1.0) < 0.01, timing  # 1.0 is a length, not 'true' (1.0 == True in Python)
    try:
        process(st, sr, [{"transient": {}}])
        raise AssertionError("transient needs an amount")
    except AudioEditError:
        pass

    # following a free tempo: beats within a few ms, the downbeat, a tempo per bar
    from cubase_ai_bridge import beats as BT

    x, truth = _drummer(sr, 96, 112, 64, rng)
    found = BT.track_beats(x, sr)
    assert len(found["beats"]) == 64 and 90 < found["bpm"] < 120, (len(found["beats"]), found["bpm"])
    err = [abs(a - b) for a, b in zip(found["beats"], truth)]
    assert max(err) < 0.012, max(err)
    assert BT.downbeat_phase(x, sr, found["beats"], 4) == 0
    plan = BT.tempo_plan(found["beats"], 4, 0)
    assert plan["bars"] == 15 and 94 < plan["events"][0]["bpm"] < 100 and 107 < plan["events"][-1]["bpm"] < 114, plan["events"][::5]
    per_beat = BT.tempo_plan(found["beats"], 4, 0, "beat")
    assert len(per_beat["events"]) == 63 and per_beat["events"][5] == {**per_beat["events"][5], "bar": 1, "beat": 1}
    assert [BT.fold_bpm(b) for b in (200, 50, 100, 140)] == [100, 100, 100, 70]
    print("  round 9 OK (width, mono bass, transients, saturation, reverse reverb, formant pitch, tempo following)")



def test_round10() -> None:
    import numpy as np

    from cubase_ai_bridge import drumreplace as DR
    from cubase_ai_bridge.audioedit import process
    from cubase_ai_bridge.musical import drum_hits
    from cubase_ai_bridge.shaping import detect_tuning

    sr = 48000

    # drum replacement: the recording's kicks found, a sample's attack aligned to each within a fraction of a ms
    x, truth = _drummer(sr, 100, 100, 32, np.random.default_rng(1))
    kicks = [h for h in drum_hits(x, sr) if h["drum"] == "kick"]
    assert len(kicks) >= 14, len(kicks)
    k = np.arange(int(sr * 0.3))
    smp = np.sin(2 * np.pi * np.cumsum(60 * (1 + 2 * np.exp(-k / (sr * 0.015)))) / sr) * np.exp(-k / (sr * 0.1))
    rb, sb = DR.band(x, sr, "kick"), DR.band(smp[:, None], sr, "kick")
    lags = [DR.align_lag(rb, sb, sr, h["t"]) for h in kicks]
    true_k = truth[0::2]
    before = np.mean([min(abs(h["t"] - b) for b in true_k) for h in kicks])
    after = np.mean([min(abs(h["t"] + lag - b) for b in true_k) for h, lag in zip(kicks, lags)])
    assert after < 0.6e-3 and after < before, (before, after)
    g = DR.gains(kicks)
    assert max(g) <= 1 and min(g) < 0.8 * max(g), g  # the accented downbeat louder than beat 3

    # concert pitch: a chord progression at A = 432 found within a cent, corrected to 440
    def chords(a4: float) -> Any:
        rng = np.random.default_rng(0)
        t = np.arange(int(4 * sr)) / sr
        out = np.zeros_like(t)
        seg = len(t) // 3
        for i, c in enumerate(((57, 60, 64), (53, 57, 60), (55, 59, 62))):
            for key in c:
                f = a4 * 2 ** ((key - 69) / 12)
                for h in range(1, 7):
                    out[i * seg:(i + 1) * seg] += (0.1 / h) * np.sin(2 * np.pi * f * h * t[i * seg:(i + 1) * seg] + rng.uniform(0, 6))
        return np.stack([out, out], axis=1)

    for a4 in (432.0, 445.0):
        found = detect_tuning(chords(a4), sr)
        assert abs(found["a4_hz"] - a4) < 0.5 and found["agreement"] > 0.8, (a4, found)
    y, done = process(chords(432.0), sr, [{"concert_pitch": 440}])
    assert abs(detect_tuning(y, sr)["a4_hz"] - 440) < 0.6 and "A4 = 431" in done[0], done
    y, done = process(chords(440.0), sr, [{"concert_pitch": True}])
    assert "already" in done[0], done
    print("  round 10 OK (drum hit alignment and gains, concert pitch)")


async def _batch_check() -> None:
    from cubase_ai_bridge.tools import handle_bridge_tool

    calls = []

    def run(name: str, args: dict) -> Any:
        calls.append(name)
        if name == "cubase_fail":
            raise OpError("no such thing")
        if name == "cubase_crash":
            raise ValueError("could not convert string to float: 'Off'")
        return {"ok": True, "echo": args}

    env = json.loads((await handle_bridge_tool("cubase_batch", {"steps": [
        {"tool": "cubase_get_transport", "args": {}}, {"tool": "cubase_fail", "args": {"x": 1}},
        {"tool": "cubase_list_channels"}]}, run))[0].text)
    obs = env["observed"]
    assert calls == ["cubase_get_transport", "cubase_fail"] and obs["stopped_at"] == 2, obs  # stops on the error
    assert obs["steps"][0]["ok"] and obs["steps"][1]["error"] == "no such thing" and not env["verified"], obs
    env = json.loads((await handle_bridge_tool("cubase_batch", {"steps": [
        {"tool": "cubase_fail"}, {"tool": "cubase_get_transport"}], "stop_on_error": False, "brief": True}, run))[0].text)
    assert [s["ok"] for s in env["observed"]["steps"]] == [False, True] and "observed" not in env["observed"]["steps"][1]
    env = json.loads((await handle_bridge_tool("cubase_batch", {"steps": [{"tool": "cubase_batch"}]}, run))[0].text)
    assert not env["ok"] and "nested" in env["error"], env
    # an unexpected failure inside a step is that step's error: the steps done before it are kept
    env = json.loads((await handle_bridge_tool("cubase_batch", {"steps": [
        {"tool": "cubase_get_transport"}, {"tool": "cubase_crash"}, {"tool": "cubase_list_channels"}]}, run))[0].text)
    steps = env["observed"]["steps"]
    assert steps[0]["ok"] and steps[1]["error"].startswith("ValueError:") and env["observed"]["stopped_at"] == 2, env


def test_round10_batch() -> None:
    asyncio.run(_batch_check())
    print("  round 10 OK (batch of tool calls)")



def test_round11() -> None:
    import numpy as np

    from cubase_ai_bridge import comping as CP

    sr = 48000

    def take(detune: list[float], seed: int, missing: tuple[int, ...] = ()) -> Any:
        """Three phrases of two notes each; every phrase sung `detune` cents sharp; some missing."""
        rng = np.random.default_rng(seed)
        x = rng.normal(0, 0.002, int(sr * 6.6))
        for p, (k1, k2) in enumerate(((57, 60), (64, 62), (60, 57))):
            if p in missing:
                continue
            for j, k in enumerate((k1, k2)):
                a, n = int((0.4 + p * 2.1 + j * 0.8) * sr), int(0.7 * sr)
                tt = np.arange(n) / sr
                f = 440 * 2 ** ((k - 69 + detune[p] / 100) / 12)
                env = np.minimum(1, tt / 0.03) * np.minimum(1, (tt[-1] - tt) / 0.05)
                x[a:a + n] += 0.25 * env * sum(np.sin(2 * np.pi * f * h * tt + 0.2 * np.sin(2 * np.pi * 5 * tt)) / h for h in (1, 2, 3))
        return np.stack([x, x], axis=1)

    a, b, c = take([5, 45, 8], 1), take([40, 4, 35], 2), take([20, 22, 0], 3, missing=(2,))
    assert [(round(s / sr, 1), round(e / sr, 1)) for s, e in CP.phrases([a, b, c], sr)] == [(0.4, 1.9), (2.5, 4.0), (4.6, 6.1)]
    y, rows = CP.comp([a, b, c], sr, "A minor")
    assert [r["take"] for r in rows] == [0, 1, 0], rows
    assert not math.isfinite(rows[2]["scores"][2]["score"]), "a missing phrase is never chosen"
    assert all(abs(r["scores"][r["take"]]["cents_off"] - d) < 3 for r, d in zip(rows, (5, 4, 8))), rows
    got = [CP.score(y[int(r["from_s"] * sr):int(r["to_s"] * sr)], sr, -100, "A minor")["cents_off"] for r in rows]
    assert max(got) < 10, got  # the comp is as good as the best take of every phrase
    print("  round 11 OK (comping takes)")



def test_round12() -> None:
    import numpy as np

    from cubase_ai_bridge import monocheck as MC
    from cubase_ai_bridge import silence as SI
    from cubase_ai_bridge.phase import shifted

    sr = 48000
    rng = np.random.default_rng(12)
    t = np.arange(sr * 3) / sr
    centre = 0.2 * np.sin(2 * np.pi * 440 * t)

    # mono check: a centred sound loses nothing; a flipped low end cancels; wide noise loses 3 dB (not flagged);
    # a 0.5 ms delay between the channels combs (first notch at 1 kHz)
    m = MC.mono_loss(np.stack([centre, centre], axis=1), sr)
    assert m["overall_db"] == 0.0 and MC.problems(m) == [] and m["mono_source"], m
    bass = 0.3 * np.sin(2 * np.pi * 60 * t)
    m = MC.mono_loss(np.stack([bass + centre, -bass + centre], axis=1), sr)
    p = MC.problems(m)
    assert p and p[0]["to_hz"] <= 80 and p[0]["worst_db"] < -40 and m["correlation"] < -0.2, (m["correlation"], p)
    assert any("mono_bass" in tip for tip in MC.advice(m, p)) and any("polarity" in tip for tip in MC.advice(m, p))
    m = MC.mono_loss(rng.normal(0, 0.1, (sr * 3, 2)), sr)
    assert -3.3 < m["overall_db"] < -2.7 and MC.problems(m) == [], (m["overall_db"], MC.problems(m))
    hi = rng.normal(0, 0.1, sr * 3)
    m = MC.mono_loss(np.stack([hi, shifted(hi[:, None], 24)[:, 0]], axis=1), sr)
    p = MC.problems(m)
    assert p and p[0]["from_hz"] <= 1000 <= p[0]["to_hz"], p

    # silences: the gaps between three phrases, the ends included, kept 50 ms inside
    x = rng.normal(0, 0.001, sr * 6)
    for a, b in ((0.5, 1.5), (2.5, 3.0), (4.0, 5.5)):
        x[int(a * sr):int(b * sr)] += 0.3 * np.sin(2 * np.pi * 220 * np.arange(int((b - a) * sr)) / sr)
    found = SI.find_silences(np.stack([x, x], axis=1), sr)["silences"]
    assert found == [(0.0, 0.45), (1.55, 2.45), (3.05, 3.95), (5.55, 6.0)], found
    assert SI.find_silences(np.stack([x, x], axis=1), sr, min_silence_s=1.2)["silences"] == [], "gaps under 1.2 s left"

    # following a free MIDI performance: beats from the note onsets, the bass on the downbeat
    from cubase_ai_bridge import beats as BT

    notes_s, truth, tt = [], [], 0.9
    for i in range(48):
        bpm = 92 + 14 * i / 48
        b = tt + rng.normal(0, 0.006)
        truth.append(b)
        notes_s.append((b, 0.3, 36 if i % 4 == 0 else 60 + (i % 3), 100 if i % 4 == 0 else 70))
        notes_s.append((b + 30 / bpm, 0.2, 64, 60))  # an off-beat eighth
        tt += 60 / bpm
    env, hop_s = BT.notes_envelope([(s, v) for s, _, _, v in notes_s])
    found = BT.beats_from_envelope(env, hop_s, BT.envelope_tempo(env, hop_s))
    assert len(found) == 48 and max(abs(a - b) for a, b in zip(found, truth)) < 0.012, (len(found), found[:3], truth[:3])
    assert BT.midi_downbeat([(s, k, v) for s, _, k, v in notes_s], found, 4) == 0
    print("  round 12 OK (mono check, silences, MIDI tempo following)")



def test_round13() -> None:
    import tempfile

    import numpy as np

    from cubase_ai_bridge import harmonycheck as HC
    from cubase_ai_bridge import loops as LP
    from cubase_ai_bridge.analysis import read_wav
    from cubase_ai_bridge.midiedit import parse_scale

    sr = 48000

    # a seamless loop: four ringing hits; folding the tail onto the start gives exactly what the second of three
    # repeats sounds like; a tail with new sound in it is reported
    n, tail = sr * 2, sr
    k = np.arange(int(sr * 1.5))
    hit = np.sin(2 * np.pi * 330 * k / sr) * np.exp(-k / (sr * 0.4)) * 0.3

    def render(cycles: int) -> Any:
        out = np.zeros((cycles * n + tail, 2))
        for c in range(cycles):
            for t0 in (0.0, 0.5, 1.0, 1.5):
                a = int((c * 2 + t0) * sr)
                out[a:a + hit.size] += hit[: len(out) - a, None]
        return out

    once = render(1)
    y = LP.fold_tail(once, n, sr)
    steady = render(3)[n:2 * n]
    assert float(np.max(np.abs(y[50:] - steady[50:]))) < 1e-9, "the folded loop is the steady state"
    assert not LP.tail_has_new_sound(once, n, sr)
    song = once.copy()
    song[n + int(0.5 * sr):n + int(0.6 * sr)] += 0.8
    assert LP.tail_has_new_sound(song, n, sr)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "loop.wav"
        LP.write_loop_wav(path, y, sr)
        assert LP.read_loop_points(path) == (0, n - 1)
        z, rate, _ = read_wav(path)
        assert rate == sr and z.shape == y.shape and float(np.max(np.abs(z - y))) < 1e-6
    assert LP.seam(y, sr)["jump_vs_median_step"] < 5

    # harmony check: a semitone clash on a strong beat, the bass outside the chord, a passing note left alone,
    # an out-of-key note, parallel octaves between bass and melody
    q, bar = 480, 1920
    bass = [(0, bar, 36), (bar, 2 * bar, 36), (2 * bar, 3 * bar, 43), (3 * bar, 4 * bar, 41)]
    keys = [(b * bar, (b + 1) * bar, k) for b in range(4) for k in ((60, 64, 67), (60, 64, 67), (59, 62, 67), (60, 64, 67))[b]]
    mel = [(0, q, 72), (q, 2 * q, 74), (bar, bar + 2 * q, 77), (bar + 2 * q, bar + 3 * q, 76), (2 * bar, 2 * bar + q, 79),
           (2 * bar + q, 2 * bar + q + 120, 78), (3 * bar, 4 * bar, 72)]
    r = HC.check({"Bass": bass, "Keys": keys, "Lead": mel}, 0, 4 * bar, q, bar, parse_scale("C major"), True,
                 lambda t: f"{t // bar + 1}.{t % bar // q + 1}")
    assert [(c["at"], c["tracks"]) for c in r["clashes"]] == [("2.1", ["Keys", "Lead"]), ("4.1", ["Bass", "Keys"])], r["clashes"]
    assert r["strong_clashes"] == 2 and [b["at"] for b in r["bass_outside_chord"]] == ["4.1"], r
    assert [o["note"] for o in r["out_of_key"]] == ["F#4"] and r["bass_part"] == "Bass" and r["top_part"] == "Lead"
    assert not r["clean"]
    par = HC.check({"Bass": [(0, q, 36), (q, 2 * q, 38)], "Lead": [(0, q, 60), (q, 2 * q, 62)]}, 0, 2 * q, q, bar, None, True)
    assert [p["kind"] for p in par["parallels"]] == ["octaves"], par["parallels"]
    calm = HC.check({"Bass": [(0, bar, 36)], "Keys": [(0, bar, 64), (0, bar, 67)]}, 0, bar, q, bar, parse_scale("C major"))
    assert calm["clean"], calm
    print("  round 13 OK (seamless loops, harmony check)")



def test_round14() -> None:
    import numpy as np

    from cubase_ai_bridge.arrangement import TempoMap
    from cubase_ai_bridge.audiochords import to_progression
    from cubase_ai_bridge.audioedit import process
    from cubase_ai_bridge.automation import AutomationError, follow_points, level_envelope

    sr = 48000
    tm = TempoMap([(0, 120)])

    # follow: a vocal's level mapped onto an EQ band's gain - 0 dB while quiet, -4 dB while loud
    env = [(t * 240, -60.0) for t in range(8)] + [(t * 240, -10.0) for t in range(8, 16)] + [(t * 240, -25.0) for t in range(16, 24)]
    pts = follow_points(env, {"trigger": "Vox", "from": 0, "to": -4}, tm, 0, 24 * 240)
    vals = dict((tm.parse_position(p), v) for p, v in pts)
    assert vals[0] == 0.0 and vals[8 * 240] == -4.0 and vals[16 * 240] == -1.0, pts  # -25 dB: a quarter of the way from quiet (-30) to loud (-10)
    assert len(pts) <= 6, "unchanged stretches are not repeated"
    pts = follow_points(env, {"trigger": "Vox", "from": 0, "to": -4, "loud_db": -40, "quiet_db": -50}, tm, 0, 24 * 240)
    assert pts[-1][1] == -4.0 and len(pts) == 3, pts  # -25 dB is loud now: it stays at -4
    for bad in ({"trigger": "Vox", "from": 0, "to": -4, "loud_db": -50, "quiet_db": -40}, {"trigger": "Vox", "from": "x", "to": 1}):
        try:
            follow_points(env, bad, tm, 0, 24 * 240)
            raise AssertionError(bad)
        except AutomationError:
            pass
    t = np.arange(sr * 2) / sr
    x = np.stack([0.5 * np.sin(2 * np.pi * 200 * t) * (t > 1.0)] * 2, axis=1)
    lv = level_envelope(x, sr)
    at = dict(lv)
    assert at[0.5] < -80 and at[1.5] > -12 and abs(lv[1][0] - 0.01) < 1e-9, (at[0.5], at[1.5])

    # chords per bar to a chord-track progression: unclear bars carry the one before, unknown names simplified
    assert to_progression(["Am", None, "F", "Gsus4", None]) == ("Am | Am | F | Gsus4 | Gsus4", 2)
    assert to_progression(["Fadd9", "C/E"])[0] in ("F | C/E", "Fadd9 | C/E")

    # quantize onto another track's onsets (the onsets given as the Cubase side would)
    clicks = np.zeros((sr * 2, 2))
    late = [0.212, 0.708, 1.236, 1.69]
    for s0 in late:
        a = int(s0 * sr)
        clicks[a:a + 2400] += (np.exp(-np.arange(2400) / 300) * np.sin(2 * np.pi * 300 * np.arange(2400) / sr))[:, None]
    timing = {"onsets_of": lambda name, band: [0.2, 0.7, 1.2, 1.7]}
    y, done = process(clicks, sr, [{"quantize": {"to_track": "Kick"}}], timing=timing)
    assert done[0].startswith("quantized to Kick's onsets") and "4 of 4" in done[0], done
    print("  round 14 OK (follow ducking, chord progression from bars, quantize to a track)")



def test_round15() -> None:
    import numpy as np

    from cubase_ai_bridge import click as CK
    from cubase_ai_bridge import delaysync as DS
    from cubase_ai_bridge.analysis import loudness
    from cubase_ai_bridge.arrangement import TempoMap
    from cubase_ai_bridge.audioedit import AudioEditError, process

    # note values in ms at a tempo, and the plug-ins' own option texts
    assert round(DS.note_ms("1/4", 120), 3) == 500.0 and round(DS.note_ms("1/8.", 120), 3) == 375.0
    assert round(DS.note_ms("1/8T", 120), 3) == 166.667 and round(DS.note_ms("1/16", 90), 2) == 166.67
    assert DS.steinberg_option("1/8.") == "1 / 8 D" and DS.steinberg_option("1/4T") == "1 / 4 T"
    assert DS.steinberg_option("1/2") == "1 / 2" and DS.valhalla_options("1/16D") == ("Dotted", "1/16")
    for bad in ("1/3", "8th", "1/8x"):
        try:
            DS.parse_note(bad)
            raise AssertionError(bad)
        except ValueError:
            pass

    # a click along a tempo change: beats where the map puts them, the bar's first beat higher
    tm = TempoMap([(0, 120), (4 * 1920, 90)])
    beats = CK.beat_ticks(tm, 1, 6)
    assert len(beats) == 24 and [b for _, b in beats[:5]] == [True, False, False, False, True]
    y = CK.render(tm, beats, 48000)
    t16 = tm.ticks_to_seconds(beats[16][0]) - tm.ticks_to_seconds(beats[0][0])
    assert abs(t16 - 8.0) < 1e-6  # four bars of 4/4 at 120
    assert abs((tm.ticks_to_seconds(beats[17][0]) - tm.ticks_to_seconds(beats[16][0])) - 60 / 90) < 1e-6
    a = int(round(t16 * 48000))
    seg = y[a:a + 1200, 0]
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
    f = np.fft.rfftfreq(len(seg), 1 / 48000)
    assert abs(f[int(np.argmax(spec))] - 1500) < 60, "bar 5's first beat is the high blip"

    # loudness: an event brought to a target LUFS
    t = np.arange(48000 * 3) / 48000
    x = np.stack([0.05 * np.sin(2 * np.pi * 440 * t)] * 2, axis=1)
    out, done = process(x, 48000, [{"loudness": -18}])
    assert abs(loudness(out, 48000)["integrated_lufs"] + 18) < 0.2 and done[0].startswith("loudness"), done
    try:
        process(x, 48000, [{"loudness": -2}])
        raise AssertionError("out of range")
    except AudioEditError:
        pass
    print("  round 15 OK (delay sync note values, click track, event loudness)")



def test_round16() -> None:
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge import gainmatch as GM
    from cubase_ai_bridge import lowclean as LC
    from cubase_ai_bridge import shaping as SH
    from cubase_ai_bridge.audiomidi import melody

    sr = 48000
    rng = np.random.default_rng(16)
    t = np.arange(sr * 4) / sr

    # the low cut: under a voice's lowest partial (its rumble below goes), under a pad's lowest note, none for a bass
    vox = sum((0.1 / k) * np.sin(2 * np.pi * 220 * k * t) for k in range(1, 10))
    vox = vox + sg.sosfilt(sg.butter(2, 60, fs=sr, output="sos"), rng.normal(0, 0.05, len(t)))
    c = LC.cutoff(np.stack([vox, vox], axis=1), sr)
    assert 150 < c["cut_hz"] < 200, c
    pad = sum(0.05 * np.sin(2 * np.pi * f * t) for f in (110, 220, 330, 440))
    c = LC.cutoff(np.stack([pad, pad], axis=1), sr)
    assert 70 < c["cut_hz"] < 100, c
    bass = 0.3 * np.sin(2 * np.pi * 55 * t) + 0.1 * np.sin(2 * np.pi * 110 * t)
    assert LC.cutoff(np.stack([bass, bass], axis=1), sr) is None
    # loud rumble and 50 Hz hum under a voice: the cut still goes under its lowest note, not into the rumble
    loud = vox + sg.sosfilt(sg.butter(2, 60, fs=sr, output="sos"), rng.normal(0, 0.6, len(t))) + 0.02 * np.sin(2 * np.pi * 50 * t)
    c = LC.cutoff(np.stack([loud, loud], axis=1), sr)
    assert c["basis"] == "lowest note" and 150 < c["cut_hz"] < 200, c
    # a guitar's low E (strong 82 Hz) is no low part; a hi-hat (no note) falls back to the energy share
    gtr = sum((0.1 / k) * np.sin(2 * np.pi * 82.4 * k * t) for k in range(1, 12))
    assert 60 < LC.cutoff(np.stack([gtr, gtr], axis=1), sr)["cut_hz"] < 70
    hat = sg.sosfilt(sg.butter(4, 6000, "highpass", fs=sr, output="sos"), rng.normal(0, 0.2, len(t)))
    c = LC.cutoff(np.stack([hat, hat], axis=1), sr)
    assert c["basis"].endswith("energy") and c["cut_hz"] == 400.0, c
    v2 = np.stack([vox, vox], axis=1)
    cut = sg.sosfilt(sg.butter(4, 173, btype="highpass", fs=sr, output="sos"), v2, axis=0)
    assert LC.energy_below(cut, sr, 173) < LC.energy_below(v2, sr, 173) - 3
    assert abs(LC.level_above(cut, sr, 173) - LC.level_above(v2, sr, 173)) < 1.0
    assert LC.LOW_NAMES.search("Bass DI") and LC.LOW_NAMES.search("底鼓") and not LC.LOW_NAMES.search("Keys")

    # the output parameter a gain match moves
    params = [{"title": "Threshold", "d": "-20.0 dB"}, {"title": "Ratio", "d": "2.00:1"}, {"title": "Output", "d": "0.0 dB"}]
    assert GM.output_param(params)["title"] == "Output"
    assert GM.output_param([{"title": "MakeUp", "d": "3.0 dB"}])["title"] == "MakeUp"
    assert GM.output_param([{"title": "Drive", "d": "10 %"}]) is None

    # formants moved, the pitch kept
    src = sg.sawtooth(2 * np.pi * 200 * t[: sr * 2])

    def formant(x: Any, fc: float, bw: float) -> Any:
        r, th = np.exp(-np.pi * bw / sr), 2 * np.pi * fc / sr
        return sg.lfilter([1 - r], [1, -2 * r * np.cos(th), r * r], x)

    vowel = np.stack([formant(src, 700, 80) + 0.7 * formant(src, 1200, 100)] * 2, axis=1) * 0.1
    y, info = SH.formant_shift(vowel, sr, 4.0)
    f0, f1 = SH.formant_peaks(vowel, sr), SH.formant_peaks(y, sr)
    assert all(1.15 < b / a < 1.35 for a, b in zip(f0, f1)), (f0, f1)
    assert abs(melody(y, sr)[0]["pitch"] - melody(vowel, sr)[0]["pitch"]) < 0.2
    try:
        SH.formant_shift(vowel, sr, 0)
        raise AssertionError("0 st")
    except SH.ShapingError:
        pass

    # master QC: a clean file passes the hard checks; clipping, a dropout and a click are caught
    import tempfile

    from scipy.io import wavfile

    from cubase_ai_bridge import masterqc as QC

    music = 0.12 * np.sin(2 * np.pi * 220 * t) + 0.02 * rng.normal(0, 1, len(t))
    good = np.stack([music, music * 0.98], axis=1)
    with tempfile.TemporaryDirectory() as tmp:
        wavfile.write(Path(tmp) / "good.wav", sr, good.astype(np.float32))
        r = QC.qc(Path(tmp) / "good.wav")
        status = {c["check"]: c["status"] for c in r["checks"]}
        assert all(status[k] == "pass" for k in ("format", "clipping", "true peak", "DC offset", "dropouts", "clicks", "mono")), status
        assert len(r["platforms"]) == 5 and r["platforms"][2]["platform"] == "Apple Music"
        bad = good.copy()
        bad[sr * 2:sr * 2 + 3000] = 0
        bad[sr * 3] += 0.9
        bad[sr * 3 + 1] -= 0.5
        bad = np.clip(bad * 9, -1, 1)
        wavfile.write(Path(tmp) / "bad.wav", sr, bad.astype(np.float32))
        r = QC.qc(Path(tmp) / "bad.wav")
        status = {c["check"]: c["status"] for c in r["checks"]}
        assert status["clipping"] == "fail" and status["dropouts"] == "fail" and r["verdict"] == "fail", status
    assert QC.dropouts(np.stack([np.r_[np.zeros(100), np.ones(sr), np.zeros(4800), np.ones(sr), np.zeros(100)]] * 2, axis=1), sr) == [
        (round((100 + sr) / sr, 3), round((100 + sr + 4800) / sr, 3))]
    # a saw / pulse wave's edges are no clicks (a synth lead must not be 'declicked'); clicks on top of one are
    from cubase_ai_bridge.audiofx import find_clicks

    tt = t[: sr * 3]
    saw = 0.2 * sg.sawtooth(2 * np.pi * 220 * tt * (1 + 0.01 * np.sin(2 * np.pi * 5 * tt)))
    assert find_clicks(np.stack([saw, saw], axis=1), sr) == []
    pulse = 0.2 * sg.square(2 * np.pi * 110 * tt, 0.1)
    assert find_clicks(np.stack([pulse, pulse], axis=1), sr) == []
    hit = np.stack([saw, saw], axis=1)
    for k in (int(0.5 * sr) + 17, int(1.3 * sr) + 5, int(2.1 * sr) + 101):
        hit[k] += 0.3
    assert [round(a / sr, 1) for a, _ in find_clicks(hit, sr)] == [0.5, 1.3, 2.1]
    print("  round 16 OK (low cuts, gain-match parameter, formant shift, master QC, saw edges no clicks)")



def test_round17() -> None:
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge import chops as CH
    from cubase_ai_bridge import report as RP
    from cubase_ai_bridge.silence import find_silences

    # chops: the stretches between silences, cut to their attack, named by their main note (C3 = 60)
    assert CH.slices([(0.0, 0.2), (0.65, 1.0)], 2.0, 0.12) == [(0.2, 0.65), (1.0, 2.0)]
    assert CH.slices([(0.3, 0.35)], 0.4, 0.12) == [(0.0, 0.3)]
    sr = 48000
    rng = np.random.default_rng(17)

    def note(f: float, dur: float) -> Any:
        t = np.arange(int(sr * dur)) / sr
        env = np.minimum(1, np.minimum(t / 0.03, (dur - t) / 0.06))
        return 0.25 * sg.sawtooth(2 * np.pi * f * t) * env

    parts = [np.zeros(int(sr * 0.2))]
    for f, d in ((220.0, 0.45), (261.63, 0.5), (196.0, 0.6)):
        parts += [note(f, d), np.zeros(int(sr * 0.35))]
    x = np.concatenate(parts) + 0.0005 * rng.normal(0, 1, sum(len(p) for p in parts))
    x = np.stack([x, x], axis=1)
    found = find_silences(x, sr, None, 0.25, 0.01)
    cut = [CH.trim(x, sr, a, b, found["threshold_db"]) for a, b in CH.slices(found["silences"], len(x) / sr, 0.12)]
    assert len(cut) == 3, cut
    assert abs(cut[0][0] - 0.2) < 0.012 and abs((cut[0][1] - cut[0][0]) - 0.47) < 0.03, cut
    names = [CH.main_note(x[int(a * sr):int(b * sr)], sr) for a, b in cut]
    assert names == ["A2", "C3", "G2"], names
    assert CH.main_note(rng.normal(0, 0.1, (sr // 2, 2)), sr) is None

    # the report: tracks with their inserts (bypassed shown), sends, EQ and cuts; sections, chords and the mix
    info = {"project": "Song", "when": "2026-12-03 10:00", "tempo": 120.0, "signature": "4/4",
            "tempo_changes": [{"position": "9. 1. 1.  0", "bpm": 100.0}],
            "sections": [{"id": 1, "start": "1. 1. 1.  0", "end": "9. 1. 1.  0"}],
            "chords": [{"position": "1. 1. 1.  0", "chord": "Am"}, {"position": "2. 1. 1.  0", "chord": "F"}],
            "tracks": [{"name": "Vox", "type": "audio", "events": "3 (bar 1-8)", "volume": "-3.00", "pan": "C",
                        "mute": False, "solo": True, "inserts": [{"plugin": "Compressor"}, {"plugin": "DeEsser", "bypass": True}],
                        "sends": [{"destination": "Reverb", "level": "-12.0 dB"}],
                        "eq": [{"band": 2, "type": "Parametric", "freq": "3000 Hz", "gain": "-2.0 dB"}], "cuts": "low cut 120Hz"}],
            "outputs": [{"name": "Stereo Out", "volume": "0.00", "inserts": [{"plugin": "Limiter"}]}],
            "mix": {"lufs": -14.1, "true_peak_dbtp": -1.2, "lra_lu": 5.0, "range": "bar 1 to bar 8", "regions": {"sub": 10.0}}}
    md = RP.render(info)
    assert md.startswith("# Song") and "bar 9: 100.0" in md and "| Vox | audio | 3 (bar 1-8) | -3.00 | C | S |" in md, md
    assert "DeEsser (bypassed)" in md and "Reverb -12.0 dB" in md and "low cut 120Hz" in md and "1: Am | 2: F" in md
    assert "- Stereo Out: 0.00 (Limiter)" in md and "-14.1 LUFS" in md
    quiet = RP.render({**info, "mix": {"lufs": None, "range": "bar 1 to bar 4"}})
    assert "- Silent over bar 1 to bar 4" in quiet and "None" not in quiet.split("## Mix")[1]
    print("  round 17 OK (chops: slices, attack trim, note names; project report)")



def test_round18() -> None:
    import numpy as np

    from cubase_ai_bridge import hum as H

    sr = 48000
    t = np.arange(sr * 6) / sr
    rng = np.random.default_rng(18)
    gate = (np.sin(2 * np.pi * 0.5 * t) > -0.3).astype(float)
    vox = sum((0.08 / k) * np.sin(2 * np.pi * 196 * k * t * (1 + 0.003 * np.sin(2 * np.pi * 5 * t))) for k in range(1, 12)) * gate
    noise = 0.002 * rng.normal(0, 1, len(t))

    def st(v: Any) -> Any:
        return np.stack([v, v], axis=1)

    # 60 Hz hum (drifted to 59.9) under a voice: found where it sits, notched out, the voice untouched
    hum = sum((0.01 / k) * np.sin(2 * np.pi * 59.9 * k * t + k) for k in (1, 2, 3, 5, 7))
    x = st(vox + hum + noise)
    d = H.detect_hum(x, sr)
    assert d["base_hz"] == 60.0 and abs(d["hz"] - 59.9) < 0.05 and {1, 2, 5} <= {h["k"] for h in d["harmonics"]}, d
    y, info = H.remove_hum(x, sr)
    assert info["removed"] == len(info["harmonics"]), info
    from scipy import signal as sg

    f, p0 = sg.welch(x[:, 0], sr, nperseg=8192)
    _, p1 = sg.welch(y[:, 0], sr, nperseg=8192)
    i = int(np.argmin(abs(f - 196)))
    assert abs(10 * np.log10(p1[i] / p0[i])) < 0.2
    # a 50 Hz buzz without its fundamental (odd harmonics, drifted to 50.2)
    buzz = sum(0.004 * np.sin(2 * np.pi * 50.2 * k * t + k) for k in (3, 5, 7, 9))
    b = H.detect_hum(st(vox + buzz + noise), sr)
    assert b["base_hz"] == 50.0 and abs(b["hz"] - 50.2) < 0.05 and {3, 5, 9} <= {h["k"] for h in b["harmonics"]}, b
    # no hum: a voice, a pad on A (its 12th harmonic of 55 Hz is 660 = 11 x 60), basses just off the mains
    assert H.detect_hum(st(vox + noise), sr) is None
    pad = sum(0.05 * np.sin(2 * np.pi * f0 * t) for f0 in (110, 138.6, 164.8, 220)) + sum(0.03 / k * np.sin(2 * np.pi * 55 * k * t) for k in range(1, 12))
    assert H.detect_hum(st(pad + noise), sr) is None
    for f0 in (49.0, 58.27, 61.74, 98.0):
        bass = sum(0.1 / k * np.sin(2 * np.pi * f0 * k * t) for k in range(1, 12))
        assert H.detect_hum(st(bass + noise), sr) is None, f0
    try:
        H.remove_hum(st(vox + noise), sr)
        raise AssertionError("no hum")
    except H.HumError:
        pass

    # wobble: the pitch sways by the asked cents (measured on a tone), the length kept; the gate: muted steps down
    from scipy.signal import hilbert

    from cubase_ai_bridge import motion as M

    tone = st(0.2 * np.sin(2 * np.pi * 440 * t))
    y, info = M.wobble(tone, sr, wow_cents=20, flutter_cents=0, drift=0)
    assert y.shape == tone.shape and 18 < info["peak_cents"] < 24, info
    c = 1200 * np.log2(np.diff(np.unwrap(np.angle(hilbert(y[:, 0])))) * sr / (2 * np.pi)/ 440)[sr // 2:-sr // 2]
    assert 16 < np.percentile(c, 99) < 24 and -24 < np.percentile(c, 1) < -16 and abs(c.mean()) < 3, (np.percentile(c, 1), c.mean())
    step = sr // 8
    g, gi = M.pattern_gate(tone, sr, list(range(0, len(t) + 1, step)), "x-x- xx-x", depth_db=-40)
    assert gi["pattern"] == "x-x-xx-x" and gi["steps"] == 48 and gi["played"] == 30, gi
    lv = [20 * np.log10(np.sqrt((g[i * step + 500:(i + 1) * step - 500, 0] ** 2).mean() / (tone[i * step + 500:(i + 1) * step - 500, 0] ** 2).mean()))
          for i in range(8)]
    assert [round(v) for v in lv] == [0, -40, 0, -40, 0, 0, -40, 0], lv
    assert np.abs(np.diff(g[:, 0])).max() <= np.abs(np.diff(tone[:, 0])).max() + 1e-6  # no click at the edges
    # autopan: hard left a quarter of the way through the cycle, hard right at three quarters, the power kept
    y, _ = M.autopan(tone, sr, sr, depth=1.0)
    win = sr // 50
    for q, side in ((1, 0), (3, 1)):
        a = int(q * sr / 4) - win // 2
        lv = 20 * np.log10(np.sqrt((y[a:a + win] ** 2).mean(axis=0)) / np.sqrt((tone[a:a + win] ** 2).mean(axis=0)) + 1e-12)
        assert lv[side] > 2.5 and lv[1 - side] < -25, (q, lv)
    assert abs((y ** 2).sum(axis=1).mean() / (tone ** 2).sum(axis=1).mean() - 1) < 0.01
    for bad in ("xxxx", "----", "x?x-"):
        try:
            M.parse_pattern(bad)
            raise AssertionError(bad)
        except M.MotionError:
            pass
    print("  round 18 OK (hum and buzz notched out, voices / pads / basses left alone; wow and flutter; pattern gate)")



def test_round19() -> None:
    from cubase_ai_bridge.compose import parse_chord, pitch
    from cubase_ai_bridge.counter import CounterError, _held, counter_line

    mel = [("E4", 0, 1), ("D4", 1, 0.5), ("C4", 1.5, 0.5), ("E4", 2, 1), ("F4", 4, 3),
           ("E4", 8, 0.5), ("G4", 8.5, 0.5), ("E4", 9, 0.5), ("C4", 9.5, 0.5), ("D4", 10, 1), ("E4", 11, 1), ("D4", 12, 2)]
    melody = [(s, length, pitch(n), 96) for n, s, length in mel]
    melody += [(s + 16, length, k, v) for s, length, k, v in melody]

    def check(chords: str, above: bool) -> list[list[Any]]:
        notes, info = counter_line(melody, chords, 32, 4, above=above)
        names = chords.split()
        starts = {n[1]: n for n in notes}
        prev = None
        for i in range(8):
            ch = parse_chord(names[i % 4])
            k = starts[4.0 * i][0]
            pcs = {(ch["root"] + j) % 12 for j in ch["intervals"]}
            assert k % 12 in pcs, (chords, i, k)  # a chord tone on every chord
            m = _held(melody, 4.0 * i)
            if m is not None:
                assert (k > m) if above else (k < m), (chords, i, k, m)  # never crossing, no unison
                assert abs(k - m) % 12 not in (1, 11), (chords, i, k, m)
            if prev is not None and m is not None and prev[1] is not None:
                same = (prev[1] - prev[0]) % 12 == (m - k) % 12 and (m - k) % 12 in (0, 7)
                assert not (same and (m - prev[1]) * (k - prev[0]) > 0), "parallel fifths / octaves"
            prev = (k, m)
        for k, s, length, v in notes:  # passing notes never a second / octave against a held melody note
            m = _held(melody, s)
            if s not in (4.0 * i for i in range(8)) and m is not None:
                assert abs(k - m) % 12 not in (0, 1, 11), (s, k, m)
        line = [n[0] for n in notes]
        assert sum(abs(b - a) for a, b in zip(line, line[1:])) / (len(line) - 1) <= 3.0, line  # smooth
        assert info["passing_notes"] >= 3, info  # it moves where the melody rests / holds
        assert all(0.5 <= n[2] <= 4 for n in notes)
        return notes

    check("Am F C G", False)
    check("Am F C G", True)
    jazz = check("Dm7 G7 Cmaj7 A7", False)
    # ii-V-I: the guide-tone line - seventh of Dm7 (C) to third of G7 (B) to seventh of Cmaj7 (B)
    assert [jazz_n[0] % 12 for jazz_n in jazz if jazz_n[1] in (0.0, 4.0, 8.0)] == [0, 11, 11], jazz
    try:
        counter_line([], "Am F", 8, 4)
        raise AssertionError("empty melody")
    except CounterError:
        pass
    print("  round 19 OK (counter-melody: chord tones, no crossing / clashes / parallels, smooth, guide tones)")



def test_round20() -> None:
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge import plosive as P

    sr = 48000
    rng = np.random.default_rng(20)

    def vowel(f: float, dur: float) -> Any:
        t = np.arange(int(sr * dur)) / sr
        src = sg.sawtooth(2 * np.pi * f * t)

        def formant(x: Any, fc: float, bw: float) -> Any:
            r, th = np.exp(-np.pi * bw / sr), 2 * np.pi * fc / sr
            return sg.lfilter([1 - r], [1, -2 * r * np.cos(th), r * r], x)

        y = formant(src, 700, 90) + 0.6 * formant(src, 1150, 110) + 0.2 * formant(src, 2600, 160)
        y = sg.sosfilt(sg.butter(2, 90, "highpass", fs=sr, output="sos"), y)
        env = np.minimum(1, np.minimum(t / 0.02, (dur - t) / 0.05))
        return 0.25 * y * env / np.abs(y).max()

    def pop(dur: float = 0.06) -> Any:
        n = int(sr * dur)
        t = np.arange(n) / sr
        burst = sg.sosfilt(sg.butter(2, 100, fs=sr, output="sos"), rng.normal(0, 1, n)) + np.sin(2 * np.pi * 45 * t)
        return 0.5 * burst * np.hanning(n) / np.abs(burst).max()

    parts, truth, pos = [], [], 0
    for i, f in enumerate((220, 247, 196, 262, 220, 175)):
        gap = np.zeros(int(sr * 0.3))
        parts.append(gap)
        pos += len(gap)
        v = vowel(f, 0.5)
        if i in (0, 2, 3):
            v[: int(sr * 0.06)] += pop()
            truth.append(pos / sr)
        parts.append(v)
        pos += len(v)
    x = np.concatenate(parts) + 0.0005 * rng.normal(0, 1, pos)
    x = np.stack([x, x], axis=1)
    found = P.find_plosives(x, sr)
    assert [round(a / sr, 1) for a, _ in found] == [round(t, 1) for t in truth], (found, truth)
    y, info = P.remove_plosives(x, sr)
    assert info["pops"] == 3 and all(d < -20 for d in info["low_down_db"]), info
    f, p0 = sg.welch(x[:, 0], sr, nperseg=4096)
    _, p1 = sg.welch(y[:, 0], sr, nperseg=4096)
    band = (f > 300) & (f < 4000)
    assert abs(10 * np.log10(p1[band].sum() / p0[band].sum())) < 0.1  # the voice itself untouched
    clean = np.concatenate([vowel(f, 0.5) for f in (220, 247, 196)])
    assert P.find_plosives(np.stack([clean, clean], axis=1), sr) == []
    t = np.arange(sr * 2) / sr
    male = sum((0.1 / k) * np.sin(2 * np.pi * 98 * k * t) for k in range(1, 15)) * (np.sin(2 * np.pi * 1.5 * t) > 0)
    assert P.find_plosives(np.stack([male, male], axis=1), sr) == []  # a low voice's own fundamental is no pop

    # the stereo spread: low end, lead and stereo sources centred, pairs mirrored, the rest balanced by energy
    from cubase_ai_bridge import stereo as SP

    assert SP._pairs(["Vocal", "Guitar", "Gtr L", "Gtr R", "Keys (1)", "Keys (2)", "BV", "BV Dbl", "Pad"]) == {
        "Gtr L": ("gtr", -1), "Gtr R": ("gtr", 1), "Keys (1)": ("keys", -1), "Keys (2)": ("keys", 1),
        "BV": ("bv", -1), "BV Dbl": ("bv", 1)}
    assert [SP._amount(c, False, 0.8) for c in (500, 1000, 4000, 8000)] == [20, 33, 60, 70]
    rows = {n: {"centroid_hz": c, "correlation": r, "power_db": p, "pan_now": 0} for n, c, r, p in (
        ("Kick", 120, 1.0, -18), ("Bass", 180, 1.0, -16), ("Lead Vox", 1500, 1.0, -17), ("Pad", 900, 0.4, -22),
        ("Gtr L", 1800, 1.0, -21), ("Gtr R", 1800, 1.0, -21), ("Keys", 700, 1.0, -20), ("Hats", 8000, 1.0, -28),
        ("Shaker", 6000, 1.0, -30), ("Pluck", 2500, 1.0, -23), ("Sub drone", 90, 1.0, -26))}
    p = SP.plan(rows, 0.8)
    assert all(p[n]["pan"] == 0 for n in ("Kick", "Bass", "Lead Vox", "Pad", "Sub drone")), p
    assert (p["Gtr L"]["pan"], p["Gtr R"]["pan"]) == (-80, 80)
    assert p["Hats"]["pan"] * p["Shaker"]["pan"] < 0 and min(abs(p["Hats"]["pan"]), abs(p["Shaker"]["pan"])) >= 55
    assert abs(p["Keys"]["pan"]) < abs(p["Pluck"]["pan"])  # brighter further out
    assert abs(SP.balance(rows, {n: v["pan"] for n, v in p.items()})) < 0.05
    kept = SP.plan({**rows, "Keys": {**rows["Keys"], "pan_now": 40}}, 0.8, movable=set(rows) - {"Keys"})
    assert "Keys" not in kept and kept["Pluck"]["pan"] < 0  # a set pan is kept and counted: the next goes the other way
    x = np.stack([np.sin(np.arange(4800) / 7.0), np.sin(np.arange(4800) / 7.0 + 1.2)], axis=1)
    m = SP.measure(x, 48000)
    assert m["correlation"] < 0.9 and 1000 < m["centroid_hz"] < 1200, m
    print("  round 20 OK (plosive pops high-passed, the voice left alone; stereo spread plan)")



def test_round21() -> None:
    from cubase_ai_bridge.compose import ComposeError
    from cubase_ai_bridge.midiedit import transform
    from cubase_ai_bridge.voicing import VoicingError, chords_of, revoice

    def block(chords: list[tuple[int, ...]]) -> list[dict[str, Any]]:
        return [{"start": i * 1920, "end": (i + 1) * 1920 - 10, "key": k, "vel": 90 + j, "channel": 1}
                for i, keys in enumerate(chords) for j, k in enumerate(keys)]

    def laid(out: list[dict[str, Any]]) -> list[list[int]]:
        return [sorted(out[i]["key"] for i in g) for g in chords_of(out)]

    # root-position C Am F G over a bass: smooth keeps the bass, the pitch classes, and moves the voices far less
    prog = [(36, 60, 64, 67), (45, 69, 72, 76), (41, 65, 69, 72), (43, 67, 71, 74)] * 2
    src = block(prog)
    out, info = revoice(src, "smooth")
    got = laid(out)
    assert [c[0] for c in got] == [p[0] for p in prog]  # the bass stays
    assert all({k % 12 for k in c} == {k % 12 for k in p} for c, p in zip(got, prog))
    assert info["voice_movement"][1] < info["voice_movement"][0] / 2, info
    assert all(max(abs(a - b) for a, b in zip(x[1:], y[1:])) <= 3 for x, y in zip(got, got[1:])), got  # steps, no leaps
    assert sorted(n["vel"] for n in out) == sorted(n["vel"] for n in src)  # velocities stay with the voices
    # drop2 on seventh chords: the second voice from the top an octave down - Cmaj7 as C G B E over the bass
    sev = [(36, 60, 64, 67, 71), (45, 69, 72, 76, 79), (38, 62, 65, 69, 72), (43, 67, 71, 74, 77)]
    out, _ = revoice(block(sev), "drop2")
    got = laid(out)
    assert all({k % 12 for k in c} == {k % 12 for k in p} for c, p in zip(got, sev))
    assert all(c[-1] - c[1] > 12 for c in got), got  # spread over more than an octave
    assert got[0][1:] == [60, 67, 71, 76], got[0]  # C3 G3 B3 E4
    for part in (src, revoice(src, "smooth")[0]):  # triads, also already close together: open triads, an octave+ wide
        out, _ = revoice(part, "drop2")
        assert all(c[-1] - c[1] > 12 and {k % 12 for k in c} == {k % 12 for k in p} for c, p in zip(laid(out), prog)), laid(out)
    # keep_top: the melody note on top stays; two-note intervals and single notes are left alone
    tops = block([(60, 64, 67, 72), (57, 60, 64, 69), (53, 57, 60, 65), (55, 59, 62, 67)])
    out, _ = revoice(tops, "smooth", keep_bass=False, keep_top=True)
    assert [c[-1] for c in laid(out)] == [72, 69, 65, 67]
    line = [{"start": i * 480, "end": i * 480 + 400, "key": k, "vel": 80, "channel": 1} for i, k in enumerate((60, 62, 64))]
    try:
        revoice(line, "smooth")
        raise AssertionError("no chords")
    except VoicingError:
        pass
    # through transform (as cubase_edit_midi runs it), with a range
    t = transform(src, revoice={"style": "smooth", "range": [55, 79]})
    assert all(55 <= k <= 79 for c in laid(t) for k in c[1:]), laid(t)
    try:
        transform(src, revoice="bebop")
        raise AssertionError("bad style")
    except ComposeError:
        pass
    print("  round 21 OK (chords re-voiced: smooth voice leading, drop2, keep bass / top)")



def test_round22() -> None:
    from cubase_ai_bridge.compose import ComposeError
    from cubase_ai_bridge.midiclean import cleanup, velocity_compress
    from cubase_ai_bridge.midiedit import transform

    def n(s: int, e: int, k: int, v: int = 90) -> dict[str, Any]:
        return {"start": s, "end": e, "key": k, "vel": v, "channel": 1}

    notes = [n(0, 480, 60), n(4, 300, 60, 70),  # a double: the first (longer) stays
             n(480, 1200, 62), n(960, 1400, 62),  # an overlap: the first cut short
             n(1500, 1510, 64),  # a blip
             n(1920, 1920 + 480 * 40, 65),  # a stuck note
             n(0, 480, 67), n(0, 480, 64)]  # a chord: left alone
    out, info = cleanup(notes, max_quarters=16)
    assert info == {"doubles": 1, "overlaps_cut": 1, "blips": 1, "stuck_cut": 1, "notes": [8, 6]}, info
    assert [(x["start"], x["end"], x["key"]) for x in out] == [(0, 480, 60), (0, 480, 64), (0, 480, 67), (480, 959, 62),
                                                                (960, 1400, 62), (1920, 9600, 65)], out
    out, _ = cleanup([n(0, 245, 60, 40), n(5, 480, 60, 90)])  # a double trigger: the stronger, longer one stays
    assert [(x["start"], x["end"], x["vel"]) for x in out] == [(5, 480, 90)], out
    out, info = velocity_compress([n(0, 1, 60, v) for v in (30, 60, 90, 120)], 50)
    assert [x["vel"] for x in out] == [52, 68, 82, 98] and info["range"] == [[30, 120], [52, 98]], info
    # through transform: cleanup first (before a transpose), the compression after the velocity changes
    t = transform(notes, transpose=12, cleanup=True, velocity_compress=100)
    assert len(t) == 6 and {x["key"] for x in t} == {72, 74, 76, 77, 79} and len({x["vel"] for x in t}) == 1, t
    try:
        transform(notes, velocity_compress=0)
        raise AssertionError("0 %")
    except ComposeError:
        pass
    print("  round 22 OK (MIDI cleanup: doubles, overlaps, blips, stuck notes; velocity compression)")



def test_round23() -> None:
    from cubase_ai_bridge import modulate as MD

    assert MD.transpose_symbol("Am7", 2) == "Bm7" and MD.transpose_symbol("F#m/C#", 1) == "Gm/D"
    assert MD.transpose_symbol("Bb", 2) == "C" and MD.transpose_symbol("Eb7", 1) == "E7" and MD.transpose_symbol("Ab", 1) == "A"
    assert MD.transpose_symbol("Cmaj7", 1) == "C#maj7" and MD.transpose_symbol("Cmaj7", 1, flats=True) == "Dbmaj7"
    assert MD.transpose_symbol("G/B", -2) == "F/A" and MD.transpose_symbol("Dbm", 12) == "Dbm"
    try:
        MD.transpose_symbol("H7", 1)
        raise AssertionError("not a chord")
    except MD.ModulateError:
        pass
    plan = MD.plan_tracks([
        {"name": "Piano", "type": "instrument", "notes": [{"channel": 0}]},
        {"name": "Drums", "type": "instrument", "notes": [{"channel": 9}]},
        {"name": "Beat", "type": "midi", "notes": [{"channel": 9}, {"channel": 9}]},
        {"name": "Vocal", "type": "audio"}, {"name": "Drum Loop", "type": "audio"},
        {"name": "FX", "type": "fx"}])
    assert plan == {"midi": ["Piano"], "audio": ["Vocal"], "left_alone": ["Drums (drums)", "Beat (drums)", "Drum Loop (drums)"]}, plan
    # the MIDI export parks the selection on a track without notes (Cubase writes the chord track's notes into
    # the selected track) and puts it back
    from types import SimpleNamespace

    calls: list[Any] = []

    class _Direct:
        sel = {2: True}

        def flag(self, i: int, tag: int) -> bool:
            return self.sel.get(i, False)

        def set_flag(self, i: int, tag: int, on: bool) -> None:
            calls.append(i)
            self.sel = {i: True}

    arr = ArrangementOps.__new__(ArrangementOps)
    arr._channels = lambda ops: [{"id": 1, "name": "Lead", "type": "midi"}, {"id": 2, "name": "Keys", "type": "instrument"},
                                 {"id": 3, "name": "Vox", "type": "audio"}, {"id": 9, "name": "Stereo Out", "type": "output"}]
    arr._save_as = lambda ops, cmd, path, why, valid, message_ok=False: calls.append(cmd) or []
    assert arr.export_midi_file(SimpleNamespace(direct=_Direct()), Path("x.mid"), "test") == []
    assert calls == [3, "File/Export MIDI File", 2], calls
    print("  round 23 OK (key change: chord symbols moved, drums left alone; MIDI export away from the chord track)")



def test_round23b() -> None:
    from cubase_ai_bridge import arrangement as AR
    from cubase_ai_bridge import timing as TM
    from cubase_ai_bridge.audioedit import AudioEditOps

    # against the grid: a part 15 ms late, steadily -> behind; a loose one; a tight one
    grid = [i * 0.125 for i in range(64)]
    late = [g + 0.015 for g in grid[::2]]
    g = TM.against_grid(late, grid)
    assert g["mean_ms"] == 15.0 and g["spread_ms"] < 0.1 and TM.verdict(g, None).startswith("behind the beat by 15"), g
    import random

    rnd = random.Random(23)
    loose = [t + rnd.uniform(-0.03, 0.03) for t in grid[::2]]
    g2 = TM.against_grid(loose, grid)
    assert TM.verdict(g2, None).startswith("loose"), (g2, TM.verdict(g2, None))
    swung = [t + (0.125 * 0.24 if i % 2 else 0) for i, t in enumerate(grid)]  # 62 % swing
    gs = TM.against_grid(swung, grid)
    assert gs["swing_pct"] == 62 and TM.verdict(gs, None).startswith("swung"), gs
    tight = [t + rnd.uniform(-0.004, 0.004) for t in grid]
    assert TM.verdict(TM.against_grid(tight, grid), None) == "tight"
    # against a reference: a bass 18 ms after the kick, onsets far from any kick not counted
    kick = grid[::8]
    bass = [k + 0.018 for k in kick] + [grid[3]]
    r = TM.against_track(bass, kick)
    assert r["together"] == len(kick) and abs(r["mean_ms"] - 18) < 0.01, r
    assert TM.verdict(TM.against_grid(bass, grid), r).startswith(("behind", "18 ms after"))
    # audio quantize swing: every second step of the grid delayed by (swing - 50) / 50 of a step
    ed = AudioEditOps.__new__(AudioEditOps)
    ed._length = lambda tempo, value, at: 240  # a 16th
    tm = AR.TempoMap([(0, 120)])
    straight = ed._grid_s(tm, "1/16", 0, 0.0, 1.0)
    swung = ed._grid_s(tm, "1/16", 0, 0.0, 1.0, 66)
    step = straight[1] - straight[0]
    assert all(abs(a - b) < 1e-9 for a, b in zip(straight[::2], swung[::2]))
    assert all(abs((b - a) - step * 0.32) < 1e-9 for a, b in zip(straight[1::2], swung[1::2])), (straight[:4], swung[:4])
    # attacks: one per kick (its pitch sweep), per bass note (a 55 Hz wave), per hat - within a few ms
    import numpy as np
    from scipy import signal as sg

    sr = 48000
    beat = 60 / 134
    nrng = np.random.default_rng(231)

    def place(x: Any, t: float, y: Any) -> None:
        a = int(t * sr)
        b = min(len(x), a + len(y))
        x[a:b] += y[:b - a]

    n = int(sr * beat * 8)
    kick, bass, hats = np.zeros(n), np.zeros(n), np.zeros(n)
    tt = np.arange(int(0.25 * sr)) / sr
    for i in range(8):
        place(kick, i * beat, np.sin(2 * np.pi * (50 + 90 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 9) * 0.7)
        t2 = np.arange(int(0.35 * sr)) / sr
        place(bass, i * beat + 0.018, 0.35 * (np.sin(2 * np.pi * 55 * t2) + 0.4 * np.sin(4 * np.pi * 55 * t2)) * np.minimum(1, t2 / 0.004) * np.exp(-t2 * 3))
    for i in range(32):
        m = int(0.04 * sr)
        place(hats, i * beat / 4, sg.sosfilt(sg.butter(4, 7000, "highpass", fs=sr, output="sos"), nrng.normal(0, 0.25, m)) * np.exp(-np.arange(m) / sr * 80))
    for x, truth in ((kick, [i * beat for i in range(8)]), (bass, [i * beat + 0.018 for i in range(8)]), (hats, [i * beat / 4 for i in range(32)])):
        found = TM.attacks(np.stack([x, x], axis=1), sr)
        assert len(found) == len(truth) and max(min(abs(f - u) for f in found) for u in truth) < 0.005, (len(found), len(truth))
    print("  round 23 OK (timing against the grid and the kick; attacks; swung audio quantize grid)")



def test_round24() -> None:
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge import naming as NM

    sr = 48000
    rng = np.random.default_rng(24)
    beat = 0.5
    t = np.arange(int(sr * 8)) / sr

    def at(times: list[float], y: Any) -> Any:
        x = np.zeros(len(t))
        for s0 in times:
            a = int(s0 * sr)
            b = min(len(x), a + len(y))
            x[a:b] += y[:b - a]
        return x

    tt = np.arange(int(0.3 * sr)) / sr
    kick = at([i * beat for i in range(16)], np.sin(2 * np.pi * (50 + 90 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 9) * 0.7)
    m = int(0.05 * sr)
    hats = at([i * beat / 2 for i in range(32)], sg.sosfilt(sg.butter(4, 7000, "highpass", fs=sr, output="sos"), rng.normal(0, 0.3, m)) * np.exp(-np.arange(m) / sr * 70))
    sn = (sg.sosfilt(sg.butter(2, [800, 6000], "bandpass", fs=sr, output="sos"), rng.normal(0, 0.4, len(tt))) + 0.3 * np.sin(2 * np.pi * 190 * tt)) * np.exp(-tt * 18)
    snare = at([i * beat * 2 + beat for i in range(8)], sn)

    def tone(f: float, dur: float, harm: int = 8, vib: float = 0.0, amp: float = 0.2, att: float = 0.01, rel: float = 0.05) -> Any:
        u = np.arange(int(dur * sr)) / sr
        ph = 2 * np.pi * np.cumsum(f * (1 + vib * np.sin(2 * np.pi * 5.5 * u))) / sr
        return sum((amp / k) * np.sin(k * ph) for k in range(1, harm + 1)) * np.minimum(1, np.minimum(u / att, (dur - u) / rel))

    def line(freqs: list[float], **kw: Any) -> Any:
        x, pos = np.zeros(len(t)), 0.2
        for f in freqs:
            y = tone(f, 0.5, **kw)
            a = int(pos * sr)
            x[a:a + len(y)] += y[:len(x) - a]
            pos += 0.65
        return x

    def chords(stab: bool, each: float, n: int) -> Any:
        x = np.zeros(len(t))
        for i in range(n):
            for f in ([220, 277, 330], [196, 247, 294], [175, 220, 262], [196, 247, 294])[i % 4]:
                y = tone(f, each, harm=5, amp=0.12, att=0.005 if stab else 0.3, rel=0.05 if stab else 0.3)
                if stab:
                    y = y * np.exp(-np.arange(len(y)) / sr * 3)
                a = int(i * each * sr)
                x[a:a + len(y)] += y[:len(x) - a]
        return x

    cases = {"Kick": kick, "Hats": hats, "Snare": snare, "Drums": kick + snare + hats,
             "Bass": line([55, 55, 73.4, 65.4] * 3, harm=4, amp=0.35), "Vocal": line([220, 247, 262, 220, 196, 220] * 2, vib=0.012, harm=10),
             "Lead": line([440, 494, 523, 440, 392, 440] * 2, harm=10), "Pad": chords(False, 2.0, 4), "Keys": chords(True, 0.5, 16),
             "FX": sg.sosfilt(sg.butter(2, [500, 8000], "bandpass", fs=sr, output="sos"), rng.normal(0, 0.2, len(t))) * np.linspace(0.1, 1, len(t))}
    got = {want: NM.classify_audio(NM.features(np.stack([x, x], axis=1), sr))[0] for want, x in cases.items()}
    assert got == {k: k for k in cases}, got
    assert NM.features(np.zeros((sr, 2)), sr) is None
    # MIDI by its notes
    N = lambda s0, e, k, ch=0: {"start": s0, "end": e, "key": k, "channel": ch}  # noqa: E731
    assert NM.classify_notes([N(i * 480, i * 480 + 100, 36 + i % 3, 9) for i in range(8)])[0] == "Drums"
    assert NM.classify_notes([N(i * 480, i * 480 + 400, 36 + i % 5) for i in range(8)])[0] == "Bass"
    assert NM.classify_notes([N(i * 480, i * 480 + 400, 72 + i % 5) for i in range(8)])[0] == "Melody"
    blocks = [N(i * 1920, i * 1920 + 1900, k) for i in range(4) for k in (60, 64, 67)]
    assert NM.classify_notes(blocks)[0] == "Pad"
    assert NM.classify_notes([N(i * 480, i * 480 + 200, k) for i in range(8) for k in (60, 64, 67)])[0] == "Chords"
    assert NM.classify_notes([]) is None
    # which names count as Cubase defaults; numbers for names taken
    assert all(NM.GENERIC.match(n) for n in ("Audio 01", "音频 02", "MIDI 03", "Instrument 4", "Audio"))
    assert not any(NM.GENERIC.match(n) for n in ("Lead Vox", "Audio Kick", "Bass 2"))
    assert NM.unique("Keys", {"Keys", "Keys 2"}) == "Keys 3" and NM.unique("Pad", {"Keys"}) == "Pad"
    print("  round 24 OK (tracks named by content: drums, bass, vocal, lead, pad, keys, FX; MIDI parts)")



def test_round25() -> None:
    from cubase_ai_bridge import depth as DP

    names = ["Kick", "Bass", "808", "Lead Vox", "Snare", "Hats", "Keys", "Gtr L", "BV", "Pad", "Strings", "Riser FX", "底鼓", "人声"]
    p = DP.plan(names)
    layers = {n: r["layer"] for n, r in p.items()}
    assert layers == {"Kick": "dry", "Bass": "dry", "808": "dry", "Lead Vox": "front", "Snare": "front", "Hats": "front",
                      "Keys": "middle", "Gtr L": "middle", "BV": "middle", "Pad": "back", "Strings": "back", "Riser FX": "back",
                      "底鼓": "dry", "人声": "front"}, layers
    assert p["Kick"]["level_db"] is None and p["Lead Vox"]["level_db"] == -24 and p["Pad"]["level_db"] == -9
    q = DP.plan(["Keys", "Pad"], {"Keys": "back"}, {"back": -6.0})
    assert q["Keys"] == {"layer": "back", "level_db": -6.0, "why": "as asked"} and q["Pad"]["level_db"] == -6.0
    try:
        DP.plan(["Keys"], {"Keys": "far"})
        raise AssertionError("bad layer")
    except ValueError:
        pass
    assert DP.REVERB_PLUGINS.search("REVerence") and DP.REVERB_PLUGINS.search("ValhallaRoom") and DP.REVERB_PLUGINS.search("RoomWorks SE")
    assert not DP.REVERB_PLUGINS.search("ValhallaDelay") and not DP.REVERB_PLUGINS.search("Compressor")
    print("  round 25 OK (reverb depth layers by name, overrides, reverb plug-ins recognised)")



def test_round26() -> None:
    import numpy as np
    from scipy import signal as sg

    from cubase_ai_bridge import loopfind as LF

    sr, bar, beat = 48000, 2.0, 0.5
    rng = np.random.default_rng(26)
    x = np.zeros(int(sr * bar * 16))

    def put(t0: float, y: Any) -> None:
        a = int(t0 * sr)
        b = min(len(x), a + len(y))
        x[a:b] += y[:b - a]

    tt = np.arange(int(0.3 * sr)) / sr
    kick = np.sin(2 * np.pi * (50 + 90 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 9) * 0.6
    sn = sg.sosfilt(sg.butter(2, [800, 6000], "bandpass", fs=sr, output="sos"), rng.normal(0, 0.35, len(tt))) * np.exp(-tt * 18)
    m = int(0.04 * sr)
    hat = sg.sosfilt(sg.butter(4, 7000, "highpass", fs=sr, output="sos"), rng.normal(0, 0.15, m)) * np.exp(-np.arange(m) / sr * 80)

    def note(f: float) -> Any:
        u = np.arange(int(0.45 * sr)) / sr
        return 0.25 * (np.sin(2 * np.pi * f * u) + 0.3 * np.sin(4 * np.pi * f * u)) * np.minimum(1, u / 0.005) * np.exp(-u * 2)

    for b in range(4):  # a quiet held chord: loops perfectly, but it is not the groove
        u = np.arange(int(bar * sr)) / sr
        put(b * bar, 0.05 * sum(np.sin(2 * np.pi * f * u) for f in (220, 277, 330)))
    pattern = [[55, 55, 65.4, 73.4], [87.3, 87.3, 98, 82.4]]  # a 2-bar bass pattern
    for b in list(range(4, 12)) + [14, 15]:
        for i in range(4):
            put(b * bar + i * beat, kick if i in (0, 2) else sn)
            put(b * bar + i * beat, note(pattern[(b - 4) % 2][i]))
        for i in range(8):
            put(b * bar + i * beat / 2, hat)
    for b in (12, 13):  # a snare roll building
        for i in range(16):
            put(b * bar + i * beat / 4, sn * (0.3 + 0.7 * ((b - 12) * 16 + i) / 32))
    feats = LF.bar_features(np.stack([x, x], axis=1), sr, [i * bar for i in range(17)])
    assert LF.section_starts(feats) == [0, 4, 12, 14], LF.section_starts(feats)
    best = LF.best_distinct(LF.candidates(feats, [1, 2, 4, 8]), 4, feats)
    assert (best[0]["start"], best[0]["bars"]) == (4, 4) and (best[1]["start"], best[1]["bars"]) == (4, 2), best[:2]
    assert best[0]["repeat"] > 0.95 and best[0]["seam"] > 0.95 and best[0]["on_phrase"]
    assert all(c["presence"] < 0.5 for c in best[2:] if c["start"] < 4)  # the intro comes after the groove
    assert not any(c["bars"] == 2 and c["start"] != 4 and 4 <= c["start"] < 12 for c in best)  # no second copy of the groove
    cands = LF.candidates(feats, [1])
    assert all(c["start"] not in (12, 13) or c["score"] < best[0]["score"] - 0.1 for c in cands)  # the build is no loop
    # the seam check: a loop starting on its downbeat kick wraps like its other kicks; a pad cut mid-wave clicks
    from cubase_ai_bridge import loops as LP

    groove = np.stack([x[int(6 * bar * sr):int(8 * bar * sr)]] * 2, axis=1)
    assert LP.seam(groove, sr)["jump_vs_attacks"] <= 1.0
    u = np.arange(int(1.3 * sr)) / sr
    pad = np.stack([0.3 * np.sin(2 * np.pi * 220.5 * u)] * 2, axis=1)
    assert LP.seam(pad, sr)["jump_vs_attacks"] > 1.0 and LP.seam(pad, sr)["jump_vs_median_step"] > 20
    whole = np.stack([x[:int(4 * bar * sr)]] * 2, axis=1)
    assert np.allclose(LP.fold_tail(whole, int(2 * bar * sr), sr, fade_in=False)[:100], whole[:100] + whole[int(2 * bar * sr):][:100])
    print("  round 26 OK (best loop: the groove on its phrase, not the intro chord or the build, no repeated suggestions; seam)")



def test_round27() -> None:
    from cubase_ai_bridge.compose import ComposeError
    from cubase_ai_bridge.harmonycheck import check
    from cubase_ai_bridge.midiedit import add_ghosts, transform

    def n(s0: int, k: int, v: int = 100, length: int = 100) -> dict[str, Any]:
        return {"start": s0, "end": s0 + length, "key": k, "vel": v, "channel": 9}

    # a laid-back snare: every note moved by the ticks asked, never before the start
    snare = [n(480, 38), n(1440, 38), n(2400, 38), n(3360, 38)]
    moved = transform(snare, nudge=40)
    assert [x["start"] for x in moved] == [520, 1480, 2440, 3400] and all(x["end"] - x["start"] == 100 for x in moved)
    assert transform([n(10, 38)], nudge=-40)[0]["start"] == 0
    # ghost notes around the backbeats: soft, on free 16ths next to them, the same again with the same seed
    part = snare + [n(0, 36), n(960, 36), n(1920, 36), n(2880, 36)] + [n(i * 240, 42, 70, 60) for i in range(16)]
    g1 = add_ghosts(part, {"density": 1.0, "seed": 3})
    ghosts = [x for x in g1 if x["key"] == 38 and x["vel"] < 40]
    assert len(ghosts) == 12 and all(24 <= x["vel"] <= 32 for x in ghosts), ghosts
    assert {x["start"] % 960 for x in ghosts} == {360, 600, 720}, sorted({x["start"] % 960 for x in ghosts})
    assert add_ghosts(part, {"density": 0.5, "seed": 3}) == add_ghosts(part, {"density": 0.5, "seed": 3})
    assert len([x for x in add_ghosts(part, {"density": 0.5, "seed": 3}) if x["key"] == 38]) < len(snare) + 12
    for bad in ({"density": 0}, {"key": 99}):
        try:
            add_ghosts(part, bad)
            raise AssertionError(bad)
        except ComposeError:
            pass
    assert len(transform(part, ghosts=True)) > len(part)
    # low interval limits: a third low down is mud, a fifth there is fine, the same third an octave up is fine
    low = {"Keys": [(0, 1920, 40), (0, 1920, 44)]}  # E2-G#2 (MIDI 40-44): a major 3rd under its limit (46)
    r = check(low, 0, 1920, 480, 1920)
    assert len(r["low_intervals"]) == 1 and r["low_intervals"][0]["interval"] == "major 3rd", r["low_intervals"]
    assert check({"Keys": [(0, 1920, 36), (0, 1920, 43)]}, 0, 1920, 480, 1920)["low_intervals"] == []  # C2-G2 fifth
    assert check({"Keys": [(0, 1920, 52), (0, 1920, 56)]}, 0, 1920, 480, 1920)["low_intervals"] == []
    print("  round 27 OK (nudge, ghost notes, low interval limits)")



def test_round28() -> None:
    import numpy as np

    from cubase_ai_bridge.audioedit import AudioEditError, break_pattern, chop

    sr = 48000
    step = 6000
    # eight slices, each an 8 ms burst at its start and a quiet tone after
    x = np.zeros((step * 8, 2))
    for i in range(8):
        x[i * step:i * step + 400, :] = 1.0
        x[i * step + 400:(i + 1) * step, :] = 0.05 * np.sin(2 * np.pi * 440 * np.arange(step - 400) / sr)[:, None]
    bounds = [i * step for i in range(9)]
    # a roll: slice 3 fired 4 times inside its step
    y, used = chop(x, sr, bounds, "1 3*4 2")
    assert len(y) == 3 * step and used == ["1", "3*4", "2"]
    seg = np.abs(y[step:2 * step, 0])
    peaks = [k * (step // 4) for k in range(4)]
    assert all(seg[p:p + 400].max() > 0.5 for p in peaks), [seg[p:p + 400].max() for p in peaks]  # four hits
    # pitched an octave up: the tone at 880 Hz, the step's length kept
    tone = np.stack([np.sin(2 * np.pi * 440 * np.arange(step * 2) / sr)] * 2, axis=1)
    y, _ = chop(tone, sr, [0, step, 2 * step], "1^12")
    assert len(y) == step
    f = np.fft.rfftfreq(step // 2, 1 / sr)
    assert abs(f[np.argmax(np.abs(np.fft.rfft(y[: step // 2, 0])))] - 880) < 20
    y, _ = chop(tone, sr, [0, step, 2 * step], "r2*2^-12")
    assert len(y) == step
    for bad in ("3*1", "3*40", "3^30", "x"):
        try:
            chop(x, sr, bounds, bad)
            raise AssertionError(bad)
        except AudioEditError:
            pass
    # the break edit: as long as the break, downbeats kept, seeded, nothing changed at intensity 0
    toks, counts = break_pattern(64, 16, 0.8, 5)
    assert len(toks) == 64 and all(toks[b * 16] == str(b * 16 + 1) for b in range(4))
    assert (toks, counts) == break_pattern(64, 16, 0.8, 5) and toks != break_pattern(64, 16, 0.8, 6)[0]
    assert counts["rolls"] >= 1 and any("*8" in t for t in toks) and counts["swapped"] > 0
    assert break_pattern(64, 16, 0.0, 5)[0] == [str(i + 1) for i in range(64)]
    xx = np.zeros((64 * 600, 2))
    y, _ = chop(xx, sr, [i * 600 for i in range(65)], toks)
    assert len(y) == len(xx)
    print("  round 28 OK (chop rolls and pitch, breakcore break edit)")


def main() -> int:
    print("ai_bridge selftest")
    for t in (test_protocol, test_channels, test_volume_pan_toggles, test_select_and_inserts,
              test_plugin_params, test_transport_and_commands, test_direct_plugins, test_tracks,
              test_fx_track_starts_empty, test_channel_strip, test_untitled_channels, test_media, test_snapshots, test_arrangement, test_compose, test_midiedit, test_structure, test_automation, test_mixcheck, test_samples_and_sounds, test_analysis, test_round2, test_round3, test_round4, test_round5, test_round6, test_round7, test_round8, test_round9, test_round10, test_round10_batch, test_round11, test_round12, test_round13, test_round14, test_round15, test_round16, test_round17, test_round18, test_round19, test_round20, test_round21, test_round22, test_round23, test_round23b, test_round24, test_round25, test_round26, test_round27, test_round28, test_new_project_reports_closed, test_reload_and_timeout, test_tool_layer):
        t0 = time.monotonic()
        t()
        took = time.monotonic() - t0
        if took > 5:
            print(f"    ({t.__name__}: {took:.0f} s)", flush=True)
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
