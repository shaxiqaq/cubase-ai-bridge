"""
Transition effects made to the project's tempo and placed at section starts: a riser that ends on the downbeat,
a reverse cymbal into it, an impact on it, a downlifter out of it. Synthesised here (filtered noise, swept sines),
written into the project's Audio folder and imported onto an audio track (made when missing) at the right spot.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

KINDS = ("riser", "reverse_cymbal", "impact", "downlifter")
BEFORE = {"riser", "reverse_cymbal"}  # end on the downbeat; the others start on it
RATE = 48000


def _np() -> Any:
    import numpy as np

    return np


def _sweep_noise(n: int, f0: float, f1: float, rate: int, seed: int) -> Any:
    """Stereo noise through a band-pass whose centre glides f0 -> f1 (exponentially), in 20 ms blocks."""
    np = _np()
    from scipy import signal

    rng = np.random.default_rng(seed)
    noise = rng.standard_normal((n, 2))
    block = int(0.02 * rate)
    out = np.zeros_like(noise)
    zi = None
    for k, a in enumerate(range(0, n, block)):
        frac = a / max(1, n - 1)
        fc = f0 * (f1 / f0) ** frac
        lo, hi = max(20.0, fc / 1.6), min(rate / 2 - 100, fc * 1.6)
        sos = signal.butter(2, [lo, hi], btype="bandpass", fs=rate, output="sos")
        if zi is None:
            zi = np.zeros((sos.shape[0], 2, 2))
        seg, zi = signal.sosfilt(sos, noise[a:a + block], axis=0, zi=zi)
        out[a:a + block] = seg
        del k
    return out


def make(kind: str, seconds: float, rate: int = RATE, seed: int = 1) -> Any:
    """The effect as float stereo samples (peak 0.7)."""
    np = _np()
    from scipy import signal

    n = max(1, int(round(seconds * rate)))
    t = np.arange(n) / rate
    if kind == "riser":
        y = _sweep_noise(n, 200.0, 9000.0, rate, seed)
        tone = np.sin(2 * np.pi * np.cumsum(220.0 * (4.0 ** (t / max(seconds, 1e-6)))) / rate)
        y = y / (np.abs(y).max() or 1.0) + 0.25 * tone[:, None]
        env = (t / max(seconds, 1e-6)) ** 2.5
        y *= env[:, None]
        cut = int(0.005 * rate)
        y[-cut:] *= np.linspace(1, 0, cut)[:, None]  # no click on the downbeat
    elif kind == "downlifter":
        y = _sweep_noise(n, 8000.0, 150.0, rate, seed)
        y = y / (np.abs(y).max() or 1.0)
        y *= np.exp(-t / max(seconds / 4, 1e-3))[:, None]
    elif kind == "reverse_cymbal":
        rng = np.random.default_rng(seed)
        noise = rng.standard_normal((n, 2))
        sos = signal.butter(2, [3000, 16000], btype="bandpass", fs=rate, output="sos")
        cym = signal.sosfilt(sos, noise, axis=0) * np.exp(-t / max(seconds / 5, 1e-3))[:, None]
        y = cym[::-1].copy()
        cut = int(0.004 * rate)
        y[-cut:] *= np.linspace(1, 0, cut)[:, None]
    elif kind == "impact":
        boom = np.sin(2 * np.pi * np.cumsum(40 + 80 * np.exp(-t * 18)) / rate) * np.exp(-t * 3.0)
        rng = np.random.default_rng(seed)
        noise = signal.sosfilt(signal.butter(2, 1200, btype="lowpass", fs=rate, output="sos"), rng.standard_normal((n, 2)), axis=0)
        noise = noise / (np.abs(noise).max() or 1.0) * np.exp(-t * 6.0)[:, None]
        y = boom[:, None] + 0.4 * noise
        att = int(0.002 * rate)
        y[:att] *= np.linspace(0, 1, att)[:, None]
    else:
        raise ValueError(kind)
    peak = float(np.abs(y).max()) or 1.0
    return y / peak * 0.7


class TransitionOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.compose import ComposeOps

        self.pm = pm
        self.compose = ComposeOps(pm)
        self.media = self.compose.media
        self.arr = self.compose.arr
        self.Error = self.compose.Error

    def run(self, kind: str, at: Any = "markers", bars: float = 2.0, track: str = "Transitions",
            gain_db: float = 0.0, dry_run: bool = False) -> dict[str, Any]:
        np = _np()
        from scipy.io import wavfile

        if kind not in KINDS:
            raise self.Error(f"kind is one of {', '.join(KINDS)}")
        if not 0.25 <= bars <= 16:
            raise self.Error("bars is 0.25..16 (the effect's length)")
        if not -40 <= gain_db <= 6:
            raise self.Error("gain_db is -40..6")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        if at == "markers":
            read = self.arr.read(notes="none", markers=True)
            bar_of = lambda pos: int(str(pos).split(".")[0])  # noqa: E731
            starts = sorted({bar_of(c["start"]) for c in read.get("cycle_markers", [])} |
                            {bar_of(m["position"]) for m in read.get("markers", []) if m.get("position")})
            starts = [b for b in starts if b > 1 or kind not in BEFORE]
            if not starts:
                raise self.Error("no markers: give at=[bars where sections start]")
        else:
            starts = sorted({int(b) for b in ([at] if isinstance(at, (int, str)) else at)})
        tempo, _ = self.arr.tempo_map(ops)
        plan = []
        for b in starts:
            down = tempo.bar_start(b)
            entry = tempo._bar_entry(down)
            length_ticks = round(bars * entry[2] * 4 * 480 / entry[3])
            if kind in BEFORE:
                a, z = down - length_ticks, down
                if a < 0:
                    raise self.Error(f"a {bars:g}-bar {kind} into bar {b} would start before bar 1")
            else:
                a, z = down, down + length_ticks
            plan.append({"section_bar": b, "from": tempo.position(a), "to": tempo.position(z),
                         "seconds": round(tempo.ticks_to_seconds(z) - tempo.ticks_to_seconds(a), 3), "ticks": (a, z)})
        result: dict[str, Any] = {"kind": kind, "track": track, "bars": bars,
                                  "placed": [{k: v for k, v in p.items() if k != "ticks"} for p in plan]}
        if dry_run:
            return {**result, "ok": True, "dry_run": "planned only; nothing was changed"}
        mixer = self.compose._mixer(ops)
        target = self.compose._find(mixer, track)
        if target is None:
            self.pm.add_track("audio", track)
            result["made_track"] = track
        elif target["type"] != "audio":
            raise self.Error(f"{target['name']!r} is a {target['type']} track: effects go on an audio track")
        folder = Path(self.pm.project_folder()) / "Audio"
        folder.mkdir(parents=True, exist_ok=True)
        done = []
        for i, p in enumerate(plan):
            y = make(kind, p["seconds"], RATE, seed=i + 1) * (10 ** (gain_db / 20))
            path = folder / f"ai_{kind}_{p['section_bar']}_{int(time.time() * 1000) % 10**7}.wav"
            wavfile.write(str(path), RATE, y.astype(np.float32))
            imp = self.media.import_audio(str(path), track, p["from"])
            want_end = p["ticks"][1]
            got_end = tempo.parse_position(imp.get("event_end") or "") if imp.get("event_end") else None
            off = None if got_end is None else round(abs(got_end - want_end) / 480 * 1000 * 60 / tempo.bpm_at(want_end), 1)
            done.append({"section_bar": p["section_bar"], "file": path.name, "event": [imp.get("position"), imp.get("event_end")],
                         "ok": bool(imp.get("ok")) and (off is None or off <= 20), **({"end_off_ms": off} if off else {})})
        result.update(ok=all(d["ok"] for d in done), verified=all(d["ok"] for d in done), written=done,
                      took_s=round(time.monotonic() - t0, 1))
        return result
