"""
Vocal clean-up beyond noise and clicks (numpy / scipy), used by cubase_edit_audio's process operations:

- deess: the band above `freq` (zero-phase 4th-order split, lo + hi = the original) turned down wherever its level
  (5 ms RMS) rises above the track's loud level (95th percentile of the full band) + threshold_db, by the excess
  (at most reduction_db), with 1 ms attack, 40 ms release and 2 ms look-ahead. The 99th percentile of the band's
  level before / after says how much the sibilants came down.
- breaths: unvoiced stretches (no pitch), 0.12 .. 1 s long, noisy (spectral flatness above 0.2 between 300 Hz and
  8 kHz - a vowel's partials are far from flat), louder than the floor + 6 dB and quieter than the loud level - 10 dB:
  turned down by reduction_db with 10 ms fades. Consonants inside a phrase are short or loud and stay.
"""

from __future__ import annotations

from typing import Any


class VocalError(ValueError):
    pass


def _libs() -> tuple[Any, Any]:
    from cubase_ai_bridge.analysis import _libs as libs

    np, signal, _ = libs()
    return np, signal


def _levels(np: Any, z: Any, hop: int, win: int) -> Any:
    m = np.abs(z).max(axis=1) if z.ndim == 2 else np.abs(z)
    frames = np.lib.stride_tricks.sliding_window_view(np.concatenate([m, np.zeros(win)]) ** 2, win)[::hop]
    return 10 * np.log10(frames.mean(axis=1) + 1e-15)


def deess(x: Any, rate: int, freq: float = 5500.0, threshold_db: float = -12.0,
          reduction_db: float = 8.0) -> tuple[Any, dict[str, Any]]:
    np, signal = _libs()
    if not 2000 <= freq <= min(12000.0, rate / 2 * 0.8):
        raise VocalError("deess freq is 2000..12000 Hz (where the sibilants start; 5-7 kHz for most voices)")
    if not -40 <= threshold_db <= 0 or not 1 <= reduction_db <= 24:
        raise VocalError("deess threshold_db is -40..0 (under the voice's loud level) and reduction_db 1..24")
    sos = signal.butter(4, freq, btype="high", fs=rate, output="sos")
    hi = signal.sosfiltfilt(sos, x, axis=0)
    lo = x - hi
    hop, win = max(1, round(rate * 0.001)), max(2, round(rate * 0.005))
    lh, lf = _levels(np, hi, hop, win), _levels(np, x, hop, win)
    live = lf[lf > lf.max() - 40]
    if not len(live) or lf.max() < -100:
        raise VocalError("deess: the audio is silent")
    threshold = float(np.percentile(live, 95)) + threshold_db
    want = -np.clip(lh - threshold, 0.0, reduction_db)
    att, rel = np.exp(-1 / 1.0), np.exp(-1 / 40.0)  # per 1 ms frame
    g = np.empty_like(want)
    cur = 0.0
    for i, w in enumerate(want):
        c = att if w < cur else rel
        cur = c * cur + (1 - c) * w
        g[i] = cur
    g = np.concatenate([g[2:], np.zeros(2)])  # 2 ms look-ahead
    gain = 10 ** (np.interp(np.arange(len(x)), np.arange(len(g)) * hop + win / 2, g) / 20)
    y = lo + hi * gain[:, None]
    after = _levels(np, signal.sosfiltfilt(sos, y, axis=0), hop, win)
    events = int(np.count_nonzero(np.diff((g < -1).astype(int)) == 1) + (1 if g[0] < -1 else 0))
    return y, {"threshold_db": round(threshold, 1), "events": events, "max_cut_db": round(float(-g.min()), 1),
               "band_p99_db": [round(float(np.percentile(lh, 99)), 1), round(float(np.percentile(after, 99)), 1)]}


def find_breaths(x: Any, rate: int, min_s: float = 0.12, max_s: float = 1.0) -> list[tuple[float, float]]:
    """(start s, end s) of the breaths: see the module notes."""
    np, signal = _libs()
    from cubase_ai_bridge.audiomidi import HOP, yin

    mono = x.mean(axis=1) if x.ndim == 2 else x
    if len(mono) < rate * 0.3:
        return []
    f0, rms = yin(mono, rate)
    db = 20 * np.log10(rms + 1e-12)
    live = db[db > db.max() - 60]
    floor, loud = float(np.percentile(live, 10)), float(np.percentile(live, 95))
    f, _, z = signal.stft(mono, fs=rate, nperseg=1024, noverlap=1024 - HOP)
    p = np.abs(z) ** 2 + 1e-20
    band = (f >= 300) & (f <= 8000)
    flat = np.exp(np.mean(np.log(p[band]), axis=0)) / np.mean(p[band], axis=0)
    m = min(len(db), len(flat))
    cand = (f0[:m] == 0) & (db[:m] > floor + 6) & (db[:m] < loud - 10) & (flat[:m] > 0.2)
    hop_s = HOP / rate
    out, k = [], 0
    while k < m:
        if not cand[k]:
            k += 1
            continue
        j = k
        while j < m and cand[j]:
            j += 1
        if min_s <= (j - k) * hop_s <= max_s:
            out.append((round(k * hop_s, 3), round(j * hop_s, 3)))
        k = j
    return out


def reduce_breaths(x: Any, rate: int, reduction_db: float = 10.0) -> tuple[Any, dict[str, Any]]:
    np, _ = _libs()
    if not 3 <= reduction_db <= 60:
        raise VocalError("breaths reduction_db is 3..60 (60: as good as removed)")
    found = find_breaths(x, rate)
    gain = np.ones(len(x))
    fade = round(0.010 * rate)
    low = 10 ** (-reduction_db / 20)
    for s, e in found:
        a, b = round(s * rate), min(len(x), round(e * rate))
        gain[a:b] = low
        fa, fb = max(0, a - fade), min(len(x), b + fade)
        gain[fa:a] = np.minimum(gain[fa:a], np.linspace(1.0, low, a - fa))
        gain[b:fb] = np.minimum(gain[b:fb], np.linspace(low, 1.0, fb - b))
    total = sum(e - s for s, e in found)
    return x * gain[:, None], {"breaths": len(found), "seconds": round(total, 2),
                               "at_s": [s for s, _ in found[:20]]}
