"""
Silence in an audio event (cubase_edit_audio action='split_silence'): the stretches quieter than a threshold for at
least min_silence_s, found on the louder channel in 10 ms steps (threshold: given, or between the floor and the
material as the gate finds it). The event is split at each silence's edges - kept `pad_s` inside the silence, so
a fade-in or a breath before a phrase survives - and with delete=true the silent pieces are removed.
"""

from __future__ import annotations

from typing import Any


def find_silences(x: Any, rate: int, threshold_db: float | None = None, min_silence_s: float = 0.3,
                  pad_s: float = 0.05) -> dict[str, Any]:
    """{silences: [(start s, end s)] after padding, threshold_db}; silences at the very start / end included."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    hop = max(1, int(rate * 0.01))
    m = np.abs(x).max(axis=1) if x.ndim == 2 else np.abs(x)
    n = len(m) // hop
    if n < 3:
        return {"silences": [], "threshold_db": None}
    lv = 20 * np.log10(np.sqrt(np.mean(m[: n * hop].reshape(n, hop) ** 2, axis=1)) + 1e-9)
    live = lv[lv > lv.max() - 80]
    p10, p90 = float(np.percentile(live, 10)), float(np.percentile(live, 90))
    thr = float(threshold_db) if threshold_db is not None else p10 + max(6.0, 0.3 * (p90 - p10))
    quiet = lv < thr
    out, k = [], 0
    dur = len(m) / rate
    while k < n:
        if not quiet[k]:
            k += 1
            continue
        j = k
        while j < n and quiet[j]:
            j += 1
        a, b = k * hop / rate, (j * hop / rate if j < n else dur)
        if b - a >= min_silence_s:
            a2 = a + (pad_s if a > 0 else 0.0)
            b2 = b - (pad_s if b < dur - 1e-6 else 0.0)
            if b2 - a2 > 0.05:
                out.append((round(a2, 3), round(b2, 3)))
        k = j
    return {"silences": out, "threshold_db": round(thr, 1)}
