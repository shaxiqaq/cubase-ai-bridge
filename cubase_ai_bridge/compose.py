"""
Writing notes into Cubase: chord progressions, bass lines, drum patterns and plain note lists (Windows, Cubase 15).

The notes go into a MIDI file, which is imported and moved onto the target track (all checked in Cubase 15):
- File/Import MIDI File into an open project places the file's ticks musically from bar 1 and ignores the file's tempo
  and time signature, so the start bar becomes leading ticks, taken from the project's own signature map.
- The import makes a new MIDI track holding one part from the first note to the end of the last. Cubase sends the
  bridge no name for that track, so it is found in the mixer tree and selected through its object (exclusive). The part
  goes onto the target with Edit/Select None, select the new track, Edit/Select All on Tracks (events of the selected
  tracks only; never 'Select from Cursor to End', which takes every track), select the target, Edit/Move to Selected
  Track. The emptied track is removed; if Cubase says it still holds events, nothing is deleted.
- The target track is read back (cubase_read_arrangement) and every written note is looked for.

Pitches: names with C3 = 60 (Cubase's default) or MIDI numbers. Times and lengths in quarter notes.
"""

from __future__ import annotations

import io
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import PPQ, TempoMap, note_name

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

PITCH_CLASSES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
PITCH = re.compile(r"^([A-Ga-g])([#b♯♭]*)(-?\d+)$")
CHORD = re.compile(r"^([A-G])([#b♯♭]?)(.*?)(?:/([A-G][#b♯♭]?))?$")
_I = {
    "": (0, 4, 7), "maj": (0, 4, 7), "M": (0, 4, 7),
    "m": (0, 3, 7), "min": (0, 3, 7), "-": (0, 3, 7),
    "dim": (0, 3, 6), "°": (0, 3, 6), "o": (0, 3, 6),
    "aug": (0, 4, 8), "+": (0, 4, 8),
    "sus2": (0, 2, 7), "sus4": (0, 5, 7), "sus": (0, 5, 7), "5": (0, 7),
    "6": (0, 4, 7, 9), "m6": (0, 3, 7, 9), "69": (0, 4, 7, 9, 14), "m69": (0, 3, 7, 9, 14),
    "7": (0, 4, 7, 10), "maj7": (0, 4, 7, 11), "M7": (0, 4, 7, 11), "Δ": (0, 4, 7, 11), "Δ7": (0, 4, 7, 11),
    "ma7": (0, 4, 7, 11), "m7": (0, 3, 7, 10), "min7": (0, 3, 7, 10), "-7": (0, 3, 7, 10),
    "mmaj7": (0, 3, 7, 11), "mM7": (0, 3, 7, 11), "m7b5": (0, 3, 6, 10), "ø": (0, 3, 6, 10), "ø7": (0, 3, 6, 10),
    "dim7": (0, 3, 6, 9), "°7": (0, 3, 6, 9), "o7": (0, 3, 6, 9),
    "7sus4": (0, 5, 7, 10), "7sus": (0, 5, 7, 10), "7sus2": (0, 2, 7, 10),
    "aug7": (0, 4, 8, 10), "7#5": (0, 4, 8, 10), "+7": (0, 4, 8, 10),
    "9": (0, 4, 7, 10, 14), "maj9": (0, 4, 7, 11, 14), "M9": (0, 4, 7, 11, 14), "m9": (0, 3, 7, 10, 14),
    "add9": (0, 4, 7, 14), "add2": (0, 2, 4, 7), "madd9": (0, 3, 7, 14), "9sus4": (0, 5, 7, 10, 14),
    "11": (0, 7, 10, 14, 17), "m11": (0, 3, 7, 10, 14, 17), "maj7#11": (0, 4, 7, 11, 18),
    "13": (0, 4, 7, 10, 14, 21), "maj13": (0, 4, 7, 11, 14, 21), "m13": (0, 3, 7, 10, 14, 21),
    "7b9": (0, 4, 7, 10, 13), "7#9": (0, 4, 7, 10, 15), "7#11": (0, 4, 7, 10, 18), "m7b9": (0, 3, 7, 10, 13),
}
CHORD_QUALITIES = _I
DRUMS = {
    "kick": 36, "bd": 36, "kick2": 35, "rim": 37, "sidestick": 37, "snare": 38, "sd": 38, "clap": 39, "snare2": 40,
    "hat": 42, "hh": 42, "closed_hat": 42, "chh": 42, "pedal_hat": 44, "open_hat": 46, "ohh": 46,
    "floor_tom": 41, "tom_low": 45, "tom_mid": 47, "tom_high": 50, "crash": 49, "ride": 51, "ride_bell": 53,
    "tambourine": 54, "tamb": 54, "cowbell": 56, "shaker": 70, "conga": 63, "bongo": 60,
}
HITS = {"x": 100, "X": 120, "o": 70, "g": 45}
RESTS = set(".-_ ")
STYLES = ("block", "arp", "arp_down", "pulse")
VOICINGS = ("smooth", "root", "spread")


