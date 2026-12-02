"""
Sample library: analyse audio files once (tempo, key, brightness, low end, loop or one-shot, loudness), keep the
results in %LOCALAPPDATA%\\CubaseAIBridge\\samples.json, and search them. No Cubase needed; importing a found file
goes through cubase_import_audio.

Analysis (own code, numpy / scipy), on the first 30 s of a file, mono, resampled to 22.05 kHz:
- Tempo: onset strength = positive spectral flux (2048-sample frames, hop 256); its autocorrelation between
  60 and 180 BPM, weighted toward 70..140 BPM; a file that spans a whole number of beats at about that tempo (a loop
  cut to its bars) is snapped to that exact tempo. Files under 1.5 s or with fewer than four onsets get none.
- Key (files of 1 s and longer): chroma from an 8192-point STFT (55 Hz .. 2 kHz, each bin to its pitch class), summed over time and correlated
  with the Krumhansl-Kessler major / minor profiles in all twelve rotations; a weak best match (r < 0.6) gives none,
  and a sound dominated by one pitch class gets a note instead (e.g. an 808's root).
- File names win where sample packs label them ('86 BPM A Min', '170BPM', 'F#m'): bpm_source / key_source say
  which one an entry carries. A hit (85 % of the energy in the first 0.4 s, or a single strike that only decays, or a drum piece by its
  name or folder) gets no key, and is a one-shot unless it has a beat.
- Brightness: spectral centroid (Hz); low end: share of the energy below 120 Hz; loudness: BS.1770 integrated
  LUFS (cubase_analyze_audio's code) when the file is long enough.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any

from cubase_ai_bridge import analysis as A

AUDIO = (".wav", ".wave", ".aif", ".aiff")
RATE = 22050
MAX_SECONDS = 30.0
NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLATS = {"Db": "C#", "Eb": "D#", "Gb": "F#", "Ab": "G#", "Bb": "A#", "Cb": "B", "Fb": "E", "E#": "F", "B#": "C"}
MAJOR = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)
KEY_MIN_R = 0.6
ANALYSIS_VERSION = 3  # entries analysed by another version are analysed again
TEMPO_MIN_CONF = 0.3
KEY_MIN_S = 1.0
NOTE_SHARE = 0.4  # one pitch class this dominant: a single note (an 808, a bass hit), not a key


def _np() -> Any:
    return A._libs()


def read_audio(path: str | Path) -> tuple[Any, int]:
    """Samples (frames x channels, float) and rate of a WAV (any PCM / float) or uncompressed AIFF file."""
    np = _np()[0]
    p = Path(path)
    if p.suffix.casefold() in (".aif", ".aiff"):
        import aifc  # standard library until 3.13

        with aifc.open(str(p), "rb") as f:
            ch, width, rate, n = f.getnchannels(), f.getsampwidth(), f.getframerate(), f.getnframes()
            raw = f.readframes(min(n, int(rate * MAX_SECONDS)))
        if width == 3:
            b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
            ints = (b[:, 0].astype(np.int32) << 24 | b[:, 1].astype(np.int32) << 16 | b[:, 2].astype(np.int32) << 8) >> 8
            x = ints.astype(np.float64) / 2 ** 23
        else:
            dt = {1: ">i1", 2: ">i2", 4: ">i4"}[width]
            x = np.frombuffer(raw, dtype=dt).astype(np.float64) / float(2 ** (8 * width - 1))
        return x.reshape(-1, ch), rate
    x, rate, _ = A.read_wav(p)
    return x, rate


def _mono22(x: Any, rate: int) -> Any:
    np, signal, _ = _np()
    mono = x[: int(rate * MAX_SECONDS)].mean(axis=1)
    if rate != RATE:
        g = math.gcd(RATE, rate)
        mono = signal.resample_poly(mono, RATE // g, rate // g)
    return mono


def onset_envelope(y: Any) -> tuple[Any, float]:
    """Positive spectral flux per frame and the frame rate (Hz)."""
    np, signal, _ = _np()
    hop, n = 256, 2048
    if y.size < n * 2:
        return np.zeros(0), RATE / hop
    _, _, z = signal.stft(y, fs=RATE, nperseg=n, noverlap=n - hop, boundary=None, padded=False)
    mag = np.log1p(100 * np.abs(z))
    flux = np.maximum(0.0, np.diff(mag, axis=1)).sum(axis=0)
    flux = flux - signal.medfilt(flux, 31) if flux.size > 31 else flux
    return np.maximum(flux, 0.0), RATE / hop


def tempo(y: Any, duration: float) -> tuple[float | None, float, int]:
    """(BPM or None, confidence 0..1, number of onsets)."""
    np, signal, _ = _np()
    env, fps = onset_envelope(y)
    if env.size < 16 or duration < 1.5:
        return None, 0.0, 0
    thr = env.mean() + env.std()
    peaks, _ = signal.find_peaks(env, height=thr, distance=max(1, int(fps * 0.07)))
    if len(peaks) < 4:
        return None, 0.0, int(len(peaks))
    e = env - env.mean()
    ac = np.correlate(e, e, mode="full")[e.size - 1:]
    if ac[0] <= 0:
        return None, 0.0, int(len(peaks))
    ac = ac / ac[0]
    best, best_score = None, -1.0
    for bpm in np.arange(60.0, 180.5, 0.5):
        lag = 60.0 * fps / bpm
        i = int(round(lag))
        if i + 1 >= ac.size:
            continue
        score = ac[i] + 0.5 * (ac[min(ac.size - 1, int(round(2 * lag)))] if 2 * lag < ac.size else 0)
        score *= math.exp(-0.5 * (math.log2(bpm / 100.0) / 0.9) ** 2)  # prefer 70..140
        if score > best_score:
            best, best_score = float(bpm), float(score)
    if best is None or best_score < TEMPO_MIN_CONF:
        return None, 0.0, int(len(peaks))
    beats = duration * best / 60.0
    for n in (round(beats), round(beats / 4) * 4):  # a loop of whole beats (or bars)
        if n >= 4:
            exact = n * 60.0 / duration
            if abs(exact - best) / best < 0.04:
                best = exact
                break
    conf = max(0.0, min(1.0, best_score))
    return round(best, 2), round(conf, 2), int(len(peaks))


def chroma(y: Any) -> Any:
    np, signal, _ = _np()
    n = 8192
    if y.size < n:
        return np.zeros(12)
    f, _, z = signal.stft(y, fs=RATE, nperseg=n, noverlap=n // 2)
    power = (np.abs(z) ** 2).sum(axis=1)
    sel = (f >= 55) & (f <= 2000)
    pcs = np.round(12 * np.log2(f[sel] / 440.0) + 9).astype(int) % 12
    out = np.zeros(12)
    np.add.at(out, pcs, np.sqrt(power[sel]))
    return out


def note_of(chroma_vec: Any) -> str | None:
    """The pitch class of a single-note sound (one class holds NOTE_SHARE of the chroma), else None."""
    np = _np()[0]
    total = float(chroma_vec.sum())
    if total <= 0:
        return None
    top = int(np.argmax(chroma_vec))
    return NAMES[top] if chroma_vec[top] / total >= NOTE_SHARE else None


def key_of(chroma_vec: Any) -> tuple[str | None, float]:
    """('A minor', r) from a 12-bin chroma; None when no profile fits well or it is a single note."""
    np = _np()[0]
    if not np.any(chroma_vec) or note_of(chroma_vec):
        return None, 0.0
    best = (None, -2.0)
    for mode, prof in (("major", MAJOR), ("minor", MINOR)):
        prof = np.array(prof)
        for root in range(12):
            r = float(np.corrcoef(np.roll(prof, root), chroma_vec)[0, 1])
            if r > best[1]:
                best = (f"{NAMES[root]} {mode}", r)
    if best[1] < KEY_MIN_R:
        return None, round(best[1], 2)
    return best[0], round(best[1], 2)


NAME_BPM = re.compile(r"(?i)(?<![\d.])(\d{2,3}(?:\.\d+)?)\s*-?\s*bpm")
NAME_KEY = re.compile(r"(?<![A-Za-z0-9])([A-G])\s?(#|b|♯|♭)?\s*-?\s*((?i:maj(?:or)?|min(?:or)?)|m)(?![A-Za-z])")


def name_hints(name: str) -> dict[str, Any]:
    """Tempo and key that sample packs write into file names ('86 BPM A Min Piano', '170BPM_...', 'Bb maj')."""
    out: dict[str, Any] = {}
    m = NAME_BPM.search(name)
    if m and 40 <= float(m.group(1)) <= 250:
        out["bpm"] = float(m.group(1))
    k = NAME_KEY.search(name)
    if k:
        acc = {"♯": "#", "♭": "b"}.get(k.group(2) or "", k.group(2) or "")
        mode = "minor" if k.group(3).casefold().startswith("mi") or k.group(3) == "m" else "major"
        try:
            pc, _ = parse_key(k.group(1) + acc)
            out["key"] = f"{NAMES[pc]} {mode}"
        except ValueError:
            pass
    return out


DRUM_WORDS = re.compile(r"(?i)(?<![a-z])(kicks?|bd|snares?|sd|hi-?hats?|hh|hats?|claps?|cymbals?|crash|ride|toms?|"
                        r"percs?|percussion|rims?|shakers?|tamb\w*|gongs?|cowbell|congas?|bongos?|snaps?)(?![a-z])"
                        r"|底鼓|军鼓|踩镲|镲|拍手|嗵鼓|打击")


def drum_named(path: str | Path) -> bool:
    """A drum piece by its name or its folder's ('Kick Davis 2', 'Samples/Drums/Cymbal/...'): no key from it."""
    p = Path(path)
    return bool(DRUM_WORDS.search(p.stem) or DRUM_WORDS.search(p.parent.name))


