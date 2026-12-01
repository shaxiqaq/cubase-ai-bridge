"""
The chord track (Windows, Cubase 15): write chord symbols onto it, read them back.

Cubase has no chord API, but two of its commands bridge chords and notes (checked in Cubase 15):
- Chords/Make Chords turns the selected MIDI part's notes into chord events (the chord track is created if there is
  none; chord events already in that range are replaced). It asks in the custom-drawn 'Create Chord Events' window,
  whose Enter keeps its options. Cubase names the chord from the notes: a slash bass is not kept (D7/F# -> D7).
- Chords/Chords to MIDI writes the chord events as notes (bass + voicing) onto the selected MIDI track; on an empty
  track it asks nothing. Every note comes twice in the MIDI export: duplicates are dropped.
Both run on a temporary MIDI track that is emptied and removed afterwards.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import PPQ, read_midi_file
from cubase_ai_bridge.compose import CHORD_QUALITIES, ComposeError, midi_file_tracks, parse_progression, voice

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
MAKE_CHORDS_WINDOW = ("创建和弦事件", "Create Chord Events", "Make Chords")
# preferred spelling of each interval set, most common first
QUALITY_ORDER = ("", "m", "7", "maj7", "m7", "sus4", "sus2", "dim", "aug", "6", "m6", "m7b5", "dim7", "mmaj7",
                 "7sus4", "add9", "madd9", "9", "maj9", "m9", "69", "m69", "aug7", "7b9", "7#9", "7#11", "m7b9",
                 "9sus4", "7sus2", "maj7#11", "11", "m11", "13", "maj13", "m13", "5")
TEMPLATES = [(q, frozenset(i % 12 for i in CHORD_QUALITIES[q])) for q in QUALITY_ORDER]


def chord_name(keys: list[int]) -> str | None:
    """Chord symbol of some MIDI keys: the lowest is the bass; a chord whose root is not the bass is written
    'X/bass'. Exact interval sets first, then the same without the fifth (voicings often leave it out)."""
    if not keys:
        return None
    pcs = frozenset(k % 12 for k in keys)
    bass = min(keys) % 12
    roots = [bass] + sorted(pcs - {bass})
    for loose in (False, True):
        for root in roots:
            rel = frozenset((p - root) % 12 for p in pcs)
            for q, tpl in TEMPLATES:
                if rel == tpl or (loose and 7 in tpl and len(tpl) >= 4 and rel == tpl - {7}):
                    name = NAMES[root] + q
                    return name if root == bass else f"{name}/{NAMES[bass]}"
    return None


def same_chord(a: str, b: str) -> bool:
    """Same root and quality (spelling and slash bass aside)."""
    from cubase_ai_bridge.compose import parse_chord

    try:
        x, y = parse_chord(a), parse_chord(b)
    except ComposeError:
        return a == b
    return x["root"] == y["root"] and {i % 12 for i in x["intervals"]} == {i % 12 for i in y["intervals"]}


def chords_from_notes(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chord events (start, end, keys) from notes grouped by start tick; duplicates dropped."""
    groups: dict[int, dict[int, int]] = {}
    for n in notes:
        g = groups.setdefault(round(n["start"]), {})
        g[n["key"]] = max(g.get(n["key"], 0), round(n["end"]))
    out = []
    for start in sorted(groups):
        keys = sorted(groups[start])
        out.append({"start": start, "end": max(groups[start].values()), "keys": keys, "name": chord_name(keys)})
    return out


class ChordTrackOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.compose import ComposeOps
        from cubase_ai_bridge.media import MediaOps

        self.pm = pm
        self.desk = pm.desk
        self.compose = ComposeOps(pm)
        self.media = MediaOps(pm)
        self.arr = self.compose.arr
        self.Error = self.compose.Error

    # ------------------------------------------------------------ helpers --

    def _tag(self) -> str:
        return f"ai_chords_{int(time.time() * 1000) % 10**8}"

    def _clear_and_remove(self, ops: Any, temp: dict[str, Any]) -> None:
        mixer = self.compose._mixer(ops)
        if all(m["id"] != temp["id"] for m in mixer):
            return
        ops.run_command("Edit/Select None")
        self.compose._select(ops, temp, mixer)
        ops.run_command("Edit/Select All on Tracks")
        time.sleep(0.2)
        ops.run_command("Edit/Delete", confirm=True)
        time.sleep(0.3)
        self.compose._remove_empty(ops, temp, self.compose._mixer(ops))

    def _chord_notes(self, ops: Any) -> list[dict[str, Any]]:
        """Chords/Chords to MIDI onto a temporary MIDI track: its notes (MIDI export), the track removed."""
        name = self._tag()
        self.pm.add_track("midi", name)
        mixer = self.compose._mixer(ops)
        temp = self.compose._find(mixer, name)
        if temp is None:
            raise self.Error("the temporary MIDI track for the chords did not appear")
        try:
            ops.run_command("Edit/Select None")
            self.compose._select(ops, temp, mixer)
            known = {d.hwnd for d in self.desk.dialogs()}
            ops.run_command("Chords/Chords to MIDI")
            time.sleep(0.8)
            d = next((d for d in self.desk.dialogs() if d.hwnd not in known), None)
            if d is not None:  # 'overwrite?' would mean the temp track is not empty: never answer it
                cancel = self.desk.find_button(d, "取消", "Cancel")
                if cancel:
                    self.desk.post_click(cancel)
                raise self.Error("Chords to MIDI asked something unexpected (cancelled)", d.describe())
            mid = self.arr._temp(".mid")
            try:
                answered = self.arr._save_as(ops, "File/Export MIDI File", mid, "exporting the chord notes",
                                             self.arr._valid_midi, message_ok=True)
                data = read_midi_file(mid.read_bytes()) if answered is not None else {"tracks": []}
            finally:
                try:
                    mid.unlink()
                except OSError:
                    pass
            track = next((t for t in data["tracks"] if t["name"] == name), None)
            return track["notes"] if track else []
        finally:
            self._clear_and_remove(ops, temp)

    # -------------------------------------------------------------- read --

    def read(self, from_bar: int | None = None, to_bar: int | None = None) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("the chord track needs Cubase 15.0.20+ (the mixer tree finds the temporary track)")
        t0 = time.monotonic()
        cursor = ops.transport().get("position")
        tempo, _ = self.arr.tempo_map(ops)
        chords = chords_from_notes(self._chord_notes(ops))
        if cursor:
            ops.set_transport(position=cursor)
        lo = tempo.bar_start(from_bar) if from_bar else None
        hi = tempo.bar_start(to_bar + 1) if to_bar else None
        rows = [{"position": tempo.position(c["start"]), "chord": c["name"] or "?", "beats": round((c["end"] - c["start"]) / PPQ, 3),
                 "notes": c["keys"]} for c in chords
                if (lo is None or c["end"] > lo) and (hi is None or c["start"] < hi)]
        out: dict[str, Any] = {"ok": True, "chords": rows, "took_s": round(time.monotonic() - t0, 1)}
        if not chords:
            out["note"] = "no chord events (or no chord track)"
        return out

    # ------------------------------------------------------------- write --

    def write(self, chords: Any, bar: int = 1, verify: bool = True, dry_run: bool = False) -> dict[str, Any]:
        if bar < 1:
            raise self.Error("bar starts at 1")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("the chord track needs Cubase 15.0.20+ (the mixer tree finds the temporary track)")
        t0 = time.monotonic()
        tempo, _ = self.arr.tempo_map(ops)
        start = tempo.bar_start(bar)
        entry = tempo._bar_entry(start)
        try:
            prog = parse_progression(chords, entry[2] * 4 / entry[3])
        except ComposeError as e:
            raise self.Error(str(e)) from None
        keys = voice(prog, 3, "root")
        rows, plan = [], []
        for ch, ks in zip(prog, keys):
            s = start + round(ch["start"] * PPQ)
            e = start + round((ch["start"] + ch["length"]) * PPQ)
            rows += [(s, e, k, 90, 0) for k in ks]
            plan.append({"position": tempo.position(s), "chord": ch["name"], "beats": ch["length"]})
        end = start + round((prog[-1]["start"] + prog[-1]["length"]) * PPQ)
        result: dict[str, Any] = {"chords": plan, "range": [tempo.position(start), tempo.position(end)]}
        if dry_run:
            return {**result, "dry_run": "nothing was written"}
        cursor = ops.transport().get("position")
        name = self._tag()
        folder = Path(tempfile.gettempdir()) / "cubase_ai_bridge"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.mid"
        path.write_bytes(midi_file_tracks([{"name": name, "notes": rows}], tempo.bpm, (entry[2], entry[3])))
        known = {m["id"] for m in self.compose._mixer(ops)}
        try:
            self.media.import_midi(str(path), name=name)
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        mixer = self.compose._mixer(ops)
        new = [m for m in mixer if m["id"] not in known]
        if len(new) != 1:
            raise self.Error(f"the MIDI import made {len(new)} new track(s), expected 1", [m["name"] for m in new])
        temp = new[0]
        try:
            ops.run_command("Edit/Select None")
            self.compose._select(ops, temp, mixer)
            ops.run_command("Edit/Select All on Tracks")
            time.sleep(0.2)
            known_d = {d.hwnd for d in self.desk.dialogs()}
            ops.run_command("Chords/Make Chords")
            win = self.desk.wait_for(lambda: next((d for d in self.desk.dialogs() if d.hwnd not in known_d), None), 4.0)
            if win is None:
                raise self.Error("Make Chords did not open its window (was the part selected?)")
            if win.title not in MAKE_CHORDS_WINDOW or win.buttons:
                raise self.pm._pending(win, "making chord events")
            time.sleep(0.3)
            self.desk.press(win.hwnd, 0x0D)  # Enter keeps the window's options
            if not self.desk.wait_for(lambda: all(d.hwnd != win.hwnd for d in self.desk.dialogs()), 3.0):
                raise self.Error("the Create Chord Events window did not close")
        finally:
            self._clear_and_remove(ops, temp)
        if cursor:
            ops.set_transport(position=cursor)
        if verify:
            got = [c for c in chords_from_notes(self._chord_notes(ops)) if start <= c["start"] < end]
            by_pos = {c["start"]: c for c in got}
            missing, differs, bass_lost = [], [], []
            for ch in prog:
                s = start + round(ch["start"] * PPQ)
                c = by_pos.get(s)
                if c is None:
                    missing.append(tempo.position(s))
                elif not same_chord(ch["name"], c["name"] or ""):
                    differs.append(f"{tempo.position(s)}: {ch['name']} came back as {c['name']}")
                elif "/" in ch["name"] and "/" not in (c["name"] or ""):
                    bass_lost.append(ch["name"])
            result["read_back"] = [{"position": tempo.position(c["start"]), "chord": c["name"]} for c in got]
            result["verified"] = not missing and not differs
            if missing:
                result["missing"] = missing
            if differs:
                result["differences"] = differs
            if bass_lost:
                result["note"] = (f"Cubase's Make Chords keeps no slash bass: {', '.join(bass_lost)} came back as the "
                                  "plain chord (set the bass in Cubase's chord editor if it matters)")
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result.get("verified", True) is not False
        return result
