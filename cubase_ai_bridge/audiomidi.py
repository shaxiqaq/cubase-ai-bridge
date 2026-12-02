"""
Audio -> MIDI for one audio event: a monophonic melody (YIN pitch tracking) or the chords per bar (chroma), with
the key. The notes can be written onto a track (cubase_write_midi's path, read back).

- Melody: YIN on 2048-sample frames every 256 samples (fmin 40 Hz .. fmax 1500 Hz, threshold 0.15), a 5-frame
  median, notes where the rounded pitch holds for >= 60 ms and the level is within 35 dB of the loudest frame;
  velocity from the note's level.
- Chords: per bar (or half bar), the magnitude spectrum 55 Hz .. 5 kHz folded into 12 pitch classes, the bass from
  the strongest pitch class below 260 Hz, then harmony.chord_of; the key from the whole event's chroma.
"""

from __future__ import annotations

import math
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import PPQ

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

FRAME, HOP = 2048, 256
FMIN, FMAX, THRESH = 40.0, 1500.0, 0.15
MIN_NOTE_S = 0.06
GATE_DB = 35.0


def _np() -> Any:
    from cubase_ai_bridge.analysis import _libs

    return _libs()[0]


def yin(x: Any, rate: int) -> tuple[Any, Any]:
    """f0 per frame (Hz, 0 = unvoiced) and frame RMS of a mono signal."""
    np = _np()
    if len(x) < FRAME:
        x = np.concatenate([x, np.zeros(FRAME - len(x))])
    frames = np.lib.stride_tricks.sliding_window_view(x, FRAME)[::HOP]
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    w = FRAME // 2
    tau_max = min(w, int(rate / FMIN))
    tau_min = max(2, int(rate / FMAX))
    f0 = np.zeros(len(frames))
    # d(tau) = sum_{j<w} (x_j - x_{j+tau})^2 = e(0..w) + e(tau..tau+w) - 2 r(tau), r over the first half window
    head = np.fft.rfft(frames[:, :w], n=2 * FRAME, axis=1)
    full = np.fft.rfft(frames, n=2 * FRAME, axis=1)
    r = np.fft.irfft(np.conj(head) * full, axis=1)[:, :tau_max + 1]
    cum = np.concatenate([np.zeros((len(frames), 1)), np.cumsum(frames ** 2, axis=1)], axis=1)
    taus = np.arange(tau_max + 1)
    e_tau = cum[:, taus + w] - cum[:, taus]
    d = cum[:, [w]] + e_tau - 2 * r
    d[:, 0] = 0
    running = np.cumsum(d[:, 1:], axis=1)
    cmnd_all = np.ones_like(d)
    cmnd_all[:, 1:] = d[:, 1:] * taus[1:] / np.where(running > 0, running, 1)
    for k in range(len(frames)):
        cmnd = cmnd_all[k]
        cands = np.where(cmnd[tau_min:] < THRESH)[0]
        if len(cands):
            t = cands[0] + tau_min
            while t + 1 < len(cmnd) and cmnd[t + 1] < cmnd[t]:
                t += 1
            if 1 <= t < len(cmnd) - 1:  # parabolic interpolation
                a, b, c = cmnd[t - 1], cmnd[t], cmnd[t + 1]
                den = a - 2 * b + c
                t = t + (0.5 * (a - c) / den if den else 0)
            f0[k] = rate / t
    return f0, rms


