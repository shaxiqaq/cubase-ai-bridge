"""
Making the project follow a free-tempo recording (cubase_follow_tempo): the beats of one audio event are tracked,
the tempo track is written so that every bar line falls on the recording's downbeats, and the event is moved so its
first downbeat lands on a bar line. MIDI written afterwards then lines up with the performance.

- Beats: spectral-flux onset envelope (1024-point frames, hop 256); the tempo estimate folded into 70..140 BPM
  (a given `bpm` is taken as it is); beats tracked at twice that tempo with dynamic programming (each beat's score = its onset strength +
  the best earlier beat 0.5..2 periods back, penalised by the squared log of the period ratio), then the stronger
  of the two interleaved halves taken as the beats - eighth notes keep the tracker on the grid, the stronger half
  is the beat. Times are moved by 3/4 of a frame (where an onset shows in the flux); silent beats at the ends are
  dropped. Measured on a synthetic drummer speeding up 96 -> 112 BPM with +-8 ms jitter: every beat within 3 ms.
- Downbeat: of the beats_per_bar phases, the one whose beats carry the most low-band (< 150 Hz) rise - the kick.
- Tempo: one tempo per bar (bars between downbeats; resolution='beat': per beat). Bars before the first downbeat
  run at the first bar's tempo; the event is placed so its first downbeat lands on the next bar line.
- Check: the tempo map and the event are read back and each tracked beat's distance to the nearest grid beat measured.
"""

from __future__ import annotations

import math
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

N_FFT, HOP = 1024, 256
TIGHTNESS = 100.0


def _np() -> Any:
    from cubase_ai_bridge.analysis import _libs

    return _libs()[0]


def fold_bpm(bpm: float) -> float:
    while bpm >= 140:
        bpm /= 2
    while bpm < 70:
        bpm *= 2
    return bpm


def _dp(env: Any, period: float) -> list[int]:
    np = _np()
    n = len(env)
    score = env.copy()
    back = np.full(n, -1)
    offs = np.arange(max(1, int(round(period / 2))), int(round(period * 2)) + 1)
    penalty = -TIGHTNESS * np.log(offs / period) ** 2
    for t in range(int(offs[0]), n):
        valid = offs[offs <= t]
        cand = score[t - valid] + penalty[: len(valid)]
        j = int(np.argmax(cand))
        if cand[j] > 0:
            score[t] = env[t] + cand[j]
            back[t] = t - valid[j]
    tail = max(1, int(period))
    t = int(np.argmax(score[n - tail:])) + n - tail
    path = []
    while t >= 0:
        path.append(t)
        t = int(back[t])
    return path[::-1]


def track_beats(x: Any, rate: int, bpm: float | None = None) -> dict[str, Any]:
    """{beats: [s], bpm: the (folded) tempo tracked around}."""
    np = _np()
    from cubase_ai_bridge.musical import onset_envelope, tempo

    env, hop_s = onset_envelope(x, rate, N_FFT, HOP)
    if len(env) < 50 or float(env.max()) <= 0:
        raise ValueError("too short or no onsets to follow")
    if bpm is None:
        found = tempo(x, rate) or {}
        if not found.get("bpm"):
            raise ValueError("no steady pulse found: give bpm (about the recording's tempo)")
        bpm = fold_bpm(float(found["bpm"]))  # an estimate can be off by an octave; a given tempo is taken as it is
    bpm = float(bpm)
    env = env / (float(env.std()) or 1.0)
    eighths = _dp(env, 60.0 / (2 * bpm) / hop_s)

    def strength(ks: list[int]) -> float:
        return float(np.mean([env[max(0, k - 2):k + 3].max() for k in ks])) if ks else 0.0

    even, odd = eighths[0::2], eighths[1::2]
    picked = even if strength(even) >= strength(odd) else odd
    vals = [float(env[max(0, k - 2):k + 3].max()) for k in picked]
    floor = 0.1 * float(np.median(vals)) if vals else 0.0
    keep = [i for i, v in enumerate(vals) if v > floor]
    if keep:
        picked = picked[keep[0]:keep[-1] + 1]
    shift = 0.75 * N_FFT / rate
    return {"beats": [round(k * hop_s + shift, 4) for k in picked], "bpm": round(bpm, 2)}


