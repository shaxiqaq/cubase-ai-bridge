"""
Clean-up and generated parts for audio events (numpy / scipy), used by cubase_edit_audio's process operations.
Each function takes frames x channels float audio and returns (new audio, measurements of what it did):

- denoise: spectral gating against a noise profile learned from the quietest tenth of the audio (it needs a pause
  or two to learn from); the noise in those quiet frames and the level of the loudest quarter are measured before
  and after.
- remove_clicks: single spikes in the second difference (far above the level around them and on either side, so
  not a drum hit's rough start) are cut out and bridged with a cubic spline; counted again afterwards.
- gate: the quiet parts (below a threshold between the noise floor and the material) turned down, with look-ahead,
  hold and release.
- harmony: a diatonic harmony of one voice: every detected note pitch-shifted onto the scale tone an interval away;
  breaths and consonants between notes are left out. The notes of the result are detected again and compared.
- double: an artificial double: the voice through a slowly wandering delay (delay_ms +- depth_ms), which also
  detunes it by a few cents.
"""

from __future__ import annotations

import math
from typing import Any


class AudioFxError(ValueError):
    pass


def _libs() -> tuple[Any, Any]:
    from cubase_ai_bridge.analysis import _libs as libs

    np, signal, _ = libs()
    return np, signal


def _db(v: float) -> float:
    return round(10 * math.log10(max(v, 1e-30)), 1)


# --------------------------------------------------------------- denoise --

