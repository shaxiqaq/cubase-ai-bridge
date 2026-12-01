"""
Musical facts of an audio file: tempo (with the loop length it implies), key, and drum hits.

Tempo: a spectral-flux onset envelope (2048-point frames, 512 hop), its autocorrelation over 60-200 BPM weighted
toward 120 (one octave either side halves the weight), the peak refined on a 0.05 BPM grid by how well a pulse
train lines up with the onsets. 'pulse' is the autocorrelation one beat apart (a drum loop ~0.8, pads ~0): below
0.15 there is no tempo to read. Half and double tempo are listed - which one is meant is a musical call. A file whose length is a whole number of bars (1, 2, 4, 8, 16, 32) within 2 % of
that tempo is taken as a loop: the tempo that makes the bars exact.

Key: the chords of beat-long windows (two beats when the tempo is known, else a second), as for audio-to-MIDI,
weighted into pitch classes (overtones in raw chroma pull keys toward the fifth). 'tonal' is the windows' mean chord
fit: below 0.5 (drums, noise) there is no key.

Drums: onsets per band merged, each hit labelled by where its energy rose: below 150 Hz (kick), 150 Hz - 4 kHz
(snare), above 9 kHz (hats); a level jump of 1.8x is needed (a kick's low ripple is not a new hit).
"""

from __future__ import annotations

import math
from typing import Any

BPM_LO, BPM_HI, BPM_PRIOR = 60.0, 200.0, 120.0
LOOP_BARS = (1, 2, 4, 8, 16, 32)
LOOP_TOLERANCE = 0.02
DRUM_NOTES = {"kick": 36, "snare": 38, "hat": 42}
DRUM_BANDS = {"low": (None, 150.0), "mid": (150.0, 4000.0), "high": (5000.0, None), "air": (9000.0, None)}
COINCIDE_S = 0.03
NOVELTY = 1.8
MIN_PULSE = 0.15  # onset self-similarity one beat apart below this: no tempo
MIN_TONAL = 0.5   # mean chord fit of the windows below this: no key


def _np() -> Any:
    import numpy as np

    return np


def onset_envelope(x: Any, rate: int, n: int = 2048, hop: int = 512) -> tuple[Any, float]:
    """Spectral flux (log-compressed magnitudes, positive differences summed) per hop, and the hop in seconds."""
    np = _np()
    mono = x.mean(axis=1) if x.ndim == 2 else x
    if len(mono) < n + hop:
        return np.zeros(0), hop / rate
    frames = np.lib.stride_tricks.sliding_window_view(mono, n)[::hop] * np.hanning(n)
    mag = np.log1p(100.0 * np.abs(np.fft.rfft(frames, axis=1)))
    flux = np.maximum(0.0, np.diff(mag, axis=0)).sum(axis=1)
    flux = np.concatenate([[0.0], flux])
    flux -= np.convolve(flux, np.ones(16) / 16, mode="same")  # local mean removed: rises, not loudness
    return np.maximum(flux, 0.0), hop / rate


def _pulse_score(env: Any, hop_s: float, bpm: float) -> float:
    """How well beats at this tempo line up with the onsets: the best phase's mean envelope at the beats."""
    np = _np()
    period = 60.0 / bpm / hop_s
    if period < 2 or len(env) < period * 2:
        return 0.0
    best = 0.0
    for phase in np.linspace(0, period, 24, endpoint=False):
        idx = np.arange(phase, len(env) - 1, period)
        lo = np.floor(idx).astype(int)
        frac = idx - lo
        v = env[lo] * (1 - frac) + env[lo + 1] * frac  # between frames: interpolated
        best = max(best, float(v.mean()))
    return best


