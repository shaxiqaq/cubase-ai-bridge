"""
Song structure: insert or delete bars, copy or move a bar range, add (named) markers (Windows, Cubase 15).

Every command was tried in Cubase 15 first; what they do:
- Edit/Insert Silence (locators = the new bars): everything from the left locator on moves right, on every track;
  parts and audio events across it are split there (notes are not), markers move too.
- Edit/Delete Time (locators = the bars): the bars go and the rest moves left, on every track, markers too; a note
  that starts before the range and reaches into it stays.
- Edit/Split Loop cuts every track's parts and events at both locators - and splits the notes that cross them.
  Edit/Select in Loop then selects the events inside; without the split it takes every event that overlaps the
  locators, whole (also what lies before them). Edit/Copy with the cursor at the range start, then the cursor at the
  destination and Edit/Paste Relative to Cursor puts the copies at exactly that offset, on their own tracks.
- Marker/Add and Edit Position (Cycle) Marker opens the Markers window with the new marker's name in a real Edit:
  WM_SETTEXT + Enter names it (it lands in the project file); names are still not readable back.

So copy / move on all tracks first split at the range edges (exact bars). Notes crossing an edge would be cut in
two, so such an edit stops and lists them unless allow_split=true. With tracks=[...] (instrument / MIDI tracks only)
a copy works note by note instead: nothing is split or shifted, the copies are added at the destination.

Each edit is checked: the arrangement is read before and after, and every note, audio event and marker must be
where the edit puts it (a mismatch is reported with Edit/Undo as the way back).
"""

from __future__ import annotations

import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import PPQ, TempoMap, note_name

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

ACTIONS = ("insert_bars", "delete_bars", "copy_bars", "move_bars", "add_marker")
MARKER_WINDOW = ("标记 - ", "Markers - ")


# ------------------------------------------------------------ expectations --

def _state(read: dict[str, Any], tempo: TempoMap) -> dict[str, Any]:
    """Comparable contents of a cubase_read_arrangement result: per track note (start, end, key) and audio-event
    (start, end, file) in ticks; marker positions."""
    tracks = {}
    for t in read["tracks"]:
        notes = [(tempo.parse_position(n[0]), tempo.parse_position(n[0]) + round(n[3] * PPQ), n[1]) for n in t.get("notes", [])]
        clips = [] if t["type"] != "audio" else [
            (tempo.parse_position(c["start"]), tempo.parse_position(c["end"]), c.get("file") or c.get("name", ""))
            for c in (t.get("clips") or []) if c.get("end")]
        tracks[t["name"]] = {"notes": notes, "clips": clips}
    markers = [tempo.parse_position(m["position"]) for m in read.get("markers", []) if m.get("position")]
    cycles = [(tempo.parse_position(c["start"]), tempo.parse_position(c["end"])) for c in read.get("cycle_markers", [])]
    return {"tracks": tracks, "markers": markers, "cycles": cycles}


def expect_insert(state: dict[str, Any], at: int, d: int) -> dict[str, Any]:
    def mv(t: int) -> int:
        return t + d if t >= at else t

    out = {"tracks": {}, "markers": [mv(m) for m in state["markers"]], "cycles": [(mv(a), mv(b)) for a, b in state["cycles"]]}
    for name, t in state["tracks"].items():
        clips = []
        for s, e, f in t["clips"]:
            if s < at < e:  # split at the insert point; the right part moves
                clips += [(s, at, f), (at + d, e + d, f)]
            else:
                clips.append((mv(s), mv(e) if s >= at else e, f))
        out["tracks"][name] = {"notes": [(mv(s), e + d if s >= at else e, k) for s, e, k in t["notes"]], "clips": clips}
    return out


def expect_delete(state: dict[str, Any], a: int, b: int) -> dict[str, Any]:
    d = b - a

    def mv(t: int) -> int | None:
        return t if t < a else (None if t < b else t - d)

    out = {"tracks": {}, "markers": [mv(m) for m in state["markers"] if mv(m) is not None],
           "cycles": [(mv(x), mv(y)) for x, y in state["cycles"] if mv(x) is not None and mv(y) is not None]}
    for name, t in state["tracks"].items():
        notes = [(mv(s), e if s < a else e - d, k) for s, e, k in t["notes"] if mv(s) is not None]
        clips = []
        for s, e, f in t["clips"]:
            if s < a:
                clips.append((s, min(e, a), f))
                if e > b:
                    clips.append((a, e - d, f))
            elif s >= b:
                clips.append((s - d, e - d, f))
            elif e > b:
                clips.append((a, e - d, f))
        out["tracks"][name] = {"notes": notes, "clips": clips}
    return out