def percussive(y: Any) -> bool:
    """A hit: most of the energy in the first 0.4 s, or one strike - the loudest moment within 80 ms of the start
    and no new attack after it (a 909 kick's long boom, a gong, a crash: one-shots without a key)."""
    np = _np()[0]
    if y.size == 0:
        return False
    e = y.astype(np.float64) ** 2
    total = float(e.sum())
    if total <= 0:
        return False
    if float(e[: int(0.4 * RATE)].sum()) / total >= 0.85:
        return True
    frame = int(0.02 * RATE)
    n = e.size // frame
    if n < 10:
        return False
    env = np.sqrt(e[: n * frame].reshape(n, frame).mean(axis=1))
    peak = int(np.argmax(env))
    if peak * 0.02 > 0.08:
        return False
    floor = 0.05 * env[peak]
    for i in range(peak + 5, n):  # a new attack: twice the lowest level of the 100 ms before, and audible
        if env[i] > floor and env[i] > 2.0 * env[i - 5:i].min():
            return False
    return True


def analyse(path: str | Path) -> dict[str, Any]:
    np, signal, _ = _np()
    x, rate = read_audio(path)
    duration = x.shape[0] / rate
    y = _mono22(x, rate)
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    out: dict[str, Any] = {"duration_s": round(duration, 3), "channels": int(x.shape[1]), "rate": rate,
                           "peak_dbfs": round(20 * math.log10(peak), 1) if peak > 0 else None}
    if y.size >= 2048:
        fr, psd = signal.welch(y, fs=RATE, nperseg=min(4096, y.size))
        total = float(psd.sum())
        out["centroid_hz"] = round(float((fr * psd).sum() / total)) if total > 0 else None
        out["low_end_pct"] = round(100 * float(psd[fr < 120].sum()) / total, 1) if total > 0 else None
    hit = percussive(y) or drum_named(path)
    hints = name_hints(Path(path).stem)
    bpm, conf, onsets = tempo(y, duration)
    out.update(bpm=bpm, bpm_confidence=conf, onsets=onsets, bpm_source="audio" if bpm else None)
    if hints.get("bpm") and duration >= 1.5:
        out.update(bpm=hints["bpm"], bpm_source="name")  # the pack's own label beats an estimate
    cv = chroma(y)
    k, r = key_of(cv) if duration >= KEY_MIN_S and not hit else (None, 0.0)  # hits carry no key
    out.update(key=k, key_r=r, note=note_of(cv), key_source="audio" if k else None)
    if hints.get("key") and not hit:
        out.update(key=hints["key"], key_source="name")
    # loop: a steady tempo; one-shot: a hit, or anything under 2 s; sustained: longer, without a beat (pads, chords)
    if hit and not (out["bpm"] and onsets >= 4):  # a drum loop is still a loop
        out["kind"] = "one-shot"
    elif out["bpm"] and duration >= 1.5 and (onsets >= 4 or out["bpm_source"] == "name"):
        out["kind"] = "loop"
    else:
        out["kind"] = "one-shot" if duration < 2.0 else "sustained"
    if duration >= 0.4:
        try:
            out["lufs"] = A.loudness(x[: int(rate * MAX_SECONDS)], rate)["integrated_lufs"]
        except Exception:  # noqa: BLE001 - silence, odd channel counts
            out["lufs"] = None
    return out


