"""
Song map of an audio file - a reference to arrange after: tempo, the bar grid, sections with letters for the ones
that come back (A B A B ...), and how loud, bright, wide and busy each section is.

Bars: the beat phase where a pulse at the tempo lines up best with the onsets, the downbeat among the four beats
where the low band (the kick) rises most and the harmony changes most. Per bar: pitch-class profile (harmony),
energy in ten log-spaced bands (timbre), K-weighted loudness, onset density. Sections: the boundaries where the
bars before and after differ most (a checkerboard kernel along the bar self-similarity matrix, Foote 2000), at
least MIN_SECTION bars apart, snapped to the phrase grid (2 bars) when the novelty there is nearly as high. Letters:
sections whose harmony, timbre and loudness match share one; a section with an earlier one's harmony but another
arrangement or level gets its letter with a mark (A').
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

MIN_SECTION = 4
SAME_HARMONY, SAME_TIMBRE = 0.93, 0.9
HARMONY_BARS = 4
CHORD_FIT = 0.5
BANDS_HZ = (40, 80, 160, 320, 640, 1280, 2560, 5120, 10240, 16000)


def _np() -> Any:
    import numpy as np

    return np


def beat_phase(env: Any, hop_s: float, bpm: float) -> float:
    """Seconds of the first beat: the phase whose pulse train meets the most onset energy."""
    np = _np()
    period = 60.0 / bpm / hop_s
    best, best_phase = -1.0, 0.0
    for phase in np.linspace(0, period, 48, endpoint=False):
        idx = np.arange(phase, len(env) - 1, period)
        lo = np.floor(idx).astype(int)
        v = env[lo] * (1 - (idx - lo)) + env[lo + 1] * (idx - lo)
        if float(v.mean()) > best:
            best, best_phase = float(v.mean()), float(phase)
    return best_phase * hop_s


def _chroma(seg: Any, rate: int) -> Any:
    np = _np()
    from cubase_ai_bridge.audiomidi import chroma

    w = np.array(chroma(seg, rate))
    n = float(np.linalg.norm(w))
    return w / n if n > 0 else w


def _bands(seg: Any, rate: int) -> Any:
    np = _np()
    mono = seg.mean(axis=1) if seg.ndim == 2 else seg
    spec = np.abs(np.fft.rfft(mono * np.hanning(len(mono)))) ** 2
    freqs = np.fft.rfftfreq(len(mono), 1 / rate)
    edges = (20,) + BANDS_HZ
    e = np.array([float(spec[(freqs >= a) & (freqs < b)].sum()) for a, b in zip(edges, edges[1:])])
    e = np.log10(e + 1e-12)
    e = e - e.mean()
    n = float(np.linalg.norm(e))
    return e / n if n > 0 else e


def downbeat_offset(x: Any, rate: int, first_beat: float, beat_s: float) -> int:
    """Which of the first four beats starts a bar: the most low-band rise plus harmony change at bar starts."""
    np = _np()
    from scipy import signal

    mono = x.mean(axis=1) if x.ndim == 2 else x
    low = signal.sosfilt(signal.butter(4, 150, btype="lowpass", fs=rate, output="sos"), mono)
    hop = max(1, int(rate * 0.01))
    n = len(low) // hop
    env = np.sqrt(np.mean(low[:n * hop].reshape(n, hop) ** 2, axis=1)) if n else np.zeros(1)
    rise = np.maximum(0.0, np.diff(env, prepend=0.0))
    scores = []
    for k in range(4):
        starts = np.arange(first_beat + k * beat_s, len(mono) / rate - beat_s, 4 * beat_s)
        kick = sum(float(rise[max(0, int(t / 0.01) - 2):int(t / 0.01) + 4].max(initial=0.0)) for t in starts)
        change = 0.0
        for t in starts[1:]:
            a, b, c = int((t - beat_s) * rate), int(t * rate), int((t + beat_s) * rate)
            if a >= 0 and c <= len(mono):
                change += 1.0 - float(_chroma(x[a:b], rate) @ _chroma(x[b:c], rate))
        scores.append((kick / (float(rise.max()) or 1.0)) / max(1, len(starts)) + change / max(1, len(starts) - 1))
    return int(np.argmax(scores))


def bar_features(x: Any, rate: int, bounds: list[float]) -> list[dict[str, Any]]:
    np = _np()
    from cubase_ai_bridge.energy import bar_metrics
    from cubase_ai_bridge.musical import onset_envelope

    metrics = bar_metrics(x, rate, bounds)
    out = []
    for (a, b), m in zip(zip(bounds, bounds[1:]), metrics):
        seg = x[int(a * rate):int(b * rate)]
        env, _ = onset_envelope(seg, rate)
        out.append({**m, "chroma": _chroma(seg, rate), "timbre": _bands(seg, rate),
                    "onsets": float((env > (env.mean() + 2 * env.std())).sum()) if len(env) else 0.0})
    return out


def _vectors(feats: list[dict[str, Any]]) -> Any:
    """Per bar: the harmony of the 4 bars around it (one bar's chord says little: a section cycles through its
    chords), its own timbre, and its loudness (10 LU = 1)."""
    np = _np()
    C = np.array([f["chroma"] for f in feats])
    n = len(feats)
    smooth = np.array([C[max(0, i - HARMONY_BARS // 2):min(n, i + HARMONY_BARS // 2)].mean(axis=0) for i in range(n)])
    smooth /= np.where(np.linalg.norm(smooth, axis=1, keepdims=True) > 0, np.linalg.norm(smooth, axis=1, keepdims=True), 1.0)
    T = np.array([f["timbre"] for f in feats])
    L = np.array([[-6.0 if f.get("lufs") is None else f["lufs"] / 10.0] for f in feats])
    L = L - L.mean()
    return np.concatenate([smooth, T, L], axis=1)


def novelty(feats: list[dict[str, Any]], width: int = 4) -> Any:
    """Novelty at each bar start (0 = the first bar): a Gaussian-tapered checkerboard kernel along the diagonal of
    the bars' self-similarity (negative euclidean distance of the bar vectors)."""
    np = _np()
    V = _vectors(feats)
    D = np.sqrt(((V[:, None, :] - V[None, :, :]) ** 2).sum(axis=2))
    S = -D
    n = len(feats)
    k = np.arange(-width, width) + 0.5
    taper = np.exp(-0.5 * (k / (width * 0.6)) ** 2)
    K = np.outer(taper, taper) * np.sign(np.outer(k, k))
    out = np.zeros(n)
    for i in range(1, n):
        acc = 0.0
        for a in range(-width, width):
            for b in range(-width, width):
                p, q = i + a, i + b
                if 0 <= p < n and 0 <= q < n:
                    acc += K[a + width, b + width] * S[p, q]
        out[i] = acc  # on each side similar, across the boundary dissimilar: high
    return out


