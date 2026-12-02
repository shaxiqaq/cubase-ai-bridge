"""
Reading what is on the timeline: tracks, parts / events, notes, tempo, time signature, markers (Windows).

The MIDI Remote API sees none of this, so the project is exported the way a user would export it, into a temp
folder, and the files are read and deleted:

- Export/DAWproject: a standard save picker, no options; about 4 s plus the time to copy the audio files the project
  uses into the archive. project.xml lists audio and instrument tracks with their clips (audio file, or the notes of
  an instrument track), in seconds. MIDI tracks and markers are not exported.
- File/Export MIDI File: the save picker, then the custom-drawn 'Export Options' window (its OK keeps the options as
  they are). Gives the tempo map, the time signatures and the notes of MIDI and instrument tracks in ticks; track
  names are in the ANSI code page. Markers only when 'Export Markers' is ticked there.
- Markers otherwise: positions from Transport/Locate Next Marker (which wraps around after the last one), IDs from
  To Marker N / Recall Cycle Marker N (1-9). Their names cannot be read.

Positions are given as Cubase shows them in bars+beats ('5. 1. 1.  0': bar, beat, sixteenth, tick of 480 per quarter).
Note names follow Cubase's default: C3 = MIDI note 60.
"""

from __future__ import annotations

import io
import locale
import math
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from bisect import bisect_right
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

PPQ = 480
SIXTEENTH = PPQ // 4
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
NOTE_COLUMNS = ["position", "key", "name", "length_quarters", "velocity"]
SAVE = ("保存(S)", "保存", "Save", "&Save")
OK = ("OK", "确定")
OPTION_WINDOWS = ("导出选项", "Export Options")
CANCELS = {"取消", "cancel", "中断", "abort"}
BAR_FORMATS = ("小节+节拍", "bars+beats")
POSITION = re.compile(r"^\s*(-?\d+)\.\s*(\d+)\.\s*(\d+)\.\s*(\d+)\s*$")
NOTE_TRACK_TYPES = ("instrument", "midi", "sampler")
CONTENT_TYPES = {"audio": "audio", "notes": "instrument", "tracks": "folder", "markers": "marker", "video": "video",
                 "automation": "automation"}


def note_name(key: int) -> str:
    return f"{NOTE_NAMES[key % 12]}{key // 12 - 2}"


# ------------------------------------------------------------------ tempo --

def _ramp_seconds(dt: float, b0: float, b1: float, span: float) -> float:
    """Seconds for dt ticks into a ramp that goes linearly (in ticks) from b0 to b1 BPM over span ticks."""
    k = (b1 - b0) / span if span else 0.0
    if abs(k) < 1e-12:
        return dt / PPQ * 60.0 / b0
    return 60.0 / (PPQ * k) * math.log((b0 + k * dt) / b0)


class TempoMap:
    """Tempo and time-signature map in ticks (PPQ 480): seconds <-> ticks, ticks <-> bars+beats.

    tempos: (tick, bpm) jumps, or (tick, bpm, ramp) where ramp=True means the tempo goes linearly from the previous
    event to this one (Cubase's tempo track 'ramp' type); the math is exact, not stepped."""

    def __init__(self, tempos: list[tuple[float, ...]] | None = None,
                 signatures: list[tuple[float, int, int]] | None = None) -> None:
        by_tick: dict[float, tuple[float, bool]] = {}
        for t in tempos or []:
            if t[1] > 0:  # a later event at the same tick wins
                by_tick[max(0.0, float(t[0]))] = (float(t[1]), bool(t[2]) if len(t) > 2 else False)
        rows = sorted((tick, bpm, ramp) for tick, (bpm, ramp) in by_tick.items())
        if not rows or rows[0][0] > 0:
            rows.insert(0, (0.0, rows[0][1] if rows else 120.0, False))
        self.tempos: list[tuple[float, float, float]] = []  # (tick, seconds at tick, bpm)
        self.ramps: list[bool] = []  # ramps[i]: the tempo ramps from event i-1 into event i
        for n, (tick, bpm, ramp) in enumerate(rows):
            sec, ramp = 0.0, ramp and n > 0
            if n:
                ptick, psec, pbpm = self.tempos[-1]
                span = tick - ptick
                sec = psec + (_ramp_seconds(span, pbpm, bpm, span) if ramp else span / PPQ * 60.0 / pbpm)
            self.tempos.append((tick, sec, bpm))
            self.ramps.append(ramp)
        self._ticks = [t for t, _, _ in self.tempos]
        self._secs = [s for _, s, _ in self.tempos]
        sigs = sorted((max(0.0, t), int(n), int(d)) for t, n, d in (signatures or []) if n > 0 and d > 0)
        if not sigs or sigs[0][0] > 0:
            sigs.insert(0, (0.0, sigs[0][1] if sigs else 4, sigs[0][2] if sigs else 4))
        self.bars: list[tuple[int, int, int, int]] = []  # (tick, bar number, numerator, denominator)
        for tick, num, den in sigs:
            if not self.bars:
                self.bars.append((0, 1, num, den))
                continue
            ptick, pbar, pnum, pden = self.bars[-1]
            plen = pnum * PPQ * 4 // pden
            elapsed = math.ceil((round(tick) - ptick) / plen)  # a change inside a bar starts a new bar there
            start = ptick + elapsed * plen if elapsed * plen == round(tick) - ptick else round(tick)
            if start == ptick:
                self.bars[-1] = (ptick, pbar, num, den)
            else:
                self.bars.append((start, pbar + elapsed, num, den))

    @property
    def bpm(self) -> float:
        return self.tempos[0][2]

    @property
    def signature(self) -> str:
        return f"{self.bars[0][2]}/{self.bars[0][3]}"

    def _ramp_to(self, i: int) -> tuple[float, float] | None:
        """(span ticks, end bpm) when the tempo ramps from event i to event i+1."""
        if i + 1 < len(self.tempos) and self.ramps[i + 1]:
            return self.tempos[i + 1][0] - self.tempos[i][0], self.tempos[i + 1][2]
        return None

    def bpm_at(self, t: float) -> float:
        i = max(0, bisect_right(self._ticks, t) - 1)
        tick, _, bpm = self.tempos[i]
        ramp = self._ramp_to(i)
        return bpm + (ramp[1] - bpm) * (t - tick) / ramp[0] if ramp else bpm

    def seconds_to_ticks(self, s: float) -> float:
        i = max(0, bisect_right(self._secs, s) - 1)
        tick, sec, bpm = self.tempos[i]
        ramp = self._ramp_to(i)
        if ramp and abs(ramp[1] - bpm) > 1e-9:
            k = (ramp[1] - bpm) / ramp[0]
            return tick + (bpm * math.exp((s - sec) * PPQ * k / 60.0) - bpm) / k
        return tick + (s - sec) * bpm / 60.0 * PPQ

    def ticks_to_seconds(self, t: float) -> float:
        i = max(0, bisect_right(self._ticks, t) - 1)
        tick, sec, bpm = self.tempos[i]
        ramp = self._ramp_to(i)
        if ramp:
            return sec + _ramp_seconds(t - tick, bpm, ramp[1], ramp[0])
        return sec + (t - tick) / PPQ * 60.0 / bpm

    def to_ticks(self, value: float, unit: str) -> float:
        return self.seconds_to_ticks(value) if unit == "seconds" else value * PPQ

    def from_ticks(self, ticks: float, unit: str) -> float:
        return self.ticks_to_seconds(ticks) if unit == "seconds" else ticks / PPQ

    def _bar_entry(self, ticks: int) -> tuple[int, int, int, int]:
        i = max(0, bisect_right([b[0] for b in self.bars], ticks) - 1)
        return self.bars[i]

    def bar_start(self, bar: int) -> int:
        entry = self.bars[0]
        for e in self.bars:
            if e[1] <= bar:
                entry = e
        tick, first, num, den = entry
        return tick + (bar - first) * num * PPQ * 4 // den

    def position(self, ticks: float) -> str:
        t = max(0, int(round(ticks)))
        start, bar, num, den = self._bar_entry(t)
        bar_len, beat_len = num * PPQ * 4 // den, PPQ * 4 // den
        rel = t - start
        bar += rel // bar_len
        rem = rel % bar_len
        beat, rem = rem // beat_len + 1, rem % beat_len
        six, tick = rem // SIXTEENTH + 1, rem % SIXTEENTH
        return f"{bar}. {beat}. {six}.{tick:>3}"

    def parse_position(self, text: str) -> int | None:
        m = POSITION.match(text or "")
        if not m:
            return None
        bar, beat, six, tick = (int(g) for g in m.groups())
        start = self.bar_start(bar)
        den = self._bar_entry(start)[3]
        return start + (beat - 1) * PPQ * 4 // den + (six - 1) * SIXTEENTH + tick

    def changes(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "tempo": [{"position": self.position(t), "bpm": round(b, 3), **({"ramp": True} if r else {})}
                      for (t, _, b), r in zip(self.tempos[1:], self.ramps[1:])],
            "time_signature": [{"position": self.position(t), "signature": f"{n}/{d}"} for t, _, n, d in self.bars[1:]],
        }