# ------------------------------------------------------------------ index --

def index_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CubaseAIBridge"
    base.mkdir(parents=True, exist_ok=True)
    return base / "samples.json"


def load_index(path: Path | None = None) -> dict[str, Any]:
    p = path or index_path()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"folders": [], "files": {}}


def save_index(data: dict[str, Any], path: Path | None = None) -> None:
    p = path or index_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def index_folders(folders: list[str], max_seconds: float = 120.0, path: Path | None = None) -> dict[str, Any]:
    """Analyse the audio files below the folders that are new or changed since the last run, for at most
    max_seconds (call again to go on); files that disappeared are dropped from the index."""
    t0 = time.monotonic()
    data = load_index(path)
    roots = [str(Path(f).expanduser().resolve()) for f in folders]
    missing = [r for r in roots if not Path(r).is_dir()]
    if missing:
        raise ValueError(f"not a folder: {', '.join(missing)}")
    data["folders"] = sorted(set(data.get("folders", [])) | set(roots))
    files = data.setdefault("files", {})
    seen: set[str] = set()
    todo: list[tuple[str, float, int]] = []
    for root in roots:
        for dirpath, _, names in os.walk(root):
            for n in names:
                if not n.casefold().endswith(AUDIO):
                    continue
                full = os.path.join(dirpath, n)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                seen.add(full)
                old = files.get(full)
                if (not old or old.get("mtime") != st.st_mtime or old.get("size") != st.st_size
                        or old.get("v") != ANALYSIS_VERSION):
                    todo.append((full, st.st_mtime, st.st_size))
    gone = [f for f in files if any(f.startswith(r + os.sep) or f == r for r in roots) and f not in seen]
    for f in gone:
        files.pop(f, None)
    done, failed = 0, []
    for full, mtime, size in todo:
        if time.monotonic() - t0 > max_seconds:
            break
        try:
            files[full] = {"mtime": mtime, "size": size, "v": ANALYSIS_VERSION, **analyse(full)}
        except Exception as e:  # noqa: BLE001 - unreadable or unusual files are listed, not fatal
            files[full] = {"mtime": mtime, "size": size, "v": ANALYSIS_VERSION, "error": str(e)[:200]}
            failed.append(full)
        done += 1
        if done % 50 == 0:
            save_index(data, path)
    save_index(data, path)
    return {"index": str(path or index_path()), "folders": roots, "analysed": done, "left": len(todo) - done,
            "failed": len(failed), "removed": len(gone), "files_in_index": len(files),
            "took_s": round(time.monotonic() - t0, 1),
            **({"note": "time budget used up: call again to analyse the rest"} if len(todo) > done else {})}


