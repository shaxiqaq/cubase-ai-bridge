"""
Drum fills into the section changes of a drum track (instrument / MIDI, GM notes by default): the last `beats` of
the bar before each section start are replaced by a fill - the groove before it and everything after it stay - and
a crash goes on the new section's downbeat. Styles: 'snare' (16ths rising in velocity), 'toms' (16ths down the
toms), 'build' (8ths, then 16ths, rising), 'stop' (the drums drop out: a break before the downbeat).

Each fill is one cubase_edit_midi 'replace' over the two bars (read back note by note).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import PPQ

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

STYLES = ("snare", "toms", "build", "stop")
GM = {"kick": 36, "snare": 38, "crash": 49, "tom_high": 50, "tom_mid": 47, "tom_low": 45, "tom_floor": 43}


def fill_notes(style: str, beats: float, notes: dict[str, int], v0: int = 70, v1: int = 120) -> list[tuple[float, float, int, int]]:
    """(start_q, length_q, key, velocity) from the fill's start."""
    if style == "stop":
        return []
    out: list[tuple[float, float, int, int]] = []
    if style == "build":
        half = beats / 2
        times = [i * 0.5 for i in range(int(round(half / 0.5)))] + [half + i * 0.25 for i in range(int(round(half / 0.25)))]
        keys = [notes["snare"]] * len(times)
    else:
        times = [i * 0.25 for i in range(int(round(beats / 0.25)))]
        if style == "snare":
            keys = [notes["snare"]] * len(times)
        else:  # toms: high to floor, an even share each, the last group ending on the floor tom
            order = [notes["tom_high"], notes["tom_mid"], notes["tom_low"], notes["tom_floor"]]
            keys = [order[min(3, i * 4 // max(1, len(times)))] for i in range(len(times))]
    n = len(times)
    for i, (t, k) in enumerate(zip(times, keys)):
        vel = round(v0 + (v1 - v0) * (i / (n - 1) if n > 1 else 1.0))
        step = (times[i + 1] - t) if i + 1 < n else (beats - t)
        out.append((t, max(0.05, step * 0.9), k, max(1, min(127, vel))))
    return out


class FillOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.midiedit import MidiEditOps

        self.pm = pm
        self.me = MidiEditOps(pm)
        self.arr = self.me.arr
        self.Error = self.me.Error

    def _section_starts(self, ops: Any) -> list[int]:
        read = self.arr.read(notes="none", markers=True)
        tempo = self.arr.last_tempo
        bar_of = lambda pos: int(str(pos).split(".")[0])  # noqa: E731
        starts = sorted({bar_of(c["start"]) for c in read.get("cycle_markers", [])} |
                        {bar_of(m["position"]) for m in read.get("markers", []) if m.get("position")})
        del tempo
        return [b for b in starts if b > 1]

    def run(self, track: str, at: Any = "markers", style: str = "snare", beats: float = 1.0, crash: bool = True,
            velocity: list[int] | None = None, drum_notes: dict[str, Any] | None = None, dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.compose import ComposeError, pitch

        if style not in STYLES:
            raise self.Error(f"style is one of {', '.join(STYLES)}")
        if beats not in (0.5, 1, 1.5, 2, 3, 4):
            raise self.Error("beats is 0.5, 1, 1.5, 2, 3 or 4 (the end of the bar before the section)")
        mapping = dict(GM)
        if drum_notes:
            bad = set(drum_notes) - set(GM)
            if bad:
                raise self.Error(f"drum_notes keys are {', '.join(GM)}")
            try:
                mapping.update({k: pitch(v) for k, v in drum_notes.items()})
            except ComposeError as e:
                raise self.Error(str(e)) from None
        v0, v1 = (velocity or [70, 120])[:2] if velocity else (70, 120)
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        if at == "markers":
            starts = self._section_starts(ops)
            if not starts:
                raise self.Error("no markers after bar 1: give at=[bars where sections start]")
        else:
            starts = sorted({int(b) for b in ([at] if isinstance(at, (int, str)) else at)})
            if any(b < 2 for b in starts):
                raise self.Error("a section starting at bar 1 has no bar before it for a fill")
        content = self.arr.track_content(ops, track, with_parts=False)
        tempo = content["tempo"]
        name = content["channel"]["name"]
        plan = []
        for s in starts:
            f = s - 1
            fb, sb, nb = tempo.bar_start(f), tempo.bar_start(s), tempo.bar_start(s + 1)
            fill_at = sb - round(beats * PPQ)
            if fill_at < fb:
                raise self.Error(f"bar {f} is shorter than {beats} beats")
            keep = [n for n in content["notes"] if (fb <= n["start"] < fill_at) or (sb <= n["start"] < nb)]
            rows = [[n["key"], (n["start"] - fb) / PPQ, max(1, min(n["end"], fill_at if n["start"] < fill_at else n["end"]) - n["start"]) / PPQ,
                     n["vel"]] for n in keep]
            added = [[k, (fill_at - fb) / PPQ + st, ln, v] for st, ln, k, v in fill_notes(style, float(beats), mapping, v0, v1)]
            if crash and not any(n["key"] == mapping["crash"] and n["start"] == sb for n in keep):
                added.append([mapping["crash"], (sb - fb) / PPQ, 1.0, 110])
            plan.append({"bar": f, "section_starts": s, "fill_from": tempo.position(fill_at), "kept": len(rows),
                         "fill_notes": len(added), "notes": rows + added,
                         "removed": sum(1 for n in content["notes"] if fill_at <= n["start"] < sb)})
        result: dict[str, Any] = {"track": name, "style": style, "beats": beats,
                                  "fills": [{k: v for k, v in p.items() if k != "notes"} for p in plan]}
        if dry_run:
            return {**result, "ok": True, "dry_run": "planned only; nothing was changed"}
        done = []
        for p in plan:
            r = self.me.edit(name, p["bar"], p["bar"] + 1, action="replace", new={"notes": p["notes"]})
            done.append({"bar": p["bar"], "ok": r.get("ok"), "verified": r.get("verified")})
            if not r.get("ok"):
                result.update(ok=False, written=done, error=f"the fill before bar {p['section_starts']} did not check out",
                              read_back=r.get("read_back"))
                return result
        result.update(ok=True, verified=all(d.get("verified") is not False for d in done), written=done,
                      took_s=round(time.monotonic() - t0, 1))
        return result