class ComposeError(ValueError):
    pass


def pitch(value: Any) -> int:
    """MIDI number from 60 / 'C3' / 'F#2' / 'Bb1' (C3 = 60, Cubase's default)."""
    if isinstance(value, bool):
        raise ComposeError(f"not a pitch: {value!r}")
    if isinstance(value, (int, float)) and float(value).is_integer():
        key = int(value)
    else:
        m = PITCH.match(str(value).strip())
        if not m:
            raise ComposeError(f"not a pitch: {value!r} (use a MIDI number or a name like C3 = 60, F#2, Bb1)")
        letter, acc, octave = m.groups()
        key = PITCH_CLASSES[letter.upper()] + sum(1 if a in "#♯" else -1 for a in acc) + (int(octave) + 2) * 12
    if not 0 <= key <= 127:
        raise ComposeError(f"pitch {value!r} is outside MIDI 0..127")
    return key


def _pc(letter: str, acc: str) -> int:
    return (PITCH_CLASSES[letter] + sum(1 if a in "#♯" else -1 for a in acc)) % 12


def parse_chord(symbol: str) -> dict[str, Any]:
    """'Fmaj7', 'Em7', 'C/E', 'Bbm9', 'F#m7b5', 'G7sus4', 'Am(add9)' -> root, intervals, slash bass."""
    text = str(symbol).strip().replace("(", "").replace(")", "").replace(" ", "")
    six_nine = text.replace("6/9", "69")
    m = CHORD.match(six_nine)
    if not m:
        raise ComposeError(f"not a chord symbol: {symbol!r}")
    letter, acc, quality, bass = m.groups()
    if quality not in _I:
        alt = quality.replace("Maj", "maj").replace("MAJ", "maj")
        if alt not in _I:
            raise ComposeError(f"unknown chord quality {quality!r} in {symbol!r}",)
        quality = alt
    out = {"name": str(symbol).strip(), "root": _pc(letter, acc), "intervals": list(_I[quality])}
    if bass:
        out["bass"] = _pc(bass[0], bass[1:])
    return out


def parse_progression(chords: Any, bar_q: float) -> list[dict[str, Any]]:
    """'Fmaj7 Em7 | Dm7:2 G7:2 | %' or a list of symbols / {'chord', 'beats'}: chords with start and length in
    quarters. A chord lasts one bar unless ':<quarters>' (or 'beats') says otherwise; '%' repeats the previous."""
    items: list[tuple[str, float]] = []
    if isinstance(chords, str):
        for token in re.split(r"[\s|,]+", chords.strip()):
            if not token:
                continue
            name, _, length = token.partition(":")
            items.append((name, float(length) if length else bar_q))
    elif isinstance(chords, list):
        for c in chords:
            if isinstance(c, dict):
                items.append((str(c.get("chord", "")), float(c.get("beats", bar_q))))
            else:
                items.append((str(c), bar_q))
    else:
        raise ComposeError("chords is a string like 'Fmaj7 Em7 Dm7 Cmaj7' or a list")
    out: list[dict[str, Any]] = []
    t = 0.0
    for name, length in items:
        if length <= 0:
            raise ComposeError(f"chord {name!r} has no length")
        if name == "%":
            if not out:
                raise ComposeError("'%' needs a chord before it")
            chord = {k: v for k, v in out[-1].items() if k not in ("start", "length")}
        else:
            chord = parse_chord(name)
        out.append({**chord, "start": t, "length": length})
        t += length
    return out


def _candidates(pitches: list[int]) -> list[list[int]]:
    out = []
    n = len(pitches)
    for inv in range(n):
        base = pitches[inv:] + [p + 12 for p in pitches[:inv]]
        for shift in (-24, -12, 0, 12):
            out.append([p + shift for p in base])
    return out


def voice(chords: list[dict[str, Any]], octave: int = 3, voicing: str = "smooth") -> list[list[int]]:
    """Pitches per chord. root: root position from the root in `octave`; smooth: the inversion / octave closest to
    the previous chord (in C2..C5); spread: the root an octave below, the chord tones smooth above it."""
    if voicing not in VOICINGS:
        raise ComposeError(f"voicing is one of {', '.join(VOICINGS)}")
    lo, hi = (octave + 1) * 12 - 2, (octave + 4) * 12 + 2   # around C2..C5 for octave 3
    out: list[list[int]] = []
    prev: list[int] | None = None
    for c in chords:
        root = c["root"] + (octave + 2) * 12
        plain = [root + i for i in c["intervals"]]
        if voicing == "root" or prev is None:
            chosen = plain
        else:
            def cost(cand: list[int]) -> float:
                a, b = sorted(cand), sorted(prev)
                if len(a) == len(b):
                    move = sum(abs(x - y) for x, y in zip(a, b))
                else:
                    move = abs(sum(a) / len(a) - sum(b) / len(b)) * max(len(a), len(b))
                return move + 50 * sum(1 for p in cand if p < lo or p > hi)
            chosen = min(_candidates(plain), key=cost)
        prev = chosen
        notes = sorted(chosen)
        if voicing == "spread":
            low = c["root"] + (octave + 1) * 12
            notes = [low] + [p for p in notes if p > low]
        if "bass" in c:  # slash chord: its bass note below the voicing
            b = c["bass"] + (octave + 1) * 12
            while b >= notes[0]:
                b -= 12
            notes = [b] + notes
        out.append(notes)
    return out