# ----------------------------------------------------------------- search --

def parse_key(text: str) -> tuple[int, str]:
    """'A minor', 'Am', 'F#m', 'Bb major', 'C' -> (pitch class, mode)."""
    t = text.strip().replace("♯", "#").replace("♭", "b")
    m = re.match(r"^([A-Ga-g])([#b]?)\s*(m|min|minor|-|maj|major|M)?$", t)
    if not m:
        raise ValueError(f"key {text!r}: use e.g. 'A minor', 'Am', 'F# major', 'Bb'")
    name = m.group(1).upper() + m.group(2)
    name = FLATS.get(name, name)
    mode = "minor" if (m.group(3) or "") in ("m", "min", "minor", "-") else "major"
    return NAMES.index(name), mode


def _key_match(have: str | None, want: tuple[int, str], relative: bool) -> int:
    """2 exact, 1 relative major / minor, 0 otherwise."""
    if not have:
        return 0
    pc, mode = parse_key(have)
    if (pc, mode) == want:
        return 2
    rel = ((want[0] + 3) % 12, "major") if want[1] == "minor" else ((want[0] + 9) % 12, "minor")
    return 1 if relative and (pc, mode) == rel else 0


# ------------------------------------------------------------- similarity --

FP_VERSION = 1
FP_BANDS = 20  # 50 Hz .. 10 kHz, log-spaced
FP_TIMES = (0.005, 0.01, 0.02, 0.035, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4, 0.55, 0.7, 0.85, 1.0, 1.5)
FP_CANDIDATES = 300


