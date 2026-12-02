"""
Rendering tracks to audio and editing audio events (Windows, Cubase 15).

Checked in Cubase 15:
- Render in Place/Render renders the selected parts / events (Edit/Select All on Tracks, or Edit/Select Events
  under Cursor for one part) onto a new audio track '<name> (R)' and mutes the source. It uses the settings of
  Render in Place/Render Setup..., a custom-drawn window the bridge cannot read or change (Cubase's default:
  channel settings).
- Audio/Fade In to Cursor, Audio/Fade Out to Cursor, Audio/Remove Fades and Edit/Split at Cursor act on the
  selected event (only its track selected, Edit/Select Events under Cursor). With nothing selected Split at Cursor
  would cut every track: the event is looked up first and the other tracks are compared afterwards (Edit/Undo if
  they changed).
- Process/Gain, Normalize, Pitch Shift, Time Stretch ... open Direct Offline Processing, a custom-drawn window that
  applies its defaults at once and whose values cannot be set. So processing with values is done here instead: the
  event's audio (from the DAWproject export) is processed with numpy / scipy, written to the project's Audio
  folder and imported in the event's place (the original event is deleted first; Edit/Undo brings it back).
"""

from __future__ import annotations

import math
import re
import time
import zipfile
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import TempoMap
from cubase_ai_bridge.client import BridgeTimeout

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

PROCESS_OPS = ("gain_db", "normalize_db", "reverse", "pitch", "speed", "stretch", "lowpass_hz", "highpass_hz",
               "bitcrush", "downsample_hz", "chop", "break_edit", "fit_bars", "fit_bpm", "tape_stop", "tape_start", "quantize", "to_key", "tune",
               "denoise", "declick", "gate", "harmony", "double", "deess", "breaths", "shift_ms",
               "width", "mono_bass", "transient", "saturate", "reverse_reverb", "concert_pitch", "loudness", "formant", "dehum",
               "wobble", "pattern_gate", "autopan", "deplosive")
NEW_TRACK_OPS = ("harmony", "double", "reverse_reverb")  # a part to go beside the original: a new track unless replace=true
ACTIONS = ("fade", "split", "delete", "process", "split_silence")
EVENT_ACTIONS = ("mute", "unmute", "duplicate", "move")
RENDER_WINDOW = ("正在渲染", "Rendering")
DECLICK_S = 0.002
TICK_SLACK = 2  # ticks: DAWproject beat positions converted to ticks are a hair off
MAX_PROCESS_S = 600.0


class AudioEditError(ValueError):
    pass


def _libs() -> tuple[Any, Any]:
    from cubase_ai_bridge.analysis import _libs as libs

    np, signal, _ = libs()
    return np, signal


# ------------------------------------------------------------------- DSP --

def resample(x: Any, factor: float) -> Any:
    """x (frames x channels) at length * factor, by polyphase resampling (pitch and length change together)."""
    np, signal = _libs()
    n = max(1, round(len(x) * factor))
    if n == len(x):
        return x.copy()
    frac = Fraction(n, len(x)).limit_denominator(1000)
    y = signal.resample_poly(x, frac.numerator, frac.denominator, axis=0)
    if len(y) >= n:
        return y[:n]
    return np.concatenate([y, np.zeros((n - len(y), x.shape[1]))])


def stretch(x: Any, factor: float, n_fft: int = 2048, hop: int = 512) -> Any:
    """x at length * factor with the pitch kept: a phase vocoder per channel."""
    np, signal = _libs()
    if abs(factor - 1.0) < 1e-6:
        return x.copy()
    win = signal.get_window("hann", n_fft)
    out_len = max(1, round(len(x) * factor))
    channels = []
    for c in range(x.shape[1]):
        sig = np.concatenate([np.zeros(n_fft), x[:, c], np.zeros(n_fft + hop)])
        frames = np.lib.stride_tricks.sliding_window_view(sig, n_fft)[::hop] * win
        spec = np.fft.rfft(frames, axis=1)
        mags, angles = np.abs(spec), np.angle(spec)
        steps = np.arange(0, len(spec) - 1, 1.0 / factor)
        omega = 2 * np.pi * hop * np.arange(spec.shape[1]) / n_fft
        phase = angles[0].copy()
        y = np.zeros(len(steps) * hop + n_fft)
        wsum = np.zeros_like(y)
        for k, t in enumerate(steps):
            i = int(t)
            a = t - i
            mag = (1 - a) * mags[i] + a * mags[i + 1]
            frame = np.fft.irfft(mag * np.exp(1j * phase), n_fft)
            y[k * hop:k * hop + n_fft] += win * frame
            wsum[k * hop:k * hop + n_fft] += win * win
            d = angles[i + 1] - angles[i] - omega
            d -= 2 * np.pi * np.round(d / (2 * np.pi))
            phase += omega + d
        y = np.where(wsum > 1e-6, y / np.maximum(wsum, 1e-6), 0.0)
        start = round(n_fft * factor)
        seg = y[start:start + out_len]
        if len(seg) < out_len:
            seg = np.concatenate([seg, np.zeros(out_len - len(seg))])
        channels.append(seg)
    return np.stack(channels, axis=1)


def pitch_shift(x: Any, semitones: float) -> Any:
    """Pitch up / down by semitones, the length kept (stretch, then resample back)."""
    r = 2.0 ** (semitones / 12.0)
    y = stretch(x, r)
    return resample(y, len(x) / len(y))


def filtered(x: Any, rate: int, hz: float, kind: str) -> Any:
    np, signal = _libs()
    if not 10 <= hz < rate / 2:
        raise AudioEditError(f"{kind} frequency {hz} Hz: use 10 Hz .. {rate // 2 - 1} Hz")
    sos = signal.butter(4, hz, btype=kind, fs=rate, output="sos")
    return signal.sosfiltfilt(sos, x, axis=0)


def bitcrush(x: Any, bits: int) -> Any:
    np, _ = _libs()
    if not 2 <= bits <= 16:
        raise AudioEditError("bitcrush is 2..16 bits")
    q = 2.0 ** (bits - 1)
    return np.round(x * q) / q


def downsample(x: Any, rate: int, target: float) -> Any:
    """Sample-and-hold down to `target` Hz (aliasing on purpose, the lo-fi way); the file keeps its rate."""
    np, _ = _libs()
    if not 500 <= target < rate:
        raise AudioEditError(f"downsample to 500 .. {rate - 1} Hz")
    k = rate / float(target)
    idx = (np.floor(np.arange(len(x)) / k) * k).astype(int)
    return x[np.minimum(idx, len(x) - 1)]


