"""
Finding the loop (cubase_find_loop): where in a long take or a song do N bars loop best? The mix (or one track,
solo) over start..end is cut into its bars (the tempo map) and each bar described - harmony (chroma), tone (six
bands), rhythm (its onset strength on sixteen steps), level, and its last beat. Every start and length (1, 2, 4, 8
bars) is scored:

- repeat: how alike it is to the N bars after it (or before): material that repeats is a groove, not a transition;
- seam: its last beat alike to the beat before its first bar, or the bar after it alike to its first bar - the
  wrap sounds like the music going on;
- steady: no build or drop inside (the bars' level spread);
- presence: its level against the loudest bars (a held intro chord loops perfectly, but the groove is the loop);
- a start on the phrase (a whole number of loop lengths after the bar where the section began - a bar unlike the
  one before) gets 0.02 more: a 2-bar groove loops from either bar, the first of the pair is the one wanted;

score = 0.45 repeat + 0.25 seam + 0.15 steady + 0.15 presence; silent bars never start a loop. The best few are returned (bars, score
and its parts); export=true writes the best one with cubase_export_loop - for a groove that repeats, its next
repetition cut as it is (it starts with the ringing of bars like its own end), else with the tail folded.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

BANDS_HZ = ((20, 120), (120, 400), (400, 1200), (1200, 3500), (3500, 8000), (8000, 20000))


def _feat(np: Any, x: Any, rate: int) -> dict[str, Any]:
    """Chroma, band shares and level of a stretch of mono audio."""
    n = len(x)
    if n < 256:
        return {"chroma": np.zeros(12), "bands": np.zeros(len(BANDS_HZ)), "level_db": -120.0}
    spec = np.abs(np.fft.rfft(x * np.hanning(n))) ** 2
    f = np.fft.rfftfreq(n, 1 / rate)
    sel = (f >= 55) & (f <= 5000)
    pcs = (np.round(12 * np.log2(f[sel] / 440.0)).astype(int) + 9) % 12
    chroma = np.zeros(12)
    np.add.at(chroma, pcs, spec[sel])
    bands = np.array([spec[(f >= lo) & (f < hi)].sum() for lo, hi in BANDS_HZ])
    total = bands.sum()
    rms = math.sqrt(float(np.mean(x * x)))
    return {"chroma": chroma / (chroma.sum() + 1e-30), "bands": bands / (total + 1e-30),
            "level_db": 20 * math.log10(rms) if rms > 0 else -120.0}


def bar_features(x: Any, rate: int, bounds: list[float]) -> list[dict[str, Any]]:
    """Per bar (bounds: bar starts in seconds, and the end): harmony, tone, level, rhythm on 16 steps, last beat."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    mono = x.mean(axis=1) if x.ndim == 2 else x
    hop = max(1, int(0.005 * rate))
    env = np.sqrt(np.convolve(mono ** 2, np.ones(hop) / hop, mode="same"))
    rise = np.maximum(0, np.diff(env, prepend=0.0))
    out = []
    for a_s, b_s in zip(bounds, bounds[1:]):
        a, b = int(a_s * rate), min(len(mono), int(b_s * rate))
        seg = mono[a:b]
        f = _feat(np, seg, rate)
        steps = np.linspace(a, b, 17).astype(int)
        f["rhythm"] = np.array([float(rise[s:e].sum()) for s, e in zip(steps, steps[1:])])
        q = a + int(0.75 * (b - a))
        f["tail"] = _feat(np, mono[q:b], rate)
        out.append(f)
    return out


def _cos(np: Any, u: Any, v: Any) -> float:
    nu, nv = float(np.linalg.norm(u)), float(np.linalg.norm(v))
    if nu == 0 or nv == 0:
        return 1.0 if nu == nv else 0.0
    return float(np.dot(u, v) / (nu * nv))