def fingerprint(path: str | Path) -> dict[str, Any]:
    """Timbre of a file: band levels (dB under its strongest band, 50 Hz .. 10 kHz, the first 10 s) and the level
    envelope (dB under its peak at 5 ms .. 1.5 s after the first moment within 20 dB of it)."""
    np, signal, _ = _np()
    x, rate = read_audio(path)
    y = _mono22(x[: int(rate * 10)], rate)
    if y.size < 512:
        raise ValueError("shorter than 25 ms")
    fr, psd = signal.welch(y, fs=RATE, nperseg=min(4096, max(256, 2 ** int(math.log2(y.size)))))
    edges = 50 * (10000 / 50) ** (np.arange(FP_BANDS + 1) / FP_BANDS)
    bands = []
    for a, b in zip(edges[:-1], edges[1:]):
        sel = (fr >= a) & (fr < b)
        bands.append(float(psd[sel].sum()) if sel.any() else float(np.interp((a + b) / 2, fr, psd)))
    top = max(bands) or 1e-20
    spec = [round(max(-60.0, 10 * math.log10(max(v, 1e-20) / top)), 1) for v in bands]
    hop = int(RATE * 0.005)
    frames = np.lib.stride_tricks.sliding_window_view(np.concatenate([y, np.zeros(hop * 2)]) ** 2, hop * 2)[::hop]
    env = 10 * np.log10(frames.mean(axis=1) + 1e-20)
    peak = float(env.max())
    start = int(np.argmax(env >= peak - 20))
    times = start + np.round(np.array(FP_TIMES) / 0.005).astype(int)
    shape = [round(max(-60.0, float(env[t]) - peak), 1) if t < len(env) else -60.0 for t in times]
    return {"v": FP_VERSION, "spec": spec, "env": shape}