KICK_KEYS = (35, 36)


def kick_bass(chords: Any, hits_q: list[float], total_q: float, bar_q: float, bass_octave: int = 1,
              velocity: int | None = None, max_q: float = 2.0) -> list[list[Any]]:
    """A bass on the kick: a note at each hit (quarters from the start) on the root (or slash bass) of the chord
    sounding there - the progression repeating over total_q - lasting to the next hit, at most max_q."""
    prog = parse_progression(chords, bar_q)
    if not prog:
        raise ComposeError("bass_follow plays the chords' roots: give chords")
    cycle = sum(c["length"] for c in prog)
    hits = sorted({round(h, 4) for h in hits_q if 0 <= h < total_q})
    out = []
    for i, h in enumerate(hits):
        pos = h % cycle
        c = next((c for c in prog if c["start"] <= pos < c["start"] + c["length"]), prog[-1])
        nxt = hits[i + 1] if i + 1 < len(hits) else total_q
        length = max(0.05, min(nxt - h, max_q) * 0.95)
        out.append([_bass_key(c.get("bass", c["root"]), bass_octave), round(h, 4), round(length, 4), velocity or 100])
    return out


def _bass_key(pc: int, octave: int) -> int:
    key = pc + (octave + 2) * 12
    return key + 12 if pc < 4 else key   # keeps a bass line in E1..D#2 for octave 1


def parse_line(text: Any) -> list[tuple[int | None, float, int | None]]:
    """'F1:4 E1:2 r:2' or [['F1', 4], ['r', 2], ['G1', 1, 110]]: (pitch or None for a rest, quarters, velocity)."""
    out: list[tuple[int | None, float, int | None]] = []
    items = re.split(r"[\s|,]+", text.strip()) if isinstance(text, str) else list(text)
    for item in items:
        if item in ("", None):
            continue
        if isinstance(item, str):
            name, _, rest = item.partition(":")
            length, _, vel = rest.partition(":")
            fields = [name, float(length) if length else 1.0, int(vel) if vel else None]
        else:
            fields = list(item) + [None] * (3 - len(item))
        name, length, vel = fields[0], float(fields[1]), fields[2]
        if length <= 0:
            raise ComposeError(f"{item!r} has no length")
        out.append((None if str(name).lower() in ("r", "rest", "-") else pitch(name), length, int(vel) if vel else None))
    return out


