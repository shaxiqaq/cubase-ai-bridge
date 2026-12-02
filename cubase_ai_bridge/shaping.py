"""
Tone and space shaping of audio events (numpy / scipy), used by cubase_edit_audio's process operations. Each
function takes frames x channels float audio and returns (new audio, measurements):

- width: mid / side - the side scaled by `amount` (0 = mono, 1 = as is, 2 = twice as wide); side-to-mid level before
  and after.
- mono_bass: below `hz` the two channels summed to mono (zero-phase split, low + high = the original); the side level
  below hz before / after.
- transient: a fast (1 ms / 20 ms) and a slow (20 ms / 200 ms) envelope; where the fast one leads (an attack) the
  gain moves by up to attack_db, where it trails (the sustain) by up to sustain_db. The attacks' peak level and the
  sustain level are measured before / after.
- saturate: drive into a waveshaper - 'tape' (tanh), 'tube' (asymmetric: even harmonics), 'hard' (clip) - at 4x the
  rate, the output matched to the input's RMS; the share of the energy that is new (distortion) is reported.
- reverse_reverb: the audio reversed, run through a decaying-noise reverb of `seconds`, reversed back: a swell that
  ends where the sound starts; the result is longer by the tail and starts that much earlier (lead_s).
- pitch_formant: a pitch shift that keeps the formants (the voice's colour): the shifted spectrum's envelope (cepstral,
  ~1.5 ms lifter) is replaced by the original's frame by frame.
"""

from __future__ import annotations

import math
from typing import Any


class ShapingError(ValueError):
    pass


def _libs() -> tuple[Any, Any]:
    from cubase_ai_bridge.analysis import _libs as libs

    np, signal, _ = libs()
    return np, signal


def _db(v: float) -> float:
    return round(10 * math.log10(max(float(v), 1e-30)), 1)


def _stereo(x: Any) -> Any:
    np, _ = _libs()
    if x.ndim == 1:
        x = x[:, None]
    return np.concatenate([x, x], axis=1) if x.shape[1] == 1 else x


# ------------------------------------------------------------------ stereo --

def width(x: Any, amount: float) -> tuple[Any, dict[str, Any]]:
    np, _ = _libs()
    if not 0 <= amount <= 3:
        raise ShapingError("width is 0 (mono) .. 1 (as is) .. 3")
    x = _stereo(x)
    mid, side = (x[:, 0] + x[:, 1]) / 2, (x[:, 0] - x[:, 1]) / 2
    before = _db(np.mean(side ** 2) / max(np.mean(mid ** 2), 1e-30))
    side = side * amount
    y = np.stack([mid + side, mid - side], axis=1)
    after = _db(np.mean(side ** 2) / max(np.mean(mid ** 2), 1e-30))
    return y, {"side_to_mid_db": [before, after], "mono_source": bool(before < -60)}


def mono_bass(x: Any, rate: int, hz: float = 120.0) -> tuple[Any, dict[str, Any]]:
    np, signal = _libs()
    if not 40 <= hz <= 400:
        raise ShapingError("mono_bass is 40..400 Hz")
    x = _stereo(x)
    sos = signal.butter(4, hz, fs=rate, output="sos")
    low = signal.sosfiltfilt(sos, x, axis=0)
    high = x - low
    side_before = _db(np.mean(((low[:, 0] - low[:, 1]) / 2) ** 2))
    m = low.mean(axis=1, keepdims=True)
    y = high + np.concatenate([m, m], axis=1)
    side_after = _db(np.mean(((signal.sosfiltfilt(sos, y, axis=0)[:, 0] - signal.sosfiltfilt(sos, y, axis=0)[:, 1]) / 2) ** 2))
    return y, {"side_below_db": [side_before, side_after]}


# -------------------------------------------------------------- transients --