def _stft(x: Any, rate: int, n: int) -> Any:
    _, signal = _libs()
    return signal.stft(x.T, fs=rate, nperseg=n, noverlap=3 * n // 4, window="hann")[2]  # channels x bins x frames


def denoise(x: Any, rate: int, amount_db: float = 12.0, sensitivity: float = 1.5) -> tuple[Any, dict[str, Any]]:
    np, signal = _libs()
    from scipy.ndimage import maximum_filter, median_filter

    if not 3 <= amount_db <= 40:
        raise AudioFxError("denoise amount_db is 3..40 (how far the noise goes down)")
    if not 0.5 <= sensitivity <= 4:
        raise AudioFxError("denoise sensitivity is 0.5..4 (higher takes more away, quiet detail included)")
    n = 2048 if rate <= 48000 else 4096
    z = _stft(x, rate, n)
    power = (np.abs(z) ** 2).mean(axis=0)  # bins x frames, the channels together
    energy = power.sum(axis=0)
    frames = len(energy)
    if frames < 40:
        raise AudioFxError("denoise needs at least about a second of audio")
    order = np.argsort(energy)
    quiet, loud = order[:max(5, frames // 10)], order[-max(5, frames // 4):]
    gap = _db(float(energy[loud].mean()) / max(float(energy[quiet].mean()), 1e-30))
    if gap < 10:
        raise AudioFxError(f"denoise: no quiet stretch to learn the noise from (the quietest tenth is only {gap} dB "
                           "below the loudest quarter); the event needs a pause, or use highpass_hz / lowpass_hz")
    noise = np.sqrt(power[:, quiet].mean(axis=1))
    floor = 10 ** (-amount_db / 20)
    ratio = sensitivity * noise[:, None] / np.maximum(np.sqrt(power), 1e-12)
    gain = np.sqrt(np.clip(1.0 - ratio ** 2, 0.0, 1.0))
    # a 3x3 median takes out lone noise bins (the 'musical noise'); widening by a bin either side keeps a partial's
    # window side lobes (averaging instead would pull the partials themselves down)
    gain = np.maximum(maximum_filter(median_filter(np.maximum(gain, floor), size=(3, 3)), size=(3, 1)), floor)
    y = signal.istft(z * gain[None], fs=rate, nperseg=n, noverlap=3 * n // 4, window="hann")[1].T
    y = y[:len(x)] if len(y) >= len(x) else np.concatenate([y, np.zeros((len(x) - len(y), x.shape[1]))])
    after = (np.abs(_stft(y, rate, n)) ** 2).mean(axis=0).sum(axis=0)
    m = min(len(after), frames)
    q, lo = quiet[quiet < m], loud[loud < m]
    info = {"noise_down_db": _db(float(energy[q].mean()) / max(float(after[q].mean()), 1e-30)),
            "loud_change_db": _db(float(after[lo].mean()) / max(float(energy[lo].mean()), 1e-30)),
            "learned_from_s": round(len(quiet) * (n // 4) / rate, 2), "quiet_vs_loud_db": -gap}
    return y, info


# ----------------------------------------------------------------- clicks --

CLICK_MAX_S = 0.002


def find_clicks(x: Any, rate: int, sensitivity: float = 1.5) -> list[tuple[int, int]]:
    """Sample ranges [a, b) of clicks: the second difference more than 10 / sensitivity times the median level of
    the ~40 ms around it and of the 1-10 ms on either side (a drum hit stays rough after its first sample, a click
    stands alone), at most 2 ms long, and not an edge the waveform repeats a period on (a saw wave's)."""
    np, _ = _libs()
    from scipy.ndimage import median_filter

    n = len(x)
    if n < 64:
        return []
    d2 = np.zeros(n)
    d2[1:-1] = np.abs(x[2:] - 2 * x[1:-1] + x[:-2]).max(axis=1)
    block = 256
    nb = -(-n // block)
    padded = np.concatenate([d2, np.full(nb * block - n, np.nan)]).reshape(nb, block)
    level = median_filter(np.nan_to_num(np.nanmedian(padded, axis=1)), size=9, mode="nearest")
    thr = np.maximum(np.repeat(level, block)[:n] * 10.0 / sensitivity, 1e-4)
    hits = np.flatnonzero(d2 > thr)
    if not len(hits):
        return []
    gap = max(2, round(0.0005 * rate))
    groups, start, prev = [], hits[0], hits[0]
    for h in hits[1:]:
        if h - prev > gap:
            groups.append((start, prev))
            start = h
        prev = h
    groups.append((start, prev))
    near, far = round(0.001 * rate), round(0.010 * rate)
    out = []
    for a, b in groups:
        peak = float(d2[a:b + 1].max())
        a, b = max(0, a - 3), min(n, b + 4)
        if b - a > CLICK_MAX_S * rate:
            continue
        # a drum hit or a noisy passage stays rough after its first sample; a click stands alone: it has to stand
        # out from the 1-10 ms on either side too
        sides = [d2[max(0, a - far):max(0, a - near)], d2[min(n, b + near):min(n, b + far)]]
        local = max((float(np.median(s)) for s in sides if len(s)), default=0.0)
        if peak <= local * 10.0 / sensitivity:
            continue
        out.append((int(a), int(b)))
    return _drop_periodic(x, out, rate)


def _drop_periodic(x: Any, clicks: list[tuple[int, int]], rate: int) -> list[tuple[int, int]]:
    """Without the waveform's own edges: a saw or pulse wave jumps once a period, and the slope (first difference)
    of the ~1 ms around such an edge matches (correlation 0.9+) the slope 1-25 ms earlier or later; a click adds a
    spike nothing near repeats. The slope, not the wave: a loud smooth tone under a click would match itself."""
    np, _ = _libs()
    from numpy.lib.stride_tricks import sliding_window_view

    n = len(x)
    pad, near, far = max(8, round(0.0005 * rate)), max(2, round(0.001 * rate)), round(0.025 * rate)
    out = []
    for a, b in clicks:
        lo, hi = max(1, a - pad), min(n, b + pad)
        ch = 0
        if x.ndim == 2 and x.shape[1] > 1:
            ch = int(np.argmax(np.abs(np.diff(x[lo - 1:hi], axis=0)).max(axis=0)))
        v = x[:, ch] if x.ndim == 2 else x
        s0, s1 = max(1, lo - far), min(n, hi + far)
        slope = np.diff(v[s0 - 1:s1])
        seg = slope[lo - s0:hi - s0]
        seg = seg - seg.mean()
        norm = float(np.sqrt((seg * seg).sum()))
        if norm <= 0 or len(slope) < len(seg) + 2 * near:
            out.append((a, b))
            continue
        win = sliding_window_view(slope, len(seg))
        win = win - win.mean(axis=1, keepdims=True)
        corr = (win @ seg) / (np.sqrt((win * win).sum(axis=1)) * norm + 1e-30)
        lags = np.abs(np.arange(len(corr)) - (lo - s0))
        if float(corr[lags >= near].max(initial=0.0)) < 0.9:
            out.append((a, b))
    return out


def remove_clicks(x: Any, rate: int, sensitivity: float = 1.5) -> tuple[Any, dict[str, Any]]:
    np, _ = _libs()
    from scipy.interpolate import CubicSpline

    if not 0.25 <= sensitivity <= 4:
        raise AudioFxError("declick sensitivity is 0.25..4 (higher finds smaller clicks)")
    clicks = find_clicks(x, rate, sensitivity)
    y = x.copy()
    k = max(8, round(0.0007 * rate))
    for a, b in clicks:
        left = np.arange(max(0, a - k), a)
        right = np.arange(b, min(len(x), b + k))
        if len(left) < 2 or len(right) < 2:
            continue
        xs = np.concatenate([left, right])
        span = np.arange(a, b)
        for c in range(x.shape[1]):
            y[span, c] = CubicSpline(xs, x[xs, c])(span)
    info = {"clicks_found": len(clicks), "clicks_left": len(find_clicks(y, rate, sensitivity)),
            "at_s": [round(a / rate, 3) for a, _ in clicks[:20]]}
    return y, info


# ------------------------------------------------------------------- gate --

def gate(x: Any, rate: int, threshold_db: float | None = None, floor_db: float = -80.0, attack_ms: float = 2.0,
         hold_ms: float = 60.0, release_ms: float = 120.0) -> tuple[Any, dict[str, Any]]:
    np, _ = _libs()
    hop = max(1, round(rate * 0.0025))
    win = hop * 4
    mono = np.abs(x).max(axis=1) if x.ndim == 2 else np.abs(x)
    if len(mono) < win * 8:
        raise AudioFxError("gate needs at least about 0.1 s of audio")
    frames = np.lib.stride_tricks.sliding_window_view(np.concatenate([mono, np.zeros(win)]) ** 2, win)[::hop]
    level = 10 * np.log10(np.maximum(frames.mean(axis=1), 1e-15))
    live = level[level > -140]
    if not len(live):
        raise AudioFxError("gate: the audio is silent")
    p10, p90 = (float(v) for v in np.percentile(live, [10, 90]))
    if threshold_db is None:
        if p90 - p10 < 12:
            raise AudioFxError(f"gate: no quiet parts to take out (the level varies only {p90 - p10:.0f} dB); "
                               "give threshold_db")
        thr = p10 + max(6.0, 0.3 * (p90 - p10))
    else:
        thr = float(threshold_db)
    if not -120 <= floor_db <= 0:
        raise AudioFxError("gate floor_db is -120..0 (how far the quiet parts go down)")
    is_open = np.zeros(len(level), dtype=bool)
    state, held = False, 0
    hold = max(1, round(hold_ms / 1000 * rate / hop))
    for i, v in enumerate(level):
        if v > thr:
            state, held = True, hold
        elif state and v < thr - 4:
            held -= 1
            if held <= 0:
                state = False
        is_open[i] = state
    ahead = round((attack_ms / 1000 * rate + win / 2) / hop)  # open early enough for the attack to come through
    if ahead > 0:
        shifted = is_open.copy()
        for k in range(1, ahead + 1):
            shifted[:-k] |= is_open[k:]
        is_open = shifted
    target = np.where(is_open, 0.0, float(floor_db))
    up = (-floor_db) / max(1.0, attack_ms / 1000 * rate / hop)
    down = (-floor_db) / max(1.0, release_ms / 1000 * rate / hop)
    g = np.empty_like(target)
    cur = target[0]
    for i, t in enumerate(target):
        cur = min(t, cur + up) if t > cur else max(t, cur - down)
        g[i] = cur
    centres = np.arange(len(g)) * hop + win / 2
    gain = 10 ** (np.interp(np.arange(len(x)), centres, g) / 20)
    y = x * gain[:, None]
    closed = g < -6
    runs = int(np.count_nonzero(np.diff(closed.astype(int)) == 1) + (1 if closed[0] else 0))
    info = {"threshold_db": round(thr, 1), "gated_pct": round(100 * float(np.mean(closed)), 1), "gated_parts": runs,
            "levels_db": {"floor_p10": round(p10, 1), "material_p90": round(p90, 1)}}
    return y, info


# ---------------------------------------------------------------- harmony --

INTERVALS = {2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh", 8: "octave"}


def harmony(x: Any, rate: int, scale: str, interval: int = 3, keep_between: float = 0.0,
            formant: bool = True) -> tuple[Any, dict[str, Any]]:
    np, _ = _libs()
    from cubase_ai_bridge.audioedit import nearest_in_scale, pitch_shift
    from cubase_ai_bridge.audiomidi import melody
    from cubase_ai_bridge.compose import ComposeError
    from cubase_ai_bridge.midiedit import parse_scale, scale_shift

    interval = int(interval)
    if abs(interval) not in INTERVALS:
        raise AudioFxError("harmony interval is a diatonic step count: 3 = a third up, -3 = a third down, 2..8 / -2..-8")
    if not 0 <= keep_between <= 1:
        raise AudioFxError("harmony keep_between is 0..1 (how much of the breaths and consonants between notes stays)")
    try:
        root, steps = parse_scale(scale)
    except ComposeError as e:
        raise AudioFxError(str(e)) from None
    notes = melody(x, rate)
    if not notes:
        raise AudioFxError("harmony: no notes found (it works on one voice: a vocal or a solo line)")
    degrees = interval - 1 if interval > 0 else interval + 1
    pad, fade = round(0.015 * rate), round(0.010 * rate)
    out = x * keep_between
    plan = []
    for n in notes:
        target = scale_shift(nearest_in_scale(n["pitch"], root, steps), degrees, root, steps)
        a = max(0, round(n["start_s"] * rate) - pad)
        b = min(len(x), round(n["end_s"] * rate) + pad)
        if b - a < round(0.05 * rate):
            continue
        shift = float(target - n["pitch"])
        if formant and abs(shift) <= 12:
            from cubase_ai_bridge.shaping import pitch_formant

            seg = pitch_formant(x[a:b], rate, shift)[0]  # the voice's colour stays
        else:
            seg = pitch_shift(x[a:b], shift)
        w = np.ones(b - a)
        f = min(fade, (b - a) // 4)
        if f > 0:
            w[:f] = np.linspace(0.0, 1.0, f)
            w[-f:] = np.linspace(1.0, 0.0, f)
        out[a:b] = out[a:b] * (1 - w[:, None]) + seg[:b - a] * w[:, None]
        plan.append((n["start_s"], n["end_s"], target))
    heard = melody(out, rate)
    hits = 0
    for s, e, target in plan:
        mid = (s + e) / 2
        got = next((m for m in heard if m["start_s"] <= mid < m["end_s"]), None)
        if got is not None and abs(got["pitch"] - target) < 0.35:
            hits += 1
    name = INTERVALS[abs(interval)] + (" up" if interval > 0 else " down")
    info = {"interval": name, "notes": len(notes), "shifted": len(plan), "on_target": f"{hits} of {len(plan)}"}
    return out, info


# ----------------------------------------------------------------- double --

def double(x: Any, rate: int, delay_ms: float = 20.0, depth_ms: float = 2.0, seed: int = 7) -> tuple[Any, dict[str, Any]]:
    np, _ = _libs()
    from scipy.interpolate import CubicSpline

    if not 5 <= delay_ms <= 60 or not 0 <= depth_ms <= min(10.0, delay_ms - 1):
        raise AudioFxError("double delay_ms is 5..60 and depth_ms 0..10 (below the delay)")
    n = len(x)
    spacing = 0.6 * rate
    knots = np.random.default_rng(seed).uniform(-1.0, 1.0, size=int(n / spacing) + 4)
    lfo = np.clip(CubicSpline(np.arange(len(knots)) * spacing, knots)(np.arange(n)), -1.0, 1.0)
    delay = (delay_ms + depth_ms * lfo) * rate / 1000.0
    pos = np.arange(n) - delay
    y = np.stack([np.interp(pos, np.arange(n), x[:, c], left=0.0, right=0.0) for c in range(x.shape[1])], axis=1)
    speed = 1.0 - np.gradient(delay)
    cents = 1200 * np.log2(np.clip(speed, 0.5, 2.0))
    info = {"delay_ms": [round(float(delay.min()) * 1000 / rate, 1), round(float(delay.max()) * 1000 / rate, 1)],
            "detune_cents": round(float(np.max(np.abs(cents))), 1)}
    return y, info