def bar_sim(np: Any, p: dict[str, Any], q: dict[str, Any], rhythm: bool = True) -> float:
    """0..1: harmony, tone and (bars) rhythm alike, levels within a few dB."""
    parts = [_cos(np, p["chroma"], q["chroma"]), _cos(np, p["bands"], q["bands"])]
    if rhythm and "rhythm" in p and "rhythm" in q:
        parts.append(_cos(np, p["rhythm"], q["rhythm"]))
    level = max(0.0, 1 - abs(p["level_db"] - q["level_db"]) / 12)
    return float(sum(parts) / len(parts)) * level


def section_starts(feats: list[dict[str, Any]], below: float = 0.6) -> list[int]:
    """Bar indexes where something new starts: unlike the bar before (bar 0 always). A groove's bars are alike
    enough (a 2-bar bass pattern's second bar is no new section); an intro, a build, a drop are not."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    return [0] + [i for i in range(1, len(feats)) if bar_sim(np, feats[i], feats[i - 1]) < below]


def candidates(feats: list[dict[str, Any]], lengths: list[int], silent_db: float = -50.0) -> list[dict[str, Any]]:
    """Every start (bar index) and length scored; best first."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    n = len(feats)
    loudest = max((f["level_db"] for f in feats), default=-120.0)
    starts = section_starts(feats)
    out = []
    for length in lengths:
        for s in range(0, n - length + 1):
            block = feats[s:s + length]
            if any(f["level_db"] < silent_db for f in block):
                continue
            if s + 2 * length <= n:
                rep = float(np.mean([bar_sim(np, feats[s + k], feats[s + length + k]) for k in range(length)]))
            elif s - length >= 0:
                rep = float(np.mean([bar_sim(np, feats[s + k], feats[s - length + k]) for k in range(length)]))
            else:
                rep = None
            # the wrap: the loop's last beat like the one before its first bar, or the bar after the loop (where
            # the recording itself goes from the loop's last bar) like its first bar
            seams = []
            if s >= 1:
                seams.append(bar_sim(np, feats[s + length - 1]["tail"], feats[s - 1]["tail"], rhythm=False))
            if s + length < n:
                seams.append(bar_sim(np, feats[s + length], feats[s]))
            seam = max(seams) if seams else 0.5
            levels = [f["level_db"] for f in block]
            steady = max(0.0, 1 - float(np.std(levels)) / 6) if len(levels) > 1 else 1.0
            presence = max(0.0, 1 - (loudest - float(np.mean(levels))) / 12)
            score = 0.45 * (rep if rep is not None else 0.5) + 0.25 * seam + 0.15 * steady + 0.15 * presence
            since = s - max([b for b in starts if b <= s], default=0)
            aligned = since % length == 0
            out.append({"start": s, "bars": length, "score": round(score + (0.02 if aligned else 0.0), 3),
                        "repeat": None if rep is None else round(rep, 3), "seam": round(seam, 3), "steady": round(steady, 3),
                        "presence": round(presence, 3), "on_phrase": aligned})
    out.sort(key=lambda c: (-c["score"], -c["bars"], c["start"]))
    return out