def boundaries(nov: Any, n: int) -> list[int]:
    """Bar indices where sections start (0 first): novelty peaks above mean + 0.5 sd, MIN_SECTION apart, the
    strongest first, moved to an even bar when the novelty there is at least 85 % of the peak."""
    np = _np()
    if n < 2 * MIN_SECTION:
        return [0]
    vals = nov[1:]
    thr = float(vals.mean() + 0.5 * vals.std())
    peaks = [i for i in range(1, n) if nov[i] >= thr and nov[i] >= nov[i - 1] and (i + 1 >= n or nov[i] >= nov[i + 1])]
    chosen: list[int] = []
    for i in sorted(peaks, key=lambda i: -nov[i]):
        j = i
        if i % 2:
            even = [e for e in (i - 1, i + 1) if 0 < e < n and nov[e] >= 0.85 * nov[i]]
            if even:
                j = max(even, key=lambda e: nov[e])
        if all(abs(j - c) >= MIN_SECTION for c in chosen) and MIN_SECTION <= j <= n - MIN_SECTION // 2:
            chosen.append(j)
    return [0] + sorted(chosen)


def letters(sections: list[dict[str, Any]]) -> list[str]:
    """A section that matches an earlier one in harmony (cosine >= SAME_HARMONY), timbre (>= SAME_TIMBRE) and
    loudness (under 3 LU apart) gets its letter; one that matches only in harmony gets that letter with a mark
    (A' - the same chords, another arrangement or level; a later one like it gets the same mark); others a new one;
    silent sections '-'."""
    np = _np()

    def unit(v: Any) -> Any:
        return v / (np.linalg.norm(v) or 1.0)

    names: list[str] = []
    reps: list[tuple[Any, Any, float | None, str]] = []
    base_count = 0
    for s in sections:
        if s["lufs"] is None:  # silence is no section to match
            names.append("-")
            continue
        c, t, lu = unit(s["chroma"]), unit(s["timbre"]), s["lufs"]
        exact = [(float(c @ rc), name) for rc, rt, rl, name in reps
                 if float(c @ rc) >= SAME_HARMONY and float(t @ rt) >= SAME_TIMBRE
                 and (lu is None or rl is None or abs(lu - rl) < 3.0)]
        if exact:
            names.append(max(exact)[1])
            continue
        harmony = [(float(c @ rc), name) for rc, _, _, name in reps if float(c @ rc) >= SAME_HARMONY]
        if harmony:
            base = max(harmony)[1].rstrip("'")
            name = base + "'"
            while name in names:
                name += "'"
        else:
            name = chr(ord("A") + base_count) if base_count < 26 else f"S{base_count + 1}"
            base_count += 1
        reps.append((c, t, lu, name))
        names.append(name)
    return names


