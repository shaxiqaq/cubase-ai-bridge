"""
How tight is it (cubase_timing_check): every track's onsets over start..end (an audio track's attacks - see
attacks() -, a note track's note starts) measured against the grid and against a reference track (the kick by name, or `reference`):

- against the grid: the signed mean (+ late, - early - a player sitting behind or pushing the beat), the median
  distance, the share within 10 ms, the spread (how loose it is, apart from any steady lean), and the on- / off-beat
  means apart - off-beats late with on-beats on time is swing (reported as its percentage, not as a fault);
- against the reference: of the onsets within 40 ms of one of its onsets, the mean offset and spread - a bass 18 ms
  behind the kick, two guitars flamming.

Each track gets a verdict (tight / loose / ahead / behind) and, where it helps, the edit that fixes it
(cubase_edit_audio quantize to the grid or to the reference track, cubase_edit_midi quantize). Read-only.
"""

from __future__ import annotations

import math
import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

KICK_NAMES = re.compile(r"kick|\bbd\b|底鼓", re.I)
TIGHT_MS = 10.0
FLAM_WINDOW_S = 0.04


def attacks(x: Any, rate: int, min_gap_s: float = 0.06) -> list[float]:
    """Attack times (s) over all frequencies (audiomidi.onsets: two-stage, one per note even for a bass or a kick)."""
    from cubase_ai_bridge.audiomidi import onsets

    return onsets(x, rate, "all", min_gap_s)