def downbeat_phase(x: Any, rate: int, beats: list[float], per_bar: int) -> int:
    """Which of the first per_bar beats starts a bar: the most low-band rise on the bar starts."""
    np = _np()
    from scipy import signal

    mono = x.mean(axis=1) if x.ndim == 2 else x
    low = signal.sosfilt(signal.butter(4, 150, fs=rate, output="sos"), mono)
    hop = max(1, int(rate * 0.005))
    n = len(low) // hop
    env = np.sqrt(np.mean(low[: n * hop].reshape(n, hop) ** 2, axis=1))
    rise = np.maximum(0.0, np.diff(env, prepend=0.0))
    scores = []
    for k in range(min(per_bar, len(beats))):
        at = [int(b / 0.005) for b in beats[k::per_bar]]
        scores.append(float(np.mean([rise[max(0, i - 4):i + 6].max(initial=0.0) for i in at])) if at else 0.0)
    return int(np.argmax(scores)) if scores else 0


def tempo_plan(beats: list[float], per_bar: int, phase: int, resolution: str = "bar",
               beat_unit: int = 4) -> dict[str, Any]:
    """Tempo events from the first downbeat on, counted from bar 1 of the music: [{bar, beat, bpm}]; first downbeat (s)."""
    if resolution not in ("bar", "beat"):
        raise ValueError("resolution is 'bar' or 'beat'")
    q = 4.0 / beat_unit  # quarters per beat
    usable = beats[phase:]
    if len(usable) < per_bar + 1:
        raise ValueError("fewer than one bar of beats after the first downbeat")
    events = []
    if resolution == "bar":
        downs = usable[::per_bar]
        for i in range(len(downs) - 1):
            span = downs[i + 1] - downs[i]
            events.append({"bar": i, "beat": 0, "bpm": round(60.0 * per_bar * q / span, 3)})
    else:
        for i in range(len(usable) - 1):
            events.append({"bar": i // per_bar, "beat": i % per_bar,
                           "bpm": round(60.0 * q / (usable[i + 1] - usable[i]), 3)})
    return {"first_downbeat_s": usable[0], "events": events, "bars": len(usable[::per_bar]) - 1}


class FollowOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edits = AudioEditOps(pm)
        self.Error = self.edits.Error

    def _audio(self, exp: dict[str, Any], ev: dict[str, Any]) -> tuple[Any, int]:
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
        tmp = self.edits.arr._temp(".wav")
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

    def run(self, track: str, at: Any = None, bpm: float | None = None, beats_per_bar: int | None = None,
            downbeat: int | None = None, resolution: str = "bar", dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.arrangement import PPQ
        from cubase_ai_bridge.mastertrack import MasterTrackOps

        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        ch, _ = self.edits._channel(ops, track)
        if ch["type"] != "audio":
            raise self.Error(f"{ch['name']!r} is a {ch['type']} track: follow an audio recording")
        exp = self.edits.arr._exports(ops, keep_files=True)
        try:
            tempo = exp["tempo"]
            clips = self.edits._clips(exp["dp"]).get(ch["name"], [])
            if not clips:
                raise self.Error(f"{ch['name']!r} has no audio event")
            ev = clips[0] if at is None else self.edits._event(exp, ch["name"], self.edits._position(tempo, at))
            x, rate = self._audio(exp, ev)
        finally:
            for f in exp["files"]:
                try:
                    Path(f).unlink()
                except OSError:
                    pass
        entry = tempo._bar_entry(0)
        per_bar, unit = (int(beats_per_bar), 4) if beats_per_bar else (int(entry[2]), int(entry[3]))
        try:
            found = track_beats(x, rate, bpm)
            beats = found["beats"]
            phase = int(downbeat) % per_bar if downbeat is not None else downbeat_phase(x, rate, beats, per_bar)
            plan = tempo_plan(beats, per_bar, phase, resolution, unit)
        except ValueError as e:
            raise self.Error(str(e)) from None
        first_bpm = plan["events"][0]["bpm"]
        bar_s = per_bar * (4.0 / unit) * 60.0 / first_bpm
        d0 = plan["first_downbeat_s"]
        lead_bars = max(0, math.ceil(d0 / bar_s - 1e-9))  # bars before the first downbeat, at the first tempo
        start_bar = 1 + lead_bars
        event_start_s = lead_bars * bar_s - d0
        tempos = [{"bar": 1, "bpm": first_bpm}]
        for e in plan["events"]:
            bar = start_bar + e["bar"]
            if e["beat"]:
                tempos.append({"position": f"{bar}. {e['beat'] + 1}. 1.  0", "bpm": e["bpm"]})
            elif bar != 1:
                tempos.append({"bar": bar, "bpm": e["bpm"]})
        bpms = [e["bpm"] for e in plan["events"]]
        result: dict[str, Any] = {
            "track": ch["name"], "beats": len(beats), "tracked_around_bpm": found["bpm"],
            "bars": plan["bars"], "first_downbeat": {"beat": phase + 1, "at_s": round(d0, 3)},
            "tempo_range": [min(bpms), max(bpms)], "music_starts_at_bar": start_bar,
            "event_start_s": round(event_start_s, 4), "tempo_events": len(tempos),
        }
        if dry_run:
            return {**result, "ok": True, "tempos": tempos[:40], "dry_run": "analysed only; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        written = MasterTrackOps(self.pm).write(tempos, None, "replace", False, True)
        result["tempo_written"] = {"verified": written.get("verified")}
        ops = self.pm._ops()
        new_tempo, _ = self.edits.arr.tempo_map(ops)
        target = round(new_tempo.seconds_to_ticks(event_start_s))
        # where the event is now (an audio track in linear time keeps its seconds, one in musical time its bars):
        # found again by its file
        now = [c for c in self.edits._clips(self.edits.arr._exports(ops)["dp"]).get(ch["name"], [])
               if c.get("files") == ev.get("files")]
        if not now:
            raise self.Error("the event is not found after the tempo change", result)
        cur = min(now, key=lambda c: abs(c["start"] - target))
        if abs(cur["start"] - target) > 1:
            moved = self.edits.event(ch["name"], new_tempo.position((cur["start"] + cur["end"]) // 2), "move",
                                     to=new_tempo.position(target))
            result["moved"] = {"to": new_tempo.position(target), "ok": moved.get("ok")}
        # check: read the event and the map back; each beat's distance to the grid
        exp2 = self.edits.arr._exports(ops)
        tm = exp2["tempo"]
        placed = min(self.edits._clips(exp2["dp"]).get(ch["name"], []),
                     key=lambda c: abs(c["start"] - target), default=None)
        if placed is None:
            raise self.Error("the event is gone after the move", result)
        e_s = tm.ticks_to_seconds(placed["start"])
        beat_ticks = PPQ * 4 // unit
        errs = []
        for b in beats[phase:]:
            ticks = tm.seconds_to_ticks(e_s + b)
            grid = round(ticks / beat_ticks) * beat_ticks
            errs.append(abs(tm.ticks_to_seconds(grid) - (e_s + b)) * 1000)
        result["grid_error_ms"] = {"mean": round(sum(errs) / len(errs), 1), "max": round(max(errs), 1)}
        result["verified"] = bool(result["grid_error_ms"]["mean"] < 10 and result["grid_error_ms"]["max"] < 40)
        result.update(ok=True, took_s=round(time.monotonic() - t0, 1),
                      note="MIDI and other musical-time content follows the new tempo; audio events stay where they are in seconds")
        return result