def build(chords: Any = None, bass: Any = None, drums: dict[str, str] | None = None, notes: list[Any] | None = None,
          bar_q: float = 4.0, style: str = "block", rate: float = 0.5, voicing: str = "smooth", octave: int = 3,
          bass_octave: int = 1, steps: int = 16, swing: float = 50.0, swing_unit: int = 16, repeat: int = 1,
          velocity: int | None = None, play_chords: bool = True, length_q: float | None = None) -> dict[str, Any]:
    """The notes to write, relative to the start bar: {'notes': [(start_q, length_q, key, velocity)], 'length_q',
    'parts'}. Drum patterns and chords loop to the length of the longest part; repeat repeats the whole block
    (length_q: the block's length, e.g. the bars taken from a MIDI file; otherwise whole bars)."""
    if style not in STYLES:
        raise ComposeError(f"style is one of {', '.join(STYLES)}")
    if not 50 <= swing <= 75:
        raise ComposeError("swing is 50 (straight) .. 75 (hard), like Cubase's / an MPC's swing percent")
    if swing_unit not in (8, 16):
        raise ComposeError("swing_unit is 16 (swing 16th notes) or 8 (swing 8th notes)")
    if rate <= 0 or steps <= 0 or repeat < 1:
        raise ComposeError("rate, steps and repeat must be positive")
    events: list[tuple[float, float, int, int]] = []
    parts: dict[str, Any] = {}
    prog = parse_progression(chords, bar_q) if chords else []
    prog_len = sum(c["length"] for c in prog)
    if prog and play_chords:
        voicings = voice(prog, octave, voicing)
        vel = velocity or 80
        listed = []
        for c, keys in zip(prog, voicings):
            listed.append({"chord": c["name"], "start_q": c["start"], "notes": [note_name(k) for k in keys]})
            if style == "block":
                events += [(c["start"], c["length"], k, vel) for k in keys]
            else:
                order = keys if style in ("arp", "pulse") else list(reversed(keys))
                t, n = c["start"], 0
                while t < c["start"] + c["length"] - 1e-9:
                    length = min(rate, c["start"] + c["length"] - t)
                    if style == "pulse":
                        events += [(t, length, k, vel) for k in keys]
                    else:
                        events.append((t, length, order[n % len(order)], vel))
                    t, n = t + rate, n + 1
        parts["chords"] = listed
    elif prog:
        parts["chords"] = "not played (play_chords=false): they only drive the bass"
    if bass:
        line: list[tuple[int | None, float, int | None]]
        vel = velocity or 95
        if isinstance(bass, str) and bass in ("roots", "root_fifth"):
            if not prog:
                raise ComposeError(f"bass={bass!r} follows the chords: give chords too")
            line = []
            for c in prog:
                key = _bass_key(c.get("bass", c["root"]), bass_octave)
                if bass == "root_fifth" and c["length"] >= 2:
                    half = c["length"] / 2
                    fifth = key + 7 if key + 7 <= _bass_key(11, bass_octave) + 5 else key - 5
                    line += [(key, half, None), (fifth, half, None)]
                else:
                    line.append((key, c["length"], None))
        else:
            line = parse_line(bass)
        t = 0.0
        count = 0
        for key, length, v in line:
            if key is not None:
                events.append((t, length, key, v or vel))
                count += 1
            t += length
        parts["bass"] = count
    pattern_len = 0.0
    if drums:
        step_q = bar_q / steps
        lanes = {}
        for name, pattern in drums.items():
            key = DRUMS.get(str(name).lower().replace(" ", "_"))
            if key is None:
                try:
                    key = pitch(name)
                except ComposeError:
                    raise ComposeError(f"unknown drum {name!r}: use {', '.join(sorted(DRUMS))} or a pitch") from None
            bad = sorted({ch for ch in str(pattern) if ch not in HITS and ch not in RESTS})
            if bad:
                raise ComposeError(f"drum pattern for {name!r} has {bad}: use x (hit), X (accent), o (soft), g (ghost), . (rest)")
            lanes[key] = str(pattern).replace(" ", "")
            pattern_len = max(pattern_len, math.ceil(len(lanes[key]) / steps) * bar_q)
        fill = max(pattern_len, math.ceil(max(prog_len, 0) / bar_q) * bar_q if prog_len else 0.0)
        count = 0
        for key, pattern in lanes.items():
            lane_len = math.ceil(len(pattern) / steps) * bar_q
            t0 = 0.0
            while t0 < fill - 1e-9:
                for i, ch in enumerate(pattern):
                    if ch in HITS and t0 + i * step_q < fill - 1e-9:
                        events.append((t0 + i * step_q, step_q, key, HITS[ch] if velocity is None else min(127, round(HITS[ch] * velocity / 100))))
                        count += 1
                t0 += lane_len
        parts["drums"] = count
    if notes:
        count = 0
        for n in notes:
            if isinstance(n, dict):
                key, start, length, vel = n.get("pitch"), n.get("start", 0), n.get("length", 1), n.get("velocity")
            else:
                key, start, length, vel = (list(n) + [None] * 4)[:4]
            if float(length) <= 0 or float(start) < 0:
                raise ComposeError(f"note {n!r}: start >= 0 and length > 0 (quarters from the start bar)")
            events.append((float(start), float(length), pitch(key), int(vel) if vel else (velocity or 100)))
            count += 1
        parts["notes"] = count
    if not events:
        raise ComposeError("nothing to write: give chords, bass, drums or notes")
    block = max(s + l for s, l, _, _ in events)
    block = max(block, length_q) if length_q else math.ceil(block / bar_q - 1e-9) * bar_q
    out = []
    for r in range(repeat):
        out += [(s + r * block, l, k, v) for s, l, k, v in events]
    if swing != 50:
        unit = 4 / swing_unit          # quarters per swung note: 0.25 (16ths) or 0.5 (8ths)
        shift = (swing / 100 - 0.5) * 2 * unit  # the pair's second note moves from 50 % toward 75 % of the pair
        swung = []
        for s, l, k, v in out:
            pos = s / unit
            if abs(pos - round(pos)) < 1e-6 and round(pos) % 2 == 1:
                s += shift
                l = max(0.05, l - shift)
            swung.append((s, l, k, v))
        out = swung
    out.sort(key=lambda e: (e[0], e[2]))
    return {"notes": out, "length_q": block * repeat, "parts": parts}


