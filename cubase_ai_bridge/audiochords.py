"""
Chords of a recording onto the chord track (cubase_chords_from_audio): an audio track (a guitar, a piano, a whole
mix) exported solo over its bars, each bar's chord found from the harmonic part of its spectrum (drums filtered out:
the song-analysis code), and written to Cubase's chord track - MIDI that follows the chord track then plays along.
Bars without a clear chord carry the chord before them; names the chord track cannot take are simplified (Fadd9 -> F).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps


def to_progression(names: list[str | None]) -> tuple[str, int]:
    """'C | Am | Am | F' from per-bar names (None: the chord before carries on); how many bars were carried."""
    from cubase_ai_bridge.compose import ComposeError, parse_chord
    from cubase_ai_bridge.songmap import simple_chord

    out, prev, carried = [], None, 0
    for n in names:
        name = n
        if name is not None:
            try:
                parse_chord(name)
            except ComposeError:
                name = simple_chord(name)
        if name is None:
            name = prev
            carried += 1
        out.append(name or "C")
        prev = name or prev
    return " | ".join(out), carried


class AudioChordsOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.chords import ChordTrackOps
        from cubase_ai_bridge.mixcheck import MixCheckOps

        self.pm = pm
        self.mc = MixCheckOps(pm)
        self.chords = ChordTrackOps(pm)
        self.Error = self.mc.Error

    def run(self, track: str, from_bar: int | None = None, to_bar: int | None = None, write: bool = True,
            dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav
        from cubase_ai_bridge.arrangement import ArrangementOps
        from cubase_ai_bridge.songmap import bar_chords

        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        name = ops.resolve(track).name
        arr = ArrangementOps(self.pm)
        if from_bar is None or to_bar is None:
            read = arr.read(tracks=[name], notes="none", markers=False)
            tm = arr.last_tempo
            clips = [c for t in read["tracks"] if t["name"] == name for c in t.get("clips", []) if c.get("end")]
            if not clips:
                raise self.Error(f"{name!r} has no audio events: give from_bar and to_bar")
            first = min(tm.parse_position(c["start"]) for c in clips)
            last = max(tm.parse_position(c["end"]) for c in clips)
            from_bar = from_bar or int(tm.position(first).split(".")[0])
            to_bar = to_bar or int(tm.position(max(first, last - 1)).split(".")[0])
        if to_bar < from_bar:
            raise self.Error("to_bar is the last bar (at or after from_bar)")
        tm, _ = arr.tempo_map(ops)
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        got: dict[str, Any] = {}

        def measure(n: str, file: str) -> dict[str, Any]:
            got["x"], got["rate"], _ = read_wav(file)
            try:
                Path(file).unlink()
            except OSError:
                pass
            return {}

        self.mc.solo_exports(ops, [name], int(from_bar), int(to_bar) + 1, folder, time.strftime("chords_%H%M%S"), measure)
        t_start = tm.ticks_to_seconds(tm.bar_start(int(from_bar)))
        bounds = [tm.ticks_to_seconds(tm.bar_start(b)) - t_start for b in range(int(from_bar), int(to_bar) + 2)]
        names = bar_chords(got["x"], got["rate"], bounds)
        prog, carried = to_progression(names)
        result: dict[str, Any] = {"track": name, "bars": [int(from_bar), int(to_bar)], "per_bar": names,
                                  "progression": prog, "carried_over": carried}
        if not any(names):
            raise self.Error("no clear chord in any bar (drums or noise?)", result)
        if dry_run or not write:
            return {**result, "ok": True, "took_s": round(time.monotonic() - t0, 1),
                    **({"dry_run": "found only; the chord track was not written"} if dry_run else {})}
        written = self.chords.write(prog, int(from_bar))
        result["chord_track"] = {"verified": written.get("verified"), "range": written.get("range")}
        result.update(ok=True, verified=bool(written.get("verified")), took_s=round(time.monotonic() - t0, 1))
        return result
