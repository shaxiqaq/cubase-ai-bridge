"""
Naming tracks by what they hold (cubase_name_tracks): tracks still called by Cubase's defaults ('Audio 01', '音频 02',
'MIDI 03', 'Instrument 04' ...; every track with overwrite=true) get a name from their content -

audio (the longest event's first 30 s):
- hits (attacks whose energy has fallen 9 dB+ 150 ms later): a low and a high part both 'Drums', mostly under
  150 Hz 'Kick', mostly over 5 kHz 'Hats', unpitched mid hits 'Snare', else 'Perc';
- noise without pitch 'FX';
- one line (60 %+ of the energy on the harmonics of the pitch tracked - a voice's formants fool a chroma count):
  low (under E2, mostly below 150 Hz) 'Bass', with vibrato (3-9 Hz, 12+ cents) 'Vocal', else 'Lead';
- chords (the rest): low 'Bass', slow attacks (80 ms+) or few 'Pad', else 'Keys';

MIDI / instrument (its notes): channel 10 or GM drum keys only 'Drums', a low single line 'Bass', chords of long
notes 'Pad', chords 'Chords', a single line 'Melody'. Names already in the project get a number ('Keys 2'). Each
row says why; dry_run=true names nothing.
"""

from __future__ import annotations

import math
import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

GENERIC = re.compile(r"^\s*(audio|track|instrument|midi|sampler|音频|音轨|乐器|轨道|采样器|audiospur)\s*[\d\s]*$", re.I)
ANALYSE_S = 30.0


