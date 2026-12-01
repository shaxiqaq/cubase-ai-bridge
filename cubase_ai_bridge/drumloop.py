"""
Drum loops built from one-shot samples (no drum plug-in): the pattern is rendered into one WAV at the project's
tempo (every hit placed through the tempo map, ramps included) and imported onto an audio track.

The kit: a file per drum, or words to look up in the sample index (cubase_index_samples); unnamed drums take the
best one-shot whose file name carries the drum's name. Patterns are cubase_write_midi's drum strings (one
character per step: X accent, x hit, o soft, g ghost, . rest).
"""

from __future__ import annotations

import math
import random
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

GAINS = {"X": 1.0, "x": 0.8, "o": 0.5, "g": 0.3}
RESTS = set(".-_ ")
ALIASES = {
    "kick": ("kick", "kik", "bd", "bassdrum", "kicks"), "snare": ("snare", "snr", "sd", "snares"),
    "hat": ("hat", "hihat", "hh", "chh", "closedhat", "closedhh", "hats", "hihats"),
    "open_hat": ("openhat", "openhh", "ohh", "oh", "open"),
    "clap": ("clap", "clp", "claps"), "rim": ("rim", "rimshot", "sidestick", "stick"), "perc": ("perc", "percussion"),
    "tom": ("tom", "toms"), "shaker": ("shaker", "shk"), "crash": ("crash", "cymbal"), "ride": ("ride",),
    "cowbell": ("cowbell", "bell"),
}
ROLE = {"bd": "kick", "sd": "snare", "hh": "hat", "closed_hat": "hat", "ohh": "open_hat", "oh": "open_hat"}
TAIL_S = 2.0
MAX_S = 300.0


class DrumLoopError(ValueError):
    pass


def _np() -> Any:
    from cubase_ai_bridge.analysis import _libs

    return _libs()[0]


def parse_pattern(pattern: dict[str, str]) -> dict[str, str]:
    if not isinstance(pattern, dict) or not pattern:
        raise DrumLoopError("pattern is {drum: 'x...x...'}, one character per step (X accent, x hit, o soft, g ghost, . rest)")
    out = {}
    for name, steps in pattern.items():
        s = str(steps).replace(" ", "")
        bad = sorted({c for c in s if c not in GAINS and c not in RESTS})
        if bad:
            raise DrumLoopError(f"pattern for {name!r} has {bad}: use X x o g and . for rests")
        out[str(name)] = s
    return out


AVOID = re.compile(r"(?i)\b(rev|reverse|reversed|fx|riser|sweep|loop|fill|roll|build|noise|vox|vocal)\b")


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.casefold()) if t}


def pick_sample(rows: list[dict[str, Any]], groups: list[set[str]], role: str) -> str | None:
    """The best one-shot for a drum among sample-index rows: each group of alternative words must match a whole
    word of the file name or its folders (a folder named after the drum counts most), no reversed / fx / loop takes,
    closed hats without 'open', short hits first."""
    best: tuple[float, str] | None = None
    for r in rows:
        p = Path(r["file"])
        name_t, folder_t = _tokens(p.stem), set().union(*(_tokens(x) for x in p.parts[:-1])) if p.parts[:-1] else set()
        if not all(g & (name_t | folder_t) for g in groups):
            continue
        score = sum(2.0 for g in groups if g & folder_t) + sum(1.0 for g in groups if g & name_t)
        if AVOID.search(p.stem):
            score -= 3
        if role == "hat" and name_t & {"open", "oh", "ohh", "openhat", "openhh"}:
            score -= 3
        dur = r.get("duration_s") or 1.0
        score -= min(1.0, dur / 2.0)
        if best is None or score > best[0]:
            best = (score, r["file"])
    return best[1] if best else None


def render(samples: dict[str, tuple[Any, int]], hits: list[tuple[str, float, float]], rate: int, length_s: float) -> Any:
    """Mix one-shots: hits = [(drum, seconds, gain)], samples = {drum: (frames x channels, rate)}; stereo out."""
    np = _np()
    from cubase_ai_bridge.audioedit import resample

    ready = {}
    for name, (x, r) in samples.items():
        y = x if x.ndim == 2 else x[:, None]
        if y.shape[1] == 1:
            y = np.repeat(y, 2, axis=1)
        y = y[:, :2]
        if r != rate:
            y = resample(y, rate / r)
        ready[name] = y
    tail = max((len(y) for y in ready.values()), default=0) / rate
    out = np.zeros((int(math.ceil((length_s + min(TAIL_S, tail)) * rate)) + 1, 2))
    for name, at, gain in hits:
        y = ready[name]
        i = max(0, int(round(at * rate)))
        n = min(len(y), len(out) - i)
        if n > 0:
            out[i:i + n] += y[:n] * gain
    return out


class DrumLoopOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.audioedit import AudioEditOps

        self.pm = pm
        self.edit = AudioEditOps(pm)
        self.arr = self.edit.arr
        self.media = self.edit.media
        self.Error = self.edit.Error

    def _kit(self, pattern: dict[str, str], kit: dict[str, str] | None) -> dict[str, str]:
        from cubase_ai_bridge import samples

        chosen = {}
        for name in pattern:
            want = (kit or {}).get(name)
            if want and Path(str(want)).expanduser().is_file():
                chosen[name] = str(Path(str(want)).expanduser())
                continue
            role = ROLE.get(name.casefold().replace(" ", "_"), name.casefold().replace(" ", "_"))
            if want:
                found = samples.find(kind="one-shot", words=str(want).split()[0], limit=400)
                pick = pick_sample(found.get("results", []), [_tokens(str(want))], role)
            else:
                aliases = ALIASES.get(role, (role,))
                rows: dict[str, dict[str, Any]] = {}
                for a in aliases:  # each alias as a substring query, scored as whole words afterwards
                    for r in samples.find(kind="one-shot", words=a, limit=400).get("results", []):
                        rows[r["file"]] = r
                found = {"results": list(rows.values())}
                pick = pick_sample(found["results"], [set(aliases)], role)
            if pick is None:
                raise self.Error(f"no one-shot sample for {name!r} (words {words!r}) in the sample index: give a file "
                                 "in kit, or run cubase_index_samples on your sample folders", found.get("note"))
            chosen[name] = pick
        return chosen

    def build(self, track: str, bar: int = 1, pattern: dict[str, str] | None = None, kit: dict[str, str] | None = None,
              repeat: int = 1, steps: int = 16, swing: float = 50.0, humanize_ms: float = 0.0,
              humanize_velocity: float = 0.0, seed: int = 1, gain_db: float = 0.0, dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.audioedit import write_wav
        from cubase_ai_bridge.samples import read_audio

        try:
            lanes = parse_pattern(pattern or {})
        except DrumLoopError as e:
            raise self.Error(str(e)) from None
        if not 50 <= swing <= 75 or steps < 1 or repeat < 1:
            raise self.Error("swing is 50..75, steps and repeat at least 1")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        tempo, _ = self.arr.tempo_map(ops)
        start = tempo.bar_start(bar)
        entry = tempo._bar_entry(start)
        bar_ticks = entry[2] * 4 * 480 / entry[3]
        step_ticks = bar_ticks / steps
        block_bars = max(math.ceil(len(s) / steps) for s in lanes.values())
        block = block_bars * bar_ticks
        sec0 = tempo.ticks_to_seconds(start)
        kit_files = self._kit(lanes, kit)
        rng = random.Random(seed)
        hits: list[tuple[str, float, float]] = []
        for r in range(repeat):
            for name, s in lanes.items():
                lane_len = math.ceil(len(s) / steps) * bar_ticks
                for rep in range(int(block // lane_len)):
                    for i, ch in enumerate(s):
                        if ch not in GAINS:
                            continue
                        tick = start + r * block + rep * lane_len + i * step_ticks
                        if i % 2 == 1 and swing != 50:
                            tick += (swing / 100 - 0.5) * 2 * step_ticks
                        at = tempo.ticks_to_seconds(tick) - sec0
                        if humanize_ms:
                            at = max(0.0, at + rng.uniform(-humanize_ms, humanize_ms) / 1000)
                        gain = GAINS[ch] * (1 + (rng.uniform(-humanize_velocity, humanize_velocity) / 100 if humanize_velocity else 0))
                        hits.append((name, at, gain * 10 ** (gain_db / 20)))
        end_tick = start + repeat * block
        length_s = tempo.ticks_to_seconds(end_tick) - sec0
        if length_s > MAX_S:
            raise self.Error(f"the loop would be {length_s:.0f} s long (max {MAX_S:.0f})")
        result: dict[str, Any] = {"track": track, "start": tempo.position(start), "end": tempo.position(end_tick),
                                  "kit": kit_files, "hits": len(hits), "length_s": round(length_s, 3)}
        if dry_run:
            return {**result, "dry_run": "nothing was written"}
        loaded = {}
        for name, f in kit_files.items():
            try:
                loaded[name] = read_audio(f)
            except (OSError, ValueError, RuntimeError) as e:
                raise self.Error(f"cannot read {f}: {e}") from None
        rate = max(r for _, r in loaded.values())
        y = render(loaded, hits, rate, length_s)
        np = _np()
        peak = float(np.max(np.abs(y))) if len(y) else 0.0
        if peak > 0.99:
            y *= 0.99 / peak
            result["normalized"] = f"peaks {20 * math.log10(peak):+.1f} dBFS brought to -0.1 dBFS"
        folder = self.pm.project_folder() / "Audio"
        folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w\-]+", "_", track).strip("_") or "drums"
        path = folder / f"{safe}_loop_{int(time.time()) % 10**6}.wav"
        write_wav(path, y, rate)
        result["file"] = str(path)
        mixer = self.edit.compose._mixer(ops)
        target = self.edit.compose._find(mixer, track)
        if target is None:
            known = {m["id"] for m in mixer}
            self.pm.add_track("audio", track)
            fresh = [m for m in self.edit.compose._mixer(ops) if m["id"] not in known and m["type"] == "audio"]
            target = fresh[0] if len(fresh) == 1 else None  # by object: the name may not have taken
            result["new_track"] = target["name"] if target else None
        if target is None or target["type"] != "audio":
            raise self.Error(f"{track!r} is not an audio track" if target else f"the new track {track!r} did not appear")
        self.media.import_audio(str(path), channel=target["name"], position=tempo.position(start))
        hit = self.edit._placed(ops, target["name"], path.name, start)
        result["verified"] = hit is not None
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = hit is not None
        return result