def best_distinct(cands: list[dict[str, Any]], top: int, feats: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The best `top`: none overlapping a better one of the same length, and (feats given) none of the same length
    that only repeats one already chosen (its bars 0.95+ alike) - the next suggestion is other music."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    chosen: list[dict[str, Any]] = []
    for c in cands:
        same = [o for o in chosen if o["bars"] == c["bars"]]
        if any(o["start"] < c["start"] + c["bars"] and c["start"] < o["start"] + o["bars"] for o in same):
            continue
        if feats is not None and any(
                max(np.mean([bar_sim(np, feats[c["start"] + k], feats[o["start"] + (k + r) % c["bars"]]) for k in range(c["bars"])])
                    for r in range(c["bars"])) >= 0.95
                for o in same):  # the same bars, also turned round (a 2-bar groove from its second bar)
            continue
        chosen.append(c)
        if len(chosen) >= top:
            break
    return chosen


class LoopFindOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def run(self, track: str | None = None, start: int | None = None, end: int | None = None,
            bars: list[int] | None = None, top: int = 3, export: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav
        from cubase_ai_bridge.arrangement import ArrangementOps

        lengths = sorted({int(b) for b in (bars or [1, 2, 4, 8])})
        if not lengths or any(b < 1 or b > 16 for b in lengths):
            raise self.Error("bars is a list of loop lengths, 1..16")
        if not 1 <= int(top) <= 10:
            raise self.Error("top is 1..10")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        arr = ArrangementOps(self.pm)
        tm, _ = arr.tempo_map(ops)
        first = int(start or 1)
        if end is None:
            last_pos = arr.read(notes="none", markers=False).get("end")
            if not last_pos:
                raise self.Error("the project is empty")
            end = int(str(last_pos).split(".")[0]) + 1
        last = int(end)
        if last - first < min(lengths):
            raise self.Error(f"bars {first}..{last - 1} are fewer than the shortest loop")
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("loopfind_%Y%m%d-%H%M%S")
        got: dict[str, Any] = {}
        if track:
            def keep(n: str, file: str) -> dict[str, Any]:
                got["x"] = read_wav(file)[:2]
                try:
                    Path(file).unlink()
                except OSError:
                    pass
                return {}

            self.mc.solo_exports(ops, [track], first, last, folder, stamp, keep)
        else:
            exp = self.mc.media.export_mixdown(name=stamp, start=first, end=last, folder=str(folder), overwrite=True)
            if not exp.get("ok"):
                raise self.Error("the export failed", exp)
            got["x"] = read_wav(exp["file"])[:2]
            try:
                Path(exp["file"]).unlink()
            except OSError:
                pass
        x, rate = got["x"]
        sec0 = tm.ticks_to_seconds(tm.bar_start(first))
        bounds = [tm.ticks_to_seconds(tm.bar_start(b)) - sec0 for b in range(first, last + 1)]
        feats = bar_features(x, rate, bounds)
        lengths = [b for b in lengths if b <= len(feats)]
        best = best_distinct(candidates(feats, lengths), int(top), feats)
        if not best:
            raise self.Error("every bar there is silent")
        rows = [{"start_bar": first + c["start"], "end_bar": first + c["start"] + c["bars"], "bars": c["bars"],
                 "score": c["score"], "repeat": c["repeat"], "seam": c["seam"], "steady": c["steady"],
                 "presence": c["presence"], "on_phrase": c["on_phrase"]} for c in best]
        result: dict[str, Any] = {"ok": True, "verified": True, "source": track or "the mix", "searched": [first, last - 1],
                                  "loops": rows,
                                  "how": "score = 0.45 repeat (alike to the next bars) + 0.25 seam (its end like what "
                                         "comes before its start) + 0.15 steady (no build inside) + 0.15 presence (level "
                                         "against the loudest bars)"}
        if export:
            from cubase_ai_bridge.loops import LoopOps

            b0 = rows[0]
            if (b0["repeat"] or 0) >= 0.9 and b0["end_bar"] + b0["bars"] <= last:
                # its next repetition, as it is: that one starts with the ringing of bars like the loop's own end,
                # so it wraps without folding a tail (the bar after a loop in a groove is the next downbeat)
                a, b = b0["end_bar"], b0["end_bar"] + b0["bars"]
                result["exported"] = LoopOps(self.mc).run(a, b, 0, None, None, track, fade_in=False)
                result["exported"]["note"] = (f"bars {a}-{b - 1}: the repetition after {b0['start_bar']}-{b0['end_bar'] - 1}, "
                                              "cut as it is (its start holds the ringing of the bars before)")
            else:
                result["exported"] = LoopOps(self.mc).run(b0["start_bar"], b0["end_bar"], 1, None, None, track)
            result["verified"] = bool(result["exported"].get("verified", result["exported"].get("ok")))
        result["took_s"] = round(time.monotonic() - t0, 1)
        return result
