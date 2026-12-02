"""
A compressor set from measurements (cubase_compress). The track is exported solo over start..end (an existing
Steinberg Compressor on it bypassed for that); its level in 10 ms steps (RMS of the louder channel) gives the loud
moments - the 95th percentile of the frames within 30 dB of the loudest - and the threshold goes where those are
turned down by target_gr_db at the ratio: T = L95 - GR / (1 - 1/R). Steinberg's Compressor (an insert, the one
already there or a free slot) gets the style's attack / release / detection, make-up off; the track is exported
again and the loud moments' reduction measured against the target - the soft knee, the detector's peak share and
the attack make it differ from the RMS model, so the threshold is moved by what was missed (up to three exports) -
then the make-up set to the loudness lost.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

STYLES: dict[str, dict[str, float]] = {
    "vocal": {"ratio": 3.0, "attack_ms": 5.0, "release_ms": 80.0, "analysis": 50.0},
    "drums": {"ratio": 4.0, "attack_ms": 10.0, "release_ms": 60.0, "analysis": 0.0},
    "bass": {"ratio": 4.0, "attack_ms": 15.0, "release_ms": 120.0, "analysis": 60.0},
    "bus": {"ratio": 2.0, "attack_ms": 30.0, "release_ms": 150.0, "analysis": 80.0},
    "gentle": {"ratio": 2.0, "attack_ms": 10.0, "release_ms": 100.0, "analysis": 80.0},
}
PLUGIN, VENDOR = "Compressor", "Steinberg"
MAX_PASSES = 3


def level_stats(x: Any, rate: int) -> dict[str, float]:
    """Loud moments (95th percentile), the middle (50th) of the 10 ms frames within 30 dB of the loudest."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    win = max(2, round(rate * 0.010))
    m = np.abs(x).max(axis=1) if x.ndim == 2 else np.abs(x)
    n = len(m) // win
    if n < 10:
        raise ValueError("shorter than 0.1 s")
    frames = 10 * np.log10((m[: n * win].reshape(n, win) ** 2).mean(axis=1) + 1e-15)
    live = frames[frames > frames.max() - 30]
    return {"p95": float(np.percentile(live, 95)), "p50": float(np.percentile(live, 50)), "max": float(frames.max())}


def threshold_for(p95: float, target_gr_db: float, ratio: float) -> float:
    return p95 - target_gr_db / (1 - 1 / ratio)


class CompressOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.mixcheck import MixCheckOps

        self.pm = pm
        self.mc = MixCheckOps(pm)
        self.Error = self.mc.Error

    def _measure(self, ops: Any, track: str, start: Any, end: Any, stamp: str) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import loudness, read_wav

        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        got: dict[str, Any] = {}

        def measure(n: str, file: str) -> dict[str, Any]:
            x, rate, _ = read_wav(file)
            got.update(level_stats(x, rate))
            got["lufs"] = loudness(x, rate)["integrated_lufs"]
            try:
                Path(file).unlink()
            except OSError:
                pass
            return {}

        self.mc.solo_exports(ops, [track], start, end, folder, stamp, measure)
        return got

    def run(self, track: str, target_gr_db: float = 4.0, style: str = "vocal", ratio: float | None = None,
            attack_ms: float | None = None, release_ms: float | None = None, start: Any = None, end: Any = None,
            dry_run: bool = False) -> dict[str, Any]:
        if style not in STYLES:
            raise self.Error(f"style is one of {', '.join(STYLES)}")
        if not 0.5 <= target_gr_db <= 20:
            raise self.Error("target_gr_db is 0.5..20 (how much the loud moments come down)")
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        cfg = dict(STYLES[style])
        for k, v in (("ratio", ratio), ("attack_ms", attack_ms), ("release_ms", release_ms)):
            if v is not None:
                cfg[k] = float(v)
        if not 1.1 <= cfg["ratio"] <= 20:
            raise self.Error("ratio is 1.1..20")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        d = ops.direct
        if d is None:
            raise self.Error("the compressor needs Cubase 15.0.20+ (direct access)")
        t0 = time.monotonic()
        name = ops.resolve(track).name
        cid = d.channel_id(ops.resolve(name))
        slots = d.insert_slots(cid)
        have = next((s for s in slots if s["plugin"] == PLUGIN), None)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bypassed = False
        if have is not None and not dry_run:
            self._write(d, have["plugin_id"], {"Bypass": "On"})
            bypassed = True
        try:
            before = self._measure(ops, name, start, end, f"comp_{stamp}_0")
        finally:
            if bypassed:
                self._write(d, have["plugin_id"], {"Bypass": "Off"})
        if before.get("lufs") is None:
            raise self.Error(f"{name!r} is silent over that range")
        thr = threshold_for(before["p95"], target_gr_db, cfg["ratio"])
        settings = {"Threshold": round(thr, 1), "Ratio": cfg["ratio"], "Attack": cfg["attack_ms"],
                    "Release": cfg["release_ms"], "Analysis": cfg["analysis"], "Auto Release": "Off",
                    "AutoMakeUp": "Off", "MakeUp": 0.0, "SoftKnee": "On"}
        result: dict[str, Any] = {"track": name, "style": style, "target_gr_db": target_gr_db,
                                  "measured": {"loud_db": round(before["p95"], 1), "middle_db": round(before["p50"], 1),
                                               "lufs": before["lufs"]},
                                  "settings": settings}
        if thr < -60:
            raise self.Error(f"the track peaks too low for that ({before['p95']:.1f} dB): raise its gain first", result)
        if dry_run:
            return {**result, "ok": True, "dry_run": "measured and planned; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        if have is None:
            loaded = ops.load_plugin(name, PLUGIN, None, VENDOR)
            if not loaded.get("ok"):
                raise self.Error(f"could not load {PLUGIN}", loaded)
            have = d.insert_slots(cid)[loaded["slot"] - 1]
            result["insert"] = {"slot": loaded["slot"], "loaded": True}
        else:
            result["insert"] = {"slot": have["slot"], "loaded": False}
        writes = self._write(d, have["plugin_id"], settings)
        bad = {k: v for k, v in writes.items() if not v.get("ok")}
        if bad:
            result["not_set"] = bad
        tol = max(1.0, 0.25 * target_gr_db)
        passes = []
        for k in range(MAX_PASSES):
            after = self._measure(ops, name, start, end, f"comp_{stamp}_{k + 1}")
            reduction = before["p95"] - after["p95"]
            passes.append({"threshold_db": round(thr, 1), "loud_reduction_db": round(reduction, 1)})
            if abs(reduction - target_gr_db) <= tol or k + 1 == MAX_PASSES:
                break
            # the soft knee, the detector's peak share and the attack make the real reduction differ from the
            # RMS model: move the threshold by what was missed
            thr = min(0.0, thr + (reduction - target_gr_db) / (1 - 1 / cfg["ratio"]))
            self._write(d, have["plugin_id"], {"Threshold": round(thr, 1)})
        settings["Threshold"] = round(thr, 1)
        result["passes"] = passes
        lost = (before["lufs"] or 0.0) - (after["lufs"] or 0.0)
        makeup = round(max(0.0, min(24.0, lost)), 1)
        if makeup >= 0.1:
            result["makeup_shown"] = self._write(d, have["plugin_id"], {"MakeUp": makeup})["MakeUp"].get("now")
        result.update(
            after={"loud_db": round(after["p95"], 1), "middle_db": round(after["p50"], 1), "lufs": after["lufs"]},
            loud_reduction_db=round(reduction, 1), loudness_lost_db=round(lost, 1), makeup_db=makeup,
            verified=bool(abs(reduction - target_gr_db) <= tol),
            ok=True, took_s=round(time.monotonic() - t0, 1),
            note="make-up set to the loudness the compression took (measured before the make-up)")
        return result

    @staticmethod
    def _write(d: Any, pid: int, values: dict[str, Any]) -> dict[str, Any]:
        params = {p["title"]: p for p in d.params(pid)}
        out: dict[str, Any] = {}
        for title, value in values.items():
            p = params.get(title)
            if p is None:
                out[title] = {"ok": False, "error": "no such parameter"}
                continue
            if isinstance(value, str):
                ok, method = d.write_value(pid, int(p["tag"]), value, choice=True)
            else:
                ok, method = d.write_value(pid, int(p["tag"]), float(value))
            out[title] = {"ok": ok, "method": method, "now": next((q["d"] for q in d.params(pid) if q["tag"] == p["tag"]), None)}
        return out