def harmonic_chroma(x: Any, rate: int, bounds: list[float], lo: float = 55.0, hi: float = 5000.0) -> list[Any]:
    """Pitch-class weights of each [a, b) in seconds from the harmonic part of the spectrum only: harmonic /
    percussive separation by median filters along time and along frequency (Fitzgerald 2010) - drums smear across
    frequency, notes hold across time - so a snare's noise does not add pitch classes."""
    np = _np()
    from scipy.ndimage import median_filter

    mono = x.mean(axis=1) if x.ndim == 2 else x
    n, hop = 16384, 4096  # 2.9 Hz bins at 48 kHz: semitones apart even low down; frames every 85 ms
    if len(mono) < n:
        mono = np.concatenate([mono, np.zeros(n - len(mono))])
    frames = np.lib.stride_tricks.sliding_window_view(mono, n)[::hop] * np.hanning(n)
    mag = np.abs(np.fft.rfft(frames, axis=1))
    harm = median_filter(mag, size=(9, 1))   # ~0.75 s along time
    perc = median_filter(mag, size=(1, 31))  # ~90 Hz along frequency
    mask = harm ** 2 / (harm ** 2 + perc ** 2 + 1e-12)
    h = (mag * mask) ** 2
    freqs = np.fft.rfftfreq(n, 1 / rate)
    sel = (freqs >= lo) & (freqs <= hi)
    pcs = (np.round(12 * np.log2(freqs[sel] / 440.0)).astype(int) + 9) % 12
    centres = (np.arange(len(frames)) * hop + n / 2) / rate
    out = []
    for a, b in zip(bounds, bounds[1:]):
        rows = (centres >= a) & (centres < b)
        w = np.zeros(12)
        if rows.any():
            np.add.at(w, pcs, h[rows][:, sel].sum(axis=0))
        out.append(w)
    return out


def simple_chord(name: str | None) -> str | None:
    """Root and kind only - 'Am7' -> 'Am', 'Fadd9' -> 'F', 'C/E' -> 'C', 'Bdim' stays: a progression to read."""
    if not name:
        return None
    import re as _re

    m = _re.match(r"^([A-G][b#]?)(.*?)(/.*)?$", name)
    if not m:
        return name
    root, q = m.group(1), m.group(2)
    if q.startswith(("dim", "m7b5")):
        return root + "dim"
    if q.startswith("aug"):
        return root + "aug"
    if q.startswith("sus"):
        return root + q[:4]
    if q.startswith("m") and not q.startswith("maj"):
        return root + "m"
    return root