def _vibrato(f0: Any, voiced: Any, hop_s: float) -> float:
    """The pitch wobble (cents, peak) of the voiced runs of 0.35 s+ that wobble at 3-9 Hz (zero crossings of the
    pitch minus its straight line); 0 without."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    depths = []
    k = 0
    n = len(f0)
    while k < n:
        if not voiced[k]:
            k += 1
            continue
        j = k
        while j < n and voiced[j] and (j == k or abs(1200 * math.log2(f0[j] / f0[j - 1])) < 60):
            j += 1
        m = j - k
        if m * hop_s >= 0.35:
            cents = 1200 * np.log2(f0[k + m // 8:j - m // 8] / 440.0)  # the note's steady middle
            idx = np.arange(len(cents))
            res = np.clip(cents - np.polyval(np.polyfit(idx, cents, 1), idx), -100, 100)
            crossings = int(np.sum(np.signbit(res[1:]) != np.signbit(res[:-1])))
            rate_hz = crossings / 2 / (len(res) * hop_s)
            depth = float(np.sqrt(np.mean(res ** 2)) * math.sqrt(2))
            if 3 <= rate_hz <= 9:
                depths.append(depth)
        k = j
    return float(np.median(depths)) if depths else 0.0


def features(x: Any, rate: int) -> dict[str, Any] | None:
    """What a track's audio is like: band shares, centroid, spectral flatness, attacks per second, how far the
    energy falls 150 ms after an attack and how long the attack takes, strong pitch classes sounding at once,
    pitch coverage and median pitch (one line), vibrato (cents), how much of the time it sounds."""
    from cubase_ai_bridge.analysis import _libs
    from cubase_ai_bridge.audiomidi import FRAME as FRAME_YIN
    from cubase_ai_bridge.audiomidi import HOP, onsets, yin

    np = _libs()[0]
    mono = x.mean(axis=1) if x.ndim == 2 else x
    mono = mono[: int(ANALYSE_S * rate)]
    if not len(mono) or float(np.max(np.abs(mono))) < 1e-4:
        return None
    n = 4096
    if len(mono) < n:
        mono = np.concatenate([mono, np.zeros(n - len(mono))])
    frames = np.lib.stride_tricks.sliding_window_view(mono, n)[:: n // 2] * np.hanning(n)
    power = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    f = np.fft.rfftfreq(n, 1 / rate)
    loud = power.sum(axis=1)
    sounding = loud > loud.max() * 1e-3
    p = power[sounding] if sounding.any() else power
    spec = (p / (p.sum(axis=1, keepdims=True) + 1e-30)).mean(axis=0)
    low, high = float(spec[f < 150].sum()), float(spec[f > 5000].sum())
    centroid = float((f * spec).sum())
    band = (f >= 30) & (f <= 20000)
    bp = p[:, band] + 1e-20
    flat = float(np.median(np.exp(np.mean(np.log(bp), axis=1)) / np.mean(bp, axis=1)))
    # attacks: their decay 150 ms on and their rise time
    dur = len(mono) / rate
    hits = onsets(mono, rate, "all")
    hop = int(0.01 * rate)
    env = np.sqrt(np.convolve(mono ** 2, np.ones(hop) / hop, mode="same"))
    decays, rises = [], []
    for t in hits:
        a = int(t * rate)
        seg = env[a:a + int(0.6 * rate)]
        if len(seg) < int(0.2 * rate):
            continue
        peak_i = int(np.argmax(seg[: int(0.04 * rate)]))
        peak = float(seg[peak_i]) + 1e-12
        later = float(env[min(len(env) - 1, a + peak_i + int(0.15 * rate))])
        decays.append(20 * math.log10(later / peak + 1e-12))
        top = float(seg.max())
        rises.append(1000 * int(np.argmax(seg >= 0.9 * top)) / rate)
    f0, rms = yin(mono, rate)
    voiced = (f0 > 0) & (rms > rms.max() * 0.03)
    sound = rms > rms.max() * 0.03
    coverage = float(voiced.sum() / max(1, sound.sum()))
    midi = 69 + 12 * np.log2(f0[voiced] / 440.0) if voiced.any() else np.array([])
    # harmonicity: per spectral frame, the share of 55 Hz-5 kHz energy on multiples (+-2 %) of the pitch tracked
    # there - one line ~0.8+, chords far less (the other notes' partials fall between)
    sel = (f >= 55) & (f <= 5000)
    shares = []
    all_frames = np.flatnonzero(sounding) if sounding.any() else np.arange(len(power))
    for i in all_frames:
        yi = int((i * (n // 2) + n // 2 - FRAME_YIN // 2) / HOP)
        if not 0 <= yi < len(f0) or f0[yi] < 70:
            continue
        fr = f[sel]
        ratio = fr / f0[yi]
        near = np.abs(ratio - np.round(ratio)) <= 0.02 * np.maximum(1, np.round(ratio))
        pw = power[i, sel]
        shares.append(float(pw[near & (np.round(ratio) >= 1)].sum() / (pw.sum() + 1e-30)))
    harmonic = float(np.median(shares)) if shares else 0.0
    return {"low_pct": round(100 * low), "high_pct": round(100 * high), "centroid_hz": round(centroid),
            "flatness": round(flat, 3), "attacks_per_s": round(len(hits) / max(dur, 1e-6), 2),
            "decay_db": round(float(np.median(decays)), 1) if decays else None,
            "attack_ms": round(float(np.median(rises))) if rises else None,
            "harmonic": round(harmonic, 2), "pitched_pct": round(100 * coverage),
            "median_key": round(float(np.median(midi))) if len(midi) else None,
            "vibrato_cents": round(_vibrato(f0, voiced, HOP / rate), 1), "sounding_pct": round(100 * float(sound.mean()))}


def classify_audio(ft: dict[str, Any]) -> tuple[str, str]:
    """(name, why) from features()."""
    low, high, cen, flat = ft["low_pct"], ft["high_pct"], ft["centroid_hz"], ft["flatness"]
    att, decay = ft["attacks_per_s"], ft["decay_db"]
    if att >= 0.5 and decay is not None and decay <= -9:  # hits
        if low >= 15 and high >= 8:
            return "Drums", f"hits with a low ({low} %) and a high ({high} %) part"
        if low >= 60:
            return "Kick", f"hits dying away ({decay} dB in 150 ms), {low} % under 150 Hz"
        if high >= 50:
            return "Hats", f"short hits, {high} % over 5 kHz"
        if ft["pitched_pct"] < 30 and 700 <= cen <= 7000:
            return "Snare", f"unpitched mid hits (centroid {cen} Hz)"
        return "Perc", f"hits (centroid {cen} Hz)"
    if ft["pitched_pct"] < 20 and flat >= 0.1:
        return "FX", f"noise-like (flatness {flat})"
    line = ft["harmonic"] >= 0.6 or (ft["median_key"] is not None and ft["median_key"] < 46 and low >= 35)
    if line and ft["pitched_pct"] >= 50 and ft["median_key"] is not None:
        if ft["median_key"] < 52 and low >= 35:
            return "Bass", f"one low line (median key {ft['median_key']}, {low} % under 150 Hz)"
        if ft["vibrato_cents"] >= 12:
            return "Vocal", f"one line with vibrato ({ft['vibrato_cents']:g} cents)"
        return "Lead", f"one line (median key {ft['median_key']}, harmonicity {ft['harmonic']})"
    if low >= 50:
        return "Bass", f"low and tonal ({low} % under 150 Hz)"
    if att <= 0.3 or (ft["attack_ms"] or 0) >= 80:
        return "Pad", f"held chords (harmonicity {ft['harmonic']}, attacks {ft['attack_ms']} ms)"
    return "Keys", f"played chords (harmonicity {ft['harmonic']}, {att} attacks/s)"


GM_DRUM_KEYS = set(range(35, 82))


def classify_notes(notes: list[dict[str, Any]], ppq: int = 480) -> tuple[str, str] | None:
    if not notes:
        return None
    if all(n.get("channel") == 9 for n in notes):
        return "Drums", "all on MIDI channel 10"
    keys = sorted(n["key"] for n in notes)
    median = keys[len(keys) // 2]
    starts: dict[int, int] = {}
    for n in notes:
        starts[round(n["start"] / 30)] = starts.get(round(n["start"] / 30), 0) + 1
    poly = sum(starts.values()) / len(starts)
    length = sorted((n["end"] - n["start"]) / ppq for n in notes)[len(notes) // 2]
    if poly < 1.4:
        if median < 48:
            return "Bass", f"a single low line (median key {median})"
        return "Melody", f"a single line (median key {median})"
    if length >= 2.0:
        return "Pad", f"chords of long notes ({poly:.1f} notes at once, {length:g} beats)"
    return "Chords", f"chords ({poly:.1f} notes at once)"


def unique(name: str, taken: set[str]) -> str:
    if name not in taken:
        return name
    k = 2
    while f"{name} {k}" in taken:
        k += 1
    return f"{name} {k}"


class NamingOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edits = AudioEditOps(pm)
        self.Error = self.edits.Error

    def run(self, tracks: list[str] | None = None, overwrite: bool = False, dry_run: bool = False) -> dict[str, Any]:
        from pathlib import Path

        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        mixer = self.edits.compose._mixer(ops)
        chans = [c for c in mixer if c["type"] in ("audio", "midi", "instrument")]
        if tracks:
            chans = [c for c in chans if c["name"] in tracks]
        elif not overwrite:
            chans = [c for c in chans if GENERIC.match(c["name"] or "") or not (c["name"] or "").strip()]
        if not chans:
            return {"ok": True, "renamed": {}, "note": "no track with a default name (overwrite=true names them all)",
                    "took_s": round(time.monotonic() - t0, 1)}
        exp = self.edits.arr._exports(ops, keep_files=True)
        rows: dict[str, Any] = {}
        try:
            clips = self.edits._clips(exp["dp"])
            notes = {t["name"]: t["notes"] for t in ((exp.get("midi") or {}).get("tracks") or [])}
            for c in chans:
                if c["type"] == "audio":
                    evs = clips.get(c["name"], [])
                    if not evs:
                        rows[c["name"]] = {"skipped": "no audio event"}
                        continue
                    ev = max(evs, key=lambda e: e["end"] - e["start"])
                    try:
                        x, rate = self.edits._event_audio(exp, ev)
                    except Exception as e:  # noqa: BLE001 - a stretched or missing file: that track is skipped
                        rows[c["name"]] = {"skipped": str(e)}
                        continue
                    ft = features(x, rate)
                    if ft is None:
                        rows[c["name"]] = {"skipped": "silent"}
                        continue
                    name, why = classify_audio(ft)
                    rows[c["name"]] = {"name": name, "why": why, "features": ft}
                else:
                    got = classify_notes(notes.get(c["name"], []))
                    rows[c["name"]] = {"skipped": "no notes"} if got is None else {"name": got[0], "why": got[1]}
        finally:
            for f in exp["files"]:
                try:
                    Path(f).unlink()
                except OSError:
                    pass
        taken = {c["name"] for c in mixer if c["name"]} - {n for n, r in rows.items() if "name" in r}
        for n, r in rows.items():
            if "name" in r:
                r["name"] = unique(r["name"], taken)
                taken.add(r["name"])
        if dry_run:
            return {"ok": True, "tracks": rows, "dry_run": "nothing was renamed", "took_s": round(time.monotonic() - t0, 1)}
        ok = True
        for n, r in rows.items():
            if "name" not in r or r["name"] == n:
                continue
            got = self.pm.rename_track(n, r["name"])
            r["renamed"] = bool(got.get("ok"))
            ok &= r["renamed"]
        names = {c["name"] for c in self.edits.compose._mixer(self.pm._ops())}
        ok &= all(r["name"] in names for r in rows.values() if r.get("renamed"))
        return {"ok": True, "verified": bool(ok), "tracks": rows, "took_s": round(time.monotonic() - t0, 1)}
