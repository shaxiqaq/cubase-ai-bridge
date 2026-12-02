"""
A key change (cubase_modulate): the song from from_bar (to to_bar, or its end) moved by `semitones` - the last
chorus a step up:

- every MIDI / instrument track's notes there transposed (cubase_edit_midi), drum tracks (by name, or all notes on
  channel 10) left alone;
- every audio event there pitch-shifted with its formants kept (a voice keeps its colour), drum tracks by name left
  alone; an event that starts earlier and runs into from_bar (or past to_bar) is split there first;
- the chord track's chords there renamed (Am -> Bm) and written back when they start at from_bar.

dry_run=true lists what would move. Every piece reports its own check; a track that fails does not stop the rest.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

SHARP = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLAT = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")
_ROOT = re.compile(r"^([A-G])([#b]?)(.*)$")
_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


class ModulateError(ValueError):
    pass


def transpose_symbol(symbol: str, semitones: int, flats: bool | None = None) -> str:
    """'Am7' up 2 -> 'Bm7'; 'F#m/C#' up 1 -> 'Gm/D'. Sharps or flats as the symbol had them (flats: as asked)."""
    head, slash, bass = str(symbol).partition("/")

    def move(text: str) -> str:
        m = _ROOT.match(text.strip())
        if not m:
            raise ModulateError(f"not a chord symbol: {symbol!r}")
        letter, acc, rest = m.groups()
        pc = (_PC[letter] + (1 if acc == "#" else -1 if acc == "b" else 0) + semitones) % 12
        use_flats = flats if flats is not None else acc == "b"
        return (FLAT if use_flats else SHARP)[pc] + rest

    return move(head) + (slash + move(bass) if slash else "")


def plan_tracks(tracks: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Which tracks move: {'midi': [...], 'audio': [...], 'left_alone': [...]} from rows {name, type, notes?}."""
    from cubase_ai_bridge.harmony import DRUM_WORDS, is_drum_track

    out: dict[str, list[str]] = {"midi": [], "audio": [], "left_alone": []}
    for t in tracks:
        kind = t.get("type")
        if kind in ("midi", "instrument"):
            if is_drum_track(t["name"], t.get("notes") or []):
                out["left_alone"].append(f"{t['name']} (drums)")
            else:
                out["midi"].append(t["name"])
        elif kind == "audio":
            if DRUM_WORDS.search(t["name"] or ""):
                out["left_alone"].append(f"{t['name']} (drums)")
            else:
                out["audio"].append(t["name"])
    return out


class ModulateOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps

        self.pm = pm
        self.arr = ArrangementOps(pm)
        self.Error = self.arr.Error

    def run(self, from_bar: int, semitones: int, to_bar: int | None = None, tracks: list[str] | None = None,
            audio: bool = True, chord_track: bool = True, dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.audioedit import AudioEditOps
        from cubase_ai_bridge.midiedit import MidiEditOps

        if not -12 <= int(semitones) <= 12 or int(semitones) == 0:
            raise self.Error("semitones is -12..12 (not 0)")
        if from_bar < 1 or (to_bar is not None and to_bar < from_bar):
            raise self.Error("from_bar >= 1, to_bar >= from_bar")
        semitones = int(semitones)
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        read = self.arr.read(notes="none", markers=False)
        exp = self.arr._exports(ops)  # the notes as exported (with their MIDI channel: drums on 10)
        tempo = exp["tempo"]
        midi_notes = {t["name"]: t["notes"] for t in ((exp.get("midi") or {}).get("tracks") or [])}
        start = tempo.bar_start(from_bar)
        end = tempo.bar_start(to_bar + 1) if to_bar else None
        rows = [{**t, "notes": midi_notes.get(t["name"], [])} for t in read.get("tracks", [])
                if not tracks or t["name"] in tracks]
        plan = plan_tracks(rows)

        def inside(t: dict[str, Any]) -> list[dict[str, Any]]:
            out = []
            for c in t.get("clips") or []:
                a = tempo.parse_position(c["start"]) if isinstance(c["start"], str) else c["start"]
                b = tempo.parse_position(c["end"]) if isinstance(c.get("end"), str) else c.get("end") or a
                if b > start and (end is None or a < end):
                    out.append({"start": a, "end": b, "at": c["start"]})
            return out

        audio_events = {n: inside(next(t for t in rows if t["name"] == n)) for n in plan["audio"]} if audio else {}
        audio_events = {n: ev for n, ev in audio_events.items() if ev}
        result: dict[str, Any] = {"from": tempo.position(start), "to": tempo.position(end) if end else "the end",
                                  "semitones": semitones, "midi": {}, "audio": {}, "left_alone": plan["left_alone"]}
        if dry_run:
            result["midi"] = {n: "would be transposed" for n in plan["midi"]}
            result["audio"] = {n: f"{len(ev)} event(s) would be pitch-shifted" for n, ev in audio_events.items()}
            return {**result, "ok": True, "dry_run": "nothing was changed", "took_s": round(time.monotonic() - t0, 1)}
        ok = True
        midi = MidiEditOps(self.pm)
        for n in plan["midi"]:
            try:
                r = midi.edit(n, from_bar, to_bar, transpose=semitones)
                result["midi"][n] = {"ok": r.get("ok", True), "verified": r.get("verified"), "notes": r.get("changed"),
                                     **({"read_back": r.get("read_back")} if r.get("verified") is False else {})}
                ok &= r.get("verified") is not False
            except Exception as e:  # noqa: BLE001 - one track's failure is reported, the others still move
                result["midi"][n] = {"ok": False, "error": str(e)}
                ok = False
        edits = AudioEditOps(self.pm)
        bar_pos = tempo.position(start)
        end_pos = tempo.position(end) if end else None
        for n, events in audio_events.items():
            done = []
            for ev in events:
                try:
                    at = ev["at"]
                    if ev["start"] < start:
                        edits.edit(n, at, "split", positions=[bar_pos])
                        at = bar_pos
                    if end is not None and ev["end"] > end:
                        edits.edit(n, at, "split", positions=[end_pos])
                    r = edits.edit(n, at, "process", operations=[{"pitch": {"semitones": semitones, "formant": True}}],
                                   replace=True)
                    done.append({"at": at, "ok": r.get("ok", True), "verified": r.get("verified")})
                    ok &= r.get("verified") is not False
                except Exception as e:  # noqa: BLE001
                    done.append({"at": ev["at"], "ok": False, "error": str(e)})
                    ok = False
            result["audio"][n] = done
        if chord_track:
            result["chord_track"] = self._chords(from_bar, to_bar, semitones)
            ok &= result["chord_track"].get("verified") is not False
        return {**result, "ok": True, "verified": bool(ok), "took_s": round(time.monotonic() - t0, 1)}

    def _chords(self, from_bar: int, to_bar: int | None, semitones: int) -> dict[str, Any]:
        from cubase_ai_bridge.chords import ChordTrackOps

        ct = ChordTrackOps(self.pm)
        try:
            got = ct.read(from_bar, to_bar)
        except Exception as e:  # noqa: BLE001 - no chord track is no failure of the key change
            return {"note": f"chord track not read: {e}"}
        rows = got.get("chords") or []
        if not rows:
            return {"note": "no chords there"}
        first = rows[0]["position"].split(".")
        if int(first[0]) != from_bar or any(int(x) != 1 for x in first[1:3]):
            return {"note": f"the chords there start at {rows[0]['position']}, not on bar {from_bar}: left as they are"}
        try:
            moved = [{"chord": transpose_symbol(r["chord"], semitones), "beats": r["beats"]} for r in rows if r["chord"] != "?"]
        except ModulateError as e:
            return {"note": str(e)}
        w = ct.write(moved, from_bar)
        return {"chords": [m["chord"] for m in moved][:32], "verified": w.get("verified")}
