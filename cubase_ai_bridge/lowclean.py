"""
Cleaning the low end (cubase_clean_lows): every track that is not a low part (kick, bass, sub, 808 by name; lowest
note under 70 Hz) exported solo; its pre-filter low cut goes to 0.8 x the lowest note it plays (the lowest
prominent spectral peak; 50 / 60 Hz hum is no note) - for noise-like tracks 0.8 x the frequency below which
`keep_pct` (0.5 %) of its energy lies - 40 .. 400 Hz, 24 dB/oct, so the rumble and mud the track adds under the
kick and bass is gone while what it plays stays. Exported again: the energy below the cut and the level above it
before / after.
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

LOW_NAMES = re.compile(r"kick|bass|sub|808|bd\b|底鼓|贝斯", re.I)
LOW_PART_HZ = 120.0
LOW_NOTE_HZ = 70.0  # a part whose lowest note is under this (bass range) is a low part
CUT_MIN, CUT_MAX = 40.0, 400.0


def spectrum(x: Any, rate: int) -> tuple[Any, Any]:
    from scipy.signal import welch

    mono = x.mean(axis=1) if x.ndim == 2 else x
    return welch(mono, fs=rate, nperseg=min(16384, len(mono)))


HUM_HZ = (50.0, 60.0)
PEAK_PROMINENCE_DB = 8.0
PEAK_RANGE_DB = 30.0


def lowest_note(f: Any, p: Any) -> float | None:
    """The lowest partial the track plays: the lowest spectral peak standing PEAK_PROMINENCE_DB over its
    surroundings within PEAK_RANGE_DB of the strongest one (mains hum at 50 / 60 Hz is not a note). None for
    noise-like material (cymbals, noise, a busy mix)."""
    from scipy.signal import find_peaks

    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    db = 10 * np.log10(np.maximum(p, 1e-30))
    band = (f >= 25) & (f <= 2000)
    if not band.any():
        return None
    df = float(f[1] - f[0])
    idx, props = find_peaks(db, prominence=PEAK_PROMINENCE_DB, wlen=max(5, int(round(60 / df)) | 1))
    keep = [(int(i), float(db[i])) for i in idx if band[i]]
    if not keep:
        return None
    top = max(v for _, v in keep)
    keep = [i for i, v in keep if v >= top - PEAK_RANGE_DB and not any(abs(f[i] - h) <= 1.5 for h in HUM_HZ)]
    return float(f[min(keep)]) if keep else None


def cutoff(x: Any, rate: int, keep_pct: float = 0.5) -> dict[str, Any] | None:
    """The suggested low cut (None: a low part - lowest note under 70 Hz, or noise-like and over 30 % of it below
    120 Hz): 0.8 x the lowest note the track plays, or - noise-like
    material - 0.8 x the frequency below which keep_pct % of the energy lies. Rumble under the lowest note goes
    whatever its level (a percentile alone stops inside loud rumble)."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    f, p = spectrum(x, rate)
    total = float(p.sum())
    if total <= 0:
        return None
    centroid = float((f * p).sum() / total)
    low_share = float(p[f < LOW_PART_HZ].sum() / total)
    note = lowest_note(f, p)
    if (note is not None and note < LOW_NOTE_HZ) or (note is None and low_share > 0.3):
        return None
    cum = np.cumsum(p) / total
    pct_edge = float(f[int(np.searchsorted(cum, keep_pct / 100.0))])
    edge, basis = (note, "lowest note") if note is not None else (pct_edge, f"{keep_pct:g} % energy")
    return {"edge_hz": round(edge, 1), "basis": basis, "cut_hz": round(min(CUT_MAX, max(CUT_MIN, edge * 0.8)), 1),
            "centroid_hz": round(centroid), "below_120_pct": round(100 * low_share, 2)}


def energy_below(x: Any, rate: int, hz: float) -> float:
    """dB of the energy below hz against the whole."""
    f, p = spectrum(x, rate)
    total = float(p.sum()) or 1e-30
    return round(10 * math.log10(max(float(p[f < hz].sum()), 1e-30) / total), 1)


def level_above(x: Any, rate: int, hz: float) -> float:
    f, p = spectrum(x, rate)
    return round(10 * math.log10(max(float(p[f >= hz * 2].sum()), 1e-30)), 2)


class LowCleanOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def run(self, tracks: Any = None, start: Any = None, end: Any = None, keep_pct: float = 0.5,
            dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav

        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        if not 0.05 <= keep_pct <= 5:
            raise self.Error("keep_pct is 0.05..5 (the share of the energy allowed below the cut)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        names = self.mc._stem_tracks(ops, tracks if tracks else True)
        named_low = [n for n in names if LOW_NAMES.search(n)]
        names = [n for n in names if n not in named_low] if not tracks else names
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        audio: dict[str, Any] = {}

        def keep(n: str, file: str) -> dict[str, Any]:
            audio[n] = read_wav(file)[:2]
            try:
                Path(file).unlink()
            except OSError:
                pass
            return {}

        self.mc.solo_exports(ops, names, start, end, folder, f"lows_{stamp}", keep)
        plan: dict[str, Any] = {}
        for n, (x, rate) in audio.items():
            c = cutoff(x, rate, keep_pct)
            if c is None:
                plan[n] = {"skipped": "a low part (its lowest note under 70 Hz, or much of it below 120 Hz)"
                           if float(abs(x).max()) > 0 else "silent"}
                continue
            current = (ops.strip.read(n).get("pre_filter") or {}).get("low_cut") or {}
            plan[n] = {**c, "low_cut_now": current}
        result: dict[str, Any] = {"tracks": plan, **({"left_alone": named_low} if named_low else {}),
                                  "how": "low cut at 0.8 x the lowest note the track plays (noise-like tracks: the frequency "
                                         f"below which {keep_pct:g} % of the energy lies), 40-400 Hz, 24 dB/oct"}
        todo = {n: r for n, r in plan.items() if "cut_hz" in r}
        if dry_run or not todo:
            return {**result, "ok": True, **({"dry_run": "measured and planned; nothing was changed"} if dry_run else
                                             {"note": "no track to cut"}), "took_s": round(time.monotonic() - t0, 1)}
        for n, r in todo.items():
            ch = ops.strip.set_filter(n, low_cut=True, low_cut_hz=r["cut_hz"], low_cut_slope=24)
            r["set"] = {k: v.get("now", v.get("ok")) for k, v in ch.get("changes", {}).items()}
        after: dict[str, Any] = {}

        def keep2(n: str, file: str) -> dict[str, Any]:
            after[n] = read_wav(file)[:2]
            try:
                Path(file).unlink()
            except OSError:
                pass
            return {}

        self.mc.solo_exports(ops, list(todo), start, end, folder, f"lows_{stamp}_after", keep2)
        ok = True
        for n, r in todo.items():
            (x0, rate), (x1, _) = audio[n], after[n]
            b0, b1 = energy_below(x0, rate, r["cut_hz"]), energy_below(x1, rate, r["cut_hz"])
            a0, a1 = level_above(x0, rate, r["cut_hz"]), level_above(x1, rate, r["cut_hz"])
            good = b1 <= b0 - 3 or b1 < -60 or b0 < -40  # -40: little was there to remove
            r["check"] = {"below_cut_db": [b0, b1], "above_2x_cut_change_db": round(a1 - a0, 2), "ok": bool(good)}
            ok &= good and abs(a1 - a0) < 1.0
        result.update(ok=True, verified=bool(ok), took_s=round(time.monotonic() - t0, 1))
        return result
