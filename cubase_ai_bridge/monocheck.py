"""
Mono compatibility (cubase_mono_check): how much of a mix (or of each track) is lost when the two channels are
summed - on a phone, a club's mono PA, a smart speaker. For each 1/3-octave band the mono sum's energy ((L+R)/2)
against the average of the two channels: 0 dB for a centred sound, -3 dB for uncorrelated wide sound, much less
where the channels cancel (one polarity flipped, a delay between them, a stereo widener). Bands losing more than
4.5 dB are flagged (wide, uncorrelated sound - a reverb - loses 3 dB by nature); with stems=true every track is exported solo too, to find which one causes it, and each problem
gets the fitting fix (mono_bass for the low end, width for a too-wide top, polarity / align_phase when the whole
track cancels).
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.mixcheck import CENTERS

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

FLAG_DB = 4.5  # uncorrelated wide sound (a reverb) loses 3 dB in mono by nature: more than this is cancelling
LOW_HZ = 200


def _np() -> Any:
    from cubase_ai_bridge.analysis import _libs

    return _libs()[0]


def mono_loss(x: Any, rate: int) -> dict[str, Any]:
    """Per 1/3-octave band: the mono sum's level against the channels' average (dB, 0 = nothing lost), the overall
    loss and the channels' correlation. Bands under -70 dB (below the loudest band) are left out."""
    np = _np()
    from scipy.signal import welch

    if x.ndim == 1 or x.shape[1] == 1:
        return {"bands": [], "overall_db": 0.0, "correlation": 1.0, "mono_source": True}
    left, right = x[:, 0], x[:, 1]
    n = min(16384, len(left))
    f, pl = welch(left, fs=rate, nperseg=n)
    _, pr = welch(right, fs=rate, nperseg=n)
    _, pm = welch((left + right) / 2, fs=rate, nperseg=n)
    bands = []
    tops = []
    for fc in CENTERS:
        lo, hi = fc / 2 ** (1 / 6), fc * 2 ** (1 / 6)
        sel = (f >= lo) & (f < hi)
        if not sel.any() or lo >= rate / 2:
            continue
        stereo = float((pl[sel].sum() + pr[sel].sum()) / 2)
        mono = float(pm[sel].sum())
        tops.append(stereo)
        bands.append((fc, stereo, mono))
    top = max(tops) if tops else 0.0
    out = []
    for fc, stereo, mono in bands:
        if stereo <= 0 or stereo < top * 1e-7:
            continue
        out.append({"hz": fc, "loss_db": round(10 * math.log10(max(mono, 1e-30) / stereo), 1),
                    "level_db": round(10 * math.log10(stereo / top), 1) if top > 0 else None})
    es = float(np.mean(left ** 2) + np.mean(right ** 2)) / 2
    em = float(np.mean(((left + right) / 2) ** 2))
    denom = math.sqrt(float(np.mean(left ** 2)) * float(np.mean(right ** 2))) or 1.0
    corr = float(np.mean(left * right)) / denom
    return {"bands": out, "overall_db": round(10 * math.log10(max(em, 1e-30) / max(es, 1e-30)), 1),
            "correlation": round(corr, 2), "mono_source": bool(np.allclose(left, right))}


def problems(m: dict[str, Any]) -> list[dict[str, Any]]:
    """Ranges of neighbouring bands losing more than FLAG_DB (only where the band is within 30 dB of the loudest)."""
    bad = [b for b in m["bands"] if b["loss_db"] <= -FLAG_DB and (b["level_db"] is None or b["level_db"] > -30)]
    out: list[dict[str, Any]] = []
    for b in bad:
        if out and CENTERS.index(b["hz"]) == CENTERS.index(out[-1]["to_hz"]) + 1:
            out[-1]["to_hz"] = b["hz"]
            out[-1]["worst_db"] = min(out[-1]["worst_db"], b["loss_db"])
        else:
            out.append({"from_hz": b["hz"], "to_hz": b["hz"], "worst_db": b["loss_db"]})
    return out


def advice(m: dict[str, Any], probs: list[dict[str, Any]]) -> list[str]:
    tips = []
    if m["correlation"] < -0.2:
        tips.append("the channels are mostly opposite: one side's polarity is flipped (or a widener) - check the "
                    "pre-filter phase switch, or cubase_align_phase against its own other side")
    for p in probs:
        if p["to_hz"] <= LOW_HZ:
            tips.append(f"{p['from_hz']}-{p['to_hz']} Hz cancels in mono: cubase_edit_audio mono_bass={max(120, int(p['to_hz'] * 1.2))}")
        elif p["from_hz"] >= 2000:
            tips.append(f"{p['from_hz']}-{p['to_hz']} Hz is too wide: cubase_edit_audio width=0.6..0.8 (or less widener)")
        else:
            tips.append(f"{p['from_hz']}-{p['to_hz']} Hz cancels in mono: a delay between the channels (a doubler, "
                        "a stereo delay) or two mics - narrow it, or align them")
    return tips


class MonoCheckOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def run(self, start: Any = None, end: Any = None, stems: Any = False) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav

        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        exp = self.mc.media.export_mixdown(name=f"mono_{stamp}", start=start, end=end, folder=str(folder), overwrite=True)
        if not exp.get("ok"):
            raise self.Error("the export failed", exp)
        try:
            x, rate, _ = read_wav(exp["file"])
        finally:
            try:
                Path(exp["file"]).unlink()
            except OSError:
                pass
        m = mono_loss(x, rate)
        probs = problems(m)
        result: dict[str, Any] = {"mix": {"overall_db": m["overall_db"], "correlation": m["correlation"],
                                          "problems": probs, "bands": m["bands"]},
                                  "how": "mono sum ((L+R)/2) against the channels' average per 1/3 octave: 0 dB = "
                                         "nothing lost, -3 dB = uncorrelated, lower = cancelling"}
        if stems:
            names = self.mc._stem_tracks(ops, stems)
            rows: dict[str, Any] = {}

            def measure(n: str, file: str) -> dict[str, Any]:
                xs, r, _ = read_wav(file)
                mm = mono_loss(xs, r)
                pp = problems(mm)
                rows[n] = {"overall_db": mm["overall_db"], "correlation": mm["correlation"], "problems": pp,
                           "fix": advice(mm, pp), **({"mono": True} if mm["mono_source"] else {})}
                try:
                    Path(file).unlink()
                except OSError:
                    pass
                return {}

            self.mc.solo_exports(ops, names, start, end, folder, f"mono_{stamp}", measure)
            result["tracks"] = dict(sorted(rows.items(), key=lambda kv: kv[1]["overall_db"]))
            culprits = [n for n, r in rows.items() if r["problems"] or r["correlation"] < -0.2]
            result["culprits"] = culprits
        result["fix"] = advice(m, probs)
        result.update(ok=True, verified=True, took_s=round(time.monotonic() - t0, 1))
        return result
