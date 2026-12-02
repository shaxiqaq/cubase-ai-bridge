"""
Mains hum (the 'dehum' process of cubase_edit_audio): a recording's 50 or 60 Hz hum and its harmonics found in the
steady part of its spectrum (each 1 Hz bin's 20th percentile over time, peaks interpolated) - the fundamental where it really sits (mains drifts: 49.8, 60.1), each harmonic up to the 16th
that stands out of its surroundings - and taken out with narrow zero-phase notches (about 1.5 Hz wide), only where
a harmonic was found, so the notes between are left alone. Before / after levels of each harmonic are reported.
"""

from __future__ import annotations

from typing import Any

MAINS = (50.0, 60.0)
MAX_HARMONICS = 16
PROMINENCE_DB = 12.0  # what proves a hum
FOUND_DB = 6.0  # what counts as one of its harmonics once it is proven
DRIFT_HZ = 0.6
NOTCH_HZ = 1.5


class HumError(ValueError):
    pass


def _spectrum(x: Any, rate: int) -> tuple[Any, Any]:
    """The steady spectrum: 1 s frames (1 Hz bins, peaks interpolated finer) every 0.25 s, the 20th percentile of
    each bin over time - hum is in every frame, notes come and go (their splatter would hide the weaker harmonics)."""
    from scipy.signal import stft, welch

    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    mono = x.mean(axis=1) if x.ndim == 2 else x
    n = int(rate)
    if len(mono) < 3 * n:
        m = min(len(mono), n)
        return welch(mono, fs=rate, nperseg=m, noverlap=(3 * m) // 4)
    f, _, z = stft(mono, fs=rate, nperseg=n, noverlap=(3 * n) // 4, boundary=None, padded=False)
    return f, np.percentile(np.abs(z) ** 2, 20, axis=1)


def _line(f: Any, db: Any, hz: float, search: float) -> dict[str, float] | None:
    """The spectral line nearest hz (within search Hz, a local maximum): its frequency, level and how far it
    stands out of the median of the 3-12 Hz around it."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    near = np.flatnonzero(np.abs(f - hz) <= search)
    if not len(near):
        return None
    i = int(near[np.argmax(db[near])])
    if not 0 < i < len(db) - 1 or db[i] < db[i - 1] or db[i] < db[i + 1]:
        return None  # the skirt of a peak beside it (a note just off the mains), not a line of its own
    around = np.flatnonzero((np.abs(f - f[i]) >= 3) & (np.abs(f - f[i]) <= 12))
    if not len(around):
        return None
    a, b, c = db[i - 1], db[i], db[i + 1]  # parabolic peak: a fraction-of-a-bin answer
    d = a - 2 * b + c
    off = max(-0.5, min(0.5, 0.5 * (a - c) / d)) if d else 0.0
    return {"hz": round(float(f[i] + off * (f[1] - f[0])), 2), "level_db": round(float(db[i]), 1),
            "prominence_db": round(float(db[i] - np.median(db[around])), 1)}


def _family(f: Any, db: Any, f0: float, rate: int) -> list[dict[str, Any]]:
    """The harmonics of f0 that stand FOUND_DB out (searched within 0.6 + 0.02 k Hz of k x f0: 1 Hz bins)."""
    rows = []
    for k in range(1, MAX_HARMONICS + 1):
        if f0 * k >= rate / 2 - 50:
            break
        line = _line(f, db, f0 * k, 0.6 + 0.02 * k)
        if line is not None and line["prominence_db"] >= FOUND_DB:
            rows.append({"k": k, **line})
    return rows


def detect_hum(x: Any, rate: int, base: float | None = None) -> dict[str, Any] | None:
    """The hum: {base_hz, hz (where its fundamental sits), harmonics: [{k, hz, level_db, prominence_db}]} - None
    without one. The fundamental is read off the fundamental's line or a harmonic's (hz / k: a buzz may have no
    fundamental, and mains drifts); a family counts when its fundamental or three harmonics stand PROMINENCE_DB
    out, and then every harmonic standing FOUND_DB out is part of it."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    f, p = _spectrum(x, rate)
    db = 10 * np.log10(np.maximum(p, 1e-30))
    best = None
    for mains in ([float(base)] if base else MAINS):
        guesses = []
        for k in range(1, 10):
            line = _line(f, db, mains * k, DRIFT_HZ * k)
            if line is not None and line["prominence_db"] >= PROMINENCE_DB:
                guesses.append((line["prominence_db"], line["hz"] / k))
        for _, f0 in sorted(guesses, reverse=True)[:4]:
            rows = _family(f, db, f0, rate)
            strong = [r for r in rows if r["prominence_db"] >= PROMINENCE_DB]
            if not (any(r["k"] == 1 for r in strong) or len(strong) >= 3):
                continue
            score = sum(r["prominence_db"] for r in rows)
            if best is None or score > best[0]:
                best = (score, {"base_hz": mains, "hz": round(f0, 2), "harmonics": rows})
    return None if best is None else best[1]


def remove_hum(x: Any, rate: int, base: float | None = None) -> tuple[Any, dict[str, Any]]:
    """x without its hum: a ~1.5 Hz wide zero-phase notch on each harmonic found (the fundamental's own drift
    followed); raises HumError when there is none."""
    from scipy.signal import filtfilt, iirnotch

    if base is not None and float(base) not in MAINS:
        raise HumError("dehum takes 50, 60 or 'auto'")
    found = detect_hum(x, rate, base)
    if found is None:
        raise HumError("no mains hum found (no 50 / 60 Hz line, nor three of its harmonics, standing 12 dB out of its surroundings)")
    y = x.astype(float, copy=True)
    for h in found["harmonics"]:
        b, a = iirnotch(h["hz"], h["hz"] / NOTCH_HZ, fs=rate)
        y = filtfilt(b, a, y, axis=0)
    after = detect_hum(y, rate, found["base_hz"]) or {"harmonics": []}
    left = {r["k"]: r for r in after["harmonics"]}
    rows = [{"k": h["k"], "hz": h["hz"], "prominence_db": [h["prominence_db"], left[h["k"]]["prominence_db"] if h["k"] in left else None]}
            for h in found["harmonics"]]
    return y, {"hum_hz": found["hz"], "mains": found["base_hz"], "harmonics": rows,
               "removed": sum(1 for r in rows if r["prominence_db"][1] is None)}
