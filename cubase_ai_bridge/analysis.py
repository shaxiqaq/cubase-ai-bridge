"""
Loudness and spectrum analysis of a WAV file (numpy + scipy), implemented from the standards:

- ITU-R BS.1770-4: K-weighting (high shelf + high-pass, derived for any sample rate from the analog
  prototype; at 48 kHz it equals the coefficient table of the standard), 400 ms blocks with 75 % overlap,
  absolute gate -70 LUFS, relative gate -10 LU -> integrated loudness; true peak by 4x oversampling.
- EBU R128 / Tech 3341: momentary (400 ms) and short-term (3 s) loudness maxima.
- EBU Tech 3342: loudness range = 95th - 10th percentile of short-term loudness after an absolute
  gate of -70 LUFS and a relative gate of -20 LU.
- Plus sample peak, RMS, crest factor, DC offset, clipped samples, stereo correlation / side level and
  the share of energy per frequency band (Welch power spectrum of the mono sum).
"""

from __future__ import annotations

import math
import struct
import warnings
from pathlib import Path
from typing import Any

BANDS = (("sub", 20, 60), ("bass", 60, 250), ("low_mid", 250, 500), ("mid", 500, 2000),
         ("high_mid", 2000, 4000), ("presence", 4000, 6000), ("air", 6000, 20000))
TARGETS = (("streaming (-14 LUFS, -1 dBTP)", -14.0, -1.0), ("apple_music (-16 LUFS, -1 dBTP)", -16.0, -1.0),
           ("ebu_r128 broadcast (-23 LUFS, -1 dBTP)", -23.0, -1.0))
ABS_GATE = -70.0


def _libs() -> tuple[Any, Any, Any]:
    try:
        import numpy as np
        from scipy import signal
        from scipy.io import wavfile
    except ImportError as e:  # pragma: no cover - depends on the environment
        raise RuntimeError("audio analysis needs numpy and scipy (pip install -r requirements.txt)") from e
    return np, signal, wavfile


def _round(v: float | None, nd: int = 2) -> float | None:
    return None if v is None or not math.isfinite(v) else round(float(v), nd)


def _db(v: float) -> float | None:
    return 20 * math.log10(v) if v > 0 else None


# ------------------------------------------------------------------ reading --

def wav_format(path: str | Path) -> dict[str, Any]:
    """Format tag, channels, rate and bits from the WAV header (scipy returns 24-bit data as int32)."""
    with open(path, "rb") as f:
        head = f.read(12)
        if len(head) < 12 or head[:4] not in (b"RIFF", b"RF64") or head[8:12] != b"WAVE":
            raise ValueError("not a WAV file (only WAV can be analysed)")
        while True:
            chunk = f.read(8)
            if len(chunk) < 8:
                raise ValueError("WAV file without a fmt chunk")
            cid, size = chunk[:4], struct.unpack("<I", chunk[4:])[0]
            if cid == b"fmt ":
                fmt = f.read(size)
                tag, channels, rate = struct.unpack("<HHI", fmt[:8])
                bits = struct.unpack("<H", fmt[14:16])[0]
                if tag == 0xFFFE and len(fmt) >= 26:  # WAVE_FORMAT_EXTENSIBLE: the sub-format carries the tag
                    tag = struct.unpack("<H", fmt[24:26])[0]
                return {"encoding": "float" if tag == 3 else "pcm", "channels": channels, "sample_rate": rate, "bits": bits}
            f.seek(size + (size & 1), 1)