# -------------------------------------------------------------- DAWproject --

def _f(el: ET.Element, name: str, default: float | None = 0.0) -> float | None:
    v = el.get(name)
    return float(v) if v not in (None, "") else default


def dawproject_tempo(root: ET.Element) -> TempoMap:
    """Tempo map of a project.xml: the transport values plus Tempo / TimeSignature automation, if any."""
    tr = root.find("Transport")
    bpm = _f(tr.find("Tempo"), "value", 120.0) if tr is not None and tr.find("Tempo") is not None else 120.0
    sig = tr.find("TimeSignature") if tr is not None else None
    num, den = (int(sig.get("numerator", 4)), int(sig.get("denominator", 4))) if sig is not None else (4, 4)
    arr = root.find("Arrangement")
    unit = "beats"
    if arr is not None and arr.find("Lanes") is not None:
        unit = arr.find("Lanes").get("timeUnit", "beats")
    tempos: list[tuple[float, float]] = [(0.0, bpm)]
    sigs: list[tuple[float, int, int]] = [(0.0, num, den)]
    if arr is not None:
        auto = arr.find("TempoAutomation")
        if auto is not None:
            pts = sorted(((_f(p, "time"), _f(p, "value", bpm), p.get("interpolation", "hold"))
                          for p in auto.findall("RealPoint")), key=lambda p: p[0])
            aunit = auto.get("timeUnit", unit)
            if pts:
                tempos = []
                # Points are in seconds or beats; build the map step by step (a linear ramp in 32 steps).
                part = TempoMap([(0.0, pts[0][1])])
                for n, (t, v, interp) in enumerate(pts):
                    nxt = pts[n + 1] if n + 1 < len(pts) else None
                    steps = 32 if interp == "linear" and nxt is not None else 1
                    for k in range(steps):
                        tt = t + (nxt[0] - t) * k / steps if steps > 1 else t
                        vv = v + (nxt[1] - v) * k / steps if steps > 1 else v
                        tempos.append((part.to_ticks(tt, aunit), vv))
                        part = TempoMap(tempos)
        sauto = arr.find("TimeSignatureAutomation")
        if sauto is not None:
            pre = TempoMap(tempos)
            aunit = sauto.get("timeUnit", unit)
            pts2 = [(pre.to_ticks(_f(p, "time"), aunit), int(p.get("numerator", num)), int(p.get("denominator", den)))
                    for p in sauto.findall("TimeSignaturePoint")]
            if pts2:
                sigs = pts2
    return TempoMap(tempos, sigs)