def declick(seg: Any, rate: int) -> Any:
    np, _ = _libs()
    n = min(len(seg) // 2, max(1, int(rate * DECLICK_S)))
    if n < 2:
        return seg
    ramp = np.linspace(0.0, 1.0, n)[:, None]
    out = seg.copy()
    out[:n] *= ramp
    out[-n:] *= ramp[::-1]
    return out


TOKEN = re.compile(r"^(r?)(\d+)(?:\*(\d+))?(?:\^([+-]?\d+))?$|^[-.]$", re.I)


def chop(x: Any, rate: int, bounds: list[int], pattern: Any) -> tuple[Any, list[str]]:
    """Slices between sample bounds, played in the order of pattern: '1 2 3 3 - r4' (slice numbers from 1; '-'
    or '.' a slice of silence; r = reversed); '3*4' slice 3 fired 4 times inside its step (a roll, a stutter),
    '3^-12' slice 3 an octave down tape-style (cut or padded to its step), together 'r5*2^-7'. Every slice edge gets
    a 2 ms fade against clicks."""
    np, _ = _libs()
    tokens = pattern.split() if isinstance(pattern, str) else [str(t) for t in pattern]
    if not tokens:
        raise AudioEditError("chop needs a pattern such as '1 2 3 3 - 4 r2 1'")
    slices = [x[a:b] for a, b in zip(bounds, bounds[1:])]
    if not slices:
        raise AudioEditError("the event is shorter than one slice")
    parts, used = [], []
    for tok in tokens:
        m = TOKEN.match(tok)
        if not m:
            raise AudioEditError(f"chop pattern token {tok!r}: slice number (1..{len(slices)}), r<n> reversed, "
                                 "<n>*<k> a roll of k (2..16), <n>^<st> pitched (-24..24), '-' silence")
        if tok in ("-", "."):
            parts.append(np.zeros((len(slices[0]), x.shape[1])))
            used.append("-")
            continue
        n = int(m.group(2))
        if not 1 <= n <= len(slices):
            raise AudioEditError(f"chop slice {n}: the event has {len(slices)} slices")
        seg = slices[n - 1][::-1] if m.group(1) else slices[n - 1]
        step = len(slices[n - 1])
        if m.group(4):
            st = int(m.group(4))
            if not -24 <= st <= 24:
                raise AudioEditError(f"chop {tok!r}: pitch -24..24 semitones")
            seg = resample(seg, 2 ** (-st / 12))[:step]  # tape-style: down is longer (cut), up is shorter (padded)
            if len(seg) < step:
                seg = np.concatenate([seg, np.zeros((step - len(seg), x.shape[1]))])
        if m.group(3):
            k = int(m.group(3))
            if not 2 <= k <= 16:
                raise AudioEditError(f"chop {tok!r}: a roll of 2..16")
            sub = step // k
            piece = declick(seg[:sub], rate)
            seg = np.concatenate([piece] * k + [np.zeros((step - sub * k, x.shape[1]))])
        parts.append(declick(seg, rate))
        used.append(tok)
    return np.concatenate(parts, axis=0), used


def break_pattern(n: int, steps_per_bar: int, intensity: float = 0.5, seed: int = 1,
                  keep_downbeats: bool = True) -> tuple[list[str], dict[str, int]]:
    """A breakcore edit of n slices (steps_per_bar to a bar) as a chop pattern: each step its own slice, or - with
    chances growing with intensity 0..1 - the slice at the same place in another bar (the groove kept) or another
    slice of its bar, reversed, pitched (-12 / -7 / -5 / +5), or a gap; the bar's downbeat kept (keep_downbeats);
    every second bar ending in a roll on its backbeat (fired 2, 3, 4, 8 times: a snare roll rising). Seeded."""
    import random

    if not 0 <= intensity <= 1:
        raise AudioEditError("break_edit intensity is 0..1")
    rng = random.Random(int(seed))
    spb = max(1, int(steps_per_bar))
    bars = -(-n // spb)
    counts = {"swapped": 0, "reversed": 0, "pitched": 0, "gaps": 0, "rolls": 0}
    out: list[str] = []
    for i in range(n):
        pos, bar = i % spb, i // spb
        if keep_downbeats and pos == 0:
            out.append(str(i + 1))
            continue
        src = i
        if rng.random() < 0.35 * intensity:
            if bars > 1 and rng.random() < 0.5:
                other = rng.randrange(bars) * spb + pos
                src = other if other < n else i
            else:
                src = min(n - 1, bar * spb + rng.randrange(spb))
            counts["swapped"] += src != i
        if rng.random() < 0.08 * intensity:
            out.append("-")
            counts["gaps"] += 1
            continue
        tok = ("r" if rng.random() < 0.12 * intensity else "") + str(src + 1)
        counts["reversed"] += tok.startswith("r")
        if rng.random() < 0.1 * intensity:
            tok += "^" + str(rng.choice((-12, -7, -5, 5)))
            counts["pitched"] += 1
        out.append(tok)
    if intensity > 0 and spb >= 8:
        back = spb // 4  # beat 2: the backbeat snare
        for bar in range(1, bars, 2):
            if rng.random() > intensity:
                continue
            snare = bar * spb + back
            if snare >= n:
                continue
            for j, k in enumerate((2, 3, 4, 8)):
                i = bar * spb + spb - 4 + j
                if 0 <= i < n:
                    out[i] = f"{snare + 1}*{k}"
            counts["rolls"] += 1
    return out, counts


KEY_ALIASES = {"DB": "C#", "D#": "EB", "GB": "F#", "G#": "AB", "A#": "BB", "CB": "B", "FB": "E", "E#": "F", "B#": "C"}


def parse_key(text: str) -> tuple[int, str]:
    """'A minor', 'Am', 'F# major', 'Bb' -> (tonic pitch class, 'major' | 'minor')."""
    import re as _re

    from cubase_ai_bridge.harmony import NAMES

    m = _re.fullmatch(r"\s*([A-Ga-g])([#b]?)\s*(major|maj|minor|min|m)?\s*", str(text))
    if not m:
        raise AudioEditError(f"key {text!r}: a tonic and a mode, e.g. 'A minor', 'F# major', 'Ebm'")
    name = (m.group(1).upper() + m.group(2)).upper()
    name = KEY_ALIASES.get(name, name)
    tonic = [n.upper() for n in NAMES].index(name)
    mode = "minor" if (m.group(3) or "").lower() in ("minor", "min", "m") else "major"
    return tonic, mode


def key_shift(src_tonic: int, src_mode: str, dst_tonic: int, dst_mode: str) -> int:
    """Semitones (-6..+5) moving a key onto another; across modes through the relative major (A minor = C major)."""
    a = (src_tonic + 3) % 12 if src_mode == "minor" else src_tonic
    b = (dst_tonic + 3) % 12 if dst_mode == "minor" else dst_tonic
    d = (b - a) % 12
    return d - 12 if d > 5 else d


def nearest_in_scale(pitch: float, root: int, steps: tuple[int, ...]) -> int:
    pcs = {(root + st) % 12 for st in steps}
    cands = [k for k in range(int(pitch) - 2, int(pitch) + 3) if k % 12 in pcs]
    return min(cands, key=lambda k: abs(k - pitch)) if cands else int(round(pitch))


def tune_notes(x: Any, rate: int, scale: str, strength: float = 100.0) -> tuple[Any, dict[str, Any]]:
    """Pitch correction of a monophonic line: each detected note shifted toward the nearest scale pitch by
    strength %, its segment (with 15 ms either side) pitch-shifted and crossfaded back in; notes within 5 cents
    are left alone."""
    np, _ = _libs()
    from cubase_ai_bridge.audiomidi import melody
    from cubase_ai_bridge.compose import ComposeError
    from cubase_ai_bridge.midiedit import parse_scale

    try:
        root, steps = parse_scale(scale)
    except ComposeError as e:
        raise AudioEditError(str(e)) from None
    notes = melody(x, rate)
    if not notes:
        raise AudioEditError("tune: no notes found (tune works on one voice: a vocal or a solo line)")
    pad, fade = round(0.015 * rate), round(0.010 * rate)
    out = x.copy()
    before, shifted = [], 0
    for n in notes:
        target = nearest_in_scale(n["pitch"], root, steps)
        cents = (target - n["pitch"]) * 100
        before.append(abs(cents))
        move = cents * strength / 100.0
        if abs(move) < 5:
            continue
        a = max(0, round(n["start_s"] * rate) - pad)
        b = min(len(x), round(n["end_s"] * rate) + pad)
        if b - a < round(0.05 * rate):
            continue
        seg = pitch_shift(x[a:b], move / 100.0)
        w = np.ones(b - a)
        f = min(fade, (b - a) // 4)
        if f > 0:
            w[:f] = np.linspace(0.0, 1.0, f)
            w[-f:] = np.linspace(1.0, 0.0, f)
        out[a:b] = out[a:b] * (1 - w[:, None]) + seg[:b - a] * w[:, None]
        shifted += 1
    after_notes = melody(out, rate)
    after = [abs((nearest_in_scale(m["pitch"], root, steps) - m["pitch"]) * 100) for m in after_notes]
    info = {"notes": len(notes), "shifted": shifted,
            "mean_cents_off": [round(sum(before) / len(before), 1), round(sum(after) / len(after), 1) if after else None]}
    return out, info


def grid_error_ms(times: list[float], grid: list[float], window: float) -> float | None:
    """Mean distance (ms) of the onsets to their nearest grid point, those within `window` s of one."""
    import bisect

    if not times or len(grid) < 2:
        return None
    d = []
    for t in times:
        i = bisect.bisect_left(grid, t)
        near = min((abs(t - g) for g in grid[max(0, i - 1):i + 1]), default=None)
        if near is not None and near <= window:
            d.append(near)
    return round(1000 * sum(d) / len(d), 1) if d else None


def quantize_slices(x: Any, rate: int, grid: list[float], strength: float = 100.0, window: float = 0.5) -> tuple[Any, dict[str, Any]]:
    """Audio quantize by slices: every onset within window x the grid step of a grid point moves toward it by
    strength %, carrying its slice (2 ms before the onset to the next one); a slice that comes too close to the next
    is cut there with a 5 ms fade, a gap stays silent. The length stays."""
    np, _ = _libs()
    from cubase_ai_bridge.audiomidi import onsets

    if len(grid) < 2:
        raise AudioEditError("quantize: the event is shorter than two grid steps")
    step = float(np.median(np.diff(grid)))
    found = onsets(x, rate, "all", 0.05)
    if not found:
        raise AudioEditError("quantize: no onsets in the event")
    import bisect

    targets = []
    moved = 0
    for t in found:
        i = bisect.bisect_left(grid, t)
        g = min(grid[max(0, i - 1):i + 1], key=lambda v: abs(v - t))
        if abs(g - t) <= window * step:
            targets.append(t + (g - t) * strength / 100.0)
            moved += abs(g - t) > 0.0005
        else:
            targets.append(t)
    pre, fade = round(0.002 * rate), max(1, round(0.005 * rate))
    n = len(x)
    src_starts = [0] + [max(0, round(t * rate) - pre) for t in found]
    dst_starts = [0] + [max(0, round(t * rate) - pre) for t in targets]
    src_ends = src_starts[1:] + [n]
    out = np.zeros_like(x)
    for k in range(len(src_starts)):
        a, b, d = src_starts[k], src_ends[k], dst_starts[k]
        nxt = dst_starts[k + 1] if k + 1 < len(dst_starts) else n
        length = min(b - a, max(0, nxt - d) + fade, n - d)
        if length <= 0:
            continue
        piece = x[a:a + length].copy()
        if k > 0:
            ramp = np.linspace(0.0, 1.0, min(pre, length))
            piece[:len(ramp)] *= ramp[:, None] if piece.ndim == 2 else ramp
        if d + length >= nxt and k + 1 < len(dst_starts):
            m = min(fade, length)
            ramp = np.linspace(1.0, 0.0, m)
            piece[-m:] *= ramp[:, None] if piece.ndim == 2 else ramp
        out[d:d + length] += piece
    after = onsets(out, rate, "all", 0.05)
    info = {"onsets": len(found), "moved": moved,
            "grid_error_ms": [grid_error_ms(found, grid, window * step), grid_error_ms(after, grid, window * step)]}
    return out, info


def tape(x: Any, n: int, stop: bool) -> Any:
    """A tape stop over the last n samples (the speed falls linearly to 0, pitch with it; silence after), or a tape
    start over the first n (from 0 up to normal speed: the audio is pushed later by n / 2)."""
    np, _ = _libs()
    n = max(2, min(n, len(x)))
    i = np.arange(n, dtype=float)
    if stop:
        head = x[:len(x) - n]
        pos = (len(x) - n) + i - i * i / (2 * n)   # integral of the falling speed
    else:
        head = None
        pos = i * i / (2 * n)                      # integral of the rising speed
    lo = np.clip(np.floor(pos).astype(int), 0, len(x) - 1)
    hi = np.clip(lo + 1, 0, len(x) - 1)
    frac = (pos - np.floor(pos))[:, None]
    seg = x[lo] * (1 - frac) + x[hi] * frac
    if stop:
        return np.concatenate([head, seg], axis=0)
    rest = x[int(pos[-1]) + 1:]
    out = np.concatenate([seg, rest], axis=0)
    return out[:len(x)] if len(out) >= len(x) else np.concatenate([out, np.zeros((len(x) - len(out), x.shape[1]))])


def process(x: Any, rate: int, operations: list[dict[str, Any]], slice_bounds: Any = None,
            timing: dict[str, Any] | None = None) -> tuple[Any, list[str]]:
    """Apply operations in order; each is one {name: value} (see PROCESS_OPS). slice_bounds(grid) gives the chop
    slice edges in samples for a grid like '1/8'; timing has bars_s(n) (seconds of n bars from the event start),
    length_s(value) (seconds of a note value there) and bpm (the project tempo there) - the caller knows the tempo."""
    np, _ = _libs()
    timing = {} if timing is None else timing  # the caller's dict: an operation may leave lead_s in it

    def need(key: str, what: str) -> Any:
        if key not in timing:
            raise AudioEditError(f"{what} needs the project tempo")
        return timing[key]

    def refit(y: Any, factor: float, mode: str, label: str) -> tuple[Any, str]:
        if not 0.25 <= factor <= 4:
            raise AudioEditError(f"{label}: the length would change x{factor:.3f} (0.25..4 allowed)")
        if mode == "speed":
            return resample(y, factor), f"{label}: tape speed x{1 / factor:.3f} ({12 * math.log2(1 / factor):+.2f} st)"
        if mode != "stretch":
            raise AudioEditError("mode is 'stretch' (pitch kept) or 'speed' (tape: pitch follows)")
        return stretch(y, factor), f"{label}: stretched x{factor:.3f} (pitch kept)"
    done = []
    y = x
    for op in operations:
        if not isinstance(op, dict) or len(op) != 1:
            raise AudioEditError("each operation is one {name: value}, e.g. {'pitch': -3}")
        (name, value), = op.items()
        if name not in PROCESS_OPS:
            raise AudioEditError(f"unknown operation {name!r}: one of {', '.join(PROCESS_OPS)}")
        if name == "gain_db":
            y = y * 10 ** (float(value) / 20)
            done.append(f"gain {float(value):+.1f} dB")
        elif name == "normalize_db":
            peak = float(np.max(np.abs(y))) if len(y) else 0.0
            if peak > 0:
                y = y * (10 ** (float(value) / 20) / peak)
            done.append(f"normalized to {float(value):.1f} dBFS peak")
        elif name == "reverse":
            if value:
                y = y[::-1].copy()
                done.append("reversed")
        elif name == "pitch":
            spec = value if isinstance(value, dict) else {"semitones": value}
            st = float(spec.get("semitones", 0))
            if not -24 <= st <= 24:
                raise AudioEditError("pitch is -24..24 semitones")
            if spec.get("formant"):
                from cubase_ai_bridge.shaping import ShapingError, pitch_formant

                try:
                    y, _ = pitch_formant(y, rate, st)
                except ShapingError as e:
                    raise AudioEditError(str(e)) from None
                done.append(f"pitch {st:+g} st, formants kept (length kept)")
            else:
                y = pitch_shift(y, st)
                done.append(f"pitch {st:+g} st (length kept)")
        elif name == "speed":
            s = float(value)
            if not 0.25 <= s <= 4:
                raise AudioEditError("speed is 0.25..4 (0.5 = half speed, an octave down)")
            y = resample(y, 1.0 / s)
            done.append(f"speed x{s:g} (tape: pitch {12 * math.log2(s):+.2f} st)")
        elif name == "stretch":
            f = float(value)
            if not 0.25 <= f <= 4:
                raise AudioEditError("stretch is 0.25..4 (the new length / the old)")
            y = stretch(y, f)
            done.append(f"stretched x{f:g} (pitch kept)")
        elif name == "lowpass_hz":
            y = filtered(y, rate, float(value), "lowpass")
            done.append(f"low-pass {float(value):g} Hz")
        elif name == "highpass_hz":
            y = filtered(y, rate, float(value), "highpass")
            done.append(f"high-pass {float(value):g} Hz")
        elif name == "bitcrush":
            y = bitcrush(y, int(value))
            done.append(f"{int(value)}-bit")
        elif name == "downsample_hz":
            y = downsample(y, rate, float(value))
            done.append(f"sample-and-hold {float(value):g} Hz")
        elif name == "pattern_gate":
            from cubase_ai_bridge.motion import MotionError, pattern_gate

            spec = value if isinstance(value, dict) else {"pattern": value}
            if not spec.get("pattern"):
                raise AudioEditError("pattern_gate is {grid: '1/16', pattern: 'x-x- xx-x', depth_db: -60, fade_ms: 3}")
            if slice_bounds is None:
                raise AudioEditError("pattern_gate needs the tempo (its grid)")
            try:
                y, info = pattern_gate(y, rate, slice_bounds(spec.get("grid", "1/16"), len(y)), str(spec["pattern"]),
                                       float(spec.get("depth_db", -60)), float(spec.get("fade_ms", 3)))
            except MotionError as e:
                raise AudioEditError(str(e)) from None
            done.append(f"gated to {info['pattern']} on {spec.get('grid', '1/16')}: {info['played']} of {info['steps']} "
                        f"steps played, the rest {float(spec.get('depth_db', -60)):g} dB")
        elif name == "autopan":
            from cubase_ai_bridge.motion import MotionError, autopan

            spec = value if isinstance(value, dict) else ({} if value is None or value is True else {"rate": value})
            if slice_bounds is None:
                raise AudioEditError("autopan needs the tempo (its cycle is a note length)")
            cycle = str(spec.get("rate", "1 bar"))
            b = slice_bounds(cycle, len(y))
            try:
                y, info = autopan(y, rate, b[1] - b[0], float(spec.get("depth", 0.6)), str(spec.get("shape", "sine")),
                                  float(spec.get("phase_deg", 0)))
            except MotionError as e:
                raise AudioEditError(str(e)) from None
            done.append(f"auto-panned: one {info['shape']} cycle every {cycle} ({info['period_s']:g} s), "
                        f"{100 * info['depth']:g} % of the way out, the level kept")
        elif name == "wobble":
            from cubase_ai_bridge.motion import MotionError, wobble

            spec = value if isinstance(value, dict) else ({} if value is None or value is True else {"wow_cents": value})
            try:
                y, info = wobble(y, rate, float(spec.get("wow_cents", 15)), float(spec.get("wow_hz", 0.6)),
                                 float(spec.get("flutter_cents", 4)), float(spec.get("flutter_hz", 8)),
                                 float(spec.get("drift", 0.5)))
            except MotionError as e:
                raise AudioEditError(str(e)) from None
            done.append(f"wow and flutter: the pitch sways up to {info['peak_cents']:g} cents "
                        f"({info['wow_hz']:g} Hz wow, {info['flutter_hz']:g} Hz flutter), the length kept")
        elif name == "chop":
            if not isinstance(value, dict) or "pattern" not in value:
                raise AudioEditError("chop is {grid: '1/8', pattern: '1 2 3 3 - r4'}")
            if slice_bounds is None:
                raise AudioEditError("chop needs the tempo (slice grid)")
            bounds = slice_bounds(value.get("grid", "1/8"), len(y))
            y, used = chop(y, rate, bounds, value["pattern"])
            done.append(f"chopped into {len(bounds) - 1} x {value.get('grid', '1/8')}: {' '.join(used)}")
        elif name == "break_edit":
            spec = value if isinstance(value, dict) else ({} if value is None or value is True else {"intensity": value})
            if slice_bounds is None:
                raise AudioEditError("break_edit needs the tempo (its slice grid)")
            grid = spec.get("grid", "1/16")
            bounds = slice_bounds(grid, len(y))
            bar = slice_bounds("1 bar", len(y))
            step = bounds[1] - bounds[0] if len(bounds) > 1 else len(y)
            spb = max(1, round((bar[1] - bar[0]) / step)) if len(bar) > 1 else len(bounds) - 1
            tokens, counts = break_pattern(len(bounds) - 1, spb, float(spec.get("intensity", 0.5)),
                                           int(spec.get("seed", 1)), bool(spec.get("keep_downbeats", True)))
            y, _ = chop(y, rate, bounds, tokens)
            done.append(f"break edit on {grid} (intensity {float(spec.get('intensity', 0.5)):g}, seed "
                        f"{int(spec.get('seed', 1))}): {counts['swapped']} slices swapped, {counts['reversed']} reversed, "
                        f"{counts['pitched']} pitched, {counts['gaps']} gaps, {counts['rolls']} roll fills - as a chop "
                        f"pattern to change by hand: {' '.join(tokens)}")
        elif name == "fit_bars":
            spec = value if isinstance(value, dict) else {"bars": value}
            bars = float(spec.get("bars", 0))
            if bars <= 0:
                raise AudioEditError("fit_bars is a number of bars, or {bars, mode: 'stretch' | 'speed'}")
            target = need("bars_s", "fit_bars")(bars)
            y, text = refit(y, target * rate / len(y), str(spec.get("mode", "stretch")), f"fitted to {bars:g} bar(s)")
            done.append(text)
        elif name == "fit_bpm":
            spec = value if isinstance(value, dict) else {"from": value}
            src = float(spec.get("from", 0))
            if not 20 <= src <= 300:
                raise AudioEditError("fit_bpm is the audio's own tempo (20..300), or {from, mode}")
            bpm = need("bpm", "fit_bpm")
            y, text = refit(y, src / bpm, str(spec.get("mode", "stretch")), f"{src:g} -> {bpm:g} BPM")
            done.append(text)
        elif name == "quantize" and isinstance(value, dict) and value.get("to_track"):
            strength = float(value.get("strength", 100))
            window_ms = float(value.get("window_ms", 40))
            if not 0 < strength <= 100 or not 1 <= window_ms <= 200:
                raise AudioEditError("quantize to a track is {to_track, band: low | mid | high | all, strength 1-100, "
                                     "window_ms 1-200}")
            grid = need("onsets_of", "quantize to a track")(str(value["to_track"]), str(value.get("band", "all")))
            if len(grid) < 2:
                raise AudioEditError(f"quantize: {value['to_track']!r} has fewer than two onsets over this event")
            step = float(np.median(np.diff(grid)))
            y, info = quantize_slices(y, rate, grid, strength, min(0.5, window_ms / 1000 / max(step, 1e-6)))
            e0, e1 = info["grid_error_ms"]
            done.append(f"quantized to {value['to_track']}'s onsets at {strength:g} %: {info['moved']} of "
                        f"{info['onsets']} onsets moved, mean distance to them {e0} -> {e1} ms")
        elif name == "quantize":
            spec = value if isinstance(value, dict) else {"grid": value}
            strength = float(spec.get("strength", 100))
            window = float(spec.get("window", 0.5))
            swing = float(spec.get("swing", 50))
            if not 0 < strength <= 100 or not 0 < window <= 0.5 or not 50 <= swing <= 75:
                raise AudioEditError("quantize is a grid ('1/16'), or {grid, strength 1-100, window 0-0.5 of a step, "
                                     "swing 50-75}")
            grid = need("grid_s", "quantize")(spec.get("grid", "1/16"), len(y) / rate, swing)
            y, info = quantize_slices(y, rate, grid, strength, window)
            e0, e1 = info["grid_error_ms"]
            done.append(f"quantized to {spec.get('grid', '1/16')}{f' swung {swing:g} %' if swing > 50 else ''} at "
                        f"{strength:g} %: {info['moved']} of {info['onsets']} onsets moved, mean distance to the grid "
                        f"{e0} -> {e1} ms")
        elif name == "to_key":
            from cubase_ai_bridge.musical import key as audio_key

            dst = parse_key(str(value))
            found = audio_key(y, rate, timing.get("bpm"))
            if not found or not found.get("key"):
                raise AudioEditError("to_key: no clear key in this audio (drums, noise): give pitch in semitones instead")
            shift = key_shift(found["tonic"], found["mode"], *dst)
            if shift:
                y = pitch_shift(y, float(shift))
            done.append(f"{found['key']} -> {str(value).strip()}: pitch {shift:+d} st (length kept)")
        elif name == "tune":
            spec = value if isinstance(value, dict) else {"scale": value}
            strength = float(spec.get("strength", 100))
            if not spec.get("scale") or not 0 < strength <= 100:
                raise AudioEditError("tune is a scale ('A minor'), or {scale, strength 1-100}")
            y, info = tune_notes(y, rate, str(spec["scale"]), strength)
            c0, c1 = info["mean_cents_off"]
            done.append(f"tuned to {spec['scale']} at {strength:g} %: {info['shifted']} of {info['notes']} notes shifted, "
                        f"mean distance to the scale {c0} -> {c1} cents")
        elif name in ("denoise", "declick", "gate", "harmony", "double"):
            from cubase_ai_bridge import audiofx as FX

            spec = value if isinstance(value, dict) else {}
            try:
                if name == "denoise":
                    if not isinstance(value, dict) and (value is not True and value is not None):
                        spec = {"amount_db": value}
                    y, info = FX.denoise(y, rate, float(spec.get("amount_db", 12)), float(spec.get("sensitivity", 1.5)))
                    done.append(f"denoised: the noise {info['noise_down_db']} dB down in the quietest "
                                f"{info['learned_from_s']} s it was learned from, the loudest parts {info['loud_change_db']:+} dB")
                elif name == "declick":
                    if not isinstance(value, dict) and (value is not True and value is not None):
                        spec = {"sensitivity": value}
                    y, info = FX.remove_clicks(y, rate, float(spec.get("sensitivity", 1.5)))
                    done.append(f"declicked: {info['clicks_found']} click(s) bridged, {info['clicks_left']} found afterwards"
                                + (f" (at {', '.join(f'{t:g}' for t in info['at_s'])} s)" if info["at_s"] else ""))
                elif name == "gate":
                    if not isinstance(value, dict) and (value is not True and value is not None):
                        spec = {"threshold_db": value}
                    y, info = FX.gate(y, rate, spec.get("threshold_db"), float(spec.get("floor_db", -80)),
                                      float(spec.get("attack_ms", 2)), float(spec.get("hold_ms", 60)),
                                      float(spec.get("release_ms", 120)))
                    done.append(f"gated below {info['threshold_db']} dB: {info['gated_parts']} quiet part(s), "
                                f"{info['gated_pct']} % of the time, down to {float(spec.get('floor_db', -80)):g} dB")
                elif name == "harmony":
                    if not isinstance(value, dict):
                        spec = {"interval": value if (value is not True and value is not None) else 3}
                    scale = spec.get("scale")
                    if not scale:
                        from cubase_ai_bridge.musical import key as audio_key

                        found = audio_key(y, rate, timing.get("bpm"))
                        if not found or not found.get("key"):
                            raise AudioEditError("harmony: no clear key in this audio: give {interval, scale: 'A minor'}")
                        scale = found["key"]
                    y, info = FX.harmony(y, rate, str(scale), int(spec.get("interval", 3)),
                                         float(spec.get("keep_between", 0.0)), bool(spec.get("formant", True)))
                    done.append(f"harmony a {info['interval']} in {scale}: {info['shifted']} of {info['notes']} notes, "
                                f"{info['on_target']} heard on the target pitch afterwards")
                else:
                    if not isinstance(value, dict) and (value is not True and value is not None):
                        spec = {"delay_ms": value}
                    y, info = FX.double(y, rate, float(spec.get("delay_ms", 20)), float(spec.get("depth_ms", 2)))
                    done.append(f"double: delay wandering {info['delay_ms'][0]}..{info['delay_ms'][1]} ms, "
                                f"detuned up to {info['detune_cents']} cents (pan it opposite the original)")
            except FX.AudioFxError as e:
                raise AudioEditError(str(e)) from None
        elif name in ("deess", "breaths"):
            from cubase_ai_bridge import vocal as VO

            spec = value if isinstance(value, dict) else {}
            try:
                if name == "deess":
                    if not isinstance(value, dict) and (value is not True and value is not None):
                        spec = {"freq": value}
                    y, info = VO.deess(y, rate, float(spec.get("freq", 5500)), float(spec.get("threshold_db", -12)),
                                       float(spec.get("reduction_db", 8)))
                    b0, b1 = info["band_p99_db"]
                    done.append(f"de-essed above {float(spec.get('freq', 5500)):g} Hz: {info['events']} sibilant(s) "
                                f"turned down (at most {info['max_cut_db']} dB), the band's loudest 1 % {b0} -> {b1} dB")
                else:
                    if not isinstance(value, dict) and (value is not True and value is not None):
                        spec = {"reduction_db": value}
                    y, info = VO.reduce_breaths(y, rate, float(spec.get("reduction_db", 10)))
                    done.append(f"breaths: {info['breaths']} turned down by {float(spec.get('reduction_db', 10)):g} dB "
                                f"({info['seconds']} s)" + (f" at {', '.join(f'{t:g}' for t in info['at_s'])} s" if info["at_s"] else ""))
            except VO.VocalError as e:
                raise AudioEditError(str(e)) from None
        elif name == "shift_ms":
            from cubase_ai_bridge.phase import shifted

            ms = float(value)
            if not -100 <= ms <= 100:
                raise AudioEditError("shift_ms is -100..100 (negative: earlier)")
            n = round(ms / 1000 * rate)
            y = shifted(y, n)
            done.append(f"moved {abs(n)} samples {'later' if n > 0 else 'earlier'} ({ms:+.3f} ms, the length kept)")
        elif name in ("width", "mono_bass", "transient", "saturate", "reverse_reverb"):
            from cubase_ai_bridge import shaping as SH

            try:
                if name == "width":
                    y, info = SH.width(y, float(value))
                    a, b = info["side_to_mid_db"]
                    done.append(f"width x{float(value):g}: side vs mid {a} -> {b} dB"
                                + (" (the source is mono: nothing to widen)" if info["mono_source"] else ""))
                elif name == "mono_bass":
                    hz = 120.0 if (value is True or value is None) else float(value)
                    y, info = SH.mono_bass(y, rate, hz)
                    a, b = info["side_below_db"]
                    done.append(f"low end mono below {hz:g} Hz: its side level {a} -> {b} dB")
                elif name == "transient":
                    spec = value if isinstance(value, dict) else {}
                    y, info = SH.transient(y, rate, float(spec.get("attack_db", 0)), float(spec.get("sustain_db", 0)))
                    (a0, a1), (s0, s1) = info["attacks_db"], info["sustain_db"]
                    done.append(f"transients: attacks {a0} -> {a1} dB, sustain {s0} -> {s1} dB")
                elif name == "saturate":
                    spec = value if isinstance(value, dict) else {"drive_db": 6 if (value is True or value is None) else value}
                    kind = str(spec.get("type", "tape"))
                    y, info = SH.saturate(y, rate, float(spec.get("drive_db", 6)), kind)
                    done.append(f"saturated ({kind}, drive {float(spec.get('drive_db', 6)):g} dB): "
                                f"{info['distortion_pct']} % of the energy is new, the level kept")
                else:
                    secs = 1.5 if (value is True or value is None) else float(value)
                    y, info = SH.reverse_reverb(y, rate, secs)
                    timing["lead_s"] = info["lead_s"]
                    done.append(f"reverse reverb: a {secs:g} s swell into the sound, starting {info['lead_s']} s earlier")
            except SH.ShapingError as e:
                raise AudioEditError(str(e)) from None
        elif name == "deplosive":
            from cubase_ai_bridge.plosive import PlosiveError, remove_plosives

            spec = value if isinstance(value, dict) else ({} if value is None or value is True else {"cut_hz": value})
            try:
                y, info = remove_plosives(y, rate, float(spec.get("cut_hz", 120)), float(spec.get("sensitivity", 1.0)))
            except PlosiveError as e:
                raise AudioEditError(str(e)) from None
            if info["pops"]:
                done.append(f"{info['pops']} plosive pop(s) high-passed at {float(spec.get('cut_hz', 120)):g} Hz "
                            f"(at {', '.join(f'{t:g}' for t in info['at_s'][:10])} s; their low band "
                            f"{', '.join(f'{d:+g}' for d in info['low_down_db'][:10])} dB)")
            else:
                done.append("no plosive pop found (nothing changed by deplosive)")
        elif name == "dehum":
            from cubase_ai_bridge.hum import HumError, remove_hum

            base = None if value is None or value is True or value == "auto" else value
            try:
                y, info = remove_hum(y, rate, None if base is None else float(base))
            except (HumError, ValueError) as e:
                raise AudioEditError(str(e)) from None
            gone = ", ".join(f"{h['hz']:g}" for h in info["harmonics"])
            done.append(f"{info['mains']:g} Hz hum (at {info['hum_hz']:g} Hz) notched out at {gone} Hz: "
                        f"{info['removed']} of {len(info['harmonics'])} lines gone")
        elif name == "formant":
            from cubase_ai_bridge.shaping import ShapingError, formant_shift

            try:
                y, info = formant_shift(y, rate, float(value))
            except ShapingError as e:
                raise AudioEditError(str(e)) from None
            done.append(f"formants moved {float(value):+g} st (x{info['ratio']}), the pitch kept")
        elif name == "loudness":
            from cubase_ai_bridge.analysis import loudness as measure_loudness

            target = float(value)
            if not -40 <= target <= -5:
                raise AudioEditError("loudness is the target LUFS, -40..-5 (e.g. -18 for a vocal take)")
            before = measure_loudness(y, rate)["integrated_lufs"]
            if before is None or not math.isfinite(before):
                raise AudioEditError("loudness: the event is too short or silent to measure")
            y = y * 10 ** ((target - before) / 20)
            after = measure_loudness(y, rate)["integrated_lufs"]
            done.append(f"loudness {before:.1f} -> {after:.1f} LUFS ({target - before:+.1f} dB)")
        elif name == "concert_pitch":
            from cubase_ai_bridge.shaping import detect_tuning

            target = 440.0 if (value is True or value is None) else float(value)
            if not 415 <= target <= 466:
                raise AudioEditError("concert_pitch is the A4 to tune to, 415..466 Hz (440 default)")
            found = detect_tuning(y, rate)
            if not found or found["agreement"] < 0.5:
                raise AudioEditError("concert_pitch: no clear tuning in this audio (drums, noise, or out-of-tune "
                                     "parts disagree): give pitch in semitones instead")
            move = 1200 * math.log2(target / found["a4_hz"])
            if abs(move) < 1.0:
                done.append(f"tuned already: A4 = {found['a4_hz']} Hz ({move:+.1f} cents from {target:g})")
            else:
                y = pitch_shift(y, move / 100)
                done.append(f"A4 = {found['a4_hz']} Hz -> {target:g} Hz: {move:+.1f} cents (length kept; "
                            f"{found['peaks']} spectral peaks, agreement {found['agreement']})")
        elif name in ("tape_stop", "tape_start"):
            secs = need("length_s", name)(value if value not in (None, True) else "1/2")
            y = tape(y, round(secs * rate), name == "tape_stop")
            done.append(f"{name.replace('_', ' ')} over {secs:.2f} s")
    peak = float(np.max(np.abs(y))) if len(y) else 0.0
    if peak > 1.0:
        done.append(f"peak {20 * math.log10(peak):+.1f} dBFS (written as float: no clipping in the file)")
    return y, done


def write_wav(path: Path, x: Any, rate: int) -> None:
    np, _ = _libs()
    from scipy.io import wavfile

    wavfile.write(str(path), rate, x.astype(np.float32))


# ------------------------------------------------------------ Cubase side --

class AudioEditOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.compose import ComposeOps

        self.pm = pm
        self.desk = pm.desk
        self.compose = ComposeOps(pm)
        self.media = self.compose.media
        self.arr = self.compose.arr
        self.Error = self.compose.Error

    # ------------------------------------------------------------ helpers --

    def _channel(self, ops: Any, track: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        mixer = self.compose._mixer(ops)
        ch = self.compose._find(mixer, track)
        if ch is None:
            raise self.Error(f"no track {track!r}", [m["name"] for m in mixer if m["type"] != "output"])
        return ch, mixer

    def _clips(self, dp: Any) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for t in dp.tracks:  # several tracks (or lanes) of one name: all their events
            out.setdefault(t["name"], []).extend(c for c in t["clips"] if c["end"] is not None)
        return out

    def _event(self, exp: dict[str, Any], name: str, at: int) -> dict[str, Any]:
        # DAWproject positions are beats: as ticks they come out a hair off (36480.001 for bar 20)
        clips = [c for c in self._clips(exp["dp"]).get(name, []) if c["start"] - TICK_SLACK <= at < c["end"] - TICK_SLACK]
        tempo = exp["tempo"]
        if not clips:
            raise self.Error(f"no event on {name!r} at {tempo.position(at)}",
                             [[tempo.position(c["start"]), tempo.position(c["end"])] for c in self._clips(exp["dp"]).get(name, [])][:30])
        if len(clips) > 1:
            raise self.Error(f"{len(clips)} events overlap at {tempo.position(at)} on {name!r}: give a position where only one is")
        return clips[0]

    def _grid_s(self, tempo: TempoMap, grid: Any, s: int, sec0: float, dur: float, swing: float = 50.0) -> list[float]:
        """The project's grid (from the bar the event starts in) as seconds from the event start, over the event;
        swing 50..75 delays every second step by (swing - 50) / 50 of a step (an MPC's swing)."""
        step = self._length(tempo, grid, s)
        if step <= 0:
            raise self.Error(f"quantize grid {grid!r}")
        bar = int(tempo.position(s).split(".")[0])
        t = tempo.bar_start(bar)
        out = []
        k = 0
        while True:
            sec = tempo.ticks_to_seconds(t + (step * (swing - 50) / 50 if k % 2 else 0)) - sec0
            if sec > dur + 1e-6:
                break
            half = (tempo.ticks_to_seconds(t + step) - tempo.ticks_to_seconds(t)) / 2
            if sec >= -half:  # a point just before the event still pulls an onset at its very start
                out.append(sec)
            t += step
            k += 1
        return out

    def _position(self, tempo: TempoMap, value: Any) -> int:
        from cubase_ai_bridge.automation import AutomationError, position_ticks

        try:
            return round(position_ticks(tempo, value))
        except AutomationError as e:
            raise self.Error(str(e)) from None

    def _length(self, tempo: TempoMap, value: Any, at: int) -> int:
        from cubase_ai_bridge.automation import AutomationError, length_ticks

        try:
            return round(length_ticks(tempo, value, at))
        except AutomationError as e:
            raise self.Error(str(e)) from None

    def _select_event(self, ops: Any, ch: dict[str, Any], mixer: list[dict[str, Any]], tempo: TempoMap, at: int) -> None:
        ops.run_command("Edit/Select None")
        self.compose._select(ops, ch, mixer)
        ops.set_transport(position=tempo.position(at))
        ops.run_command("Edit/Select Events under Cursor")
        time.sleep(0.25)

    def _run(self, ops: Any, command: str, why: str) -> None:
        known = {d.hwnd for d in self.desk.dialogs()}
        ops.run_command(command, confirm=True)
        time.sleep(0.4)
        d = next((d for d in self.desk.dialogs() if d.hwnd not in known and d.buttons), None)
        if d is not None:
            raise self.pm._pending(d, why)

    def _others_unchanged(self, before: dict[str, list[dict[str, Any]]], after: dict[str, list[dict[str, Any]]],
                          name: str) -> list[str]:
        def sig(cs: list[dict[str, Any]]) -> list[tuple[int, int]]:
            return sorted((round(c["start"]), round(c["end"])) for c in cs)

        return [t for t in set(before) | set(after) if t != name and sig(before.get(t, [])) != sig(after.get(t, []))]

    def _placed(self, ops: Any, track: str, file: str, start: int) -> dict[str, Any] | None:
        clips = self._clips(self.arr._exports(ops)["dp"]).get(track, [])
        return next((c for c in clips if abs(round(c["start"]) - start) <= 2 and file in (c.get("files") or [])), None)

    # -------------------------------------------------------------- parts --

    def _parts(self, ops: Any, exp: dict[str, Any], ch: dict[str, Any]) -> list[dict[str, Any]]:
        """The track's parts / events: DAWproject clips, or (MIDI tracks) the event boundaries around its notes."""
        clips = self._clips(exp["dp"]).get(ch["name"])
        if clips:
            return clips
        if ch["type"] == "midi" and exp.get("midi"):
            mt = next((t for t in exp["midi"]["tracks"] if t["name"] == ch["name"]), None)
            starts = [n["start"] for n in mt["notes"]] if mt else []
            if starts:
                return [{"start": a, "end": b, "files": []} for a, b in self.arr.part_spans(ops, ch["id"], exp["tempo"], starts)]
        return []

    def event(self, track: str, at: Any, action: str, to: Any = None, count: int = 1, dry_run: bool = False) -> dict[str, Any]:
        """Mute / unmute, duplicate (count copies right after it, like Edit/Duplicate) or move (to a position) the part
        or event of `track` under `at` - on any track type."""
        if action not in EVENT_ACTIONS:
            raise self.Error(f"action is one of {', '.join(EVENT_ACTIONS)}")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("editing parts needs Cubase 15.0.20+ (mixer tree)")
        t0 = time.monotonic()
        ch, mixer = self._channel(ops, track)
        cursor = ops.transport().get("position")
        exp = self.arr._exports(ops)
        tempo = exp["tempo"]
        at_tick = self._position(tempo, at)
        parts = self._parts(ops, exp, ch)
        hits = [p for p in parts if p["start"] - TICK_SLACK <= at_tick < p["end"] - TICK_SLACK]
        if len(hits) != 1:
            raise self.Error(f"{'several parts overlap' if hits else 'no part'} on {ch['name']!r} at {tempo.position(at_tick)}",
                             [[tempo.position(p["start"]), tempo.position(p["end"])] for p in parts][:30])
        s, e = round(hits[0]["start"]), round(hits[0]["end"])
        info: dict[str, Any] = {"track": ch["name"], "action": action, "part": [tempo.position(s), tempo.position(e)]}
        want: list[tuple[int, int]] = []
        if action == "duplicate":
            if not 1 <= int(count) <= 64:
                raise self.Error("count is 1..64")
            want = [(s + k * (e - s), e + k * (e - s)) for k in range(1, int(count) + 1)]
            info["copies"] = [[tempo.position(a), tempo.position(b)] for a, b in want]
        elif action == "move":
            if to is None:
                raise self.Error("move needs to (a bar like 9 or a position)")
            dest = self._position(tempo, to)
            want = [(dest, dest + e - s)]
            info["to"] = [tempo.position(dest), tempo.position(dest + e - s)]
        if dry_run:
            return {**info, "dry_run": "nothing was changed"}
        before = self._fingerprint(exp, ch["name"])
        in_dawproject = bool(self._clips(exp["dp"]).get(ch["name"]))
        try:
            self._select_event(ops, ch, mixer, tempo, (s + e) // 2)
            if action in ("mute", "unmute"):
                self._run(ops, "Edit/Mute Events" if action == "mute" else "Edit/Unmute Events", action)
            elif action == "duplicate":
                for _ in want:
                    self._run(ops, "Edit/Duplicate", "duplicating")  # the copy is selected: the next one follows it
            else:
                ops.set_transport(position=tempo.position(want[0][0]))
                self._run(ops, "Edit/Move to Cursor", "moving")
        finally:
            if cursor:
                ops.set_transport(position=cursor)
        after_exp = self.arr._exports(ops)
        after = self._fingerprint(after_exp, ch["name"])
        moved = sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))
        if moved:
            ops.run_command("Edit/Undo")
            raise self.Error(f"other tracks changed too ({', '.join(moved)}): the edit was undone (Edit/Undo)")
        now = self._parts(ops, after_exp, ch)
        sig = self._sig(now)
        if action == "move":
            # the start: an audio event keeps its length in seconds, so under another tempo its end tick moves
            ok = any(abs(want[0][0] - x) <= TICK_SLACK for x, _ in sig)
            if not (s < want[0][1] and want[0][0] < e):
                ok = ok and not any(abs(x - s) <= 1 for x, _ in sig)  # gone from where it was
        elif action == "duplicate":
            ok = all(any(abs(a - x) <= 1 and abs(b - y) <= 1 for x, y in sig) for a, b in want)
        else:
            target = next((p for p in now if abs(round(p["start"]) - s) <= 1), None)
            if in_dawproject:  # the DAWproject export keeps muted clips (enable=false)
                ok = target is not None and bool(target.get("muted")) == (action == "mute")
            else:  # a muted part of a MIDI track drops out of the MIDI export
                ok = (target is None) == (action == "mute")
        info["parts_now"] = [[tempo.position(a), tempo.position(b)] for a, b in sig][:40]
        info.update(verified=ok, ok=ok, took_s=round(time.monotonic() - t0, 1))
        return info

    @staticmethod
    def _sig(parts: list[dict[str, Any]]) -> list[tuple[int, int]]:
        return sorted((round(p["start"]), round(p["end"])) for p in parts)

    def _fingerprint(self, exp: dict[str, Any], skip: str) -> dict[str, Any]:
        """Every other track's clips (DAWproject) and MIDI notes: what an edit of one part must leave alone."""
        out: dict[str, Any] = {n: self._sig(c) for n, c in self._clips(exp["dp"]).items() if n != skip}
        for t in (exp.get("midi") or {}).get("tracks", []):
            if t["name"] != skip:
                out[f"{t['name']} (notes)"] = sorted((round(n["start"]), n["key"]) for n in t["notes"])
        return out

    # ------------------------------------------------------------- render --

    def render(self, track: str, bar: Any = None, timeout: float = 300.0) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("rendering needs Cubase 15.0.20+ (the mixer tree finds the new track)")
        t0 = time.monotonic()
        ch, mixer = self._channel(ops, track)
        if ch["type"] in ("output", "fx", "group", "vca"):
            raise self.Error(f"{ch['name']!r} is a {ch['type']} channel: render a track with parts or events")
        cursor = ops.transport().get("position")
        tempo, _ = self.arr.tempo_map(ops)
        known = {m["id"] for m in mixer}
        ops.run_command("Edit/Select None")
        self.compose._select(ops, ch, mixer)
        if bar is not None:
            ops.set_transport(position=tempo.position(self._position(tempo, bar)))
            ops.run_command("Edit/Select Events under Cursor")
        else:
            ops.run_command("Edit/Select All on Tracks")
        time.sleep(0.25)
        known_d = {d.hwnd for d in self.desk.dialogs()}
        ops.run_command("Render in Place/Render")
        deadline = time.monotonic() + timeout
        new: list[dict[str, Any]] = []
        seen_progress = False
        while time.monotonic() < deadline:
            time.sleep(0.3)
            fresh = [d for d in self.desk.dialogs() if d.hwnd not in known_d]
            busy = [d for d in fresh if d.title.startswith(RENDER_WINDOW)]
            asks = [d for d in fresh if d.buttons and not all(b.strip() in ("中断", "Abort", "取消", "Cancel") for b in d.buttons)]
            if asks:
                raise self.pm._pending(asks[0], f"rendering {ch['name']}")
            seen_progress = seen_progress or bool(busy)
            if busy:
                continue  # Cubase holds the script while it renders: ask only once the progress window is gone
            try:
                new = [m for m in self.compose._mixer(ops) if m["id"] not in known]
            except BridgeTimeout:
                continue
            if new:
                break
            if not busy and not new and time.monotonic() - t0 > 6 and not seen_progress:
                break
        if cursor:
            ops.set_transport(position=cursor)
        if not new:
            raise self.Error(f"no rendered track appeared for {ch['name']!r} (nothing selected to render at "
                             f"{'bar ' + str(bar) if bar is not None else 'any bar'}?)")
        names = [m["name"] for m in new]
        read = self.arr.read(tracks=names + [ch["name"]], notes="none", markers=False)
        rows: dict[str, dict[str, Any]] = {}
        for t in read["tracks"]:  # a track may come as several lane entries of the same name
            rows.setdefault(t["name"], {"clips": []})["clips"] += t.get("clips") or []
        result: dict[str, Any] = {
            "ok": True, "source": ch["name"], "rendered_tracks": names,
            "events": {n: rows.get(n, {}).get("clips", []) for n in names},
            "settings": "Cubase's Render Setup (Render in Place/Render Setup...; default: channel settings)",
        }
        src = rows.get(ch["name"], {}).get("clips", [])
        if any(c.get("muted") for c in src):
            result["source_muted"] = [c["start"] for c in src if c.get("muted")]
        result["took_s"] = round(time.monotonic() - t0, 1)
        return result

    # --------------------------------------------------------------- edit --

    def edit(self, track: str, at: Any, action: str, fade_in: Any = None, fade_out: Any = None,
             remove_fades: bool = False, positions: list[Any] | None = None, operations: list[dict[str, Any]] | None = None,
             replace: bool | None = None, dry_run: bool = False, silence: dict[str, Any] | None = None) -> dict[str, Any]:
        if action not in ACTIONS:
            raise self.Error(f"action is one of {', '.join(ACTIONS)}")
        if replace is None:  # a harmony or a double goes beside the original
            replace = not any(isinstance(op, dict) and set(op) & set(NEW_TRACK_OPS) for op in operations or [])
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("editing audio needs Cubase 15.0.20+ (mixer tree)")
        t0 = time.monotonic()
        ch, mixer = self._channel(ops, track)
        if ch["type"] != "audio" and action in ("fade", "process", "split_silence"):
            raise self.Error(f"{ch['name']!r} is a {ch['type']} track: fades and processing are for audio events")
        cursor = ops.transport().get("position")
        needs_audio = action in ("process", "split_silence")
        exp = self.arr._exports(ops, keep_files=needs_audio)
        quiet: list[tuple[int, int]] = []
        try:
            tempo = exp["tempo"]
            at_tick = self._position(tempo, at)
            ev = self._event(exp, ch["name"], at_tick)
            before = self._clips(exp["dp"])
            info = {"track": ch["name"], "event": [tempo.position(ev["start"]), tempo.position(ev["end"])],
                    "file": (ev.get("files") or [None])[0]}
            if action == "process":
                return self._process(ops, ch, mixer, exp, ev, operations or [], replace, dry_run, info, t0)
            if action == "split_silence":
                from cubase_ai_bridge.silence import find_silences

                opts = dict(silence or {})
                x, rate = self._event_audio(exp, ev)
                found = find_silences(x, rate, opts.get("threshold_db"), float(opts.get("min_silence_s", 0.3)),
                                      float(opts.get("pad_s", 0.05)))
                sec0 = tempo.ticks_to_seconds(ev["start"])
                quiet = [(round(tempo.seconds_to_ticks(sec0 + a)), round(tempo.seconds_to_ticks(sec0 + b)))
                         for a, b in found["silences"]]
                info["threshold_db"] = found["threshold_db"]
                if not quiet:
                    raise self.Error(f"no silence of {opts.get('min_silence_s', 0.3)} s or more in this event "
                                     f"(threshold {found['threshold_db']} dB)", info)
        finally:
            if needs_audio:
                for f in exp["files"]:
                    try:
                        Path(f).unlink()
                    except OSError:
                        pass
        try:
            if action == "fade":
                result = self._fade(ops, ch, mixer, tempo, ev, fade_in, fade_out, remove_fades, dry_run, info)
            elif action == "split":
                result = self._split(ops, ch, mixer, tempo, ev, positions or [], dry_run, info)
            elif action == "split_silence":
                s0, e0 = round(ev["start"]), round(ev["end"])
                cuts = sorted({t for a, b in quiet for t in (a, b) if s0 + 1 < t < e0 - 1})
                result = self._split(ops, ch, mixer, tempo, ev, [tempo.position(t) for t in cuts], dry_run, info)
                result["action"] = "split_silence"
                result["silences"] = [[tempo.position(a), tempo.position(b)] for a, b in quiet]
                result["delete"] = bool((silence or {}).get("delete"))
                if result["delete"] and not dry_run:
                    for a, b in quiet:
                        self._select_event(ops, ch, mixer, tempo, (a + b) // 2)
                        self._run(ops, "Edit/Delete", "deleting a silent piece")
            else:
                result = {**info, "action": "delete"}
                if not dry_run:
                    self._select_event(ops, ch, mixer, tempo, at_tick)
                    self._run(ops, "Edit/Delete", "deleting the event")
            if dry_run:
                return {**result, "dry_run": "nothing was changed"}
        finally:
            if cursor:
                ops.set_transport(position=cursor)
        after_exp = self.arr._exports(ops)
        after = self._clips(after_exp["dp"])
        moved = self._others_unchanged(before, after, ch["name"])
        if moved:
            self.pm._ops().run_command("Edit/Undo")
            raise self.Error(f"other tracks changed too ({', '.join(moved)}): the edit was undone (Edit/Undo)")
        result.update(self._check(action, result, after.get(ch["name"], []), tempo, ev))
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result.get("verified", True) is not False
        return result

    def _fade(self, ops: Any, ch: dict[str, Any], mixer: list[dict[str, Any]], tempo: TempoMap, ev: dict[str, Any],
              fade_in: Any, fade_out: Any, remove: bool, dry_run: bool, info: dict[str, Any]) -> dict[str, Any]:
        if fade_in is None and fade_out is None and not remove:
            raise self.Error("give fade_in and / or fade_out (a length like '1/8', '1/2', '1 bar'), or remove_fades=true")
        s, e = round(ev["start"]), round(ev["end"])
        steps: list[tuple[str, int | None]] = []
        want: dict[str, float] = {}
        if remove:
            steps.append(("Audio/Remove Fades", None))
            want.update(fade_in_s=0.0, fade_out_s=0.0)
        if fade_in is not None:
            n = self._length(tempo, fade_in, s)
            if not 0 < n < e - s:
                raise self.Error(f"fade_in {fade_in!r} does not fit the event ({tempo.position(s)}..{tempo.position(e)})")
            steps.append(("Audio/Fade In to Cursor", s + n))
            want["fade_in_s"] = tempo.ticks_to_seconds(s + n) - tempo.ticks_to_seconds(s)
        if fade_out is not None:
            n = self._length(tempo, fade_out, e)
            if not 0 < n < e - s:
                raise self.Error(f"fade_out {fade_out!r} does not fit the event")
            steps.append(("Audio/Fade Out to Cursor", e - n))
            want["fade_out_s"] = tempo.ticks_to_seconds(e) - tempo.ticks_to_seconds(e - n)
        result = {**info, "action": "fade", "want": {k: round(v, 3) for k, v in want.items()}}
        if dry_run:
            return result
        self._select_event(ops, ch, mixer, tempo, (s + e) // 2)
        for command, pos in steps:
            if pos is not None:
                ops.set_transport(position=tempo.position(pos))
            self._run(ops, command, "fading")
        return result

    def _split(self, ops: Any, ch: dict[str, Any], mixer: list[dict[str, Any]], tempo: TempoMap, ev: dict[str, Any],
               positions: list[Any], dry_run: bool, info: dict[str, Any]) -> dict[str, Any]:
        if not positions:
            raise self.Error("split needs positions (bars like 3 or 3.5, or 'bar. beat. 16th. tick')")
        s, e = round(ev["start"]), round(ev["end"])
        ticks = sorted({self._position(tempo, p) for p in positions})
        outside = [tempo.position(t) for t in ticks if not s < t < e]
        if outside:
            raise self.Error(f"split positions outside the event {info['event']}: {outside}")
        result = {**info, "action": "split", "at": [tempo.position(t) for t in ticks]}
        if dry_run:
            return result
        for t in ticks:
            self._select_event(ops, ch, mixer, tempo, t)
            self._run(ops, "Edit/Split at Cursor", "splitting")
        return result

    def _check(self, action: str, result: dict[str, Any], clips: list[dict[str, Any]], tempo: TempoMap,
               ev: dict[str, Any]) -> dict[str, Any]:
        s, e = round(ev["start"]), round(ev["end"])
        inside = [c for c in clips if round(c["start"]) < e and round(c["end"]) > s]
        if action == "delete":
            gone = not any(round(c["start"]) == s and round(c["end"]) == e for c in clips)
            return {"verified": gone}
        if action in ("split", "split_silence"):
            edges = sorted({round(c["start"]) for c in inside} | {round(c["end"]) for c in inside})
            want = sorted({tempo.parse_position(p) for p in result["at"]})
            if not result.get("delete"):
                want = sorted(set(want) | {s, e})
            ok = all(any(abs(x - w) <= TICK_SLACK for x in edges) for w in want)
            if result.get("delete"):  # the silent pieces are gone
                mids = [(tempo.parse_position(a) + tempo.parse_position(b)) // 2 for a, b in result["silences"]]
                ok = ok and not any(round(c["start"]) <= m < round(c["end"]) for m in mids for c in inside)
            return {"verified": ok, "events_now": [[tempo.position(c["start"]), tempo.position(c["end"])] for c in inside][:60]}
        if action == "fade":
            c = next((c for c in inside if abs(round(c["start"]) - s) <= 1), None)
            if c is None:
                return {"verified": False, "read_back": "the event is no longer there"}
            got = {k: c.get(k, 0.0) for k in result["want"]}
            ok = all(abs(got[k] - v) <= 0.02 for k, v in result["want"].items())
            return {"verified": ok, "read_back": got}
        return {}

    # ------------------------------------------------------------ process --

    def _onsets_of(self, ops: Any, name: str, band: str, s: int, e: int, tempo: TempoMap, sec0: float) -> list[float]:
        """Another track's onsets over [s, e) in seconds from sec0: an audio track's hits in `band`, a note track's
        note starts."""
        ch = self.compose._find(self.compose._mixer(ops), name)
        if ch is None:
            raise AudioEditError(f"quantize: no track {name!r}")
        if ch["type"] == "audio":
            from cubase_ai_bridge.audiomidi import BANDS, AudioMidiOps

            if band not in BANDS:
                raise AudioEditError(f"quantize band is one of {', '.join(BANDS)}")
            ticks = AudioMidiOps(self.pm).hits(ops, ch["name"], s, e, band)
        else:
            content = self.arr.track_content(ops, ch["name"], with_parts=False)
            ticks = sorted({n["start"] for n in content["notes"] if s <= n["start"] < e})
        return [tempo.ticks_to_seconds(t) - sec0 for t in ticks]

    def _event_audio(self, exp: dict[str, Any], ev: dict[str, Any]) -> tuple[Any, int]:
        """The audio an event plays (its source file from the DAWproject export, from its offset, its length)."""
        from cubase_ai_bridge.analysis import read_wav

        if not ev.get("files"):
            raise self.Error("the event has no audio file in the DAWproject export")
        if ev.get("stretched"):
            raise self.Error("the event is time-stretched in Cubase: render it first")
        with zipfile.ZipFile(exp["files"][0]) as z:
            member = next((n for n in z.namelist() if n.startswith("audio/") and Path(n).name == ev["files"][0]), None)
            if member is None:
                raise self.Error(f"{ev['files'][0]} is not in the DAWproject export")
            raw = z.read(member)
        tmp = self.arr._temp(".wav")
        tmp.write_bytes(raw)
        try:
            x, rate, _ = read_wav(tmp)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        a = max(0, round(float(ev.get("source_offset_s") or 0.0) * rate))
        length = float(ev.get("audio_s") or 0.0)
        b = len(x) if length <= 0 else min(len(x), a + round(length * rate))
        return x[a:b], rate

    def _process(self, ops: Any, ch: dict[str, Any], mixer: list[dict[str, Any]], exp: dict[str, Any], ev: dict[str, Any],
                 operations: list[dict[str, Any]], replace: bool, dry_run: bool, info: dict[str, Any],
                 t0: float) -> dict[str, Any]:
        np, _ = _libs()
        from cubase_ai_bridge.analysis import read_wav

        if not operations:
            raise self.Error("process needs operations, e.g. [{'speed': 0.8}, {'lowpass_hz': 4000}, {'bitcrush': 10}]")
        if ev.get("stretched"):
            raise self.Error("the event is time-stretched / warped in Cubase: process its source file instead "
                             "(or render it first)")
        if not ev.get("files"):
            raise self.Error("the event has no audio file in the DAWproject export")
        tempo = exp["tempo"]
        dawp = Path(exp["files"][0])
        with zipfile.ZipFile(dawp) as z:
            member = next((n for n in z.namelist() if n.startswith("audio/") and Path(n).name == ev["files"][0]), None)
            if member is None:
                raise self.Error(f"{ev['files'][0]} is not in the DAWproject export")
            raw = z.read(member)
        if not member.casefold().endswith((".wav", ".wave")):
            raise self.Error(f"{Path(member).name}: only WAV sources can be processed")
        tmp = self.arr._temp(".wav")
        tmp.write_bytes(raw)
        try:
            x, rate, _ = read_wav(tmp)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        s, e = round(ev["start"]), round(ev["end"])
        offset = float(ev.get("source_offset_s") or 0.0)
        length = float(ev.get("audio_s") or (tempo.ticks_to_seconds(e) - tempo.ticks_to_seconds(s)))
        a = max(0, round(offset * rate))
        b = min(len(x), a + round(length * rate))
        seg = x[a:b]
        if len(seg) < rate * 0.01:
            raise self.Error("the event holds less than 10 ms of audio")
        if len(seg) / rate > MAX_PROCESS_S:
            raise self.Error(f"the event is longer than {MAX_PROCESS_S:.0f} s: split it first")
        sec0 = tempo.ticks_to_seconds(s)

        def slice_bounds(grid: Any, n: int) -> list[int]:
            step = self._length(tempo, grid, s)
            if step <= 0:
                raise self.Error(f"chop grid {grid!r}")
            out, t = [0], s + step
            while True:
                pos = round((tempo.ticks_to_seconds(t) - sec0) * rate)
                if pos >= n - 1:
                    break
                out.append(pos)
                t += step
            out.append(n)
            return out

        entry = tempo._bar_entry(s)
        bar_ticks = entry[2] * 4 * 480 / entry[3]
        timing = {
            "bars_s": lambda n: tempo.ticks_to_seconds(s + round(n * bar_ticks)) - sec0,
            "length_s": lambda v: tempo.ticks_to_seconds(s + self._length(tempo, v, s)) - sec0,
            "bpm": round(tempo.bpm_at(s), 3),
            "grid_s": lambda v, dur, swing=50.0: self._grid_s(tempo, v, s, sec0, dur, swing),
            "onsets_of": lambda name, band: self._onsets_of(ops, name, band, s, e, tempo, sec0),
        }
        try:
            y, done = process(seg, rate, operations, slice_bounds, timing)
        except AudioEditError as err:
            raise self.Error(str(err)) from None
        new_s = len(y) / rate
        at = s  # where the new audio starts: earlier when an effect leads into the event (a reverse reverb)
        lead = float(timing.get("lead_s") or 0.0)
        if lead:
            if sec0 - lead < 0:
                raise self.Error(f"the result starts {lead:.2f} s before the event - before the project start: "
                                 "move the event later first")
            sec0 -= lead
            at = round(tempo.seconds_to_ticks(sec0))
        end_tick = round(tempo.seconds_to_ticks(sec0 + new_s))
        result: dict[str, Any] = {**info, "action": "process", "applied": done,
                                  "length_s": [round(len(seg) / rate, 3), round(new_s, 3)],
                                  "new_event": [tempo.position(at), tempo.position(end_tick)], "replace": replace}
        if ev.get("fade_in_s") or ev.get("fade_out_s"):
            result["fades"] = "the event's fades are applied again to the new event"
        if dry_run:
            return {**result, "dry_run": "nothing was changed"}
        folder = self.pm.project_folder() / "Audio"
        folder.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^\w\-]+", "_", Path(ev["files"][0]).stem)[:40] or "audio"
        path = folder / f"{stem}_ai{int(time.time()) % 10**6}.wav"
        write_wav(path, y, rate)
        result["file"] = str(path)
        cursor = ops.transport().get("position")
        target = ch
        try:
            if replace:
                self._select_event(ops, ch, mixer, tempo, (s + e) // 2)
                self._run(ops, "Edit/Delete", "deleting the original event")
            else:
                present = self.compose._mixer(ops)
                known = {m["id"] for m in present}
                names = {m["name"] for m in present}
                name = next(n for n in (f"{ch['name']} edit" + (f" {k}" if k > 1 else "") for k in range(1, 100))
                            if n not in names)
                self.pm.add_track("audio", name)
                fresh = [m for m in self.compose._mixer(ops) if m["id"] not in known and m["type"] == "audio"]
                if len(fresh) != 1:
                    raise self.Error("the new audio track for the processed file did not appear", {"file": str(path)})
                target = fresh[0]  # by object: its name may not have taken
            imported = self.media.import_audio(str(path), channel=target["name"], position=tempo.position(at))
            # import_audio's own check (the next event boundary moved) misses an event that ends where the next
            # one starts: look for the file's event in the export instead
            placed = self._placed(ops, target["name"], path.name, at)
            if placed is None:
                if replace:
                    ops.run_command("Edit/Undo")  # nothing was imported: this takes the deletion back
                raise self.Error("the processed file was not imported" + (" (the deleted event is back)" if replace else ""),
                                 imported)
            fade_in, fade_out = ev.get("fade_in_s"), ev.get("fade_out_s")
            if fade_in or fade_out:
                mixer2 = self.compose._mixer(ops)
                self._select_event(ops, target, mixer2, tempo, (at + end_tick) // 2)
                if fade_in:
                    ops.set_transport(position=tempo.position(round(tempo.seconds_to_ticks(sec0 + fade_in))))
                    self._run(ops, "Audio/Fade In to Cursor", "fading")
                if fade_out:
                    ops.set_transport(position=tempo.position(round(tempo.seconds_to_ticks(sec0 + new_s - fade_out))))
                    self._run(ops, "Audio/Fade Out to Cursor", "fading")
        finally:
            if cursor:
                ops.set_transport(position=cursor)
        hit = self._placed(ops, target["name"], path.name, at)
        got_s = (hit.get("audio_s") or tempo.ticks_to_seconds(hit["end"]) - sec0) if hit is not None else None
        result["verified"] = got_s is not None and abs(got_s - new_s) < 0.02
        if hit is None:
            result["read_back"] = "no event of the new file at the start position"
        result["track"] = target["name"]
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result["verified"]
        return result
