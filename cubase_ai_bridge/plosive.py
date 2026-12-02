"""
Plosive pops (the 'deplosive' process of cubase_edit_audio): the low thump a 'p' or 'b' puts into a close mic - a
burst of 10-150 ms below 150 Hz, far louder in that band than the voice's own low end and outweighing everything
above it for that moment. Each one found is high-passed (zero-phase, 4th order at `cut_hz`, 120 default) for just
its length, faded in and out over 5 ms; the rest of the take is not touched. Reports each pop's time and how far
its low band came down.
"""

from __future__ import annotations

import math
from typing import Any

LOW_HZ = 150.0
FRAME_S = 0.005
OVER_DB = 15.0  # a pop's low band over the take's usual low band
MIN_S, MAX_S = 0.01, 0.15


class PlosiveError(ValueError):
    pass


def _bands(x: Any, rate: int) -> tuple[Any, Any, int]:
    """Per 5 ms frame: the low band's (< 150 Hz) and the rest's mean square, mono."""
    from scipy.signal import butter, sosfiltfilt

    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    mono = x.mean(axis=1) if x.ndim == 2 else x
    low = sosfiltfilt(butter(4, LOW_HZ, fs=rate, output="sos"), mono)
    high = mono - low
    hop = max(1, int(FRAME_S * rate))
    n = len(mono) // hop
    lo = (low[: n * hop].reshape(n, hop) ** 2).mean(axis=1)
    hi = (high[: n * hop].reshape(n, hop) ** 2).mean(axis=1)
    return lo, hi, hop


def find_plosives(x: Any, rate: int, sensitivity: float = 1.0) -> list[tuple[int, int]]:
    """Sample ranges [a, b) of pops: frames whose low band is OVER_DB / sensitivity over the low band's median
    in the sounding frames and outweighs the band above, 10-150 ms in a row."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    lo, hi, hop = _bands(x, rate)
    total = lo + hi
    if not len(total) or total.max() <= 0:
        return []
    sounding = total > total.max() * 10 ** (-50 / 10)
    if sounding.sum() < 10:
        return []
    base = float(np.median(lo[sounding])) or 1e-20
    over = (10 * np.log10(np.maximum(lo, 1e-30) / base) > OVER_DB / sensitivity) & (lo > hi)
    out, k, n = [], 0, len(over)
    while k < n:
        if not over[k]:
            k += 1
            continue
        j = k
        while j < n and over[j]:
            j += 1
        dur = (j - k) * hop / rate
        if MIN_S <= dur <= MAX_S:
            out.append((k * hop, j * hop))
        k = j
    return out


def remove_plosives(x: Any, rate: int, cut_hz: float = 120.0, sensitivity: float = 1.0) -> tuple[Any, dict[str, Any]]:
    from scipy.signal import butter, sosfiltfilt

    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    if not 60 <= cut_hz <= 300:
        raise PlosiveError("deplosive cut_hz is 60..300")
    if not 0.5 <= sensitivity <= 3:
        raise PlosiveError("deplosive sensitivity is 0.5..3 (higher finds smaller pops)")
    pops = find_plosives(x, rate, sensitivity)
    if not pops:
        return x, {"pops": 0, "at_s": [], "low_down_db": []}
    hp = sosfiltfilt(butter(4, cut_hz, btype="highpass", fs=rate, output="sos"), x, axis=0)
    w = np.zeros(len(x))
    pad, fade = int(0.01 * rate), max(1, int(0.005 * rate))
    for a, b in pops:
        a, b = max(0, a - pad), min(len(x), b + pad)
        w[a:b] = 1.0
    kernel = np.hanning(2 * fade + 1)
    kernel /= kernel.sum()
    w = np.convolve(np.pad(w, fade, mode="edge"), kernel, mode="valid")
    w2 = w[:, None] if x.ndim == 2 else w
    y = x + w2 * (hp - x)
    lo0, _, hop = _bands(x, rate)
    lo1, _, _ = _bands(y, rate)
    down = []
    for a, b in pops:
        f0, f1 = a // hop, max(a // hop + 1, b // hop)
        down.append(round(10 * math.log10(max(float(lo1[f0:f1].sum()), 1e-30) / max(float(lo0[f0:f1].sum()), 1e-30)), 1))
    return y, {"pops": len(pops), "at_s": [round(a / rate, 3) for a, _ in pops][:30], "low_down_db": down[:30]}