class DawProject:
    """project.xml read into tracks with clips (ticks), notes, audio files, automation counts and markers."""

    def __init__(self, xml: bytes | str, tempo: TempoMap | None = None) -> None:
        self.root = ET.fromstring(xml)
        self.tempo = tempo or dawproject_tempo(self.root)
        app = self.root.find("Application")
        self.application = f"{app.get('name', '')} {app.get('version', '')}".strip() if app is not None else ""
        self.names = {el.get("id"): el.get("name") or el.tag for el in self.root.iter() if el.get("id")}
        self.tracks: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        structure = self.root.find("Structure")
        if structure is not None:
            self._structure(structure, None)
        self.markers: list[dict[str, Any]] = []
        arr = self.root.find("Arrangement")
        if arr is not None:
            lanes = arr.find("Lanes")
            unit = lanes.get("timeUnit", "beats") if lanes is not None else "beats"
            if lanes is not None:
                self._lanes(lanes, None, 0.0, unit)
            marks = arr.find("Markers")
            if marks is not None:
                munit = marks.get("timeUnit", unit)
                for m in marks.findall("Marker"):
                    self.markers.append({"ticks": self.tempo.to_ticks(_f(m, "time"), munit), "name": m.get("name", "")})

    def _structure(self, el: ET.Element, parent: str | None) -> None:
        for tr in el.findall("Track"):
            kinds = (tr.get("contentType") or "").split()
            kind = next((CONTENT_TYPES[k] for k in kinds if k in CONTENT_TYPES), kinds[0] if kinds else "unknown")
            track = {"id": tr.get("id"), "name": tr.get("name", ""), "type": kind, "folder": parent,
                     "clips": [], "notes": [], "automation": {}}
            self.tracks.append(track)
            self._by_id[track["id"]] = track
            self._structure(tr, track["name"])

    def _lanes(self, el: ET.Element, track: dict[str, Any] | None, origin: float, unit: str) -> None:
        unit = el.get("timeUnit", unit)
        if el.get("track") in self._by_id:
            track = self._by_id[el.get("track")]
        for child in el:
            if child.tag == "Lanes":
                self._lanes(child, track, origin, unit)
            elif child.tag == "Clips" and track is not None:
                for clip in child.findall("Clip"):
                    track["clips"].append(self._clip(clip, track, origin, unit, top=True))
            elif child.tag == "Points" and track is not None:
                target = child.find("Target")
                param = self.names.get(target.get("parameter"), "?") if target is not None else "?"
                track["automation"][param] = track["automation"].get(param, 0) + sum(1 for c in child if c.tag.endswith("Point"))

    def _clip(self, clip: ET.Element, track: dict[str, Any], origin: float, unit: str, top: bool) -> dict[str, Any]:
        tm = self.tempo
        start = tm.to_ticks(origin + _f(clip, "time"), unit)
        dur = _f(clip, "duration", None)
        end = tm.to_ticks(origin + _f(clip, "time") + dur, unit) if dur is not None else None
        cunit = clip.get("contentTimeUnit") or unit
        play = _f(clip, "playStart")
        corigin = tm.from_ticks(start, cunit) - play  # absolute content zero, in the content's unit
        visible = (tm.from_ticks(end, cunit) - tm.from_ticks(start, cunit)) if end is not None else None
        loop = (_f(clip, "loopStart", None), _f(clip, "loopEnd", None))
        out: dict[str, Any] = {"start": start, "end": end, "name": clip.get("name") or "", "files": [], "notes": 0}
        if clip.get("enable") == "false":
            out["muted"] = True
        funit = clip.get("fadeTimeUnit") or unit
        for attr, key, edge in (("fadeInTime", "fade_in_s", start), ("fadeOutTime", "fade_out_s", end)):
            v = _f(clip, attr, None)
            if v and edge is not None:
                if funit == "seconds":
                    out[key] = round(v, 3)
                else:  # beats from the clip edge
                    other = edge + v * PPQ if key == "fade_in_s" else edge - v * PPQ
                    out[key] = round(abs(tm.ticks_to_seconds(edge) - tm.ticks_to_seconds(other)), 3)

        def places(c: float) -> list[float]:
            """Absolute positions (content unit) where content time c plays inside this clip."""
            ls, le = loop
            found = []
            if ls is not None and le is not None and le > ls:
                if play <= c < le:
                    found.append(c - play)
                if ls <= c < le:
                    k = 0
                    while True:
                        p = (le - play) + k * (le - ls) + (c - ls)
                        if visible is not None and p >= visible - 1e-9:
                            break
                        found.append(p)
                        k += 1
                        if k > 4096:
                            break
            elif c >= play - 1e-9 and (visible is None or c - play < visible - 1e-9):
                found.append(c - play)
            return [corigin + play + p for p in found]

        for child in clip:
            if child.tag == "Notes":
                for n in child.findall("Note"):
                    nt, nd = _f(n, "time"), _f(n, "duration")
                    for at in places(nt):
                        t0 = tm.to_ticks(at, cunit)
                        t1 = tm.to_ticks(at + nd, cunit)
                        if end is not None:
                            t1 = min(t1, end)
                        vel = _f(n, "vel", 0.8)
                        track["notes"].append({"start": t0, "end": t1, "key": int(n.get("key", 60)),
                                               "vel": max(1, min(127, round(vel * 127))) if vel <= 1.0 else int(vel),
                                               "channel": int(n.get("channel", 0))})
                        out["notes"] += 1
            elif child.tag in ("Audio", "Warps", "Video"):
                if child.tag == "Warps":
                    out["stretched"] = True
                for f in child.iter("File"):
                    out["files"].append(Path(f.get("path", "")).name)
                if child.tag == "Audio" and play:
                    out["source_offset_s"] = round(play if cunit == "seconds" else tm.ticks_to_seconds(play * PPQ), 3)
                if child.tag == "Audio" and unit == "seconds" and dur is not None:
                    out["audio_s"] = round(dur, 6)  # the clip's length in seconds of its audio
            elif child.tag == "Clips":
                for inner in child.findall("Clip"):
                    sub = self._clip(inner, track, corigin, cunit, top=False)
                    out["files"] += sub["files"]
                    out["notes"] += sub["notes"]
                    for k in ("source_offset_s", "stretched", "audio_s"):
                        if k in sub:
                            out.setdefault(k, sub[k])
                    if cunit == "seconds" and inner.find("Audio") is not None:
                        # the inner clip places the file at its time (minus its playStart); this clip shows its
                        # content from playStart for its own length: the file region actually heard
                        t_in, p_in, d_in = _f(inner, "time"), _f(inner, "playStart"), _f(inner, "duration", None)
                        out["source_offset_s"] = round(p_in + play - t_in, 6)
                        shown = dur if unit == "seconds" and dur is not None else visible
                        if d_in is not None:
                            rest = d_in - (play - t_in)
                            shown = rest if shown is None else min(shown, rest)
                        if shown is not None:
                            out["audio_s"] = round(shown, 6)
            elif child.tag == "Lanes":
                before = len(track["notes"])
                self._lanes(child, track, corigin, cunit)
                out["notes"] += len(track["notes"]) - before
        return out