def against_grid(onsets_s: list[float], grid_s: list[float]) -> dict[str, Any] | None:
    """Each onset's distance (ms, + late) to the nearest grid point (grid_s from a bar start, so its even points
    are the on-beats of each pair): mean, median |d|, share within TIGHT_MS, spread; and the on- / off-beat means
    apart (swing: the off-beats late, the on-beats on time)."""
    if not onsets_s or len(grid_s) < 2:
        return None
    import bisect

    devs, odd, even = [], [], []
    for t in onsets_s:
        i = bisect.bisect_left(grid_s, t)
        j = min(range(max(0, i - 1), min(len(grid_s), i + 1)), key=lambda k: abs(grid_s[k] - t))
        d = (t - grid_s[j]) * 1000
        devs.append(d)
        (odd if j % 2 else even).append(d)
    n = len(devs)
    mean = sum(devs) / n
    spread = math.sqrt(sum((d - mean) ** 2 for d in devs) / n)
    absd = sorted(abs(d) for d in devs)
    out = {"onsets": n, "mean_ms": round(mean, 1), "median_abs_ms": round(absd[n // 2], 1),
           "within_10ms_pct": round(100 * sum(1 for d in absd if d <= TIGHT_MS) / n), "spread_ms": round(spread, 1)}
    if len(odd) >= 3 and len(even) >= 3:
        mo, me = sum(odd) / len(odd), sum(even) / len(even)
        so = math.sqrt(sum((d - mo) ** 2 for d in odd) / len(odd))
        out.update(on_beat_ms=round(me, 1), off_beat_ms=round(mo, 1))
        step_ms = (grid_s[1] - grid_s[0]) * 1000
        if abs(me) <= TIGHT_MS / 2 and mo > TIGHT_MS and so < mo / 2:
            out["swing_pct"] = round(50 + 50 * mo / step_ms)
    return out


def against_track(onsets_s: list[float], ref_s: list[float], window_s: float = FLAM_WINDOW_S) -> dict[str, Any] | None:
    """Of the onsets within window_s of a reference onset: how many, the mean offset (ms, + after it), spread."""
    import bisect

    if not onsets_s or not ref_s:
        return None
    ref = sorted(ref_s)
    offs = []
    for t in onsets_s:
        i = bisect.bisect_left(ref, t)
        near = min(ref[max(0, i - 1):i + 1], key=lambda r: abs(r - t))
        if abs(t - near) <= window_s:
            offs.append((t - near) * 1000)
    if not offs:
        return {"together": 0}
    mean = sum(offs) / len(offs)
    spread = math.sqrt(sum((d - mean) ** 2 for d in offs) / len(offs))
    return {"together": len(offs), "mean_ms": round(mean, 1), "spread_ms": round(spread, 1)}


def verdict(g: dict[str, Any] | None, r: dict[str, Any] | None) -> str:
    if g is None:
        return "no onsets"
    lean = g["mean_ms"]
    if g.get("swing_pct"):
        return f"swung: the off-beats {g['off_beat_ms']:g} ms late, the on-beats on time (about {g['swing_pct']} % swing)"
    if abs(lean) > TIGHT_MS and g["spread_ms"] < abs(lean):
        return f"{'behind' if lean > 0 else 'ahead of'} the beat by {abs(lean):g} ms (steadily)"
    if r and r.get("together", 0) >= 3 and abs(r["mean_ms"]) > TIGHT_MS:
        return f"{abs(r['mean_ms']):g} ms {'after' if r['mean_ms'] > 0 else 'before'} the reference"
    if g["median_abs_ms"] <= TIGHT_MS and g["within_10ms_pct"] >= 80:
        return "tight"
    return f"loose (spread {g['spread_ms']:g} ms)"


class TimingOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edits = AudioEditOps(pm)
        self.arr = self.edits.arr
        self.Error = self.edits.Error

    def _onsets(self, ops: Any, ch: dict[str, Any], s: int, e: int, notes: dict[str, list[int]]) -> list[int]:
        if ch["type"] == "audio":
            from cubase_ai_bridge.audiomidi import AudioMidiOps

            found = AudioMidiOps(self.pm)._clip_onsets(ops, ch["name"], s, e, lambda x, rate: [(t, None) for t in attacks(x, rate)])
            return sorted({t for t, _ in found})
        return sorted({t for t in notes.get(ch["name"], []) if s <= t < e})

    def run(self, tracks: list[str] | None = None, start: Any = None, end: Any = None, grid: Any = "1/16",
            reference: str | None = None) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        exp = self.arr._exports(ops)
        tempo = exp["tempo"]
        notes = {t["name"]: [round(n["start"]) for n in t["notes"]] for t in ((exp.get("midi") or {}).get("tracks") or [])}
        s = self.edits._position(tempo, start) if start is not None else 0
        last = max([round(c["end"]) for t in exp["dp"].tracks for c in (t.get("clips") or []) if c.get("end") is not None]
                   + [max(v) for v in notes.values() if v] + [s + 1])
        e = self.edits._position(tempo, end) if end is not None else last
        if e <= s:
            raise self.Error("end is not after start")
        mixer = self.edits.compose._mixer(ops)
        chans = [c for c in mixer if c["type"] in ("audio", "midi", "instrument")]
        if tracks:
            chans = [c for c in chans if c["name"] in tracks]
            missing = sorted(set(tracks) - {c["name"] for c in chans})
            if missing:
                raise self.Error(f"no such audio / MIDI / instrument track: {', '.join(missing)}")
        step = self.edits._length(tempo, grid, s)
        if step <= 0:
            raise self.Error(f"grid {grid!r}")
        first_bar = tempo.bar_start(int(tempo.position(s).split(".")[0]))
        grid_s, t = [], first_bar
        while t <= e + step:
            grid_s.append(tempo.ticks_to_seconds(t))
            t += step
        found = {c["name"]: self._onsets(ops, c, s, e, notes) for c in chans}
        found = {n: v for n, v in found.items() if v}
        ref = reference or next((n for n in found if KICK_NAMES.search(n)), None)
        if reference and reference not in found:
            raise self.Error(f"the reference {reference!r} has no onsets there")
        ref_s = [tempo.ticks_to_seconds(x) for x in found.get(ref, [])] if ref else []
        rows: dict[str, Any] = {}
        for n, ticks in found.items():
            secs = [tempo.ticks_to_seconds(x) for x in ticks]
            g = against_grid(secs, grid_s)
            r = against_track(secs, ref_s) if ref and n != ref else None
            row: dict[str, Any] = {"grid": g, **({"vs_reference": r} if r else {}), "verdict": verdict(g, r)}
            ch = next(c for c in chans if c["name"] == n)
            if row["verdict"].startswith(("behind", "ahead", "loose")) or (
                    r and abs(r.get("mean_ms") or 0) > TIGHT_MS and not row["verdict"].startswith("swung")):
                if ch["type"] == "audio":
                    row["fix"] = (f"cubase_edit_audio quantize {{to_track: '{ref}'}}" if r and abs(r.get("mean_ms") or 0) > TIGHT_MS
                                  else f"cubase_edit_audio quantize {{grid: '{grid}', strength: 60}}")
                else:
                    row["fix"] = f"cubase_edit_midi quantize='{grid}' strength=60"
            rows[n] = row
        return {"ok": True, "verified": True, "range": [tempo.position(s), tempo.position(e)], "grid": grid,
                "reference": ref, "tracks": rows, "took_s": round(time.monotonic() - t0, 1)}
