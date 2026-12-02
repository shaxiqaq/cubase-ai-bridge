"""
Phase alignment of tracks that picked up the same source (kick in / out, snare top / bottom, a DI and its amp, two
mics on one guitar). Each track is exported solo over start..end, like the reference; the lag (within +-max_ms) and
sign of their largest cross-correlation say how many samples it comes late and whether its polarity is reversed.
Applying shifts every audio event of the track in the range by that many samples (the audio processed through
cubase_edit_audio, its length kept) and flips the polarity on the channel's pre-filter when the correlation is
negative. Then each pair is exported again: their correlation and the low end of their sum (below 250 Hz, where
comb filtering costs the most) before and after.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

LOW_HZ = 250.0
MIN_R = 0.3  # weaker than this: the tracks do not share a source


def _libs() -> tuple[Any, Any]:
    from cubase_ai_bridge.analysis import _libs as libs

    np, signal, _ = libs()
    return np, signal


def best_lag(a: Any, b: Any, rate: int, max_ms: float = 10.0) -> tuple[int, float]:
    """(lag, r): b[t + lag] ~ r * a[t] at the largest |cross-correlation| within +-max_ms; r normalised."""
    np, _ = _libs()
    a = a.mean(axis=1) if a.ndim == 2 else a
    b = b.mean(axis=1) if b.ndim == 2 else b
    n = min(len(a), len(b))
    a, b = a[:n], b[:n]
    size = 1 << int(math.ceil(math.log2(2 * n)))
    cc = np.fft.irfft(np.conj(np.fft.rfft(a, size)) * np.fft.rfft(b, size), size)
    m = max(1, min(n - 1, int(max_ms / 1000 * rate)))
    lags = np.concatenate([np.arange(0, m + 1), np.arange(-m, 0)])
    vals = np.concatenate([cc[:m + 1], cc[-m:]])
    i = int(np.argmax(np.abs(vals)))
    norm = math.sqrt(float(np.sum(a * a)) * float(np.sum(b * b))) or 1.0
    return int(lags[i]), float(vals[i] / norm)


def shifted(x: Any, samples: int) -> Any:
    """x moved later by `samples` (earlier when negative), the length kept."""
    np, _ = _libs()
    if samples == 0:
        return x.copy()
    pad = np.zeros((abs(samples),) + x.shape[1:])
    if samples > 0:
        return np.concatenate([pad, x[:-samples]])
    return np.concatenate([x[-samples:], pad])


def low_sum_db(a: Any, b: Any, rate: int) -> float:
    np, signal = _libs()
    n = min(len(a), len(b))
    s = (a[:n].mean(axis=1) if a.ndim == 2 else a[:n]) + (b[:n].mean(axis=1) if b.ndim == 2 else b[:n])
    low = signal.sosfilt(signal.butter(4, LOW_HZ, fs=rate, output="sos"), s)
    return round(10 * math.log10(float(np.mean(low ** 2)) + 1e-20), 1)


def plan(ref: Any, others: dict[str, Any], rate: int, max_ms: float) -> list[dict[str, Any]]:
    rows = []
    for name, x in others.items():
        lag, r = best_lag(ref, x, rate, max_ms)
        fixed = shifted(x, -lag) * (-1 if r < 0 else 1)
        rows.append({"track": name, "late_samples": lag, "late_ms": round(lag / rate * 1000, 3),
                     "polarity": "reversed" if r < 0 else "same", "correlation": round(r, 2),
                     "shares_source": abs(r) >= MIN_R,
                     "low_sum_db": [low_sum_db(ref, x, rate), low_sum_db(ref, fixed, rate)]})
    return rows


class PhaseOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.mixcheck import MixCheckOps

        self.pm = pm
        self.mc = MixCheckOps(pm)
        self.Error = self.mc.Error

    def _exports(self, ops: Any, names: list[str], start: Any, end: Any, stamp: str) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav

        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        out: dict[str, Any] = {}

        def measure(n: str, file: str) -> dict[str, Any]:
            x, rate, _ = read_wav(file)
            out[n] = (x, rate)
            try:
                Path(file).unlink()
            except OSError:
                pass
            return {}

        self.mc.solo_exports(ops, names, start, end, folder, stamp, measure)
        return out

    def align(self, reference: str, tracks: list[str], start: Any = None, end: Any = None, max_ms: float = 10.0,
              dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.audioedit import AudioEditOps

        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        if not 0.5 <= max_ms <= 50:
            raise self.Error("max_ms is 0.5..50 (how far apart the mics can be: 1 ms is about 34 cm)")
        if not tracks:
            raise self.Error("give the tracks to align to the reference")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        ref = ops.resolve(reference).name
        names = [ops.resolve(t).name for t in tracks]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        got = self._exports(ops, [ref] + names, start, end, f"phase_{stamp}")
        rate = got[ref][1]
        rows = plan(got[ref][0], {n: got[n][0] for n in names}, rate, max_ms)
        result: dict[str, Any] = {"reference": ref, "tracks": rows}
        if dry_run:
            return {**result, "ok": True, "dry_run": "measured only; nothing was changed", "took_s": round(time.monotonic() - t0, 1)}
        edits = AudioEditOps(self.pm)
        tempo = None
        for row in rows:
            if not row["shares_source"]:
                row["skipped"] = f"correlation {row['correlation']}: these do not pick up the same source"
                continue
            done = []
            if row["late_samples"]:
                if tempo is None:
                    exp = edits.arr._exports(ops)
                    tempo, clips = exp["tempo"], edits._clips(exp["dp"])
                lo = edits._position(tempo, start) if start is not None else None
                hi = edits._position(tempo, end) if end is not None else None
                events = [c for c in clips.get(row["track"], [])
                          if (lo is None or c["end"] > lo) and (hi is None or c["start"] < hi)]
                for ev in events:
                    r = edits.edit(row["track"], tempo.position((ev["start"] + ev["end"]) // 2), "process",
                                   operations=[{"shift_ms": -row["late_ms"]}])
                    done.append(f"event at {r['event'][0]} moved {-row['late_ms']:+.3f} ms")
                ops = self.pm._ops()
            if row["polarity"] == "reversed":
                state = ops.strip.read(row["track"]).get("pre_filter") or {}
                ops.strip.set_filter(row["track"], phase_invert=not state.get("phase_invert"))
                done.append("polarity flipped (pre-filter)")
            row["applied"] = done
        targets = [r["track"] for r in rows if r.get("applied")]
        if targets:
            after = self._exports(ops, [ref] + targets, start, end, f"phase_{stamp}_after")
            for row in rows:
                if row["track"] in after:
                    x = after[row["track"]][0]
                    lag, r = best_lag(after[ref][0], x, rate, max_ms)
                    row["after"] = {"late_samples": lag, "correlation": round(r, 2),
                                    "low_sum_db": low_sum_db(after[ref][0], x, rate)}
                    row["verified"] = bool(abs(lag) <= 1 and r > 0 and row["after"]["low_sum_db"] >= row["low_sum_db"][0])
        result["verified"] = all(r.get("verified", True) for r in rows) and bool(targets)
        result.update(ok=True, took_s=round(time.monotonic() - t0, 1))
        return result