def fp_distance(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Mean dB difference of the band levels plus half that of the envelopes (both clipped at -60 dB)."""
    spec = sum(abs(x - y) for x, y in zip(a["spec"], b["spec"])) / len(a["spec"])
    env = sum(abs(x - y) for x, y in zip(a["env"], b["env"])) / len(a["env"])
    return spec + 0.5 * env


def _similar(like: str, files: dict[str, Any], data: dict[str, Any], limit: int, path: Path | None) -> dict[str, Any]:
    target_path = Path(like).expanduser()
    if not target_path.is_file():
        raise ValueError(f"like: no such file {target_path}")
    target = fingerprint(target_path)
    info = files.get(str(target_path.resolve())) or analyse(target_path)
    # cheap prefilter on what the index already holds: duration, brightness, low end
    def near(v: dict[str, Any]) -> float:
        d = abs(math.log((v.get("duration_s") or 0.01) / max(info["duration_s"], 0.01)))
        if v.get("centroid_hz") and info.get("centroid_hz"):
            d += abs(math.log(v["centroid_hz"] / info["centroid_hz"])) * 2
        if v.get("low_end_pct") is not None and info.get("low_end_pct") is not None:
            d += abs(v["low_end_pct"] - info["low_end_pct"]) / 25
        return d

    pool = sorted((f for f in files if Path(f) != target_path.resolve()), key=lambda f: near(files[f]))[:FP_CANDIDATES]
    changed = False
    scored = []
    for f in pool:
        fp = files[f].get("fp")
        if not fp or fp.get("v") != FP_VERSION:
            try:
                fp = fingerprint(f)
            except (OSError, ValueError, RuntimeError):
                continue
            data["files"][f]["fp"] = fp
            changed = True
        scored.append((fp_distance(target, fp), f))
    if changed:
        save_index(data, path)
    scored.sort()
    rows = [{"file": f, "distance_db": round(d, 1), "similarity": round(math.exp(-d / 6.0), 2),
             **{k: files[f].get(k) for k in ("kind", "bpm", "key", "note", "duration_s", "centroid_hz", "low_end_pct")}}
            for d, f in scored[:limit]]
    return {"results": rows, "like": str(target_path), "compared": len(scored), "files_in_index": len(files),
            "how": "band levels 50 Hz .. 10 kHz and the attack / decay envelope against the given file; the "
                   f"{FP_CANDIDATES} closest by length, brightness and low end are compared"}


def find(bpm: float | None = None, bpm_tolerance: float = 4.0, half_double: bool = True, key: str | None = None,
         relative: bool = True, kind: str | None = None, min_s: float | None = None, max_s: float | None = None,
         brightness: str | None = None, words: str | None = None, folder: str | None = None, limit: int = 20,
         path: Path | None = None, like: str | None = None) -> dict[str, Any]:
    data = load_index(path)
    files = {f: v for f, v in data.get("files", {}).items() if "error" not in v}
    if not files:
        return {"results": [], "note": "the index is empty: run cubase_index_samples on your sample folders first"}
    if like:  # the other filters narrow the files compared
        narrowed = find(bpm, bpm_tolerance, half_double, key, relative, kind, min_s, max_s, brightness, words, folder,
                        limit=len(files), path=path)["results"] if any(
            v is not None for v in (bpm, key, kind, min_s, max_s, brightness, words, folder)) else None
        pool = files if narrowed is None else {r["file"]: files[r["file"]] for r in narrowed}
        return _similar(like, pool, data, limit, path)
    want_key = parse_key(key) if key else None
    centroids = sorted(v["centroid_hz"] for v in files.values() if v.get("centroid_hz"))

    def pct(c: float) -> float:
        import bisect

        return bisect.bisect_left(centroids, c) / max(1, len(centroids))

    terms = [w.casefold() for w in re.split(r"[\s,]+", words or "") if w]
    out = []
    for f, v in files.items():
        if folder and not f.casefold().startswith(str(Path(folder).expanduser()).casefold()):
            continue
        if kind and v.get("kind") != kind:
            continue
        if min_s is not None and v["duration_s"] < min_s or max_s is not None and v["duration_s"] > max_s:
            continue
        name = f.casefold()
        if terms and not all(t in name for t in terms):
            continue
        score = 0.0
        if bpm is not None:
            if not v.get("bpm"):
                continue
            cands = [(v["bpm"], 0.0)] + ([(v["bpm"] / 2, 0.4), (v["bpm"] * 2, 0.4)] if half_double else [])
            dist, penalty = min((abs(c - bpm), pen) for c, pen in cands)
            if dist > bpm_tolerance:
                continue
            score += 1.0 - dist / (bpm_tolerance + 1e-9) * 0.5 - penalty  # half / double time after the real tempo
        if want_key is not None:
            km = _key_match(v.get("key"), want_key, relative)
            if km == 0:
                continue
            score += 1.0 if km == 2 else 0.6
        if brightness and v.get("centroid_hz"):
            p = pct(v["centroid_hz"])
            if brightness == "dark" and p > 0.4 or brightness == "bright" and p < 0.6:
                continue
            score += (1 - p) if brightness == "dark" else p
        elif brightness:
            continue
        score += 0.2 * sum(1 for t in terms if t in Path(f).name.casefold())
        out.append((score, f, v))
    out.sort(key=lambda r: (-r[0], r[1]))
    rows = [{"file": f, "score": round(s, 2), **{k: v.get(k) for k in ("kind", "bpm", "key", "note", "duration_s", "lufs",
                                                                         "centroid_hz", "low_end_pct")}}
            for s, f, v in out[:limit]]
    return {"results": rows, "matches": len(out), "files_in_index": len(files)}
