"""
Chops (cubase_export_chops): an audio event cut at its silences into its phrases / hits, each written as its own WAV
(5 ms fades) named with its number and - for pitched material - its main note ('Vox_chop_03_A3.wav'), in
<project>/Chops or `folder`: a vocal chopped for a sampler, a drum take into one-shots. Returns each chop's place in
the song (bars), length and note. Each chop starts 5 ms before its attack and ends 20 ms after its sound.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def slices(silences: list[tuple[float, float]], duration: float, min_len_s: float) -> list[tuple[float, float]]:
    """The sounding stretches between silences (seconds), at least min_len_s long."""
    out, t = [], 0.0
    for a, b in sorted(silences):
        if a - t >= min_len_s:
            out.append((round(t, 3), round(a, 3)))
        t = max(t, b)
    if duration - t >= min_len_s:
        out.append((round(t, 3), round(duration, 3)))
    return out


def trim(x: Any, rate: int, a: float, b: float, threshold_db: float) -> tuple[float, float]:
    """The slice a..b (seconds) cut to its sound: from 5 ms before the first 5 ms frame over threshold_db to 20 ms
    after the last (a sampler's chop starts on the attack)."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    i0, i1 = int(a * rate), int(b * rate)
    seg = x[i0:i1]
    hop = max(1, int(0.005 * rate))
    n = len(seg) // hop
    if n < 2:
        return a, b
    mono = seg.mean(axis=1) if seg.ndim == 2 else seg
    rms = np.sqrt((mono[: n * hop].reshape(n, hop) ** 2).mean(axis=1))
    loud = np.flatnonzero(20 * np.log10(np.maximum(rms, 1e-12)) > threshold_db)
    if not len(loud):
        return a, b
    start = max(0, int(loud[0]) * hop - hop)
    end = min(len(seg), (int(loud[-1]) + 1) * hop + int(0.02 * rate))
    return round(a + start / rate, 3), round(a + end / rate, 3)


def main_note(x: Any, rate: int) -> str | None:
    """The longest-held note of the slice (C3 = 60 names), None when unpitched."""
    from cubase_ai_bridge.audiomidi import melody

    notes = melody(x, rate)
    if not notes:
        return None
    best = max(notes, key=lambda n: n["end_s"] - n["start_s"])
    if best["end_s"] - best["start_s"] < 0.08:
        return None
    k = int(round(best["pitch"]))
    return f"{NAMES[k % 12]}{k // 12 - 2}"


class ChopOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edits = AudioEditOps(pm)
        self.Error = self.edits.Error

    def run(self, track: str, at: Any = None, min_silence_s: float = 0.25, threshold_db: float | None = None,
            min_len_s: float = 0.12, folder: str | None = None, name: str | None = None) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import _libs
        from cubase_ai_bridge.audioedit import write_wav
        from cubase_ai_bridge.silence import find_silences

        np = _libs()[0]
        if not 0.05 <= min_silence_s <= 5 or not 0.02 <= min_len_s <= 10:
            raise self.Error("min_silence_s is 0.05..5 and min_len_s 0.02..10")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        ch, _ = self.edits._channel(ops, track)
        if ch["type"] != "audio":
            raise self.Error(f"{ch['name']!r} is a {ch['type']} track: chops come from audio")
        exp = self.edits.arr._exports(ops, keep_files=True)
        try:
            tempo = exp["tempo"]
            clips = self.edits._clips(exp["dp"]).get(ch["name"], [])
            if not clips:
                raise self.Error(f"{ch['name']!r} has no audio event")
            ev = clips[0] if at is None else self.edits._event(exp, ch["name"], self.edits._position(tempo, at))
            x, rate = self.edits._event_audio(exp, ev)
        finally:
            for f in exp["files"]:
                try:
                    Path(f).unlink()
                except OSError:
                    pass
        found = find_silences(x, rate, threshold_db, min_silence_s, 0.01)
        parts = slices(found["silences"], len(x) / rate, min_len_s)
        if not parts:
            raise self.Error("no sounding stretch between silences: lower min_silence_s or give threshold_db",
                             {"threshold_db": found["threshold_db"]})
        out_dir = Path(folder).expanduser() if folder else Path(self.pm.project_folder()) / "Chops"
        out_dir.mkdir(parents=True, exist_ok=True)
        label = re.sub(r"[^\w\-]+", "_", name or ch["name"])[:30] or "chop"
        sec0 = tempo.ticks_to_seconds(ev["start"])
        fade = max(1, int(0.005 * rate))
        rows = []
        parts = [trim(x, rate, a, b, found["threshold_db"]) for a, b in parts]
        for k, (a, b) in enumerate(parts, 1):
            seg = x[int(a * rate):int(b * rate)].copy()
            w = np.ones(len(seg))
            w[:fade] = np.linspace(0, 1, min(fade, len(seg)))[: len(w[:fade])]
            w[-fade:] = np.linspace(1, 0, min(fade, len(seg)))[-len(w[-fade:]):]
            seg *= w[:, None]
            note = main_note(seg, rate)
            path = out_dir / f"{label}_chop_{k:02d}{'_' + note if note else ''}.wav"
            write_wav(path, seg, rate)
            rows.append({"file": path.name, "at": tempo.position(round(tempo.seconds_to_ticks(sec0 + a))),
                         "seconds": round(b - a, 3), **({"note": note} if note else {})})
        return {"ok": True, "verified": all((out_dir / r["file"]).is_file() for r in rows), "track": ch["name"],
                "folder": str(out_dir), "chops": rows, "threshold_db": found["threshold_db"],
                "took_s": round(time.monotonic() - t0, 1)}