def crossing_notes(state: dict[str, Any], edges: list[int]) -> list[tuple[str, int, int, int]]:
    return [(name, s, e, k) for name, t in state["tracks"].items() for s, e, k in t["notes"] if any(s < x < e for x in edges)]


def expect_copy(state: dict[str, Any], a: int, b: int, dest: int) -> dict[str, Any]:
    """Split at a and b (notes and audio events across them are cut), copies of what lies in [a, b) at dest."""
    out = {"tracks": {}, "markers": list(state["markers"]), "cycles": list(state["cycles"])}
    for name, t in state["tracks"].items():
        def cut(items: list[tuple[int, int, Any]]) -> list[tuple[int, int, Any]]:
            res = []
            for s, e, x in items:
                points = [s] + [p for p in (a, b) if s < p < e] + [e]
                res += [(p, q, x) for p, q in zip(points, points[1:])]
            return res

        notes, clips = cut(t["notes"]), cut(t["clips"])
        notes += [(dest + s - a, dest + e - a, k) for s, e, k in notes if a <= s < b]
        clips += [(dest + s - a, dest + e - a, f) for s, e, f in clips if a <= s < b]
        out["tracks"][name] = {"notes": notes, "clips": clips}
    return out


def compare(want: dict[str, Any], got: dict[str, Any], tempo: TempoMap) -> list[str]:
    """Differences in note starts / keys, audio event starts and markers (lengths are left out: Cubase trims notes
    and events at part edges in ways the read-back cannot always tell apart)."""
    issues = []
    for name in sorted(set(want["tracks"]) | set(got["tracks"])):
        w, g = want["tracks"].get(name, {"notes": [], "clips": []}), got["tracks"].get(name, {"notes": [], "clips": []})
        for kind, label in (("notes", "note"), ("clips", "audio event")):
            wc = Counter((s, x) for s, _, x in w[kind])
            gc = Counter((s, x) for s, _, x in g[kind])
            for (s, x), n in (wc - gc).items():
                issues.append(f"{name}: missing {label} {note_name(x) if kind == 'notes' else x} at {tempo.position(s)}" + (f" (x{n})" if n > 1 else ""))
            for (s, x), n in (gc - wc).items():
                issues.append(f"{name}: unexpected {label} {note_name(x) if kind == 'notes' else x} at {tempo.position(s)}" + (f" (x{n})" if n > 1 else ""))
    if sorted(want["markers"]) != sorted(got["markers"]):
        issues.append(f"markers {[tempo.position(m) for m in sorted(got['markers'])]}, expected "
                      f"{[tempo.position(m) for m in sorted(want['markers'])]}")
    if sorted(want["cycles"]) != sorted(got["cycles"]):
        issues.append("cycle markers moved differently than expected")
    return issues


# ------------------------------------------------------------ Cubase side --

class StructureOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.compose import ComposeOps

        self.pm = pm
        self.desk = pm.desk
        self.compose = ComposeOps(pm)
        self.arr = self.compose.arr
        self.Error = self.compose.Error

    def _read(self) -> dict[str, Any]:
        return self.arr.read(notes="all", max_notes=10**6, markers=True)

    def _locators(self, ops: Any, tempo: TempoMap, a: int, b: int) -> None:
        ops.set_transport(cycle_left=tempo.position(a), cycle_right=tempo.position(b))

    def _marker_window(self) -> int | None:
        return next((h for h, t, _ in self.desk.top_windows() if t.startswith(MARKER_WINDOW)), None)

    def _name_marker(self, ops: Any, command: str, name: str) -> None:
        was_open = self._marker_window() is not None
        ops.run_command(command)
        win = self.desk.wait_for(self._marker_window, 4.0)
        if win is None:
            raise self.Error("the Markers window did not open to name the marker")
        edit = self.desk.wait_for(lambda: self.desk.child_edit(win), 2.0)
        if edit is None:
            raise self.Error("the Markers window shows no name box for the new marker (it was added without a name)")
        self.desk.set_text(edit, name)
        self.desk.press(edit, 0x0D)
        self.desk.wait_for(lambda: self.desk.child_edit(win) is None, 2.0)
        if not was_open:
            self.desk.close_window(win)
            self.desk.wait_for(lambda: self._marker_window() is None, 2.0)

    def edit(self, action: str, bar: int | None = None, bars: int | None = None, from_bar: int | None = None,
             to_bar: int | None = None, to: int | None = None, insert: bool = True, allow_split: bool = False,
             name: str | None = None, tracks: list[str] | None = None, dry_run: bool = False,
             verify: bool = True) -> dict[str, Any]:
        if action not in ACTIONS:
            raise self.Error(f"action is one of {', '.join(ACTIONS)}")
        if isinstance(tracks, str):
            tracks = [tracks]
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        tr0 = ops.transport()
        before_read = self._read()
        tempo = self.arr.last_tempo
        before = _state(before_read, tempo)
        result: dict[str, Any] = {"action": action}
        if action == "add_marker":
            if bar is None or bar < 1:
                raise self.Error("add_marker needs bar (>= 1)")
            at = tempo.bar_start(bar)
            want = {"tracks": before["tracks"], "markers": list(before["markers"]), "cycles": list(before["cycles"])}
            if to_bar is not None:
                if to_bar < bar:
                    raise self.Error("to_bar is before bar")
                end = tempo.bar_start(to_bar + 1)
                want["cycles"].append((at, end))
                result["cycle_marker"] = [tempo.position(at), tempo.position(end)]
            else:
                want["markers"].append(at)
                result["marker"] = tempo.position(at)
            if dry_run:
                return {**result, "dry_run": "nothing was changed"}
            try:
                if to_bar is not None:
                    self._locators(ops, tempo, at, end)
                    if name:
                        self._name_marker(ops, "Marker/Add and Edit Cycle Marker", name)
                    else:
                        ops.run_command("Transport/Insert Cycle Marker")
                else:
                    ops.set_transport(position=tempo.position(at))
                    if name:
                        self._name_marker(ops, "Marker/Add and Edit Position Marker", name)
                    else:
                        ops.run_command("Transport/Insert Marker")
                time.sleep(0.3)
            finally:
                ops.set_transport(position=tr0["position"], cycle_left=tr0["cycle_left"], cycle_right=tr0["cycle_right"])
            if name:
                result["name"] = name
            return self._finish(result, want, tempo, verify, t0)

        if action == "insert_bars":
            if bar is None or not bars or bars < 1:
                raise self.Error("insert_bars needs bar and bars (>= 1)")
            at, d = tempo.bar_start(bar), tempo.bar_start(bar + bars) - tempo.bar_start(bar)
            want = expect_insert(before, at, d)
            result["inserted"] = [tempo.position(at), tempo.position(at + d)]
            if dry_run:
                return {**result, "dry_run": "nothing was changed", "moves_right_from": tempo.position(at)}
            self._run(ops, tr0, [("loc", at, at + d), ("cmd", "Edit/Insert Silence")], tempo)
            return self._finish(result, want, tempo, verify, t0)

        if from_bar is None or to_bar is None or from_bar < 1 or to_bar < from_bar:
            raise self.Error(f"{action} needs from_bar <= to_bar")
        a, b = tempo.bar_start(from_bar), tempo.bar_start(to_bar + 1)
        if action == "delete_bars":
            want = expect_delete(before, a, b)
            result["deleted"] = [tempo.position(a), tempo.position(b)]
            gone = sum(1 for t in before["tracks"].values() for s, _, _ in t["notes"] if a <= s < b)
            result["notes_removed"] = gone
            if dry_run:
                return {**result, "dry_run": "nothing was changed"}
            self._run(ops, tr0, [("loc", a, b), ("cmd", "Edit/Delete Time")], tempo)
            return self._finish(result, want, tempo, verify, t0)

        if to is None or to < 1:
            raise self.Error(f"{action} needs to (the destination bar)")
        dest = tempo.bar_start(to)
        length = b - a
        if action == "move_bars" and a < dest < b:
            raise self.Error("the destination lies inside the bars to move")
        if tracks:
            if action == "move_bars" and dest < b and dest + length > a:
                raise self.Error("moving notes onto bars that overlap their own range: pick a destination outside it")
            return self._copy_notes(ops, action, tracks, before, before_read, tempo, a, b, dest, dry_run, verify, t0)
        do_insert = insert or action == "move_bars"
        if do_insert and a < dest < b:
            raise self.Error("with room inserted, the destination cannot lie inside the copied bars (use insert=false)")
        state = expect_insert(before, dest, length) if do_insert else before
        sa, sb = (a + length, b + length) if do_insert and a >= dest else (a, b)
        cut = crossing_notes(state, [sa, sb])
        result.update(source=[tempo.position(a), tempo.position(b)], destination=tempo.position(dest),
                      inserted_room=do_insert)
        if cut and not allow_split:
            raise self.Error(f"{len(cut)} note(s) cross the range edges and would be cut in two by the split; pass "
                             "allow_split=true to go ahead (or tracks=[...] to copy notes only)",
                             [f"{n}: {note_name(k)} {tempo.position(s)}..{tempo.position(e)}" for n, s, e, k in cut[:20]])
        want = expect_copy(state, sa, sb, dest)
        if action == "move_bars":
            want = expect_delete(want, sa, sb)  # the original, where the inserted room has pushed it
        result["notes_split"] = len(cut)
        if dry_run:
            return {**result, "dry_run": "nothing was changed"}
        steps: list[tuple[Any, ...]] = []
        if do_insert:
            steps += [("loc", dest, dest + length), ("cmd", "Edit/Insert Silence")]
        steps += [("loc", sa, sb), ("cmd", "Edit/Split Loop"), ("cmd", "Edit/Select None"), ("cmd", "Edit/Select in Loop"),
                  ("pos", sa), ("cmd", "Edit/Copy"), ("pos", dest), ("cmd", "Edit/Paste Relative to Cursor"),
                  ("cmd", "Edit/Select None")]
        if action == "move_bars":
            steps += [("loc", sa, sb), ("cmd", "Edit/Delete Time")]
        self._run(ops, tr0, steps, tempo)
        return self._finish(result, want, tempo, verify, t0)

    def _run(self, ops: Any, tr0: dict[str, Any], steps: list[tuple[Any, ...]], tempo: TempoMap) -> None:
        try:
            for step in steps:
                if step[0] == "loc":
                    self._locators(ops, tempo, step[1], step[2])
                elif step[0] == "pos":
                    ops.set_transport(position=tempo.position(step[1]))
                else:
                    ops.run_command(step[1], confirm=True)
                    time.sleep(0.4)
                    d = self.pm._dialog()
                    if d is not None:
                        raise self.pm._pending(d, step[1])
        finally:
            ops.set_transport(position=tr0["position"], cycle_left=tr0["cycle_left"], cycle_right=tr0["cycle_right"])

    def _finish(self, result: dict[str, Any], want: dict[str, Any], tempo: TempoMap, verify: bool, t0: float) -> dict[str, Any]:
        if verify:
            after_read = self._read()
            issues = compare(want, _state(after_read, tempo), tempo)
            result["verified"] = not issues
            if issues:
                result["read_back"] = {"differences": issues[:30], "undo": "Edit/Undo reverts the edit step by step"}
            result["end"] = after_read.get("end")
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result.get("verified", True) is not False
        return result

    def _copy_notes(self, ops: Any, action: str, tracks: list[str], before: dict[str, Any], before_read: dict[str, Any],
                    tempo: TempoMap, a: int, b: int, dest: int, dry_run: bool, verify: bool, t0: float) -> dict[str, Any]:
        """Copy (move) the notes starting in [a, b) of instrument / MIDI tracks to dest, note by note: nothing is split
        or shifted; for a move the originals are deleted afterwards."""
        from cubase_ai_bridge.compose import midi_file_tracks
        from cubase_ai_bridge.midiedit import MidiEditOps

        mixer = self.compose._mixer(ops)
        chosen = []
        for name in tracks:
            ch = self.compose._find(mixer, name)
            if ch is None:
                raise self.Error(f"no track {name!r}")
            if ch["type"] not in ("instrument", "midi", "sampler"):
                raise self.Error(f"{ch['name']!r} is a {ch['type']} track: tracks=[...] copies notes only "
                                 "(copy audio with all tracks)")
            chosen.append(ch)
        rows = {t["name"]: t.get("notes", []) for t in before_read["tracks"]}
        want = {"tracks": {n: dict(t) for n, t in before["tracks"].items()}, "markers": before["markers"], "cycles": before["cycles"]}
        plan = {}
        for ch in chosen:
            notes = [(tempo.parse_position(r[0]), tempo.parse_position(r[0]) + round(r[3] * PPQ), r[1], r[4])
                     for r in rows.get(ch["name"], [])]
            picked = [n for n in notes if a <= n[0] < b]
            kept = [(s, e, k) for s, e, k, _ in notes if not (action == "move_bars" and a <= s < b)]
            want["tracks"][ch["name"]] = {"notes": kept + [(dest + s - a, dest + e - a, k) for s, e, k, _ in picked], "clips": []}
            plan[ch["name"]] = (ch, picked)
        result: dict[str, Any] = {"action": action, "tracks": [c["name"] for c in chosen],
                                  "source": [tempo.position(a), tempo.position(b)], "destination": tempo.position(dest),
                                  "notes": {n: len(v[1]) for n, v in plan.items()}}
        if dry_run:
            return {**result, "dry_run": "nothing was changed"}
        for name, (ch, picked) in plan.items():
            if not picked:
                continue
            data = midi_file_tracks([{"name": "ai_copy", "notes": [(dest + s - a, dest + e - a, k, v, 0) for s, e, k, v in picked]}],
                                    tempo.bpm)
            self.compose.place(ops, ch, data, 1, [])
            if action == "move_bars":
                MidiEditOps(self.pm).edit(name, self._bar_of(tempo, a), self._bar_of(tempo, b - 1), action="delete",
                                          verify=False)
        return self._finish(result, want, tempo, verify, t0)

    @staticmethod
    def _bar_of(tempo: TempoMap, tick: int) -> int:
        return int(tempo.position(tick).split(".")[0])