def _envelope(np: Any, peaks: Any, hop_s: float, attack_ms: float, release_ms: float) -> Any:
    """Attack / release peak follower over frame peaks (one value per hop)."""
    ca, cr = math.exp(-hop_s * 1000 / attack_ms), math.exp(-hop_s * 1000 / release_ms)
    env = np.empty(len(peaks))
    cur = 0.0
    for i, p in enumerate(peaks):
        c = ca if p > cur else cr
        cur = c * cur + (1 - c) * p
        env[i] = cur
    return np.maximum(env, 1e-9)


def transient(x: Any, rate: int, attack_db: float = 0.0, sustain_db: float = 0.0) -> tuple[Any, dict[str, Any]]:
    np, _ = _libs()
    if not -12 <= attack_db <= 12 or not -12 <= sustain_db <= 12 or (attack_db == 0 and sustain_db == 0):
        raise ShapingError("transient needs attack_db and / or sustain_db, each -12..12")
    hop = max(1, round(rate * 0.0005))
    a = np.abs(x).max(axis=1)
    n = -(-len(a) // hop)
    peaks = np.concatenate([a, np.zeros(n * hop - len(a))]).reshape(n, hop).max(axis=1)
    fast = 20 * np.log10(_envelope(np, peaks, hop / rate, 1.0, 20.0))
    slow = 20 * np.log10(_envelope(np, peaks, hop / rate, 20.0, 200.0))
    lead = fast - slow
    gain_db = attack_db * np.clip(lead / 6.0, 0, 1) + sustain_db * np.clip(-lead / 6.0, 0, 1)
    gain_db = np.convolve(gain_db, np.ones(3) / 3, "same")  # against zipper noise
    centres = np.arange(n) * hop + hop / 2
    g = 10 ** (np.interp(np.arange(len(x)), centres, gain_db) / 20)
    y = x * g[:, None]
    lead_s = np.interp(np.arange(len(x)), centres, lead)
    att, sus = lead_s > 3, (lead_s < -3) & (a > a.max() * 1e-3)

    def lvl(z: Any, mask: Any) -> float | None:
        return _db(np.mean(z[mask] ** 2)) if mask.any() else None

    return y, {"attacks_db": [lvl(x, att), lvl(y, att)], "sustain_db": [lvl(x, sus), lvl(y, sus)]}


# -------------------------------------------------------------- saturation --

SAT_TYPES = ("tape", "tube", "hard")


def saturate(x: Any, rate: int, drive_db: float = 6.0, kind: str = "tape") -> tuple[Any, dict[str, Any]]:
    np, signal = _libs()
    if kind not in SAT_TYPES:
        raise ShapingError(f"saturate type is one of {', '.join(SAT_TYPES)}")
    if not 0 <= drive_db <= 36:
        raise ShapingError("saturate drive_db is 0..36")
    up = signal.resample_poly(x, 4, 1, axis=0)
    g = 10 ** (drive_db / 20)
    z = up * g
    if kind == "tape":
        z = np.tanh(z)
    elif kind == "tube":
        z = np.tanh(z + 0.25 * z * z) - np.tanh(0.0)
        z = z - np.mean(z, axis=0)  # the asymmetry leaves a DC offset
    else:
        z = np.clip(z, -1.0, 1.0)
    y = signal.resample_poly(z, 1, 4, axis=0)[: len(x)]
    rms_in, rms_out = float(np.sqrt(np.mean(x ** 2))), float(np.sqrt(np.mean(y ** 2)))
    if rms_out > 0:
        y = y * (rms_in / rms_out)
    # what is new: the part of y the input does not explain (least squares per channel)
    resid = 0.0
    for c in range(x.shape[1]):
        k = float(np.dot(x[:, c], y[:, c]) / max(np.dot(x[:, c], x[:, c]), 1e-30))
        resid += float(np.mean((y[:, c] - k * x[:, c]) ** 2))
    share = 100 * resid / max(float(np.mean(y ** 2)) * x.shape[1], 1e-30)
    peak_in, peak_out = float(np.max(np.abs(x))), float(np.max(np.abs(y)))
    return y, {"distortion_pct": round(share, 2), "peak_db": [_db(peak_in ** 2), _db(peak_out ** 2)]}


# ------------------------------------------------------------------ reverb --

def reverse_reverb(x: Any, rate: int, seconds: float = 1.5, seed: int = 3) -> tuple[Any, dict[str, Any]]:
    np, signal = _libs()
    if not 0.2 <= seconds <= 6:
        raise ShapingError("reverse_reverb is 0.2..6 seconds (the swell's length)")
    n = int(seconds * rate)
    rng = np.random.default_rng(seed)
    t = np.arange(n) / rate
    ir = rng.normal(0, 1, (n, 2)) * np.exp(-6.9 * t / seconds)[:, None]  # -60 dB at `seconds`
    ir = signal.sosfilt(signal.butter(2, [200, 8000], btype="band", fs=rate, output="sos"), ir, axis=0)
    ir /= math.sqrt(float(np.sum(ir ** 2)) / 2)
    xs = _stereo(x)
    rev = xs[::-1]
    wet = np.stack([signal.fftconvolve(rev[:, c], ir[:, c]) for c in range(2)], axis=1)
    y = wet[::-1]  # len(x) + n - 1: the swell ends where the sound starts (n - 1 samples in)
    peak = float(np.max(np.abs(y)))
    if peak > 0:
        y = y * (float(np.max(np.abs(xs))) / peak)
    lead = (n - 1) / rate
    return y, {"lead_s": round(lead, 3), "swell_s": round(seconds, 2)}


# ---------------------------------------------------------- formant pitch --

def _cepstral_env(np: Any, mag: Any, lifter: int) -> Any:
    """log-magnitude envelope per frame (bins x frames) by keeping the first `lifter` cepstral coefficients."""
    logm = np.log(np.maximum(mag, 1e-12))
    cep = np.fft.irfft(logm, axis=0)
    cep[lifter:-lifter or None] = 0.0
    return np.fft.rfft(cep, axis=0).real[: mag.shape[0]]


def pitch_formant(x: Any, rate: int, semitones: float) -> tuple[Any, dict[str, Any]]:
    np, signal = _libs()
    from cubase_ai_bridge.audioedit import pitch_shift

    if not -12 <= semitones <= 12:
        raise ShapingError("a formant-keeping pitch shift is -12..12 semitones")
    y = pitch_shift(x, float(semitones))
    n = 2048
    lifter = max(8, int(rate * 0.0015))
    out = []
    for c in range(x.shape[1]):
        _, _, zx = signal.stft(x[:, c], fs=rate, nperseg=n, noverlap=n * 3 // 4)
        _, _, zy = signal.stft(y[:, c], fs=rate, nperseg=n, noverlap=n * 3 // 4)
        m = min(zx.shape[1], zy.shape[1])
        ex = _cepstral_env(np, np.abs(zx[:, :m]), lifter)
        ey = _cepstral_env(np, np.abs(zy[:, :m]), lifter)
        corr = np.exp(np.clip(ex - ey, -4.6, 4.6))  # at most +-40 dB of correction
        zz = zy[:, :m] * corr
        yc = signal.istft(zz, fs=rate, nperseg=n, noverlap=n * 3 // 4)[1][: len(x)]
        if len(yc) < len(x):
            yc = np.concatenate([yc, np.zeros(len(x) - len(yc))])
        out.append(yc)
    z = np.stack(out, axis=1)
    rms_in, rms_out = float(np.sqrt(np.mean(y ** 2))), float(np.sqrt(np.mean(z ** 2)))
    if rms_out > 0:
        z = z * (rms_in / rms_out)
    return z, {"semitones": semitones}


def formant_peaks(x: Any, rate: int, lo: float = 300.0, hi: float = 3500.0, count: int = 2) -> list[float]:
    """The strongest peaks (Hz) of the average cepstral envelope between lo and hi: a voice's first formants."""
    np, signal = _libs()
    mono = x.mean(axis=1) if x.ndim == 2 else x
    f, _, z = signal.stft(mono, fs=rate, nperseg=2048, noverlap=1536)
    mag = np.abs(z)
    loud = mag.sum(axis=0) > mag.sum(axis=0).max() * 0.1
    env = _cepstral_env(np, mag[:, loud], max(8, int(rate * 0.0015))).mean(axis=1)
    sel = (f >= lo) & (f <= hi)
    idx, _ = signal.find_peaks(env[sel])
    peaks = sorted(idx, key=lambda i: -env[sel][i])[:count]
    return sorted(round(float(f[sel][i])) for i in peaks)


# ---------------------------------------------------------- concert pitch --

def detect_tuning(x: Any, rate: int, lo: float = 80.0, hi: float = 2000.0) -> dict[str, Any] | None:
    """How far the music sits from A4 = 440 Hz: the spectral peaks between lo and hi (Welch, ~1-2 s segments, each
    peak placed by parabolic interpolation), each one's distance in cents from the nearest equal-tempered pitch,
    averaged on the circle (so +49 and -49 cents do not cancel to 0) weighted by level. agreement is the length of
    that mean (1 = all peaks agree)."""
    np, signal = _libs()
    mono = x.mean(axis=1) if x.ndim == 2 else x
    if len(mono) < rate // 2:
        return None
    n = 1 << int(math.log2(min(len(mono), rate * 2)))
    f, p = signal.welch(mono, fs=rate, nperseg=n, noverlap=n // 2)
    db = 10 * np.log10(p + 1e-30)
    sel = np.flatnonzero((f >= lo) & (f <= hi))
    peaks, _ = signal.find_peaks(db[sel], prominence=10)
    peaks = peaks[(peaks > 0) & (peaks < len(sel) - 1)]
    if len(peaks) < 3:
        return None
    idx = sel[peaks]
    a, b, c = db[idx - 1], db[idx], db[idx + 1]
    den = a - 2 * b + c
    delta = 0.5 * (a - c) / np.where(den == 0, -1e-9, den)
    freq = (idx + delta) * (f[1] - f[0])
    cents = 1200 * np.log2(freq / 440.0)
    dev = cents - 100 * np.round(cents / 100)
    w = 10 ** (db[idx] / 20)
    m = np.sum(w * np.exp(1j * dev / 100 * 2 * np.pi)) / np.sum(w)
    off = float(np.angle(m) / (2 * np.pi) * 100)
    return {"offset_cents": round(off, 1), "a4_hz": round(440 * 2 ** (off / 1200), 2),
            "agreement": round(float(abs(m)), 2), "peaks": int(len(idx))}


# ---------------------------------------------------------- formant shift --

def formant_shift(x: Any, rate: int, semitones: float) -> tuple[Any, dict[str, Any]]:
    """The formants (the voice's colour: bigger / smaller, darker / brighter) moved by `semitones`, the pitch kept:
    frame by frame the spectrum is divided by its cepstral envelope and multiplied by that envelope stretched along
    the frequency axis."""
    np, signal = _libs()
    if not -12 <= semitones <= 12 or semitones == 0:
        raise ShapingError("formant is -12..12 semitones (not 0): + smaller / brighter, - bigger / darker")
    r = 2 ** (semitones / 12)
    n = 2048
    lifter = max(8, int(rate * 0.0015))
    out = []
    for c in range(x.shape[1]):
        _, _, z = signal.stft(x[:, c], fs=rate, nperseg=n, noverlap=n * 3 // 4)
        mag = np.abs(z)
        env = _cepstral_env(np, mag, lifter)
        bins = np.arange(env.shape[0], dtype=float)
        warped = np.stack([np.interp(bins / r, bins, env[:, k]) for k in range(env.shape[1])], axis=1)
        zz = z * np.exp(np.clip(warped - env, -4.6, 4.6))
        y = signal.istft(zz, fs=rate, nperseg=n, noverlap=n * 3 // 4)[1][: len(x)]
        if len(y) < len(x):
            y = np.concatenate([y, np.zeros(len(x) - len(y))])
        out.append(y)
    z = np.stack(out, axis=1)
    rin, rout = float(np.sqrt(np.mean(x ** 2))), float(np.sqrt(np.mean(z ** 2)))
    if rout > 0:
        z = z * (rin / rout)
    return z, {"semitones": semitones, "ratio": round(r, 3)}
