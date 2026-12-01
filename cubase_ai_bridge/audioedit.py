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
               "bitcrush", "downsample_hz", "chop")
ACTIONS = ("fade", "split", "delete", "process")
RENDER_WINDOW = ("正在渲染", "Rendering")
DECLICK_S = 0.002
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


TOKEN = re.compile(r"^(r?)(\d+)$|^[-.]$", re.I)


def chop(x: Any, rate: int, bounds: list[int], pattern: Any) -> tuple[Any, list[str]]:
    """Slices between sample bounds, played in the order of pattern: '1 2 3 3 - r4' (slice numbers from 1; '-'
    or '.' a slice of silence; r = reversed). Every slice edge gets a 2 ms fade against clicks."""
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
            raise AudioEditError(f"chop pattern token {tok!r}: slice number (1..{len(slices)}), r<n> reversed, '-' silence")
        if tok in ("-", "."):
            parts.append(np.zeros((len(slices[0]), x.shape[1])))
            used.append("-")
            continue
        n = int(m.group(2))
        if not 1 <= n <= len(slices):
            raise AudioEditError(f"chop slice {n}: the event has {len(slices)} slices")
        seg = slices[n - 1][::-1] if m.group(1) else slices[n - 1]
        parts.append(declick(seg, rate))
        used.append(tok)
    return np.concatenate(parts, axis=0), used


def process(x: Any, rate: int, operations: list[dict[str, Any]], slice_bounds: Any = None) -> tuple[Any, list[str]]:
    """Apply operations in order; each is one {name: value} (see PROCESS_OPS). slice_bounds(grid) gives the chop
    slice edges in samples for a grid like '1/8' (needs the tempo, so the caller provides it)."""
    np, _ = _libs()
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
            if not -24 <= float(value) <= 24:
                raise AudioEditError("pitch is -24..24 semitones")
            y = pitch_shift(y, float(value))
            done.append(f"pitch {float(value):+g} st (length kept)")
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
        elif name == "chop":
            if not isinstance(value, dict) or "pattern" not in value:
                raise AudioEditError("chop is {grid: '1/8', pattern: '1 2 3 3 - r4'}")
            if slice_bounds is None:
                raise AudioEditError("chop needs the tempo (slice grid)")
            bounds = slice_bounds(value.get("grid", "1/8"), len(y))
            y, used = chop(y, rate, bounds, value["pattern"])
            done.append(f"chopped into {len(bounds) - 1} x {value.get('grid', '1/8')}: {' '.join(used)}")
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
        return {t["name"]: [c for c in t["clips"] if c["end"] is not None] for t in dp.tracks}

    def _event(self, exp: dict[str, Any], name: str, at: int) -> dict[str, Any]:
        clips = [c for c in self._clips(exp["dp"]).get(name, []) if c["start"] <= at < c["end"]]
        tempo = exp["tempo"]
        if not clips:
            raise self.Error(f"no event on {name!r} at {tempo.position(at)}",
                             [[tempo.position(c["start"]), tempo.position(c["end"])] for c in self._clips(exp["dp"]).get(name, [])][:30])
        if len(clips) > 1:
            raise self.Error(f"{len(clips)} events overlap at {tempo.position(at)} on {name!r}: give a position where only one is")
        return clips[0]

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
        rows = {t["name"]: t for t in read["tracks"]}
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
             replace: bool = True, dry_run: bool = False) -> dict[str, Any]:
        if action not in ACTIONS:
            raise self.Error(f"action is one of {', '.join(ACTIONS)}")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("editing audio needs Cubase 15.0.20+ (mixer tree)")
        t0 = time.monotonic()
        ch, mixer = self._channel(ops, track)
        if ch["type"] != "audio" and action in ("fade", "process"):
            raise self.Error(f"{ch['name']!r} is a {ch['type']} track: fades and processing are for audio events")
        cursor = ops.transport().get("position")
        exp = self.arr._exports(ops, keep_files=action == "process")
        try:
            tempo = exp["tempo"]
            at_tick = self._position(tempo, at)
            ev = self._event(exp, ch["name"], at_tick)
            before = self._clips(exp["dp"])
            info = {"track": ch["name"], "event": [tempo.position(ev["start"]), tempo.position(ev["end"])],
                    "file": (ev.get("files") or [None])[0]}
            if action == "process":
                return self._process(ops, ch, mixer, exp, ev, operations or [], replace, dry_run, info, t0)
        finally:
            if action == "process":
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
        if action == "split":
            edges = sorted({round(c["start"]) for c in inside} | {round(c["end"]) for c in inside})
            want = sorted({s, e} | {tempo.parse_position(p) for p in result["at"]})
            ok = all(any(abs(x - w) <= 1 for x in edges) for w in want)
            return {"verified": ok, "events_now": [[tempo.position(c["start"]), tempo.position(c["end"])] for c in inside]}
        if action == "fade":
            c = next((c for c in inside if abs(round(c["start"]) - s) <= 1), None)
            if c is None:
                return {"verified": False, "read_back": "the event is no longer there"}
            got = {k: c.get(k, 0.0) for k in result["want"]}
            ok = all(abs(got[k] - v) <= 0.02 for k, v in result["want"].items())
            return {"verified": ok, "read_back": got}
        return {}

    # ------------------------------------------------------------ process --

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

        try:
            y, done = process(seg, rate, operations, slice_bounds)
        except AudioEditError as err:
            raise self.Error(str(err)) from None
        new_s = len(y) / rate
        end_tick = round(tempo.seconds_to_ticks(sec0 + new_s))
        result: dict[str, Any] = {**info, "action": "process", "applied": done,
                                  "length_s": [round(len(seg) / rate, 3), round(new_s, 3)],
                                  "new_event": [tempo.position(s), tempo.position(end_tick)], "replace": replace}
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
            imported = self.media.import_audio(str(path), channel=target["name"], position=tempo.position(s))
            # import_audio's own check (the next event boundary moved) misses an event that ends where the next
            # one starts: look for the file's event in the export instead
            placed = self._placed(ops, target["name"], path.name, s)
            if placed is None:
                if replace:
                    ops.run_command("Edit/Undo")  # nothing was imported: this takes the deletion back
                raise self.Error("the processed file was not imported" + (" (the deleted event is back)" if replace else ""),
                                 imported)
            fade_in, fade_out = ev.get("fade_in_s"), ev.get("fade_out_s")
            if fade_in or fade_out:
                mixer2 = self.compose._mixer(ops)
                self._select_event(ops, target, mixer2, tempo, (s + end_tick) // 2)
                if fade_in:
                    ops.set_transport(position=tempo.position(round(tempo.seconds_to_ticks(sec0 + fade_in))))
                    self._run(ops, "Audio/Fade In to Cursor", "fading")
                if fade_out:
                    ops.set_transport(position=tempo.position(round(tempo.seconds_to_ticks(sec0 + new_s - fade_out))))
                    self._run(ops, "Audio/Fade Out to Cursor", "fading")
        finally:
            if cursor:
                ops.set_transport(position=cursor)
        hit = self._placed(ops, target["name"], path.name, s)
        got_s = (hit.get("audio_s") or tempo.ticks_to_seconds(hit["end"]) - sec0) if hit is not None else None
        result["verified"] = got_s is not None and abs(got_s - new_s) < 0.02
        if hit is None:
            result["read_back"] = "no event of the new file at the start position"
        result["track"] = target["name"]
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result["verified"]
        return result