def tempo(x: Any, rate: int) -> dict[str, Any] | None:
    """Tempo estimate: {'bpm', 'confidence' (0..1), 'alternatives': [half / double]} or None without pulse."""
    np = _np()
    env, hop_s = onset_envelope(x, rate)
    if len(env) < 64 or float(env.max()) <= 0:
        return None
    e = env - env.mean()
    ac = np.correlate(e, e, mode="full")[len(e) - 1:]
    if ac[0] <= 0:
        return None
    ac = ac / ac[0]
    lags = np.arange(len(ac))
    lo_lag = max(2, int(60.0 / BPM_HI / hop_s))
    hi_lag = min(len(ac) - 2, int(math.ceil(60.0 / BPM_LO / hop_s)))
    if hi_lag <= lo_lag:
        return None
    cand = lags[lo_lag:hi_lag + 1]
    bpms = 60.0 / (cand * hop_s)
    weight = np.exp(-0.5 * (np.log2(bpms / BPM_PRIOR) / 1.0) ** 2)
    score = ac[lo_lag:hi_lag + 1] * weight
    k = int(np.argmax(score))
    if score[k] <= 0:
        return None
    lag = float(cand[k])
    if 0 < k < len(score) - 1:  # parabolic peak
        a, b, c = score[k - 1], score[k], score[k + 1]
        den = a - 2 * b + c
        if den != 0:
            lag += 0.5 * (a - c) / den
    rough = 60.0 / (lag * hop_s)
    fine = max(np.arange(rough * 0.96, rough * 1.04, 0.05), key=lambda b: _pulse_score(env, hop_s, float(b)))
    at = 60.0 / float(fine) / hop_s  # the onsets' self-similarity one beat apart: ~0.8 for a drum loop, ~0 for pads
    i = int(at)
    pulse = float(ac[i] + (ac[i + 1] - ac[i]) * (at - i)) if i + 1 < len(ac) else 0.0
    if pulse < MIN_PULSE:
        return {"bpm": None, "pulse": round(pulse, 2),
                "note": "no steady pulse (sustained or free-time material): the tempo cannot be read from it"}
    alts = [round(float(fine) / 2, 2)] if fine / 2 >= 50 else []
    alts += [round(float(fine) * 2, 2)] if fine * 2 <= 260 else []
    return {"bpm": round(float(fine), 2), "pulse": round(pulse, 2), "alternatives": alts}


def loop_fit(duration_s: float, bpm: float, beats_per_bar: int = 4) -> dict[str, Any] | None:
    """A whole number of bars at (nearly) this tempo or its half / double: the bars and the exact tempo."""
    best = None
    for factor in (1.0, 0.5, 2.0):
        b = bpm * factor
        for n in LOOP_BARS:
            exact = n * beats_per_bar * 60.0 / duration_s
            dev = abs(exact - b) / b
            if dev <= LOOP_TOLERANCE and BPM_LO * 0.8 <= exact <= BPM_HI * 1.3 and (best is None or (factor == 1.0, -dev) > best[0]):
                best = ((factor == 1.0, -dev), {"bars": n, "bpm": round(exact, 3), "beats_per_bar": beats_per_bar})
    return best[1] if best else None


