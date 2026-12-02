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


def beats_from_envelope(env: Any, hop_s: float, bpm: float) -> list[float]:
    """Beat times (s, frame starts) of an onset envelope: tracked at twice `bpm` (eighths keep the tracker on the
    grid), the stronger half kept, silent beats at the ends dropped."""
    np = _np()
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
    return [k * hop_s for k in picked]


def track_beats(x: Any, rate: int, bpm: float | None = None) -> dict[str, Any]:
    """{beats: [s], bpm: the (folded) tempo tracked around} of audio."""
    from cubase_ai_bridge.musical import onset_envelope, tempo

    env, hop_s = onset_envelope(x, rate, N_FFT, HOP)
    if len(env) < 50 or float(env.max()) <= 0:
        raise ValueError("too short or no onsets to follow")
    if bpm is None:
        found = tempo(x, rate) or {}
        if not found.get("bpm"):
            raise ValueError("no steady pulse found: give bpm (about the recording's tempo)")
        bpm = fold_bpm(float(found["bpm"]))  # an estimate can be off by an octave; a given tempo is taken as it is
    shift = 0.75 * N_FFT / rate  # where an onset shows in the flux
    return {"beats": [round(b + shift, 4) for b in beats_from_envelope(env, hop_s, float(bpm))], "bpm": round(float(bpm), 2)}


# ------------------------------------------------------------------- MIDI --

MIDI_HOP_S = 0.005


def notes_envelope(onsets: list[tuple[float, int]], hop_s: float = MIDI_HOP_S) -> tuple[Any, float]:
    """An onset envelope from note starts (seconds, velocity): each note adds velocity / 127 at its frame (and half
    to the frames beside it)."""
    np = _np()
    if not onsets:
        return np.zeros(0), hop_s
    n = int(max(s for s, _ in onsets) / hop_s) + int(2.0 / hop_s)
    env = np.zeros(n)
    for s, v in onsets:
        k = int(round(s / hop_s))
        if 0 <= k < n:
            env[k] += v / 127.0
    return np.convolve(env, [0.5, 1.0, 0.5], "same"), hop_s


def envelope_tempo(env: Any, hop_s: float) -> float:
    """The tempo (70..140 BPM) whose beat period the envelope's autocorrelation likes best (with its double time)."""
    np = _np()
    e = env - env.mean()
    ac = np.correlate(e, e, "full")[len(e) - 1:]
    best, best_bpm = -np.inf, 120.0
    for bpm in np.arange(70.0, 140.0, 0.5):
        lag = 60.0 / bpm / hop_s
        val = 0.0
        for mult in (1, 2):
            k = int(round(lag * mult))
            if k < len(ac):
                val += ac[k] / mult
        if val > best:
            best, best_bpm = val, float(bpm)
    return best_bpm


def midi_downbeat(notes: list[tuple[float, int, int]], beats: list[float], per_bar: int) -> int:
    """Which of the first per_bar beats starts a bar: the most velocity - low notes (below C2 = 48) counted twice -
    on the bar starts. notes: (seconds, key, velocity)."""
    scores = []
    for k in range(min(per_bar, len(beats))):
        starts = beats[k::per_bar]
        total = 0.0
        for s, key, vel in notes:
            if any(abs(s - b) < 0.04 for b in starts):
                total += vel * (2.0 if key < 48 else 1.0)
        scores.append(total / max(1, len(starts)))
    return max(range(len(scores)), key=lambda i: scores[i]) if scores else 0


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


def tempo_events(plan: dict[str, Any], per_bar: int, unit: int) -> tuple[list[dict[str, Any]], int, float]:
    """(tempo track events, the bar the music's first downbeat lands on, that bar's time in s): the bars before it
    run at the first bar's tempo."""
    first_bpm = plan["events"][0]["bpm"]
    bar_s = per_bar * (4.0 / unit) * 60.0 / first_bpm
    lead_bars = max(0, math.ceil(plan["first_downbeat_s"] / bar_s - 1e-9))
    start_bar = 1 + lead_bars
    tempos = [{"bar": 1, "bpm": first_bpm}]
    for e in plan["events"]:
        bar = start_bar + e["bar"]
        if e["beat"]:
            tempos.append({"position": f"{bar}. {e['beat'] + 1}. 1.  0", "bpm": e["bpm"]})
        elif bar != 1:
            tempos.append({"bar": bar, "bpm": e["bpm"]})
    return tempos, start_bar, lead_bars * bar_s


class FollowOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edits = AudioEditOps(pm)
        self.Error = self.edits.Error

    def _audio(self, exp: dict[str, Any], ev: dict[str, Any]) -> tuple[Any, int]:
        return self.edits._event_audio(exp, ev)

    def run(self, track: str, at: Any = None, bpm: float | None = None, beats_per_bar: int | None = None,
            downbeat: int | None = None, resolution: str = "bar", dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.arrangement import PPQ
        from cubase_ai_bridge.mastertrack import MasterTrackOps

        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        ch, _ = self.edits._channel(ops, track)
        if ch["type"] in ("midi", "instrument"):
            return self._run_midi(ops, ch, bpm, beats_per_bar, downbeat, resolution, dry_run, t0)
        if ch["type"] != "audio":
            raise self.Error(f"{ch['name']!r} is a {ch['type']} track: follow an audio recording or a MIDI performance")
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
        d0 = plan["first_downbeat_s"]
        tempos, start_bar, lead_s = tempo_events(plan, per_bar, unit)
        event_start_s = lead_s - d0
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

    def _run_midi(self, ops: Any, ch: dict[str, Any], bpm: float | None, beats_per_bar: int | None,
                  downbeat: int | None, resolution: str, dry_run: bool, t0: float) -> dict[str, Any]:
        """A MIDI performance played without a click: beats from its note starts, the tempo track written, and the
        notes moved onto the new grid so each keeps the time (in seconds) it was played at, its first downbeat on a
        bar line (written back through cubase_edit_midi replace; controller events stay where they were)."""
        from cubase_ai_bridge.arrangement import PPQ
        from cubase_ai_bridge.mastertrack import MasterTrackOps
        from cubase_ai_bridge.midiedit import MidiEditOps

        content = self.edits.arr.track_content(ops, ch["name"], with_parts=False)
        tempo = content["tempo"]
        notes = sorted(content["notes"], key=lambda n: n["start"])
        if len(notes) < 8:
            raise self.Error(f"{ch['name']!r} holds {len(notes)} notes: too few to follow")
        secs = [(tempo.ticks_to_seconds(n["start"]), tempo.ticks_to_seconds(n["end"]), n["key"], n["vel"]) for n in notes]
        entry = tempo._bar_entry(0)
        per_bar, unit = (int(beats_per_bar), 4) if beats_per_bar else (int(entry[2]), int(entry[3]))
        env, hop_s = notes_envelope([(s, v) for s, _, _, v in secs])
        try:
            bpm_used = float(bpm) if bpm else envelope_tempo(env, hop_s)
            beats = beats_from_envelope(env, hop_s, bpm_used)
            phase = int(downbeat) % per_bar if downbeat is not None else midi_downbeat(
                [(s, k, v) for s, _, k, v in secs], beats, per_bar)
            plan = tempo_plan(beats, per_bar, phase, resolution, unit)
        except ValueError as e:
            raise self.Error(str(e)) from None
        tempos, start_bar, lead_s = tempo_events(plan, per_bar, unit)
        shift = lead_s - plan["first_downbeat_s"]  # every note moves by this in seconds
        bpms = [e["bpm"] for e in plan["events"]]
        result: dict[str, Any] = {
            "track": ch["name"], "notes": len(notes), "beats": len(beats), "tracked_around_bpm": round(bpm_used, 2),
            "bars": plan["bars"], "first_downbeat": {"beat": phase + 1, "at_s": round(plan["first_downbeat_s"], 3)},
            "tempo_range": [min(bpms), max(bpms)], "music_starts_at_bar": start_bar, "tempo_events": len(tempos),
        }
        if dry_run:
            return {**result, "ok": True, "tempos": tempos[:40], "dry_run": "analysed only; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        written = MasterTrackOps(self.pm).write(tempos, None, "replace", False, True)
        result["tempo_written"] = {"verified": written.get("verified")}
        ops = self.pm._ops()
        new_tempo, _ = self.edits.arr.tempo_map(ops)
        moved = []
        for s, e, key, vel in secs:
            a = new_tempo.seconds_to_ticks(s + shift)
            b = new_tempo.seconds_to_ticks(e + shift)
            moved.append([key, round(a / PPQ, 4), round(max(b - a, 1) / PPQ, 4), vel])
        last_bar = max(1, int(new_tempo.position(round(max(n[1] + n[2] for n in moved) * PPQ)).split(".")[0]) + 1)
        old_last = int(tempo.position(max(n["end"] for n in notes)).split(".")[0]) + 1
        edit = MidiEditOps(self.pm).edit(ch["name"], 1, max(last_bar, old_last), action="replace",
                                         new={"notes": moved}, verify=True)
        result["notes_rewritten"] = {"verified": edit.get("verified"), "parts": edit.get("parts_rewritten")}
        # check: the beats, moved like the notes, against the new grid
        beat_ticks = PPQ * 4 // unit
        errs = []
        for b in beats[phase:]:
            ticks = new_tempo.seconds_to_ticks(b + shift)
            grid = round(ticks / beat_ticks) * beat_ticks
            errs.append(abs(new_tempo.ticks_to_seconds(grid) - (b + shift)) * 1000)
        result["grid_error_ms"] = {"mean": round(sum(errs) / len(errs), 1), "max": round(max(errs), 1)}
        result["verified"] = bool(edit.get("verified") and result["grid_error_ms"]["mean"] < 10)
        result.update(ok=True, took_s=round(time.monotonic() - t0, 1),
                      note="the notes keep their played timing (seconds); controller events (pedal, bends) stay at "
                           "their old bar positions")
        return result