def midi_file_tracks(tracks: list[dict[str, Any]], bpm: float = 120.0, signature: tuple[int, int] = (4, 4)) -> bytes:
    """A type-1 MIDI file with tempo / signature (Cubase ignores both on import) and one track per entry:
    {'name', 'notes': [(start_tick, end_tick, key, velocity, channel)], 'events': [(tick, mido message)]}."""
    import mido

    mid = mido.MidiFile(ticks_per_beat=PPQ, type=1)
    mid.tracks.append(mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(bpm), time=0),
                                      mido.MetaMessage("time_signature", numerator=signature[0], denominator=signature[1], time=0)]))
    for t in tracks:
        ev: list[tuple[int, int, Any]] = []
        for t0, t1, k, v, ch in t["notes"]:
            t0 = max(0, int(t0))
            ev.append((t0, 2, mido.Message("note_on", channel=ch, note=k, velocity=max(1, min(127, int(v))))))
            ev.append((max(t0 + 1, int(t1)), 0, mido.Message("note_off", channel=ch, note=k, velocity=0)))
        ev += [(max(0, int(tick)), 1, msg.copy(time=0)) for tick, msg in t.get("events", [])]
        ev.sort(key=lambda e: (e[0], e[1]))
        tr = mido.MidiTrack([mido.MetaMessage("track_name", name=t["name"], time=0)])
        now = 0
        for tick, _, msg in ev:
            tr.append(msg.copy(time=tick - now))
            now = tick
        mid.tracks.append(tr)
    buf = io.BytesIO()
    mid.save(file=buf)
    return buf.getvalue()


def midi_file(notes: list[tuple[float, float, int, int]], offset_ticks: int, track: str, bpm: float = 120.0,
              signature: tuple[int, int] = (4, 4)) -> bytes:
    """One track: notes (start / length in quarters) placed `offset_ticks` after bar 1."""
    rows = [(offset_ticks + round(s * PPQ), offset_ticks + round((s + l) * PPQ), k, v, 0) for s, l, k, v in notes]
    return midi_file_tracks([{"name": track, "notes": rows}], bpm, signature)


# ------------------------------------------------------------ Cubase side --

NOTE_TYPES = ("instrument", "midi", "sampler")
SELECT_TAG = 4000


class ComposeOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps
        from cubase_ai_bridge.media import MediaOps
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.desk = pm.desk
        self.Error = ProjectError
        self.media = MediaOps(pm)
        self.arr = ArrangementOps(pm)

    def _mixer(self, ops: Any) -> list[dict[str, Any]]:
        root = int(ops.direct.call("getBaseObjectID"))
        types = ops.direct.CHANNEL_TYPES
        return [{"id": r["id"], "name": r["title"], "type": types.get(r["tname"].lower(), r["tname"].lower())}
                for r in ops.direct.tree(root, depth=1)[1:]]

    def _find(self, mixer: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
        exact = [c for c in mixer if c["name"] == name]
        if exact:
            return exact[0]
        part = [c for c in mixer if name.casefold() in c["name"].casefold()]
        if len(part) > 1:
            raise self.Error(f"{name!r} matches several tracks", [c["name"] for c in part])
        return part[0] if part else None

    def _select(self, ops: Any, channel: dict[str, Any], mixer: list[dict[str, Any]]) -> None:
        """Select one track through its mixer object (exclusive in Cubase 15) and check that only it is selected."""
        ops.direct.set_flag(channel["id"], SELECT_TAG, True)
        deadline = time.monotonic() + 2.0
        while True:
            chosen = [c["id"] for c in mixer if c["type"] != "output" and ops.direct.flag(c["id"], SELECT_TAG)]
            if chosen == [channel["id"]]:
                return
            if time.monotonic() > deadline:
                raise self.Error(f"could not select only {channel['name']!r}",
                                 {"selected": [c["name"] for c in mixer if c["id"] in chosen]})
            time.sleep(0.1)

    def place(self, ops: Any, target: dict[str, Any], data: bytes, tracks: int, steps: list[str]) -> None:
        """Import a MIDI file holding `tracks` note tracks, move each new track's part onto the target (selected
        through mixer objects), remove the emptied tracks - never one that still holds events."""
        tag = f"ai_write_{int(time.time() * 1000) % 10**8}"
        folder = Path(tempfile.gettempdir()) / "cubase_ai_bridge"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{tag}.mid"
        path.write_bytes(data)
        known = {c["id"] for c in self._mixer(ops)}
        try:
            imported = self.media.import_midi(str(path))
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        mixer = self._mixer(ops)
        new = [c for c in mixer if c["id"] not in known]
        if len(new) != tracks:
            raise self.Error(f"the MIDI import made {len(new)} new track(s), expected {tracks}",
                             {"new": [c["name"] for c in new], "import": imported})
        steps.append(f"imported the notes into {len(new)} new track(s)")
        for temp in new:
            ops.run_command("Edit/Select None")
            self._select(ops, temp, mixer)
            ops.run_command("Edit/Select All on Tracks")
            time.sleep(0.2)
            self._select(ops, target, mixer)
            ops.run_command("Edit/Move to Selected Track")
            time.sleep(0.4)
        steps.append(f"moved {'its part' if len(new) == 1 else f'{len(new)} parts'} onto {target['name']!r}")
        for temp in reversed(new):
            self._remove_empty(ops, temp, mixer)
        steps.append("removed the emptied track" + ("" if len(new) == 1 else "s"))
        self._select(ops, target, self._mixer(ops))

    def _remove_empty(self, ops: Any, temp: dict[str, Any], mixer: list[dict[str, Any]]) -> None:
        self._select(ops, temp, mixer)
        probe = "1. 1. 1.  0"
        if self.media._next_boundary(ops, probe) != probe:
            raise self.Error(f"the part did not move: {temp['name']!r} still holds events (left in place, nothing deleted)")
        ops.run_command("Project/Remove Selected Tracks", confirm=True)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            d = self.pm._dialog()
            if d is not None:  # Cubase asks only when the track still holds events: keep them
                no = self.desk.find_button(d, "否", "No")
                if no:
                    self.desk.post_click(no)
                raise self.Error(f"Cubase says {temp['name']!r} still holds events; it was not removed", d.describe())
            if all(c["id"] != temp["id"] for c in self._mixer(ops)):
                return
            time.sleep(0.2)
        raise self.Error(f"the emptied track {temp['name']!r} was not removed")

    def write(self, track: str, bar: int = 1, chords: Any = None, bass: Any = None, drums: dict[str, str] | None = None,
              notes: list[Any] | None = None, style: str = "block", rate: float = 0.5, voicing: str = "smooth",
              octave: int = 3, bass_octave: int = 1, steps: int = 16, swing: float = 50.0, swing_unit: int = 16,
              repeat: int = 1, velocity: int | None = None, play_chords: bool = True, new_track: str | None = None, instrument: str | None = None,
              verify: bool = True, dry_run: bool = False, file: str | None = None,
              controllers: list[dict[str, Any]] | None = None, sustain: Any = None, midi_file: str | None = None,
              midi_track: Any = None, midi_bars: Any = None, bass_follow: str | None = None,
              counter_to: str | None = None, counter_above: bool = False) -> dict[str, Any]:
        if bar < 1:
            raise self.Error("bar starts at 1")
        follow_info = None
        if bass_follow:
            if not chords:
                raise self.Error("bass_follow plays the chords' roots on the kick: give chords")
            if bass:
                raise self.Error("bass_follow writes the bass itself: leave bass out")
            got_bass, follow_info = self._kick_bass(bass_follow, bar, chords, repeat, bass_octave, velocity)
            notes = list(notes or []) + got_bass
            play_chords = False
            repeat = 1
        counter_info = None
        if counter_to:
            if not chords:
                raise self.Error("counter_to writes a line against the melody over chords: give chords")
            if bass_follow:
                raise self.Error("counter_to and bass_follow are two parts: write them one after the other")
            got_line, counter_info = self._counter(counter_to, bar, chords, repeat, counter_above, velocity)
            notes = list(notes or []) + got_line
            play_chords = False
            repeat = 1
        taken, file_events, length_q = None, [], None
        if midi_file:
            from cubase_ai_bridge.midifile import MidiFileError, load

            try:
                got = load(midi_file, midi_track, midi_bars)
            except MidiFileError as e:
                raise self.Error(str(e), e.details) from None
            if not got["notes"]:
                raise self.Error("that part of the file has controller events but no notes", got["taken"])
            notes = list(notes or []) + got["notes"]
            taken, file_events, length_q = got["taken"], got["events"], got["length_q"]
        elif midi_track is not None or midi_bars is not None:
            raise self.Error("midi_track and midi_bars go with midi_file")
        kw = dict(chords=chords, bass=bass, drums=drums, notes=notes, style=style, rate=rate, voicing=voicing,
                  octave=octave, bass_octave=bass_octave, steps=steps, swing=swing, swing_unit=swing_unit, repeat=repeat,
                  velocity=velocity, play_chords=play_chords, length_q=length_q)
        if dry_run:
            try:
                plan = build(bar_q=4.0, **kw)
            except ComposeError as e:
                raise self.Error(str(e)) from None
            tempo = TempoMap([(0, 120)])
            out = self._report(plan, tempo, bar, track, file, dry_run=True)
            if taken:
                out["from_midi_file"] = taken
            return out
        if new_track is not None and new_track not in ("instrument", "midi"):
            raise self.Error("new_track is 'instrument' or 'midi'")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("writing MIDI needs Cubase 15.0.20+ (the mixer tree finds the imported track)")
        t0 = time.monotonic()
        cursor = ops.transport().get("position")
        steps_done: list[str] = []
        mixer = self._mixer(ops)
        target = self._find(mixer, track)
        if target is None:
            if new_track is None:
                raise self.Error(f"no track {track!r} (pass new_track='instrument' or 'midi' to create it)",
                                 [c["name"] for c in mixer if c["type"] in NOTE_TYPES])
            self.pm.add_track(new_track, track)
            steps_done.append(f"added {new_track} track {track!r}")
            if instrument:
                loaded = ops.load_plugin(track, instrument, "instrument")
                steps_done.append(f"loaded {loaded.get('plugin', instrument)!r}")
            mixer = self._mixer(ops)
            target = self._find(mixer, track)
            if target is None:
                raise self.Error(f"the new track {track!r} is not in the mixer tree")
        elif instrument:
            raise self.Error("instrument is only for a new track (load_plugin changes an existing one)")
        if target["type"] not in NOTE_TYPES:
            raise self.Error(f"{target['name']!r} is a {target['type']} track: notes go on instrument or MIDI tracks")
        tempo, tempo_source = self.arr.tempo_map(ops)
        start = tempo.bar_start(bar)
        bar_entry = tempo._bar_entry(start)
        bar_q = bar_entry[2] * 4 / bar_entry[3]
        try:
            plan = build(bar_q=bar_q, **kw)
        except ComposeError as e:
            raise self.Error(str(e)) from None
        rows = [(start + round(q * PPQ), start + round((q + l) * PPQ), k, v, 0) for q, l, k, v in plan["notes"]]
        events, lanes = self._controller_events(controllers, sustain, chords, repeat, plan, tempo, start, bar_q)
        if file_events:  # the file's controllers, repeated with its notes
            block = plan["length_q"] / max(1, repeat)
            events = sorted(events + [(start + round((q + r * block) * PPQ), m) for r in range(max(1, repeat))
                                      for q, m in file_events], key=lambda e: e[0])
        data = midi_file_tracks([{"name": "ai_write", "notes": rows, "events": events}], tempo.bpm,
                                (bar_entry[2], bar_entry[3]))
        self.place(ops, target, data, 1, steps_done)
        if cursor:
            ops.set_transport(position=cursor)
        result = self._report(plan, tempo, bar, target["name"], file)
        if follow_info:
            result["bass_follow"] = follow_info
        if counter_info:
            result["counter_melody"] = counter_info
        result["steps"] = steps_done
        result["tempo_map"] = tempo_source
        if lanes:
            result["controllers"] = lanes
        if taken:
            result["from_midi_file"] = taken
        if verify:
            result["verified"] = self._verify(plan, tempo, start, target["name"], bar, result)
            if events:
                from cubase_ai_bridge.controllers import missing_events

                got = self.arr.track_content(ops, target["name"], with_parts=False)["events"]
                lost = missing_events(events, got)
                result["controllers_read_back"] = {"events_written": len(events), "missing": len(lost),
                                                   "first_missing": [[tempo.position(t), str(m)] for t, m in lost[:10]]}
                result["verified"] = result["verified"] and not lost
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result.get("verified", True) is not False
        return result

    def _counter(self, source: str, bar: int, chords: Any, repeat: int, above: bool,
                 velocity: int | None) -> tuple[list[list[Any]], dict[str, Any]]:
        """A counter-melody to the notes of `source` (a MIDI / instrument track) from `bar` over the progression."""
        from cubase_ai_bridge.counter import CounterError, counter_line

        self.pm.guard_single_project()
        ops = self.pm._ops()
        tempo, _ = self.arr.tempo_map(ops)
        start = tempo.bar_start(bar)
        entry = tempo._bar_entry(start)
        bar_q = entry[2] * 4 / entry[3]
        try:
            total_q = sum(c["length"] for c in parse_progression(chords, bar_q)) * max(1, int(repeat))
        except ComposeError as e:
            raise self.Error(str(e)) from None
        end = start + round(total_q * PPQ)
        ch = self._find(self._mixer(ops), source)
        if ch is None:
            raise self.Error(f"counter_to: no track {source!r}")
        if ch["type"] == "audio":
            raise self.Error(f"counter_to: {ch['name']!r} is audio - turn the melody into MIDI first "
                             "(cubase_audio_to_midi), then write against that")
        content = self.arr.track_content(ops, ch["name"], with_parts=False)
        melody = [((n["start"] - start) / PPQ, (n["end"] - n["start"]) / PPQ, n["key"], n.get("vel", 96))
                  for n in content["notes"] if start <= n["start"] < end]
        try:
            line, info = counter_line(melody, chords, total_q, bar_q, above, velocity)
        except CounterError as e:
            raise self.Error(str(e)) from None
        return line, {"against": ch["name"], "melody_notes": len(melody), **info}

    def _kick_bass(self, source: str, bar: int, chords: Any, repeat: int, bass_octave: int,
                   velocity: int | None) -> tuple[list[list[Any]], dict[str, Any]]:
        """The kick hits of `source` from `bar` over the progression (x repeat): a MIDI / instrument track's kick
        notes (C1 / B0; all notes when it has none), an audio track's low-band onsets."""
        self.pm.guard_single_project()
        ops = self.pm._ops()
        tempo, _ = self.arr.tempo_map(ops)
        start = tempo.bar_start(bar)
        entry = tempo._bar_entry(start)
        bar_q = entry[2] * 4 / entry[3]
        try:
            total_q = sum(c["length"] for c in parse_progression(chords, bar_q)) * max(1, int(repeat))
        except ComposeError as e:
            raise self.Error(str(e)) from None
        end = start + round(total_q * PPQ)
        ch = self._find(self._mixer(ops), source)
        if ch is None:
            raise self.Error(f"bass_follow: no track {source!r}")
        if ch["type"] == "audio":
            from cubase_ai_bridge.audiomidi import AudioMidiOps

            ticks = AudioMidiOps(self.pm).hits(ops, ch["name"], start, end, "low")
            how = "low-band onsets of its audio"
        else:
            content = self.arr.track_content(ops, ch["name"], with_parts=False)
            inside = [n for n in content["notes"] if start <= n["start"] < end]
            kicks = [n["start"] for n in inside if n["key"] in KICK_KEYS]
            ticks = kicks or [n["start"] for n in inside]
            how = "its kick notes (C1 / B0)" if kicks else "all its notes (no C1 / B0 there)"
        if not ticks:
            raise self.Error(f"bass_follow: {ch['name']!r} has no hits in bars {bar}..")
        try:
            line = kick_bass(chords, [(t - start) / PPQ for t in ticks], total_q, bar_q, bass_octave, velocity)
        except ComposeError as e:
            raise self.Error(str(e)) from None
        return line, {"from": ch["name"], "hits": len(line), "how": how}

    def _controller_events(self, controllers: Any, sustain: Any, chords: Any, repeat: int, plan: dict[str, Any],
                           tempo: TempoMap, start: int, bar_q: float) -> tuple[list[tuple[int, Any]], list[dict[str, Any]]]:
        if not controllers and not sustain:
            return [], []
        from cubase_ai_bridge.controllers import build_events

        end = start + round(plan["length_q"] * PPQ)
        chord_starts: list[int] = []
        if chords:
            prog = parse_progression(chords, bar_q)
            block = plan["length_q"] / max(1, repeat)
            chord_starts = [start + round((c["start"] + r * block) * PPQ) for r in range(max(1, repeat)) for c in prog]
        try:
            return build_events(controllers, sustain, tempo, start, end, chord_starts)
        except ComposeError as e:
            raise self.Error(str(e)) from None

    def _report(self, plan: dict[str, Any], tempo: TempoMap, bar: int, track: str, file: str | None,
                dry_run: bool = False) -> dict[str, Any]:
        start = tempo.bar_start(bar)
        end_tick = start + round(plan["length_q"] * PPQ)
        rows = [[tempo.position(start + s * PPQ), k, note_name(k), round(l, 3), v] for s, l, k, v in plan["notes"]]
        out: dict[str, Any] = {"ok": True, "track": track, "start": tempo.position(start), "end": tempo.position(end_tick),
                               "notes_written": len(rows), "parts": plan["parts"]}
        if len(rows) <= 200:
            out["notes"] = rows
            out["note_columns"] = ["position", "key", "name", "length_quarters", "velocity"]
        if dry_run:
            out["dry_run"] = "nothing was written to Cubase; positions assume 4/4 from bar 1"
        if file:
            p = Path(file).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(midi_file(plan["notes"], start, Path(file).stem, tempo.bpm))
            out["file"] = str(p)
        return out

    def _verify(self, plan: dict[str, Any], tempo: TempoMap, start: int, track: str, bar: int,
                result: dict[str, Any]) -> bool:
        last = tempo.position(start + round(plan["length_q"] * PPQ) - 1)
        to_bar = int(last.split(".")[0])
        got = self.arr.read(tracks=[track], from_bar=bar, to_bar=to_bar, notes="all", max_notes=10**6, markers=False)
        found = {(row[0], row[1]) for t in got["tracks"] if t["name"] == track for row in t.get("notes", [])}
        wanted = [(tempo.position(start + round(s * PPQ)), k) for s, _, k, _ in plan["notes"]]
        missing = [w for w in wanted if w not in found]
        result["read_back"] = {"notes_in_range": len(found), "missing": [list(m) for m in missing[:20]]}
        return not missing
