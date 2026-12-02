"""
Volume riding: volume automation that evens a track's level out, as an engineer rides a vocal fader. The track is
exported solo (inserts kept - the level after its compressor is what gets ridden; sends and automation read off),
its K-weighted loudness measured every `step` of a bar over 400 ms windows, and the gain that brings each step to
the target (the median of the passages where it plays, or a given LUFS) - limited to +-max_db, held through
rests, smoothed - written as volume automation around the current fader. Checked by exporting again with the
automation read.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge import analysis as A

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

READ_TAG = 4014
ACTIVE_RANGE_DB = 30.0
WINDOW_S = 0.4


def step_loudness(x: Any, rate: int, times_s: list[float]) -> list[float | None]:
    """K-weighted loudness (LUFS scale) of a 400 ms window centred on each time; None where it is silent."""
    import numpy as np
    from scipy import signal

    y = x
    for b, a in A.k_weighting(rate):
        y = signal.lfilter(b, a, y, axis=0)
    w = np.array(A.channel_weights(x.shape[1]))
    half = int(WINDOW_S * rate / 2)
    out: list[float | None] = []
    for t in times_s:
        c = int(t * rate)
        seg = y[max(0, c - half):min(len(y), c + half)]
        p = float((np.mean(seg ** 2, axis=0) * w).sum()) if len(seg) else 0.0
        out.append(-0.691 + 10 * math.log10(p) if p > 1e-10 else None)
    return out


def ride_gains(loud: list[float | None], target: float | None, max_db: float) -> tuple[list[float], float | None]:
    """Gain per step (dB): target - loudness on the steps that play (within 30 dB of the loudest), limited, held
    through the rest, smoothed over three steps. The target defaults to the median playing loudness."""
    vals = [v for v in loud if v is not None]
    if not vals:
        return [0.0] * len(loud), None
    top = max(vals)
    playing = [v if v is not None and v >= top - ACTIVE_RANGE_DB else None for v in loud]
    act = sorted(v for v in playing if v is not None)
    goal = target if target is not None else act[len(act) // 2]
    raw: list[float] = []
    last = 0.0
    for v in playing:
        if v is not None:
            last = max(-max_db, min(max_db, goal - v))
        raw.append(last)
    sm = [sum(raw[max(0, i - 1):i + 2]) / len(raw[max(0, i - 1):i + 2]) for i in range(len(raw))]
    return [round(g, 2) for g in sm], round(goal, 1)


def spread(loud: list[float | None]) -> float | None:
    vals = [v for v in loud if v is not None]
    if len(vals) < 2:
        return None
    top = max(vals)
    vals = [v for v in vals if v >= top - ACTIVE_RANGE_DB]
    m = sum(vals) / len(vals)
    return round(math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals)), 2)


class RiderOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.automation import AutomationOps
        from cubase_ai_bridge.mixcheck import MixCheckOps

        self.pm = pm
        self.mc = MixCheckOps(pm)
        self.auto = AutomationOps(pm)
        self.Error = self.mc.Error

    def _export(self, ops: Any, name: str, cid: int, first: int, last: int, folder: Path, read_on: bool) -> tuple[Any, int]:
        d, strip = ops.direct, ops.strip
        sends = [s["send"] for s in strip.read(name).get("sends", []) if s.get("on")]
        was = float(d.call("getParameterProcessValue", cid, READ_TAG)) >= 0.5
        solos = {t["name"]: bool(t.get("solo")) for t in ops.list_channels()["tracks"] if t["name"]}
        try:
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=False)
            for k in sends:
                strip.set_send(name, k, False, None, None)
            d.call("setParameterProcessValue", cid, READ_TAG, 1.0 if read_on else 0.0)
            ops.set_channel(name, solo=True)
            exp = self.mc.media.export_mixdown(name=f"ride_{int(time.time())}", start=first, end=last + 1,
                                               folder=str(folder), overwrite=True)
        finally:
            ops.set_channel(name, solo=False)
            d.call("setParameterProcessValue", cid, READ_TAG, 1.0 if was else 0.0)
            for k in sends:
                strip.set_send(name, k, True, None, None)
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=True)
        if not exp.get("ok"):
            raise self.Error("the export failed", exp)
        x, rate, _ = A.read_wav(exp["file"])
        try:
            Path(exp["file"]).unlink()
        except OSError:
            pass
        return x, rate

    def run(self, track: str, start: int, end: int, target_lufs: float | None = None, max_db: float = 6.0,
            step: float = 0.125, verify: bool = True, dry_run: bool = False) -> dict[str, Any]:
        if end < start:
            raise self.Error("end is before start")
        if not 0.5 <= max_db <= 12:
            raise self.Error("max_db is 0.5..12")
        if step not in (0.0625, 0.125, 0.25, 0.5):
            raise self.Error("step is 0.0625, 0.125, 0.25 or 0.5 of a bar")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("riding needs Cubase 15.0.20+ (direct access)")
        t0 = time.monotonic()
        ref = ops.resolve(track)
        name = ref.name
        _, cid, _ = ops.direct._channel(name)
        fader = next((t.get("volume_db") for t in ops.list_channels()["tracks"] if t["name"] == name), None)
        if fader is None:
            raise self.Error(f"{name!r} has no fader in dB (a MIDI track?)")
        tempo, _ = self.auto.arr.tempo_map(ops)
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        x, rate = self._export(ops, name, cid, start, end, folder, read_on=False)
        s0 = tempo.ticks_to_seconds(tempo.bar_start(start))
        positions = [start + i * step for i in range(int(round((end + 1 - start) / step)))]
        times = []
        for p in positions:  # measured in the middle of each step, written at its start
            mid = p + step / 2
            n = int(math.floor(mid))
            a = tempo.bar_start(n)
            times.append(tempo.ticks_to_seconds(round(a + (mid - n) * (tempo.bar_start(n + 1) - a))) - s0)
        loud = step_loudness(x, rate, times)
        gains, goal = ride_gains(loud, target_lufs, max_db)
        if goal is None:
            raise self.Error(f"{name!r} is silent in bars {start}-{end}")
        predicted = spread([None if v is None else v + g for v, g in zip(loud, gains)])
        points = [[round(p, 4), round(fader + g, 2)] for p, g in zip(positions, gains)]
        points.append([end + 1, round(fader + gains[-1], 2)])
        result: dict[str, Any] = {"track": name, "bars": [start, end], "target_lufs": goal, "fader_db": fader,
                                  "gain_db": {"min": min(gains), "max": max(gains)},
                                  "level_spread_db": {"before": spread(loud), "predicted": predicted}}
        if dry_run:
            return {**result, "ok": True, "dry_run": "measured and planned only", "points": points[:64]}
        written = self.auto.write(name, lanes=[{"parameter": "volume", "points": points}], from_bar=start, to_bar=end)
        result["automation"] = {k: written.get(k) for k in ("ok", "verified", "lanes") if k in written}
        if verify:
            y, rate2 = self._export(ops, name, cid, start, end, folder, read_on=True)
            after = spread(step_loudness(y, rate2, times))
            result["level_spread_db"]["after"] = after
            result["verified"] = after is not None and result["level_spread_db"]["before"] is not None and \
                after < result["level_spread_db"]["before"]
        result["ok"] = bool(written.get("ok", True))
        result["took_s"] = round(time.monotonic() - t0, 1)
        return result