def melody(x: Any, rate: int) -> list[dict[str, Any]]:
    """Notes {start_s, end_s, key, vel} of a monophonic signal (frames x channels or mono)."""
    np = _np()
    from scipy.signal import medfilt

    mono = x.mean(axis=1) if x.ndim == 2 else x
    f0, rms = yin(mono, rate)
    midi = np.where(f0 > 0, 69 + 12 * np.log2(np.maximum(f0, 1e-9) / 440.0), 0)
    midi = medfilt(midi, 5)
    top = float(np.max(rms)) if len(rms) else 0.0
    if top <= 0:
        return []
    db = 20 * np.log10(np.maximum(rms, 1e-12) / top)
    voiced = (midi > 0) & (db > -GATE_DB)
    notes: list[dict[str, Any]] = []
    cur = None
    hop_s = HOP / rate
    for k in range(len(midi)):
        key = int(round(midi[k])) if voiced[k] else None
        if cur is not None and (key is None or abs(midi[k] - cur["pitch"]) > 0.6):
            cur["end"] = k
            notes.append(cur)
            cur = None
        if key is not None and cur is None:
            cur = {"start": k, "pitch": float(midi[k]), "keys": [], "dbs": []}
        if cur is not None:
            cur["keys"].append(midi[k])
            cur["dbs"].append(db[k])
    if cur is not None:
        cur["end"] = len(midi)
        notes.append(cur)
    centre = FRAME / 4 / rate  # a frame's pitch belongs to the middle of its first half (the YIN window)
    segs = []
    for n in notes:
        segs.append({"start_s": n["start"] * hop_s + centre, "end_s": n["end"] * hop_s + centre,
                     "key": max(0, min(127, int(round(float(np.median(n["keys"])))))),
                     "pitch": float(np.median(n["keys"])),
                     "vel": int(max(20, min(127, round(127 + float(np.max(n["dbs"])) * 2.5))))})
    # Pitch changes leave ~0.1 s of unstable frames: short segments, often an octave off. They are dropped, and a
    # dropped stretch right before a kept note becomes that note's attack (its start moves back to it).
    keep = []
    for k, n in enumerate(segs):
        dur = n["end_s"] - n["start_s"]
        near = [m["key"] for m in segs[max(0, k - 1):k + 2] if m is not n and m["end_s"] - m["start_s"] >= 2 * MIN_NOTE_S]
        outlier = dur < 2.5 * MIN_NOTE_S and near and all(abs(n["key"] - q) >= 11 for q in near)
        keep.append(dur >= MIN_NOTE_S and not outlier)
    out: list[dict[str, Any]] = []
    pending: float | None = None
    for n, ok in zip(segs, keep):
        if not ok:
            pending = n["start_s"] if pending is None else pending
            continue
        n = dict(n)
        if pending is not None and n["start_s"] - pending < 0.25:
            n["start_s"] = pending
        pending = None
        if out and out[-1]["key"] == n["key"] and n["start_s"] - out[-1]["end_s"] < 0.03:
            out[-1]["end_s"] = n["end_s"]  # the same pitch split by a short dip is one note
        else:
            out.append(n)
    return out


BANDS = {"low": (None, 150.0), "mid": (150.0, 4000.0), "high": (5000.0, None), "all": (None, None)}


