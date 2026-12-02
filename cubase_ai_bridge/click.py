"""
A click track (cubase_click_track): every beat of from_bar..to_bar rendered as audio along the project's tempo
track and signatures (tempo changes, ramps and a tempo map written by cubase_follow_tempo included) - a short
1500 Hz blip on each bar's first beat, 1000 Hz on the others (accent_db louder on the one) - onto a new audio track.
For stems sent to someone who records to them, or to hear a followed tempo against the playing.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

PPQ = 480
BLIP_S = 0.025


def beat_ticks(tempo: Any, from_bar: int, to_bar: int) -> list[tuple[int, bool]]:
    """(tick, is the bar's first beat) of every beat in bars from_bar..to_bar."""
    out = []
    for bar in range(int(from_bar), int(to_bar) + 1):
        start = tempo.bar_start(bar)
        entry = tempo._bar_entry(start)
        step = PPQ * 4 // int(entry[3])
        for k in range(int(entry[2])):
            out.append((start + k * step, k == 0))
    return out


def render(tempo: Any, beats: list[tuple[int, bool]], rate: int, accent_db: float = 6.0) -> Any:
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    t0 = tempo.ticks_to_seconds(beats[0][0])
    end = tempo.ticks_to_seconds(beats[-1][0]) - t0 + 0.5
    out = np.zeros((int(math.ceil(end * rate)) + 1, 2))
    n = int(BLIP_S * rate)
    k = np.arange(n) / rate
    env = np.exp(-k / 0.006)
    hi = np.sin(2 * np.pi * 1500 * k) * env * 0.5
    lo = np.sin(2 * np.pi * 1000 * k) * env * 0.5 * 10 ** (-accent_db / 20)
    for tick, first in beats:
        a = int(round((tempo.ticks_to_seconds(tick) - t0) * rate))
        blip = hi if first else lo
        m = min(n, len(out) - a)
        if m > 0:
            out[a:a + m] += blip[:m, None]
    return out


class ClickOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edits = AudioEditOps(pm)
        self.Error = self.edits.Error

    def run(self, from_bar: int = 1, to_bar: int | None = None, name: str = "Click", accent_db: float = 6.0,
            rate: int = 48000) -> dict[str, Any]:
        from cubase_ai_bridge.audioedit import write_wav

        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        exp = self.edits.arr._exports(ops)
        tempo = exp["tempo"]
        if to_bar is None:
            ends = [c["end"] for cs in self.edits._clips(exp["dp"]).values() for c in cs if c.get("end")]
            last = max(ends) if ends else tempo.bar_start(int(from_bar) + 8)
            to_bar = max(int(from_bar), int(tempo.position(last).split(".")[0]))
        if int(to_bar) < int(from_bar):
            raise self.Error("to_bar is the last bar (at or after from_bar)")
        if not 0 <= float(accent_db) <= 24:
            raise self.Error("accent_db is 0..24")
        beats = beat_ticks(tempo, int(from_bar), int(to_bar))
        y = render(tempo, beats, rate, float(accent_db))
        folder = self.pm.project_folder() / "Audio"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"click_{from_bar}-{to_bar}_{int(time.time()) % 10**6}.wav"
        write_wav(path, y, rate)
        present = {m["name"] for m in self.edits.compose._mixer(ops)}
        track = name if name not in present else next(f"{name} {k}" for k in range(2, 50) if f"{name} {k}" not in present)
        self.pm.add_track("audio", track)
        start = beats[0][0]
        self.edits.media.import_audio(str(path), channel=track, position=tempo.position(start))
        placed = self.edits._placed(self.pm._ops(), track, path.name, start)
        bpms = sorted({round(tempo.bpm_at(t), 2) for t, _ in beats})
        return {"ok": True, "verified": placed is not None, "track": track, "file": str(path),
                "bars": [int(from_bar), int(to_bar)], "beats": len(beats),
                "tempo": bpms[0] if len(bpms) == 1 else {"from": bpms[0], "to": bpms[-1], "changes": len(bpms)},
                "took_s": round(time.monotonic() - t0, 1)}