# --------------------------------------------------------------- MIDI file --

def _decode_name(name: str) -> str:
    """mido reads meta text as latin-1; Cubase writes names in the ANSI code page (cp936 here) or UTF-8."""
    try:
        raw = name.encode("latin-1")
    except UnicodeEncodeError:
        return name
    for enc in ("utf-8", locale.getpreferredencoding(False), "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return name


CONTROLLER_TYPES = ("control_change", "pitchwheel", "aftertouch", "polytouch", "program_change")


def read_midi_file(data: bytes) -> dict[str, Any]:
    """Tempo map, markers and per-track notes (ticks scaled to PPQ 480) of a standard MIDI file."""
    import mido

    mid = mido.MidiFile(file=io.BytesIO(data))
    scale = PPQ / (mid.ticks_per_beat or PPQ)
    tempos: list[tuple[float, float]] = []
    sigs: list[tuple[float, int, int]] = []
    markers: list[dict[str, Any]] = []
    tracks: list[dict[str, Any]] = []
    for tr in mid.tracks:
        now = 0
        name = ""
        active: dict[tuple[int, int], list[tuple[float, int]]] = {}
        notes: list[dict[str, Any]] = []
        events: list[tuple[float, Any]] = []  # controllers, pitch bend, aftertouch, program changes
        for msg in tr:
            now += msg.time
            t = now * scale
            if msg.type == "set_tempo":
                tempos.append((t, mido.tempo2bpm(msg.tempo)))
            elif msg.type == "time_signature":
                sigs.append((t, msg.numerator, msg.denominator))
            elif msg.type == "track_name" and not name:
                name = _decode_name(msg.name)
            elif msg.type in ("marker", "cue_marker"):
                markers.append({"ticks": t, "name": _decode_name(msg.text)})
            elif msg.type == "note_on" and msg.velocity > 0:
                active.setdefault((msg.channel, msg.note), []).append((t, msg.velocity))
            elif msg.type in ("note_off", "note_on"):
                started = active.get((msg.channel, msg.note))
                if started:
                    t0, vel = started.pop(0)
                    notes.append({"start": t0, "end": t, "key": msg.note, "vel": vel, "channel": msg.channel})
            elif msg.type in CONTROLLER_TYPES:
                events.append((t, msg.copy(time=0)))
        for (ch, key), rest in active.items():  # no note-off: ends with the track
            notes += [{"start": t0, "end": now * scale, "key": key, "vel": vel, "channel": ch} for t0, vel in rest]
        if notes or events:
            notes.sort(key=lambda n: (n["start"], n["key"]))
            tracks.append({"name": name, "notes": notes, "events": events})
    return {"tempo": TempoMap(tempos, sigs), "markers": markers, "tracks": tracks}


# ---------------------------------------------------------------- summary --

def _match(name: str, wanted: list[str] | None) -> bool:
    if not wanted:
        return True
    n = name.casefold()
    return any(n == w.casefold() or w.casefold() in n for w in wanted)


def summarize(dp: DawProject | None, midi: dict[str, Any] | None, tempo: TempoMap,
              mixer: list[tuple[str, str]] | None = None, tracks: list[str] | None = None,
              from_bar: int | None = None, to_bar: int | None = None, notes: str = "auto",
              max_notes: int = 400, midi_parts: dict[str, list[tuple[int, int]]] | None = None) -> dict[str, Any]:
    """The arrangement as compact JSON: tracks in mixer order with clips and notes, positions in bars+beats."""
    lo = tempo.bar_start(from_bar) if from_bar else None
    hi = tempo.bar_start(to_bar + 1) if to_bar else None

    def inside(start: float, end: float | None) -> bool:
        e = start if end is None else end
        return (lo is None or e > lo or start >= lo) and (hi is None or start < hi)

    found: list[dict[str, Any]] = []
    covered: set[str] = set()
    for t in (dp.tracks if dp else []):
        covered.add(t["name"])
        if t["type"] == "folder" and not t["clips"]:
            continue
        found.append(dict(t))
    midi_types = {name for name, kind in (mixer or []) if kind == "midi"}
    for mt in (midi["tracks"] if midi else []):
        if mt["name"] in covered and mt["name"] not in midi_types:
            continue  # an instrument track: its clips came from the DAWproject file
        if not mt["notes"]:
            continue
        listed = next((t for t in found if t["name"] == mt["name"]), None)
        if listed is not None:  # a MIDI track the DAWproject file has too: its clips, the MIDI file's exact notes
            listed.update(type="midi", notes=mt["notes"])
            continue
        clips = None
        if midi_parts and mt["name"] in midi_parts:
            clips = [{"start": a, "end": b, "name": "", "files": [],
                      "notes": sum(1 for n in mt["notes"] if a <= n["start"] < b)} for a, b in midi_parts[mt["name"]]]
        found.append({"name": mt["name"], "type": "midi", "folder": None, "clips": clips, "notes": mt["notes"], "automation": {}})
    if mixer:
        order = {}
        for n, (name, _) in enumerate(mixer):
            order.setdefault(name, n)
        found.sort(key=lambda t: order.get(t["name"], len(order)))

    last_end = 0.0
    for t in found:
        ends = [c["end"] for c in (t["clips"] or []) if c["end"] is not None] + [n["end"] for n in t["notes"]]
        last_end = max([last_end] + ends)
    out_tracks = []
    total = shown = 0
    rows_by_track: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for t in found:
        if not _match(t["name"], tracks):
            continue
        entry: dict[str, Any] = {"name": t["name"], "type": t["type"]}
        if t.get("folder"):
            entry["folder"] = t["folder"]
        if t["clips"] is not None:
            clips = [c for c in t["clips"] if inside(c["start"], c["end"])]
            entry["clips"] = []
            for c in sorted(clips, key=lambda c: c["start"]):
                row: dict[str, Any] = {"start": tempo.position(c["start"])}
                if c["end"] is not None:
                    row["end"] = tempo.position(c["end"])
                if c["name"]:
                    row["name"] = c["name"]
                if c["files"]:
                    row["file"] = c["files"][0] if len(c["files"]) == 1 else c["files"]
                if c["notes"]:
                    row["notes"] = c["notes"]
                for k in ("muted", "source_offset_s", "fade_in_s", "fade_out_s", "stretched"):
                    if k in c:
                        row[k] = c[k]
                entry["clips"].append(row)
        else:
            entry["parts"] = "not listed (the MIDI export merges a MIDI track's parts)"
        sel = sorted((n for n in t["notes"] if inside(n["start"], n["end"])), key=lambda n: (n["start"], n["key"]))
        if sel:
            entry["note_count"] = len(sel)
            lo_key, hi_key = min(n["key"] for n in sel), max(n["key"] for n in sel)
            entry["range"] = f"{note_name(lo_key)}..{note_name(hi_key)}"
            total += len(sel)
            rows_by_track.append((entry, sel))
        if t.get("automation"):
            entry["automation"] = [{"parameter": k, "points": v} for k, v in t["automation"].items()]
        out_tracks.append(entry)
    show = notes == "all" or (notes == "auto" and total <= max_notes)
    for entry, sel in rows_by_track:
        if show:
            entry["notes"] = [[tempo.position(n["start"]), n["key"], note_name(n["key"]),
                               round((n["end"] - n["start"]) / PPQ, 3), n["vel"]] for n in sel]
            shown += len(sel)
    result: dict[str, Any] = {
        "tempo_bpm": round(tempo.bpm, 3), "time_signature": tempo.signature, **{
            f"{k}_changes": v for k, v in tempo.changes().items() if v},
        "end": tempo.position(last_end) if last_end else None,
        "tracks": out_tracks,
        "notes_total": total, "notes_shown": shown,
    }
    if shown:
        result["note_columns"] = NOTE_COLUMNS
        result["note_names"] = "C3 = MIDI note 60 (Cubase default)"
    if total and not shown and notes != "none":
        result["notes_hint"] = (f"{total} notes is more than max_notes={max_notes}: narrow it with tracks / from_bar / "
                                "to_bar, or pass notes='all'")
    if from_bar or to_bar:
        result["bars"] = [from_bar or 1, to_bar]
    return result


# ------------------------------------------------------------ Cubase side --

PICKER_WAIT_S = 20.0
LATE_PICKER_WAIT_S = 2.0  # a picker that comes after PICKER_WAIT_S anyway is cancelled


class ArrangementOps:
    STEADY_S = 1.0         # an export counts as written once its size stays put this long
    LOCATE_WAIT_S = 0.15   # Cubase moves the cursor ~50 ms after a locate command; longer = it did not move

    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.desk = pm.desk
        self.Error = ProjectError

    @staticmethod
    def _temp_folder() -> Path:
        folder = Path(tempfile.gettempdir()) / "cubase_ai_bridge"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _temp(self, suffix: str) -> Path:
        return self._temp_folder() / f"read_{os.getpid()}_{int(time.time() * 1000)}{suffix}"

    def _sweep_temp(self, age_s: float = 120.0) -> None:
        """Exports of an earlier read that failed half-way can land after it gave up: remove them."""
        now = time.time()
        for f in self._temp_folder().glob("read_*"):
            try:
                if now - f.stat().st_mtime > age_s:
                    f.unlink()
            except OSError:
                pass

    def _save_as(self, ops: Any, command: str, path: Path, why: str, valid: Any, timeout: float = 600.0,
                 message_ok: bool = False) -> list[str] | None:
        """Run an export command, give its save picker the path, accept an options window, wait until the file is
        complete (valid(path), unchanged for 1 s) and Cubase shows no window of the export any more.
        message_ok: a message box with only OK instead of the picker (MIDI export of a project without MIDI or
        instrument data) is closed and None returned."""
        known = {d.hwnd for d in self.desk.dialogs()}
        ops.run_command(command, confirm=True)

        def first() -> Any:
            for d in self.desk.dialogs():
                if d.hwnd not in known and (d.standard or (message_ok and d.buttons and
                                                           all(b.strip() in OK for b in d.buttons))):
                    return d
            return None

        picker = self.desk.wait_for(first, PICKER_WAIT_S)  # under load (a big project) the picker takes its time
        if picker is not None and not picker.standard:
            self.desk.post_click(self.desk.find_button(picker, *OK))
            self.desk.wait_for(lambda: all(d.hwnd != picker.hwnd for d in self.desk.dialogs()), 3.0)
            return None
        if picker is None:
            late = self.desk.wait_for(first, LATE_PICKER_WAIT_S)
            if late is not None and late.standard:  # it came after all: cancel it, it would block what follows
                cancel = self.desk.find_button(late, "取消", "Cancel")
                if cancel:
                    self.desk.post_click(cancel)
            d = self.pm._dialog()
            raise self.pm._pending(d, why) if d else self.Error(f"{why}: Cubase did not open its save picker")
        edit = self.desk.child_edit(picker.hwnd, 1001) or self.desk.child_edit(picker.hwnd)
        save = self.desk.find_button(picker, *SAVE)
        if edit is None or save is None:
            raise self.Error(f"{why}: the save picker has no file name box / save button", picker.describe())
        self.desk.set_text(edit, str(path))
        self.desk.post_click(save)  # posted: the export runs inside the click handler
        known.add(picker.hwnd)
        answered: list[str] = []
        t0 = time.monotonic()
        last, since = -1, time.monotonic()
        while time.monotonic() - t0 < timeout:
            time.sleep(0.25)
            fresh = [d for d in self.desk.dialogs() if d.hwnd not in known]
            if fresh:
                d = fresh[0]
                ok = self.desk.find_button(d, *OK)
                if d.title in OPTION_WINDOWS and ok:
                    self.desk.post_click(ok)
                    answered.append(f"{d.title}: OK")
                    known.add(d.hwnd)
                elif d.buttons and not all(b.strip().casefold() in CANCELS for b in d.buttons):
                    raise self.pm._pending(d, why)
                last, since = -1, time.monotonic()  # a progress window (Cancel only): still busy
                continue
            if path.exists():
                size = path.stat().st_size
                if size != last:
                    last, since = size, time.monotonic()
                elif size > 0 and time.monotonic() - since >= self.STEADY_S and valid(path) and self.desk.file_released(path):
                    return answered
            elif time.monotonic() - t0 > 10 and any(d.hwnd == picker.hwnd for d in self.desk.dialogs()):
                raise self.Error(f"{why}: the save picker is still open (path refused?)", {"path": str(path)})
        raise self.Error(f"{why}: no complete file after {timeout:.0f} s", {"path": str(path)})

    @staticmethod
    def _valid_dawproject(path: Path) -> bool:
        try:
            with zipfile.ZipFile(path) as z:
                return "project.xml" in z.namelist()
        except (OSError, zipfile.BadZipFile):
            return False

    @staticmethod
    def _valid_midi(path: Path) -> bool:
        try:
            with open(path, "rb") as f:
                return f.read(4) == b"MThd"
        except OSError:
            return False

    def _mixer(self, ops: Any) -> list[tuple[str, str]] | None:
        if ops.direct is None:
            return None
        root = int(ops.direct.call("getBaseObjectID"))
        types = ops.direct.CHANNEL_TYPES
        return [(r["title"], types.get(r["tname"].lower(), r["tname"].lower())) for r in ops.direct.tree(root, depth=1)[1:]]

    @classmethod
    def _after(cls, ops: Any, command: str, read: Any, timeout: float | None = None) -> Any:
        """Run a locate command and return read(transport) once it changes, or after timeout: it did not move
        (the transport follows a locate command within ~50 ms)."""
        before = read(ops.transport())
        ops.run_command(command)
        deadline = time.monotonic() + (cls.LOCATE_WAIT_S if timeout is None else timeout)
        while True:
            now = read(ops.transport())
            if now != before or time.monotonic() > deadline:
                return now
            time.sleep(0.03)

    def scan_markers(self, ops: Any) -> dict[str, Any]:
        """Position markers (To Marker 1-9) and cycle markers (Recall Cycle Marker 1-9) through the transport.

        Only key commands move the cursor while scanning (a few ms each; setting a position takes ~0.2-0.5 s);
        the cursor and the cycle locators are put back at the end."""
        tr0 = ops.transport()
        if (tr0.get("position_format") or "").casefold() not in BAR_FORMATS:
            return {"markers_note": f"markers need Cubase's time display in bars+beats (now {tr0.get('position_format')!r})"}

        def key(text: str) -> tuple[int, ...]:
            m = POSITION.match(text or "")
            return tuple(int(g) for g in m.groups()) if m else (0,)

        def pos(tr: dict[str, Any]) -> str:
            return tr["position"]

        def cycle(tr: dict[str, Any]) -> tuple[str, str]:
            return tr["cycle_left"], tr["cycle_right"]

        markers: list[dict[str, Any]] = []
        cycles: list[dict[str, Any]] = []
        content_end = None
        try:
            self._after(ops, "Transport/Return to Zero", pos)
            walk: list[str] = []
            prev = pos(ops.transport())
            for _ in range(128):
                here = self._after(ops, "Transport/Locate Next Marker", pos)
                if here == prev or key(here) <= key(prev):
                    break  # no further marker: Cubase stays or wraps around to the first one
                walk.append(here)
                prev = here
            remaining = set(walk)
            # The 'not moved' mark: the end of the last event (Goto End) unless a marker sits there, else 1.1.1.1.
            sentinel = self._after(ops, "Transport/Goto End", pos)
            content_end = sentinel  # Locate Next Marker also stops at the end of the last event
            use_end = sentinel not in remaining
            if not use_end:
                ops.set_transport(position="1. 1. 1.  1")
                sentinel = pos(ops.transport())

            def park() -> None:
                if use_end:
                    self._after(ops, "Transport/Goto End", pos)
                else:
                    ops.set_transport(position=sentinel)

            # A jump that does not move found no marker - unless the marker is where the cursor already is:
            # only then the cursor is parked and the jump is tried once more.
            misses = 0
            for n in range(1, 10):
                start = pos(ops.transport())
                here = self._after(ops, f"Transport/To Marker {n}", pos)
                if here == start and start != sentinel:
                    park()
                    here = self._after(ops, f"Transport/To Marker {n}", pos)
                if here != sentinel:
                    markers.append({"id": n, "position": here})
                    remaining.discard(here)
                    misses = 0
                else:
                    misses += 1
                if misses and (not remaining or misses >= 2):
                    break  # IDs after a gap of two are left to other_marker_positions
            misses = 0
            parked = (sentinel, sentinel)

            def park_locators() -> None:
                park()
                ops.run_command("Transport/Set Left Locator")
                self._after(ops, "Transport/Set Right Locator", cycle)

            for n in range(1, 10):
                start = cycle(ops.transport())
                here = self._after(ops, f"Transport/Recall Cycle Marker {n}", cycle)
                if here == start and start != parked:
                    park_locators()
                    here = self._after(ops, f"Transport/Recall Cycle Marker {n}", cycle)
                if here != parked:
                    cycles.append({"id": n, "start": here[0], "end": here[1]})
                    remaining.discard(here[0])
                    remaining.discard(here[1])
                    misses = 0
                else:
                    misses += 1
                if misses and (not remaining or misses >= 2):
                    break
        finally:
            ops.set_transport(position=tr0["position"], cycle_left=tr0["cycle_left"], cycle_right=tr0["cycle_right"])
        # With no position marker n, 'To Marker n' goes to cycle marker n's start: that stop is the cycle marker
        cycle_starts = {c["id"]: c["start"] for c in cycles}
        markers = [m for m in markers if cycle_starts.get(m["id"]) != m["position"]]
        out: dict[str, Any] = {"markers": markers, "cycle_markers": cycles,
                               "markers_note": "marker names are not readable (tick 'Export Markers' in the MIDI export options to get them)"}
        remaining.discard(content_end)
        if remaining:
            out["other_marker_positions"] = sorted(remaining, key=key)  # IDs above 9
        return out

    def master_tempo(self, ops: Any) -> TempoMap | None:
        """Exact tempo map (ramps included) and signatures from File > Export Master Track (~1 s); None when that
        export does not work."""
        from cubase_ai_bridge.mastertrack import parse_master, tempo_map_of

        path = self._temp(".smt")

        def valid(p: Path) -> bool:
            try:
                ET.parse(p)
                return True
            except (OSError, ET.ParseError):
                return False

        try:
            self._save_as(ops, "File/Export Master Track", path, "exporting the tempo track", valid, timeout=20.0)
            return tempo_map_of(parse_master(path.read_bytes()))
        except Exception:  # noqa: BLE001 - fall back to the MIDI / DAWproject tempo
            return None
        finally:
            try:
                path.unlink()
            except OSError:
                pass

    def tempo_map(self, ops: Any) -> tuple[TempoMap, str]:
        """The project's tempo and time-signature map: from the tempo track export (~1 s), else a MIDI export
        (~3 s), or a DAWproject export when the project has no MIDI data to export."""
        self._sweep_temp()
        master = self.master_tempo(ops)
        if master is not None:
            return master, "tempo track export"
        mid = self._temp(".mid")
        try:
            if self.export_midi_file(ops, mid, "exporting the MIDI file") is not None:
                return read_midi_file(mid.read_bytes())["tempo"], "MIDI export"
        finally:
            try:
                mid.unlink()
            except OSError:
                pass
        dawp = self._temp(".dawproject")
        try:
            self._save_as(ops, "Export/DAWproject", dawp, "exporting DAWproject", self._valid_dawproject)
            with zipfile.ZipFile(dawp) as z:
                return dawproject_tempo(ET.fromstring(z.read("project.xml"))), "DAWproject export"
        finally:
            try:
                dawp.unlink()
            except OSError:
                pass

    def _exports(self, ops: Any, keep_files: bool = False) -> dict[str, Any]:
        """Both exports, read: DAWproject (dp), MIDI file (midi, None without MIDI data), tempo map, timings."""
        self._sweep_temp()
        t0 = time.monotonic()
        dawp, mid = self._temp(".dawproject"), self._temp(".mid")
        timings: dict[str, float] = {}
        try:
            self._save_as(ops, "Export/DAWproject", dawp, "exporting DAWproject", self._valid_dawproject)
            timings["dawproject_s"] = round(time.monotonic() - t0, 1)
            t1 = time.monotonic()
            answered = self.export_midi_file(ops, mid, "exporting the MIDI file")
            timings["midi_file_s"] = round(time.monotonic() - t1, 1)
            with zipfile.ZipFile(dawp) as z:
                xml = z.read("project.xml")
                audio_bytes = sum(i.file_size for i in z.infolist() if i.filename.startswith("audio/"))
            midi = read_midi_file(mid.read_bytes()) if answered is not None else None
        finally:
            if not keep_files:
                for p in (dawp, mid):
                    try:
                        p.unlink()
                    except OSError:
                        pass
        t2 = time.monotonic()
        master = self.master_tempo(ops)  # exact ramps; the MIDI file steps them, the DAWproject file leaves them out
        if master is not None:
            timings["tempo_track_s"] = round(time.monotonic() - t2, 1)
        dp = DawProject(xml, master or (midi["tempo"] if midi else None))
        return {"dp": dp, "midi": midi, "tempo": dp.tempo, "timings": timings, "audio_bytes": audio_bytes,
                "dialogs": answered or [], "files": [str(dawp), str(mid)]}

    def export_midi_file(self, ops: Any, path: Path, why: str) -> list[str] | None:
        """File/Export MIDI File into path (None: Cubase had no MIDI data). Cubase writes the chord track's notes into
        whichever track is selected - a MIDI track read back then holds chords it does not play - so the selection is
        parked on a track without notes (audio, then group / FX) for the export and put back afterwards."""
        parked = None
        before: list[int] = []
        if ops.direct is not None:
            try:
                channels = [c for c in self._channels(ops) if c["type"] != "output"]
                before = [c["id"] for c in channels if ops.direct.flag(c["id"], 4000)]
                spare = sorted((c for c in channels if c["type"] in ("audio", "group", "fx")),
                               key=lambda c: ("audio", "group", "fx").index(c["type"]))
                if spare and [c["id"] for c in spare[:1]] != before:
                    parked = spare[0]
                    ops.direct.set_flag(parked["id"], 4000, True)
            except Exception:  # noqa: BLE001 - an export without parking is still an export
                parked = None
        try:
            return self._save_as(ops, "File/Export MIDI File", path, why, self._valid_midi, message_ok=True)
        finally:
            if parked is not None and len(before) == 1:
                try:
                    ops.direct.set_flag(before[0], 4000, True)
                except Exception:  # noqa: BLE001
                    pass

    @staticmethod
    def _channels(ops: Any) -> list[dict[str, Any]]:
        types = ops.direct.CHANNEL_TYPES
        return [{"id": r["id"], "name": r["title"], "type": types.get(r["tname"].lower(), r["tname"].lower())}
                for r in ops.direct.tree(int(ops.direct.call("getBaseObjectID")), depth=1)[1:]]

    def part_spans(self, ops: Any, channel_id: int, tempo: TempoMap, starts: list[float]) -> list[tuple[int, int]]:
        """Parts of a MIDI track: its event boundaries (Transport/Locate Next Event with only that track selected),
        as the intervals between them that hold note starts. Selection and cursor are put back."""
        channels = [c for c in self._channels(ops) if c["type"] != "output"]
        before = [c["id"] for c in channels if ops.direct.flag(c["id"], 4000)]
        cursor = ops.transport()["position"]
        bounds: list[int] = []
        try:
            ops.direct.set_flag(channel_id, 4000, True)
            self._after(ops, "Transport/Return to Zero", lambda tr: tr["position"])
            prev = tempo.parse_position(ops.transport()["position"]) or 0
            # a part starting at the project start is not a 'next' event: the start counts as a boundary (an interval
            # without note starts is dropped below - its first note may come later than the part's start)
            bounds.append(prev)
            for _ in range(4096):
                here = tempo.parse_position(self._after(ops, "Transport/Locate Next Event", lambda tr: tr["position"]))
                if here is None or here <= prev:
                    break  # no further event: the cursor stays (or wraps around)
                bounds.append(here)
                prev = here
        finally:
            if len(before) == 1:
                ops.direct.set_flag(before[0], 4000, True)
            ops.set_transport(position=cursor)
        return [(a, b) for a, b in zip(bounds, bounds[1:]) if any(a <= s < b for s in starts)]

    def track_content(self, ops: Any, name: str, with_parts: bool = True) -> dict[str, Any]:
        """One instrument / MIDI track for editing: notes and controller events (MIDI export, exact ticks), parts
        (DAWproject clips, or the event boundaries of a MIDI track) and the tempo map."""
        if ops.direct is None:
            raise self.Error("editing MIDI needs Cubase 15.0.20+ (mixer tree)")
        channels = self._channels(ops)
        channel = next((c for c in channels if c["name"] == name), None)
        if channel is None:
            parts = [c for c in channels if name.casefold() in c["name"].casefold()]
            if len(parts) == 1:
                channel = parts[0]
        if channel is None:
            raise self.Error(f"no track {name!r}", [c["name"] for c in channels if c["type"] in NOTE_TRACK_TYPES])
        if channel["type"] not in NOTE_TRACK_TYPES:
            raise self.Error(f"{channel['name']!r} is a {channel['type']} track: only instrument and MIDI tracks hold notes")
        exp = self._exports(ops)
        dp, midi, tempo = exp["dp"], exp["midi"], exp["tempo"]
        mt = next((t for t in (midi["tracks"] if midi else []) if t["name"] == channel["name"]), {"notes": [], "events": []})
        notes = [{**n, "start": round(n["start"]), "end": round(n["end"])} for n in mt["notes"]]
        events = [(round(t), m) for t, m in mt.get("events", [])]
        if not with_parts:
            parts = []
        elif channel["type"] == "midi":
            parts = self.part_spans(ops, channel["id"], tempo, [n["start"] for n in notes] + [t for t, _ in events])
        else:
            track = next((t for t in dp.tracks if t["name"] == channel["name"]), None)
            parts = [(round(c["start"]), round(c["end"])) for c in (track["clips"] if track else []) if c["end"] is not None]
        return {"channel": channel, "tempo": tempo, "notes": notes, "events": events, "parts": sorted(parts),
                "timings": exp["timings"]}

    def read(self, tracks: list[str] | None = None, from_bar: int | None = None, to_bar: int | None = None,
             notes: str = "auto", max_notes: int = 400, markers: bool = True, keep_files: bool = False,
             midi_parts: bool = True) -> dict[str, Any]:
        if notes not in ("auto", "all", "none"):
            raise self.Error("notes is 'auto', 'all' or 'none'")
        if isinstance(tracks, str):
            tracks = [tracks]
        if from_bar is not None and to_bar is not None and to_bar < from_bar:
            raise self.Error("to_bar is before from_bar")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        exp = self._exports(ops, keep_files)
        dp, midi, tempo, timings = exp["dp"], exp["midi"], exp["tempo"], exp["timings"]
        audio_bytes, dialogs = exp["audio_bytes"], list(exp["dialogs"])
        dawp, mid = exp["files"]
        mixer = self._mixer(ops)
        parts: dict[str, list[tuple[int, int]]] = {}
        if midi_parts and midi and ops.direct is not None:
            t3 = time.monotonic()
            midi_channels = {c["name"]: c["id"] for c in self._channels(ops) if c["type"] == "midi"}
            for mt in midi["tracks"]:
                if mt["name"] in midi_channels and mt["notes"] and _match(mt["name"], tracks):
                    parts[mt["name"]] = self.part_spans(ops, midi_channels[mt["name"]], tempo,
                                                        [n["start"] for n in mt["notes"]])
            if parts:
                timings["midi_parts_s"] = round(time.monotonic() - t3, 1)
        self.last_tempo = tempo
        result = {"project": next(iter(self.desk.project_windows()), None), **summarize(
            dp, midi, tempo, mixer, tracks, from_bar, to_bar, notes, max_notes, parts)}
        marks = (midi["markers"] if midi else []) or dp.markers
        if marks:
            result["markers"] = [{"position": tempo.position(m["ticks"]), "name": m["name"]} for m in marks]
        elif markers:
            t2 = time.monotonic()
            result.update(self.scan_markers(ops))
            timings["markers_s"] = round(time.monotonic() - t2, 1)
        timings["total_s"] = round(time.monotonic() - t0, 1)
        result["took"] = timings
        exports = "DAWproject export (audio + instrument tracks)" + (", MIDI file export (tempo map, MIDI tracks)" if midi else "")
        result["source"] = f"{dp.application or 'Cubase'}: {exports}; {audio_bytes / 1e6:.1f} MB of audio copied into the temp export"
        if midi is None:
            result["midi_export"] = ("Cubase answered File > Export MIDI File with a message instead of the save picker "
                                     "(closed with OK): no MIDI or instrument data; tempo from the DAWproject file")
        if dialogs:
            result["dialogs_answered"] = dialogs
        if keep_files:
            result["files"] = [str(dawp), str(mid)]
        return result