def key(x: Any, rate: int, bpm: float | None = None) -> dict[str, Any] | None:
    from cubase_ai_bridge.audiomidi import chords_per_window, chroma, weights_of_chords
    from cubase_ai_bridge.harmony import key_of

    win = round(rate * (120.0 / bpm if bpm else 1.0))  # two beats, or a second
    bounds = list(range(0, len(x), max(win, rate // 4)))
    if len(bounds) < 2:
        bounds = [0, len(x)]
    elif bounds[-1] != len(x):
        bounds.append(len(x))
    rows = chords_per_window(x, rate, bounds)
    lengths = [b - a for a, b in zip(bounds, bounds[1:])]
    tonal = sum(r["fit"] * n for r, n in zip(rows, lengths)) / max(1, sum(lengths))
    if tonal < MIN_TONAL:
        return {"key": None, "tonal": round(tonal, 2),
                "note": "no clear harmony (drums, noise or effects): no key"}
    found = key_of(weights_of_chords(rows, lengths)) or key_of(chroma(x, rate))
    return {**found, "tonal": round(tonal, 2)} if found else None


def describe(x: Any, rate: int) -> dict[str, Any]:
    """Tempo (loop-aware) and key of a whole file."""
    duration = len(x) / rate
    out: dict[str, Any] = {}
    t = tempo(x, rate)
    if t and t.get("bpm"):
        out["tempo"] = t
        lf = loop_fit(duration, t["bpm"])
        if lf:
            out["loop"] = lf
        bpm = lf["bpm"] if lf else t["bpm"]
        out["beats"] = round(duration * bpm / 60.0, 2)
    else:
        out["tempo"] = t
        bpm = None
    k = key(x, rate, bpm)
    out["key"] = k
    return out


# -------------------------------------------------------------------- drums --

def _band_envelopes(mono: Any, rate: int, hop: int) -> dict[str, Any]:
    np = _np()
    from scipy import signal

    out = {}
    for name, (lo, hi) in DRUM_BANDS.items():
        if lo and hi:
            sos = signal.butter(4, [lo, hi], btype="bandpass", fs=rate, output="sos")
        elif hi:
            sos = signal.butter(4, hi, btype="lowpass", fs=rate, output="sos")
        else:
            sos = signal.butter(4, lo, btype="highpass", fs=rate, output="sos")
        y = signal.sosfilt(sos, mono)
        n = len(y) // hop
        out[name] = np.sqrt(np.mean(y[:n * hop].reshape(n, hop) ** 2, axis=1)) if n else np.zeros(0)
    return out


def drum_hits(x: Any, rate: int) -> list[dict[str, Any]]:
    """Kick / snare / hat hits: [{'t': seconds, 'drum', 'velocity'}]. The onsets of all bands merged (30 ms), and
    at each the rise of every band's energy: kick when the rise below 150 Hz outweighs the one above (x1.2), snare
    when the 150 Hz - 4 kHz rise does, hat when the air band (> 9 kHz) rises unless a snare explains it (a snare's
    noise reaches up there too)."""
    np = _np()
    from cubase_ai_bridge.audiomidi import onsets

    mono = x.mean(axis=1) if x.ndim == 2 else x
    hop = max(1, int(rate * 0.005))
    envs = _band_envelopes(mono, rate, hop)
    rises = {k: np.maximum(0.0, np.diff(v, prepend=0.0)) for k, v in envs.items()}
    tops = {k: (float(v.max()) if len(v) else 0.0) or 1.0 for k, v in rises.items()}
    found = sorted((t, band) for band in ("low", "mid", "high") for t in onsets(x, rate, band, 0.05))
    clusters: list[list[tuple[float, str]]] = []
    for t, band in found:
        if not clusters or t - clusters[-1][0][0] > COINCIDE_S:
            clusters.append([])
        clusters[-1].append((t, band))

    def rise(band: str, t: float, relative: bool = True) -> float:
        """The band's rise at t (relative to its biggest rise, or absolute); 0 unless the level after is NOVELTY x
        the level before (a low sine's ripple inside a sustained kick is not a new hit)."""
        k = int(t * rate / hop)
        seg = rises[band][max(0, k - 2):k + 8]  # -10 .. +40 ms
        if not len(seg):
            return 0.0
        env = envs[band]
        before = env[max(0, k - 8):max(0, k - 2)]
        after = env[k:k + 8]
        if len(before) and len(after) and float(after.max()) < NOVELTY * float(before.mean()):
            return 0.0
        return float(seg.max()) / (tops[band] if relative else 1.0)

    out = []
    for group in clusters:
        t = max(group, key=lambda tb: rise(tb[1], tb[0]))[0]  # the time of the band that rose most
        r = {b: rise(b, t) for b in ("low", "mid", "high", "air")}
        low_abs, mid_abs = rise("low", t, False), rise("mid", t, False)
        # kick against snare by where the energy is: a kick's body below 150 Hz outweighs its attack above, a
        # snare's body and noise above 150 Hz outweigh what leaks below
        kick = r["low"] >= 0.3 and low_abs >= 1.2 * mid_abs
        snare = r["mid"] >= 0.3 and mid_abs >= low_abs
        # hats live above the snare's noise: the air band (> 9 kHz) against the high band decides
        hat = r["air"] >= 0.15 and (not snare or r["air"] > r["mid"] * 0.9)
        for drum, on, level in (("kick", kick, r["low"]), ("snare", snare, r["mid"]), ("hat", hat, r["air"])):
            if on:
                out.append({"t": round(t, 4), "drum": drum, "velocity": int(max(30, min(127, round(40 + 87 * math.sqrt(min(1.0, level))))))})
    return out