def onsets(x: Any, rate: int, band: str = "low", min_gap_s: float = 0.06) -> list[float]:
    """Hit times (s) in a mono / multichannel signal, band: low (kick), mid, high (hats), all. Two stages: found on
    the band's 20 ms centred energy envelope (a 5 ms one rises with every period of a bass note or a kick's sweep -
    one 55 Hz note became five onsets, and quantizing cut it at each), where it rises by more than 0.15 x its largest
    rise and to 1.5 x its level 20 ms before, at least min_gap_s apart; then each placed on the steepest rise of a
    2 ms envelope within 15 ms (the smooth envelope is up to 10 ms off)."""
    np = _np()
    from scipy import signal

    if band not in BANDS:
        raise ValueError(f"band is one of {', '.join(BANDS)}")
    mono = x.mean(axis=1) if x.ndim == 2 else x
    lo, hi = BANDS[band]
    if lo and hi:
        sos = signal.butter(4, [lo, hi], btype="bandpass", fs=rate, output="sos")
    elif hi:
        sos = signal.butter(4, hi, btype="lowpass", fs=rate, output="sos")
    elif lo:
        sos = signal.butter(4, lo, btype="highpass", fs=rate, output="sos")
    else:
        sos = None
    y = signal.sosfiltfilt(sos, mono) if sos is not None else mono  # zero phase: the band's attack not delayed
    sq = y * y
    hop, w = max(1, int(rate * 0.005)), max(1, int(rate * 0.02))
    n = len(y) // hop
    if n < 6:
        return []
    env = np.sqrt(np.convolve(sq, np.ones(w) / w, mode="same")[hop // 2::hop][:n])
    # linear energy rises (silence before the start): loud hits stand out, leakage in a quiet band does not
    rise = np.maximum(0, np.diff(env, prepend=0.0))
    thr = 0.15 * float(np.max(rise))
    before = np.concatenate([np.zeros(4), env[:-4]])
    coarse: list[float] = []
    for k in range(0, n - 1):
        if (rise[k] > thr and rise[k] >= (rise[k - 1] if k else 0) and rise[k] >= rise[k + 1]
                and env[k] > 1.5 * before[k]):
            t = k * hop / rate
            if not coarse or t - coarse[-1] >= min_gap_s:
                coarse.append(t)
    f = max(1, int(rate * 0.002))
    fine = np.sqrt(np.convolve(sq, np.ones(f) / f, mode="full")[:len(sq)])
    hits: list[float] = []
    for t in coarse:
        a, b = max(1, int((t - 0.015) * rate)), min(len(fine) - 1, int((t + 0.015) * rate))
        hits.append(max(0.0, (a + int(np.argmax(np.diff(fine[a - 1:b])))) / rate - 0.001) if b > a else t)
    return hits


def weights_of_notes(notes: list[dict[str, Any]]) -> list[float]:
    w = [0.0] * 12
    for n in notes:
        w[n["key"] % 12] += n["end_s"] - n["start_s"]
    return w


def weights_of_chords(rows: list[dict[str, Any]], lengths: list[float]) -> list[float]:
    """Pitch classes of the recognised chords, weighted by their windows (the overtones in the raw chroma would
    pull the key toward the fifth)."""
    from cubase_ai_bridge.compose import ComposeError, parse_chord

    w = [0.0] * 12
    for r, length in zip(rows, lengths):
        if not r.get("chord"):
            continue
        try:
            c = parse_chord(r["chord"])
        except ComposeError:
            continue
        for i in c["intervals"]:
            w[(c["root"] + i) % 12] += length
        if "bass" in c:
            w[c["bass"]] += length * 0.5
    return w


def chroma(x: Any, rate: int, lo: float = 55.0, hi: float = 5000.0) -> list[float]:
    """12 pitch-class weights of a mono or multichannel signal."""
    np = _np()
    mono = x.mean(axis=1) if x.ndim == 2 else x
    n = 8192
    if len(mono) < n:
        mono = np.concatenate([mono, np.zeros(n - len(mono))])
    frames = np.lib.stride_tricks.sliding_window_view(mono, n)[::n // 2] * np.hanning(n)
    mag = np.abs(np.fft.rfft(frames, axis=1)).mean(axis=0)
    freqs = np.fft.rfftfreq(n, 1 / rate)
    sel = (freqs >= lo) & (freqs <= hi)
    pcs = (np.round(12 * np.log2(freqs[sel] / 440.0)).astype(int) + 9) % 12
    w = np.zeros(12)
    np.add.at(w, pcs, mag[sel] ** 2)
    return [float(v) for v in w]


def chords_per_window(x: Any, rate: int, bounds: list[int]) -> list[dict[str, Any]]:
    from cubase_ai_bridge.harmony import chord_of

    rows = []
    for a, b in zip(bounds, bounds[1:]):
        seg = x[a:b]
        w = chroma(seg, rate)
        bass_w = chroma(seg, rate, 40.0, 260.0)
        bass = int(max(range(12), key=lambda i: bass_w[i])) if sum(bass_w) > 0 else None
        # weak bins (spectral leakage, harmonics) count less: square-root compression, then a relative floor
        top = max(w) or 1.0
        w = [v / top for v in w]
        w = [v if v >= 0.12 else 0.0 for v in w]
        name, fit = chord_of(w, bass)
        rows.append({"start": a, "end": b, "chord": name, "fit": round(fit, 2)})
    return rows


class AudioMidiOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edit = AudioEditOps(pm)
        self.arr = self.edit.arr
        self.Error = self.edit.Error

    def _clip_onsets(self, ops: Any, track: str, start: int, end: int, find: Any) -> list[tuple[int, Any]]:
        """find(x, rate) -> [(seconds, payload)] over every audio event of `track` overlapping [start, end); the
        hits as (tick, payload) inside the range."""
        from cubase_ai_bridge.analysis import read_wav

        exp = self.arr._exports(ops, keep_files=True)
        try:
            tempo = exp["tempo"]
            clips = [c for c in self.edit._clips(exp["dp"]).get(track, []) if c["end"] > start and c["start"] < end]
            out: list[tuple[int, Any]] = []
            with zipfile.ZipFile(exp["files"][0]) as z:
                names = z.namelist()
                for c in clips:
                    member = next((n for n in names if n.startswith("audio/") and Path(n).name == (c.get("files") or [""])[0]), None)
                    if member is None or not member.casefold().endswith((".wav", ".wave")):
                        continue
                    tmp = self.arr._temp(".wav")
                    tmp.write_bytes(z.read(member))
                    try:
                        x, rate, _ = read_wav(tmp)
                    finally:
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
                    sec0 = tempo.ticks_to_seconds(c["start"])
                    a = max(0, round(float(c.get("source_offset_s") or 0) * rate))
                    length = float(c.get("audio_s") or (tempo.ticks_to_seconds(c["end"]) - sec0))
                    for t, payload in find(x[a:a + round(length * rate)], rate):
                        tick = round(tempo.seconds_to_ticks(sec0 + t))
                        if start <= tick < end:
                            out.append((tick, payload))
            return sorted(out, key=lambda h: h[0])
        finally:
            for f in exp["files"]:
                try:
                    Path(f).unlink()
                except OSError:
                    pass

    def hits(self, ops: Any, track: str, start: int, end: int, band: str = "low") -> list[int]:
        """Onset ticks of an audio track's events within [start, end) (the band's energy rises)."""
        found = self._clip_onsets(ops, track, start, end, lambda x, rate: [(t, None) for t in onsets(x, rate, band)])
        return sorted({t for t, _ in found})

    def hit_notes(self, ops: Any, track: str, start: int, end: int) -> list[dict[str, Any]]:
        """The drum hits of an audio track as notes {start, vel} (hits at one moment merged, the loudest kept):
        a groove source."""
        from cubase_ai_bridge.musical import drum_hits

        found = self._clip_onsets(ops, track, start, end,
                                  lambda x, rate: [(h["t"], h["velocity"]) for h in drum_hits(x, rate)])
        merged: list[dict[str, Any]] = []
        for tick, vel in found:
            if merged and tick - merged[-1]["start"] <= 30:
                merged[-1]["vel"] = max(merged[-1]["vel"], vel)
            else:
                merged.append({"start": tick, "vel": vel})
        return merged

    def run(self, track: str, at: Any, mode: str = "melody", per: str = "bar", write_to: str | None = None,
            new_track: str | None = None, instrument: str | None = None, quantize: Any = None,
            drum_notes: dict[str, Any] | None = None) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav
        from cubase_ai_bridge.harmony import key_of, roman
        from cubase_ai_bridge.musical import DRUM_NOTES

        if mode not in ("melody", "chords", "drums"):
            raise self.Error("mode is 'melody' (one voice), 'chords' or 'drums' (kick / snare / hat hits)")
        mapping = dict(DRUM_NOTES)
        if drum_notes:
            from cubase_ai_bridge.compose import ComposeError, pitch

            if set(drum_notes) - set(DRUM_NOTES):
                raise self.Error(f"drum_notes keys are {', '.join(DRUM_NOTES)}")
            try:
                mapping.update({k: pitch(v) for k, v in drum_notes.items()})
            except ComposeError as e:
                raise self.Error(str(e)) from None
        if per not in ("bar", "half"):
            raise self.Error("per is 'bar' or 'half'")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        ch, _ = self.edit._channel(ops, track)
        exp = self.arr._exports(ops, keep_files=True)
        try:
            tempo = exp["tempo"]
            ev = self.edit._event(exp, ch["name"], self.edit._position(tempo, at))
            if not ev.get("files"):
                raise self.Error("the event has no audio file in the DAWproject export")
            with zipfile.ZipFile(exp["files"][0]) as z:
                member = next((n for n in z.namelist() if n.startswith("audio/") and Path(n).name == ev["files"][0]), None)
                if member is None or not member.casefold().endswith((".wav", ".wave")):
                    raise self.Error(f"{ev['files'][0]}: only WAV sources can be analysed")
                tmp = self.arr._temp(".wav")
                tmp.write_bytes(z.read(member))
        finally:
            for f in exp["files"]:
                try:
                    Path(f).unlink()
                except OSError:
                    pass
        try:
            x, rate, _ = read_wav(tmp)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        s, e = round(ev["start"]), round(ev["end"])
        sec0 = tempo.ticks_to_seconds(s)
        a = max(0, round(float(ev.get("source_offset_s") or 0) * rate))
        length = float(ev.get("audio_s") or (tempo.ticks_to_seconds(e) - sec0))
        seg = x[a:a + round(length * rate)]
        if len(seg) < rate * 0.1:
            raise self.Error("the event holds less than 0.1 s of audio")
        result: dict[str, Any] = {"track": ch["name"], "event": [tempo.position(s), tempo.position(e)], "mode": mode}
        key = None
        notes: list[dict[str, Any]] = []
        if mode == "drums":
            from cubase_ai_bridge.musical import drum_hits

            for h in drum_hits(seg, rate):
                t_on = round(tempo.seconds_to_ticks(sec0 + h["t"]))
                notes.append({"start": t_on, "end": t_on + PPQ // 4, "key": mapping[h["drum"]], "vel": h["velocity"],
                              "drum": h["drum"]})
            if quantize is not None:
                from cubase_ai_bridge.midiedit import grid_ticks

                g = grid_ticks(quantize)
                for n in notes:
                    n["start"] = round(n["start"] / g) * g
                    n["end"] = n["start"] + PPQ // 4
            result["hits"] = {d: {"count": sum(1 for n in notes if n["drum"] == d), "note": _name(mapping[d])}
                              for d in DRUM_NOTES}
            result["notes"] = [[tempo.position(n["start"]), n["key"], n["drum"], n["vel"]] for n in notes][:300]
            result["note_columns"] = ["position", "key", "drum", "velocity"]
            result["notes_found"] = len(notes)
            result["how"] = ("onsets per band, each labelled by the band that rose most (kick < 150 Hz, snare 150 Hz - "
                             "4 kHz, hats > 9 kHz); a hat on a snare hit is usually heard as the snare")
        elif mode == "melody":
            found = melody(seg, rate)
            key = key_of(weights_of_notes(found)) if found else None
            result["key"] = key
            for n in found:
                t_on = tempo.seconds_to_ticks(sec0 + n["start_s"])
                t_off = tempo.seconds_to_ticks(sec0 + n["end_s"])
                notes.append({"start": round(t_on), "end": max(round(t_on) + 1, round(t_off)), "key": n["key"], "vel": n["vel"]})
            if quantize is not None:
                from cubase_ai_bridge.midiedit import grid_ticks

                g = grid_ticks(quantize)
                for n in notes:
                    d = n["end"] - n["start"]
                    n["start"] = round(n["start"] / g) * g
                    n["end"] = n["start"] + max(g, round(d / g) * g)
            result["notes"] = [[tempo.position(n["start"]), n["key"], _name(n["key"]), round((n["end"] - n["start"]) / PPQ, 3),
                                n["vel"]] for n in notes][:300]
            result["note_columns"] = ["position", "key", "name", "length_quarters", "velocity"]
            result["notes_found"] = len(notes)
        else:
            bounds_t: list[int] = []
            t = s
            while t < e:
                bar = int(tempo.position(t).split(".")[0])
                nxt = min(e, tempo.bar_start(bar + 1))
                if per == "half":
                    mid = t + (nxt - t) // 2
                    bounds_t += [t, mid]
                else:
                    bounds_t.append(t)
                t = nxt
            bounds_t.append(e)
            bounds = [min(len(seg), max(0, round((tempo.ticks_to_seconds(b) - sec0) * rate))) for b in bounds_t]
            rows = chords_per_window(seg, rate, bounds)
            key = key_of(weights_of_chords(rows, [b - a for a, b in zip(bounds, bounds[1:])])) or key_of(chroma(seg, rate))
            result["key"] = key
            listed = []
            for (ta, tb), r in zip(zip(bounds_t, bounds_t[1:]), rows):
                item = {"position": tempo.position(ta), "chord": r["chord"] or "-", "fit": r["fit"],
                        "beats": round((tb - ta) / PPQ, 3)}
                rn = roman(r["chord"], key) if r["chord"] and key else None
                if rn:
                    item["roman"] = rn
                listed.append(item)
            result["chords"] = listed
        if write_to:
            from cubase_ai_bridge.compose import ComposeOps

            if mode in ("melody", "drums"):
                if not notes:
                    raise self.Error("no notes were found to write")
                bar = int(tempo.position(notes[0]["start"]).split(".")[0])
                b0 = tempo.bar_start(bar)
                spec: dict[str, Any] = {"notes": [[n["key"], (n["start"] - b0) / PPQ, (n["end"] - n["start"]) / PPQ, n["vel"]]
                                                  for n in notes]}
            else:
                rows = result["chords"]
                first = next((i for i, c in enumerate(rows) if c["chord"] != "-"), None)
                if first is None:
                    raise self.Error("no chords were found to write")
                bar = int(rows[first]["position"].split(".")[0])
                seq, prev = [], None
                for c in rows[first:]:  # a window without a chord keeps the one before (the progression has no rests)
                    prev = c["chord"] if c["chord"] != "-" else prev
                    seq.append({"chord": prev, "beats": c["beats"]})
                spec = {"chords": seq}
            written = ComposeOps(self.pm).write(write_to, bar=bar, new_track=new_track, instrument=instrument, **spec)
            result["written"] = {k: written.get(k) for k in ("ok", "verified", "track", "start", "end", "notes_written", "read_back")}
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result.get("written", {}).get("ok", True) is not False
        return result


def _name(key: int) -> str:
    from cubase_ai_bridge.arrangement import note_name

    return note_name(key)
