"""
Movement on audio (cubase_edit_audio process ops):

- wobble: tape wow and flutter - the pitch swaying slowly (wow: a ~0.6 Hz sway that drifts, as a worn capstan or
  a warped record does) and trembling fast (flutter: ~8 Hz, a few cents), made with a modulated delay line, the
  length kept. Depth in cents; the sway actually made is measured back from the delay curve.
- pattern_gate: a rhythmic gate ('trance gate', chopped pads) - the grid steps from the event's start played or
  muted by a pattern ('x-x- xxx-', or '1 0 1 1'; spaces only for reading), the muted steps down by depth_db,
  each edge a short fade so nothing clicks.
- autopan: the sound panned back and forth once per note length ('1/4', '1 bar'), equal power, sine or
  triangle.
"""

from __future__ import annotations

import math
from typing import Any

CENTS_PER_RATIO = 1200 / math.log(2)


class MotionError(ValueError):
    pass


def _libs() -> Any:
    from cubase_ai_bridge.analysis import _libs as libs

    return libs()[0]


def wobble(x: Any, rate: int, wow_cents: float = 15.0, wow_hz: float = 0.6, flutter_cents: float = 4.0,
           flutter_hz: float = 8.0, drift: float = 0.5, seed: int = 7) -> tuple[Any, dict[str, Any]]:
    """x with wow (a wow_hz sway of wow_cents, its speed and depth drifting by `drift` 0..1) and flutter."""
    np = _libs()
    if not 0 <= wow_cents <= 100 or not 0 <= flutter_cents <= 50:
        raise MotionError("wobble: wow_cents is 0..100, flutter_cents 0..50")
    if not 0.05 <= wow_hz <= 4 or not 2 <= flutter_hz <= 30 or not 0 <= drift <= 1:
        raise MotionError("wobble: wow_hz is 0.05..4, flutter_hz 2..30, drift 0..1")
    if wow_cents == 0 and flutter_cents == 0:
        raise MotionError("wobble: give wow_cents or flutter_cents")
    n = len(x)
    t = np.arange(n) / rate
    rng = np.random.default_rng(seed)

    def slow_noise(hz: float) -> Any:
        k = max(2, int(t[-1] * hz) + 3)
        pts = rng.normal(0, 1, k)
        return np.interp(t * hz, np.arange(k), pts)

    # the pitch deviation in cents over time: a sway whose speed and depth drift, plus flutter
    phase = 2 * np.pi * np.cumsum(wow_hz * (1 + 0.35 * drift * slow_noise(wow_hz / 3))) / rate
    depth = wow_cents * (1 + 0.4 * drift * slow_noise(wow_hz / 4))
    cents = depth * np.sin(phase) + flutter_cents * np.sin(2 * np.pi * flutter_hz * t + rng.uniform(0, 2 * np.pi))
    ratio = 2 ** (cents / 1200)
    # read position: the integral of the playback-speed ratio, re-centred so the event keeps its place
    read = np.cumsum(ratio) - ratio[0]
    read -= np.linspace(0.0, read[-1] - (n - 1), n)  # no net drift: start and end stay where they were
    read = np.clip(read, 0, n - 1)
    src = np.arange(n)
    y = np.stack([np.interp(read, src, x[:, c]) for c in range(x.shape[1])], axis=1) if x.ndim == 2 else np.interp(read, src, x)
    made = (np.diff(read, prepend=read[0] - 1))
    made_cents = CENTS_PER_RATIO * np.log(np.clip(made, 1e-3, None))
    return y, {"peak_cents": round(float(np.percentile(np.abs(made_cents[rate // 10:]), 99)), 1),
               "wow_hz": wow_hz, "flutter_hz": flutter_hz}


def parse_pattern(pattern: str) -> list[bool]:
    steps = []
    for ch in str(pattern):
        if ch in "x1X":
            steps.append(True)
        elif ch in "-0._":
            steps.append(False)
        elif ch.isspace() or ch == "|":
            continue
        else:
            raise MotionError(f"gate pattern: {ch!r} - use x / 1 for a played step, - / 0 for a muted one")
    if not steps or all(steps) or not any(steps):
        raise MotionError("gate pattern needs played (x) and muted (-) steps, e.g. 'x-x- xx-x'")
    return steps


def pattern_gate(x: Any, rate: int, bounds: list[int], pattern: str, depth_db: float = -60.0,
                 fade_ms: float = 3.0) -> tuple[Any, dict[str, Any]]:
    """x gated by pattern over the grid steps bounds (sample edges from the event's start), repeating."""
    np = _libs()
    if not -90 <= depth_db <= -1:
        raise MotionError("gate depth_db is -90..-1 (how far the muted steps go down)")
    if not 0.5 <= fade_ms <= 30:
        raise MotionError("gate fade_ms is 0.5..30")
    steps = parse_pattern(pattern)
    low = 10 ** (depth_db / 20)
    g = np.ones(len(x))
    for i in range(len(bounds) - 1):
        if not steps[i % len(steps)]:
            g[bounds[i]:bounds[i + 1]] = low
    # each edge a raised-cosine fade: the gain curve smoothed with a short window
    w = max(1, int(fade_ms / 1000 * rate))
    kernel = np.hanning(2 * w + 1)
    kernel /= kernel.sum()
    g = np.convolve(np.pad(g, w, mode="edge"), kernel, mode="valid")
    y = x * (g[:, None] if x.ndim == 2 else g)
    played = sum(1 for i in range(len(bounds) - 1) if steps[i % len(steps)])
    return y, {"steps": len(bounds) - 1, "played": played, "pattern": "".join("x" if s else "-" for s in steps)}


def autopan(x: Any, rate: int, period: int, depth: float = 0.6, shape: str = "sine",
            phase_deg: float = 0.0) -> tuple[Any, dict[str, Any]]:
    """x panned back and forth once every `period` samples (a tempo-synced cycle): depth 0..1 of the way out to
    each side, equal power (the centre keeps its level, a hard side is +3 dB on one channel and silence on the
    other); shape sine or triangle; phase_deg where in the cycle the event starts (0: centre, heading left)."""
    np = _libs()
    if not 0 < depth <= 1:
        raise MotionError("autopan depth is 0..1 (1: hard left to hard right)")
    if shape not in ("sine", "triangle"):
        raise MotionError("autopan shape is sine or triangle")
    if period < int(0.02 * rate):
        raise MotionError("autopan period is too short")
    n = len(x)
    ph = 2 * np.pi * (np.arange(n) / period) + np.radians(phase_deg)
    lfo = np.sin(ph) if shape == "sine" else (2 / np.pi) * np.arcsin(np.sin(ph))
    theta = np.pi / 4 * (1 - depth * lfo)  # pi/4 centre; 0 hard left, pi/2 hard right
    gl, gr = np.sqrt(2) * np.cos(theta), np.sqrt(2) * np.sin(theta)
    st = x if x.ndim == 2 and x.shape[1] == 2 else np.stack([x if x.ndim == 1 else x[:, 0]] * 2, axis=1)
    y = np.stack([st[:, 0] * gl, st[:, 1] * gr], axis=1)
    return y, {"period_s": round(period / rate, 4), "depth": depth, "shape": shape}