def bar_chords(x: Any, rate: int, bounds: list[float]) -> list[str | None]:
    """The chord of each bar from its harmonic pitch classes (the bass from below 260 Hz), None where unclear."""
    from cubase_ai_bridge.harmony import chord_of

    full = harmonic_chroma(x, rate, bounds)
    low = harmonic_chroma(x, rate, bounds, 40.0, 260.0)
    out: list[str | None] = []
    for w, b in zip(full, low):
        top = float(w.max())
        if top <= 0:
            out.append(None)
            continue
        ww = [float(v / top) if v / top >= 0.12 else 0.0 for v in w]
        bass = int(b.argmax()) if float(b.max()) > 0 else None
        name, fit = chord_of(ww, bass)
        out.append(name if fit >= CHORD_FIT else None)
    return out


def progression(names: list[str | None]) -> str:
    """'Am F C G' - repeats of a chord across bars collapsed into one, unclear bars as '?'."""
    out: list[str] = []
    for n in names:
        n = n or "?"
        if not out or out[-1] != n:
            out.append(n)
    return " ".join(out)


def analyze(path: str | Path, bpm: float | None = None, downbeat_s: float | None = None,
            chords: bool = False) -> dict[str, Any]:
    np = _np()
    from cubase_ai_bridge.analysis import read_wav
    from cubase_ai_bridge.energy import _mean_lufs
    from cubase_ai_bridge.musical import key as key_of_audio
    from cubase_ai_bridge.musical import onset_envelope, tempo

    x, rate, _ = read_wav(path)
    duration = len(x) / rate
    result: dict[str, Any] = {"file": str(path), "duration_s": round(duration, 2)}
    if bpm is None:
        t = tempo(x, rate)
        if not t or not t.get("bpm"):
            raise ValueError("no steady pulse: give bpm to lay the bar grid")
        bpm = float(t["bpm"])
        result["tempo"] = t
    else:
        result["tempo"] = {"bpm": float(bpm), "given": True}
    beat = 60.0 / bpm
    if downbeat_s is not None:  # the grid is known (a project export starting on bar 1)
        d0 = float(downbeat_s)
    else:
        env, hop_s = onset_envelope(x, rate)
        first = beat_phase(env, hop_s, bpm)
        k = downbeat_offset(x, rate, first, beat)
        d0 = first + k * beat
        while d0 - 4 * beat >= -0.05 * beat:
            d0 -= 4 * beat  # the grid runs back to the file start; a shorter start is a pickup
        d0 = max(0.0, d0)
    bounds = list(np.arange(d0, duration - 0.5 * beat, 4 * beat))
    if len(bounds) < 2:
        raise ValueError("the file is shorter than two bars")
    if duration - bounds[-1] > 2 * beat:
        bounds.append(min(duration, bounds[-1] + 4 * beat))
    feats = bar_features(x, rate, bounds)
    per_bar = bar_chords(x, rate, bounds) if chords else None
    nov = novelty(feats)
    starts = boundaries(nov, len(feats))
    spans = list(zip(starts, starts[1:] + [len(feats)]))
    sections = []
    for a, b in spans:
        sel = feats[a:b]
        lit = [f for f in sel if f.get("centroid_hz") is not None]
        sections.append({
            "bars": [a + 1, b], "length_bars": b - a,
            "start_s": round(bounds[a], 2),
            "lufs": _mean_lufs([f.get("lufs") for f in sel]),
            "centroid_hz": int(round(sum(f["centroid_hz"] for f in lit) / len(lit))) if lit else None,
            "low_pct": round(sum(f.get("low_pct", 0.0) for f in lit) / len(lit), 1) if lit else None,
            "onsets_per_bar": round(sum(f["onsets"] for f in sel) / len(sel), 1),
            "chroma": np.mean([f["chroma"] for f in sel], axis=0), "timbre": np.mean([f["timbre"] for f in sel], axis=0),
        })
    names = letters(sections)
    song = _mean_lufs([s["lufs"] for s in sections])
    louds = sorted((s["lufs"] for s in sections if s["lufs"] is not None))
    for s, name in zip(sections, names):
        s["label"] = name
        s["vs_song_lu"] = round(s["lufs"] - song, 1) if s["lufs"] is not None and song is not None else None
        if s["lufs"] is not None and len(louds) > 1:
            s["energy_rank"] = 1 + sum(1 for v in louds if v > s["lufs"])  # 1 = loudest
        del s["chroma"], s["timbre"]
        if per_bar is not None:
            s["chords"] = progression([simple_chord(c) for c in per_bar[s["bars"][0] - 1:s["bars"][1]]])
    result.update(
        bar_s=round(4 * beat, 4), first_downbeat_s=round(d0, 3), bars=len(feats),
        pickup_s=round(d0, 3) if d0 > 0.05 else 0.0,
        form=" ".join(names), sections=sections, song_lufs=song,
        **({"chords_per_bar": [c or "?" for c in per_bar]} if per_bar is not None else {}),
        key=key_of_audio(x, rate, bpm),
        how="bars from the beat phase and the downbeat (kick + harmony change); sections where the bars before and "
            "after differ most (self-similarity novelty), at least 4 bars; equal letters = the same harmony, timbre and "
            "level, A' = A's harmony with another arrangement or level. Names (verse, chorus) are a musical call: the "
            "loudest recurring letter is usually the chorus.")
    return result