def read_wav(path: str | Path) -> tuple[Any, int, dict[str, Any]]:
    """Samples as float64 (frames x channels, full scale = 1.0), sample rate, format."""
    np, _, wavfile = _libs()
    fmt = wav_format(path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # Cubase writes bext / iXML chunks scipy does not know
        rate, data = wavfile.read(str(path))
    if data.dtype.kind == "f":
        x = data.astype(np.float64)
    elif data.dtype == np.uint8:
        x = (data.astype(np.float64) - 128.0) / 128.0
    else:  # integers come left-justified in the smallest fitting type
        x = data.astype(np.float64) / float(2 ** (8 * data.dtype.itemsize - 1))
    if x.ndim == 1:
        x = x[:, None]
    return x, int(rate), fmt


# ----------------------------------------------------------------- loudness --

def k_weighting(rate: int) -> list[tuple[list[float], list[float]]]:
    """The two K-weighting biquads (b, a) for a sample rate."""
    f0, gain_db, q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    k = math.tan(math.pi * f0 / rate)
    vh = 10 ** (gain_db / 20)
    vb = vh ** 0.4996667741545416
    a0 = 1 + k / q + k * k
    shelf = ([(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0, (vh - vb * k / q + k * k) / a0],
             [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0])
    f0, q = 38.13547087602444, 0.5003270373238773
    k = math.tan(math.pi * f0 / rate)
    a0 = 1 + k / q + k * k
    highpass = ([1.0, -2.0, 1.0], [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0])
    return [shelf, highpass]


def channel_weights(channels: int) -> list[float]:
    if channels == 6:  # L R C LFE Ls Rs
        return [1.0, 1.0, 1.0, 0.0, 1.41, 1.41]
    if channels == 5:  # L R C Ls Rs
        return [1.0, 1.0, 1.0, 1.41, 1.41]
    return [1.0] * channels


def _block_powers(y: Any, rate: int, block_s: float, hop_s: float) -> Any:
    """Mean square per channel of each block (blocks x channels)."""
    np = _libs()[0]
    n, ch = y.shape
    length, hop = int(round(block_s * rate)), int(round(hop_s * rate))
    if n < length:
        return np.zeros((0, ch))
    acc = np.concatenate([np.zeros((1, ch)), np.cumsum(y * y, axis=0)])
    starts = np.arange(0, n - length + 1, hop)
    return (acc[starts + length] - acc[starts]) / length


def _to_lufs(power: Any) -> Any:
    np = _libs()[0]
    with np.errstate(divide="ignore"):
        return -0.691 + 10 * np.log10(power)


def gated_mean(power: Any, relative_lu: float) -> float | None:
    """Mean power of the blocks above the absolute gate and `relative_lu` below their own mean."""
    np = _libs()[0]
    loud = _to_lufs(power)
    above = power[loud > ABS_GATE]
    if above.size == 0:
        return None
    rel = _to_lufs(above.mean()) + relative_lu
    kept = power[(loud > ABS_GATE) & (loud > rel)]
    return float(kept.mean()) if kept.size else None


def loudness(x: Any, rate: int) -> dict[str, Any]:
    np, signal, _ = _libs()
    y = x
    for b, a in k_weighting(rate):
        y = signal.lfilter(b, a, y, axis=0)
    weights = np.array(channel_weights(x.shape[1]))
    momentary = _block_powers(y, rate, 0.4, 0.1) @ weights
    short = _block_powers(y, rate, 3.0, 0.1) @ weights
    integrated = gated_mean(momentary, -10.0)
    lra = None
    if short.size:
        loud = _to_lufs(short)
        above = short[loud > ABS_GATE]
        if above.size:
            rel = _to_lufs(above.mean()) - 20.0
            kept = loud[(loud > ABS_GATE) & (loud > rel)]
            if kept.size:
                lra = float(np.percentile(kept, 95) - np.percentile(kept, 10))
    return {
        "integrated_lufs": _round(float(_to_lufs(integrated)) if integrated else None, 1),
        "momentary_max_lufs": _round(float(_to_lufs(momentary.max())) if momentary.size else None, 1),
        "short_term_max_lufs": _round(float(_to_lufs(short.max())) if short.size else None, 1),
        "loudness_range_lu": _round(lra, 1),
    }


def true_peak(x: Any, rate: int, chunk: int = 1 << 18, margin: int = 64) -> float:
    """Largest absolute value of the 4x oversampled signal (2x at 96 kHz, none from 192 kHz)."""
    np, signal, _ = _libs()
    factor = 4 if rate < 96000 else (2 if rate < 192000 else 1)
    if factor == 1:
        return float(np.max(np.abs(x))) if x.size else 0.0
    n = x.shape[0]
    peak = 0.0
    for c in range(x.shape[1]):
        col = x[:, c]
        for s in range(0, n, chunk):
            a, e = max(0, s - margin), min(n, s + chunk)
            b = min(n, e + margin)
            up = signal.resample_poly(col[a:b], factor, 1)
            lo = (s - a) * factor
            part = up[lo: lo + (e - s) * factor]
            if part.size:
                peak = max(peak, float(np.max(np.abs(part))))
    return peak


# ------------------------------------------------------------------ spectrum --

def spectrum(x: Any, rate: int) -> dict[str, Any]:
    np, signal, _ = _libs()
    mono = x.mean(axis=1)
    if mono.size < 256:
        return {"bands": [], "centroid_hz": None}
    freqs, psd = signal.welch(mono, fs=rate, nperseg=min(16384, mono.size))
    audible = (freqs >= 20) & (freqs <= min(20000, rate / 2))
    total = float(psd[audible].sum())
    bands = []
    for name, lo, hi in BANDS:
        if lo >= rate / 2:
            continue
        sel = (freqs >= lo) & (freqs < min(hi, rate / 2))
        energy = float(psd[sel].sum())
        share = energy / total if total > 0 else 0.0
        bands.append({"band": name, "from_hz": lo, "to_hz": hi, "share_pct": _round(100 * share, 1),
                      "rel_db": _round(10 * math.log10(share) if share > 0 else None, 1)})
    centroid = float((freqs[audible] * psd[audible]).sum() / total) if total > 0 else None
    return {"bands": bands, "centroid_hz": _round(centroid, 0)}


# ---------------------------------------------------------------- analysis --

def analyze(path: str | Path) -> dict[str, Any]:
    np = _libs()[0]
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no such file: {p}")
    x, rate, fmt = read_wav(p)
    frames, channels = x.shape
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    tp = true_peak(x, rate)
    rms = [float(np.sqrt(np.mean(x[:, c] ** 2))) if frames else 0.0 for c in range(channels)]
    rms_all = float(np.sqrt(np.mean(x ** 2))) if x.size else 0.0
    full_scale = 1.0 - 1.0 / 32768
    result: dict[str, Any] = {
        "file": str(p),
        "format": {**fmt, "duration_s": _round(frames / rate, 3)},
        "loudness": loudness(x, rate),
        "peak": {"sample_peak_dbfs": _round(_db(peak)), "true_peak_dbtp": _round(_db(tp)),
                 "clipped_samples": int(np.sum(np.abs(x) >= full_scale))},
        "level": {"rms_dbfs": [_round(_db(r)) for r in rms],
                  "crest_factor_db": _round(_db(peak / rms_all) if rms_all > 0 else None),
                  "dc_offset": [_round(float(np.mean(x[:, c])), 5) for c in range(channels)]},
        "spectrum": spectrum(x, rate),
    }
    if channels == 2:
        left, right = x[:, 0], x[:, 1]
        denom = math.sqrt(float(np.sum(left ** 2)) * float(np.sum(right ** 2)))
        mid, side = (left + right) / 2, (left - right) / 2
        m2, s2 = float(np.sum(mid ** 2)), float(np.sum(side ** 2))
        result["stereo"] = {"correlation": _round(float(np.sum(left * right)) / denom if denom > 0 else None),
                            "side_to_mid_db": _round(10 * math.log10(s2 / m2) if s2 > 0 and m2 > 0 else None, 1)}
    integrated = result["loudness"]["integrated_lufs"]
    tp_db = result["peak"]["true_peak_dbtp"]
    if integrated is not None:
        result["vs_targets"] = {name: {"gain_to_target_db": _round(lufs - integrated, 1),
                                       "true_peak_after_gain_dbtp": _round(tp_db + lufs - integrated, 1) if tp_db is not None else None,
                                       "true_peak_limit_dbtp": limit}
                                for name, lufs, limit in TARGETS}
    return result