def analyze_project(pm: Any, start: int | None = None, end: int | None = None, chords: bool = False) -> dict[str, Any]:
    """The song map of this project's own mix: bars start..end (default all) exported once and mapped on the
    project's bar grid, so the sections come out in project bars."""
    import time

    from cubase_ai_bridge.arrangement import ArrangementOps
    from cubase_ai_bridge.mixcheck import MixCheckOps

    pm.guard_single_project()
    ops = pm._ops()
    arr = ArrangementOps(pm)
    mc = MixCheckOps(pm)
    read = arr.read(notes="none", markers=False)
    tempo = arr.last_tempo
    if not read.get("end"):
        raise mc.Error("the project is empty")
    end_tick = tempo.parse_position(str(read["end"]))
    last_bar = int(tempo.position(max(0, end_tick - 1)).split(".")[0])  # an end on a bar line closes the bar before
    first = int(start) if start else 1
    last = int(end) if end else last_bar
    if last <= first:
        raise mc.Error("map at least two bars")
    folder = Path(pm.project_folder()) / ".ai_mixchecks" / "audio"
    folder.mkdir(parents=True, exist_ok=True)
    exp = mc.media.export_mixdown(name=f"songmap_{time.strftime('%Y%m%d-%H%M%S')}", start=first, end=last + 1,
                                  folder=str(folder), overwrite=True)
    if not exp.get("ok"):
        raise mc.Error("the export failed", exp)
    bpm = tempo.bpm_at(tempo.bar_start(first))
    try:
        result = analyze(exp["file"], bpm, 0.0, chords)
    except ValueError as e:
        raise mc.Error(str(e)) from None
    finally:
        try:
            Path(exp["file"]).unlink()
        except OSError:
            pass
    for sec in result["sections"]:
        sec["bars"] = [sec["bars"][0] + first - 1, sec["bars"][1] + first - 1]
    changes = tempo.changes()
    if changes.get("tempo") or changes.get("time_signature"):
        result["note"] = "the project changes tempo or metre: the grid is the first tempo's, bars after a change drift"
    result.update(file=None, source=f"this project's mix, bars {first}-{last}")
    return result
