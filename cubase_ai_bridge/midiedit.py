"""
Editing the notes already on an instrument or MIDI track between two bars (Windows, Cubase 15).

How it is done (each step checked in Cubase 15):
- The track is read through the arrangement exports: notes and controller events (CC, pitch bend, aftertouch,
  program changes) in exact ticks from the MIDI export; parts from the DAWproject clips (instrument tracks) or from
  the track's event boundaries (MIDI tracks).
- Only the parts holding notes to change (for 'replace': the parts overlapping the range) are rewritten. Each one is
  deleted on its own: only the track selected (its mixer object), Edit/Select None, the cursor inside the part,
  Edit/Select Events under Cursor, Edit/Delete. The logical-editor preset 'Delete All Data on Selected Tracks inside
  Cycle' cannot be used (it ignores the cycle and clears the whole track) nor Edit/Split Loop (it cuts every track).
  Automation stays as it is.
- Their notes come back in one MIDI import - one file track per part, with the controller events it held - the notes
  outside the range unchanged, those starting inside it edited; each becomes a part from its first note to the end of
  its last (part names and colours are not kept).
- The track is read again and compared note by note with what it should now hold.
"""

from __future__ import annotations

import random
import re
import time
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import PPQ, TempoMap, note_name
from cubase_ai_bridge.compose import ComposeError, build, midi_file_tracks, pitch

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

ACTIONS = ("modify", "delete", "replace")
GRID = re.compile(r"^(?:1/)?(\d+)(t?)$", re.I)
SCALES = {
    "major": (0, 2, 4, 5, 7, 9, 11), "ionian": (0, 2, 4, 5, 7, 9, 11), "minor": (0, 2, 3, 5, 7, 8, 10),
    "aeolian": (0, 2, 3, 5, 7, 8, 10), "harmonic_minor": (0, 2, 3, 5, 7, 8, 11), "melodic_minor": (0, 2, 3, 5, 7, 9, 11),
    "dorian": (0, 2, 3, 5, 7, 9, 10), "phrygian": (0, 1, 3, 5, 7, 8, 10), "lydian": (0, 2, 4, 6, 7, 9, 11),
    "mixolydian": (0, 2, 4, 5, 7, 9, 10), "locrian": (0, 1, 3, 5, 6, 8, 10), "pentatonic": (0, 2, 4, 7, 9),
    "major_pentatonic": (0, 2, 4, 7, 9), "minor_pentatonic": (0, 3, 5, 7, 10), "blues": (0, 3, 5, 6, 7, 10),
}
ARP_PATTERNS = ("up", "down", "updown", "random")


def parse_scale(text: str) -> tuple[int, tuple[int, ...]]:
    """'C minor', 'F# dorian', 'Bb minor pentatonic', 'A' (major) -> (root pitch class, intervals)."""
    m = re.match(r"^\s*([A-Ga-g])([#b]?)\s*(.*)$", str(text))
    if not m:
        raise ComposeError(f"scale {text!r}: a root and a mode, e.g. 'C minor', 'F# dorian', 'A minor pentatonic'")
    root = ("C", "", "D", "", "E", "F", "", "G", "", "A", "", "B").index(m.group(1).upper())
    root = (root + (1 if m.group(2) == "#" else -1 if m.group(2) == "b" else 0)) % 12
    mode = re.sub(r"[\s\-]+", "_", m.group(3).strip().casefold()) or "major"
    if mode == "pentatonic_minor":
        mode = "minor_pentatonic"
    if mode not in SCALES:
        raise ComposeError(f"scale mode {m.group(3)!r}: one of {', '.join(sorted(SCALES))}")
    return root, SCALES[mode]


def snap_to_scale(key: int, root: int, steps: tuple[int, ...]) -> int:
    """The nearest key in the scale (a tie goes down)."""
    pcs = {(root + s) % 12 for s in steps}
    for d in (0, -1, 1, -2, 2):
        if (key + d) % 12 in pcs:
            return key + d
    return key


def scale_shift(key: int, degrees: int, root: int, steps: tuple[int, ...]) -> int:
    """key moved by `degrees` scale steps (key itself snapped into the scale first)."""
    k = snap_to_scale(key, root, steps)
    ladder = sorted({o * 12 + root + s for o in range(-2, 13) for s in steps})
    i = ladder.index(k) if k in ladder else min(range(len(ladder)), key=lambda j: abs(ladder[j] - k))
    j = max(0, min(len(ladder) - 1, i + degrees))
    return ladder[j]


def grid_ticks(value: Any) -> int:
    """'1/16', '16', 16 -> 120 ticks; '1/8T' -> a triplet eighth (160)."""
    m = GRID.match(str(value).strip().replace(" ", ""))
    if not m or int(m.group(1)) not in (1, 2, 4, 8, 16, 32, 64):
        raise ComposeError(f"quantize grid {value!r}: use 1/4, 1/8, 1/16, 1/32 (add T for triplets, e.g. 1/8T)")
    ticks = PPQ * 4 // int(m.group(1))
    return ticks * 2 // 3 if m.group(2) else ticks


def transform(notes: list[dict[str, Any]], transpose: int = 0, quantize: Any = None, strength: float = 100.0,
              quantize_ends: bool = False, velocity: int | None = None, velocity_scale: float | None = None,
              velocity_add: int | None = None, humanize_timing: int = 0, humanize_velocity: int = 0, seed: int = 1,
              length: Any = None, length_scale: float | None = None, swing: float | None = None,
              groove: dict[str, Any] | None = None, scale: str | None = None, harmonize: list[int] | None = None,
              velocity_ramp: dict[str, Any] | None = None, arpeggiate: dict[str, Any] | None = None,
              strum: int = 0, strum_direction: str = "up", double: list[int] | None = None,
              thin: dict[str, Any] | None = None, chord_tones: list[tuple[int, int, set[int]]] | None = None,
              chords_on: str = "beats", fold_range: Any = None, revoice: Any = None, cleanup: Any = None,
              velocity_compress: float | None = None, nudge: int = 0, ghosts: Any = None) -> list[dict[str, Any]]:
    """The edited copies of notes ({'start', 'end', 'key', 'vel', 'channel'}, ticks), in this order: transpose,
    quantize (toward the grid by `strength` %; swing 50..75 delays every second grid step like an MPC's swing),
    length (legato / quarters / scale), velocity (set, scale %, add), humanize (random offsets up to the given ticks
    / velocity, repeatable through `seed`)."""
    if not 0 <= strength <= 100:
        raise ComposeError("strength is 0..100 %")
    if swing is not None and not 50 <= float(swing) <= 75:
        raise ComposeError("swing is 50 (straight) .. 75 (hard)")
    out = [dict(n) for n in sorted(notes, key=lambda n: (n["start"], n["key"]))]
    if cleanup:
        from cubase_ai_bridge.midiclean import CleanError
        from cubase_ai_bridge.midiclean import cleanup as clean

        spec = cleanup if isinstance(cleanup, dict) else {}
        try:
            out = clean(out, int(spec.get("min_ticks", 30)), spec.get("max_quarters"))[0]
        except CleanError as e:
            raise ComposeError(str(e)) from None
    for n in out:
        n["key"] += int(transpose)
        if not 0 <= n["key"] <= 127:
            raise ComposeError(f"transposing {note_name(n['key'] - int(transpose))} by {transpose} leaves MIDI 0..127")
    sc = parse_scale(scale) if scale else None
    if sc:
        for n in out:
            n["key"] = snap_to_scale(n["key"], *sc)
    if chord_tones:
        out = fit_to_chords(out, chord_tones, chords_on)
    if harmonize:
        if not sc:
            raise ComposeError("harmonize counts scale degrees: give scale too (e.g. scale='A minor', harmonize=[3])")
        voices = []
        for n in out:
            for deg in harmonize:
                d = int(deg)
                if d in (0, 1, -1):
                    continue
                k = scale_shift(n["key"], d - 1 if d > 0 else d + 1, *sc)
                if 0 <= k <= 127:
                    voices.append({**n, "key": k, "vel": max(1, round(n["vel"] * 0.85))})
        out = sorted(out + voices, key=lambda n: (n["start"], n["key"]))
    if thin:
        out = thin_notes(out, thin)
    if double:
        copies = []
        for n in out:
            for d in double:
                k = n["key"] + int(d)
                if int(d) and 0 <= k <= 127:
                    copies.append({**n, "key": k, "vel": max(1, round(n["vel"] * 0.85))})
        have = {(n["start"], n["key"]) for n in out}
        out = sorted(out + [c for c in copies if (c["start"], c["key"]) not in have], key=lambda n: (n["start"], n["key"]))
    if groove is not None:
        # toward the grid step plus the groove's offset there, the velocity scaled by the groove's accent there
        g = groove["grid"]
        for n in out:
            dur = n["end"] - n["start"]
            bs = groove["bar_start"](n["start"])
            i = round((n["start"] - bs) / g)
            target = bs + i * g + groove["offsets"].get(i, 0.0)
            n["start"] = max(0, round(n["start"] + (target - n["start"]) * strength / 100))
            n["end"] = n["start"] + dur
            if groove.get("velocity") and i in groove["velocity"]:
                n["vel"] = round(n["vel"] * groove["velocity"][i])
    elif quantize is not None:
        g = grid_ticks(quantize)
        shift = (float(swing if swing is not None else 50) / 100 - 0.5) * 2 * g  # where an odd grid step sits
        for n in out:
            dur = n["end"] - n["start"]
            k = round(n["start"] / g)
            target = min((i * g + (shift if i % 2 else 0) for i in (k - 1, k, k + 1)), key=lambda c: abs(c - n["start"]))
            n["start"] = round(n["start"] + (target - n["start"]) * strength / 100)
            n["end"] = n["start"] + dur
            if quantize_ends:
                end = max(n["start"] + g, round(n["end"] / g) * g)
                n["end"] = round(n["start"] + dur + (end - n["start"] - dur) * strength / 100)
    if length is not None:
        if str(length).lower() == "legato":
            starts = sorted({n["start"] for n in out})
            for n in out:
                later = [s for s in starts if s > n["start"]]
                if later:
                    n["end"] = later[0]
        else:
            q = float(length)
            if q <= 0:
                raise ComposeError("length is 'legato' or a positive number of quarters")
            for n in out:
                n["end"] = n["start"] + round(q * PPQ)
    if length_scale is not None:
        if length_scale <= 0:
            raise ComposeError("length_scale must be positive")
        for n in out:
            n["end"] = n["start"] + max(1, round((n["end"] - n["start"]) * length_scale))
    for n in out:
        if velocity is not None:
            n["vel"] = int(velocity)
        if velocity_scale is not None:
            n["vel"] = round(n["vel"] * velocity_scale / 100)
        if velocity_add is not None:
            n["vel"] += int(velocity_add)
    if velocity_ramp:
        if velocity_ramp.get("from") is None or velocity_ramp.get("to") is None:
            raise ComposeError("velocity_ramp is {from, to}: velocities across the edited notes (a crescendo 50 -> 110)")
        t0, t1 = min(n["start"] for n in out), max(n["start"] for n in out)
        for n in out:
            frac = (n["start"] - t0) / (t1 - t0) if t1 > t0 else 1.0
            n["vel"] = round(float(velocity_ramp["from"]) + (float(velocity_ramp["to"]) - float(velocity_ramp["from"])) * frac)
    if arpeggiate:
        pattern = str(arpeggiate.get("pattern", "up"))
        if pattern not in ARP_PATTERNS:
            raise ComposeError(f"arpeggiate pattern is one of {', '.join(ARP_PATTERNS)}")
        step = grid_ticks(arpeggiate.get("rate", "1/16"))
        octaves = max(1, min(4, int(arpeggiate.get("octaves", 1))))
        rng_a = random.Random(seed)
        groups: dict[int, list[dict[str, Any]]] = {}
        for n in out:
            groups.setdefault(n["start"], []).append(n)
        arp: list[dict[str, Any]] = []
        for start, chord in sorted(groups.items()):
            if len(chord) < 2:
                arp += chord
                continue
            keys = sorted({c["key"] for c in chord})
            ladder = [k + 12 * o for o in range(octaves) for k in keys if k + 12 * o <= 127]
            seq = {"up": ladder, "down": ladder[::-1], "updown": ladder + ladder[-2:0:-1], "random": ladder}[pattern]
            end = max(c["end"] for c in chord)
            proto = chord[0]
            t, i = start, 0
            while t < end:
                k = rng_a.choice(seq) if pattern == "random" else seq[i % len(seq)]
                arp.append({**proto, "start": t, "end": min(end, t + step), "key": k})
                t, i = t + step, i + 1
        out = arp
    if strum:
        groups2: dict[int, list[dict[str, Any]]] = {}
        for n in out:
            groups2.setdefault(n["start"], []).append(n)
        for k, (start, chord) in enumerate(sorted(groups2.items())):
            if len(chord) < 2:
                continue
            down = strum_direction == "down" or (strum_direction == "alternate" and k % 2)
            for j, n in enumerate(sorted(chord, key=lambda c: c["key"], reverse=down)):
                n["start"] = start + j * int(strum)
                n["end"] = max(n["start"] + 1, n["end"])
    if humanize_timing or humanize_velocity:
        rng = random.Random(seed)
        for n in out:
            if humanize_timing:
                shift = rng.randint(-int(humanize_timing), int(humanize_timing))
                shift = max(shift, -n["start"])
                n["start"] += shift
                n["end"] += shift
            if humanize_velocity:
                n["vel"] += rng.randint(-int(humanize_velocity), int(humanize_velocity))
    for n in out:
        n["vel"] = max(1, min(127, int(n["vel"])))
        n["end"] = max(n["start"] + 1, int(n["end"]))
    if nudge:
        for n in out:  # a steady lean: the snare laid back, the hats pushed
            d = max(int(nudge), -n["start"])
            n["start"] += d
            n["end"] += d
    if ghosts:
        out = add_ghosts(out, ghosts if isinstance(ghosts, dict) else {})
    if velocity_compress is not None:
        from cubase_ai_bridge.midiclean import CleanError
        from cubase_ai_bridge.midiclean import velocity_compress as squeeze

        try:
            out = squeeze(out, float(velocity_compress))[0]
        except CleanError as e:
            raise ComposeError(str(e)) from None
    if revoice is not None:
        from cubase_ai_bridge.voicing import VoicingError
        from cubase_ai_bridge.voicing import revoice as lay_out

        spec = revoice if isinstance(revoice, dict) else {"style": revoice}
        lo = hi = None
        if spec.get("range") is not None:
            lo, hi, _ = parse_range(spec["range"])
        try:
            out = lay_out(out, str(spec.get("style", "smooth")), bool(spec.get("keep_bass", True)),
                          bool(spec.get("keep_top", False)), lo, hi)[0]
        except VoicingError as e:
            raise ComposeError(str(e)) from None
    if fold_range is not None:
        lo, hi, _ = parse_range(fold_range)
        out = fold_into(out, lo, hi)[0]
    return out


def add_ghosts(notes: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Ghost notes around a drum's main hits (its notes at 70 %+ of its loudest velocity): on the 16th before, the 16th
    after and the 8th after each, each kept with probability `density` (0.6), at `velocity` (28) +-4, a 32nd long; never
    where that drum already plays within a 32nd. key: the drum (38, the snare); seed: the same ghosts again."""
    import random

    key = int(spec.get("key", 38))
    vel = int(spec.get("velocity", 28))
    density = float(spec.get("density", 0.6))
    step = grid_ticks(spec.get("grid", "1/16"))
    if not 0 < density <= 1 or not 1 <= vel <= 80:
        raise ComposeError("ghosts: density 0..1 (above 0), velocity 1..80")
    rng = random.Random(int(spec.get("seed", 1)))
    hits = [n for n in notes if n["key"] == key]
    if not hits:
        raise ComposeError(f"ghosts: no note {key} (the drum to ghost) in that range")
    loudest = max(n["vel"] for n in hits)
    mains = sorted((n for n in hits if n["vel"] >= 0.7 * loudest), key=lambda n: n["start"])
    taken = [n["start"] for n in hits]
    added = []
    for main in mains:
        for off in (-step, step, 2 * step):
            at = main["start"] + off
            if at < 0 or rng.random() > density:
                continue
            if any(abs(at - s) < step // 2 for s in taken):
                continue
            taken.append(at)
            # a copy of its main hit (the part it belongs to, the channel), soft and short
            added.append({**main, "start": at, "end": at + max(1, step // 2),
                          "vel": max(1, min(127, vel + rng.randint(-4, 4)))})
    return sorted(notes + added, key=lambda n: (n["start"], n["key"]))


# Sounding ranges as MIDI numbers (middle C = 60): what the instrument (or voice) plays comfortably
RANGES = {
    "bass": (28, 67), "electric bass": (28, 67), "double bass": (28, 67), "contrabass": (28, 67), "cello": (36, 76),
    "viola": (48, 88), "violin": (55, 100), "flute": (60, 96), "piccolo": (74, 108), "oboe": (58, 91),
    "clarinet": (50, 91), "bassoon": (34, 75), "trumpet": (54, 82), "trombone": (40, 72), "horn": (34, 77),
    "french horn": (34, 77), "tuba": (26, 58), "alto sax": (49, 81), "tenor sax": (44, 76), "baritone sax": (36, 69),
    "guitar": (40, 88), "piano": (21, 108), "harp": (24, 103), "glockenspiel": (79, 108), "marimba": (45, 96),
    "soprano": (60, 81), "mezzo": (57, 77), "alto": (53, 74), "tenor": (48, 69), "baritone": (45, 65),
    "bass voice": (40, 62),
}


def parse_range(value: Any) -> tuple[int, int, str]:
    """[low, high] (MIDI numbers or names, C3 = 60) or an instrument / voice name -> (low, high, label)."""
    if isinstance(value, str):
        key = value.strip().casefold()
        if key not in RANGES:
            raise ComposeError(f"fold_range {value!r}: [low, high] or one of {', '.join(sorted(RANGES))}")
        return RANGES[key][0], RANGES[key][1], key
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ComposeError("fold_range is [low, high] (e.g. ['E0', 'G3'] or [40, 72]) or an instrument name")
    lo, hi = pitch(value[0]), pitch(value[1])
    if hi - lo < 11:
        raise ComposeError("fold_range must span at least 11 semitones for every note to fit")
    return lo, hi, f"{note_name(lo)}..{note_name(hi)}"


def fold_into(notes: list[dict[str, Any]], lo: int, hi: int) -> tuple[list[dict[str, Any]], int]:
    """Notes below lo / above hi moved by whole octaves into lo..hi; a note landing on another at the same start
    and key merges into it (the louder stays, the longer end). -> (notes, how many moved)."""
    moved = 0
    out: dict[tuple[int, int], dict[str, Any]] = {}
    for n in notes:
        n = dict(n)
        k = n["key"]
        while k < lo:
            k += 12
        while k > hi:
            k -= 12
        if k != n["key"]:
            moved += 1
            n["key"] = k
        twin = out.get((n["start"], k))
        if twin is None:
            out[(n["start"], k)] = n
        else:
            keep = n if n["vel"] > twin["vel"] else twin
            out[(n["start"], k)] = {**keep, "end": max(n["end"], twin["end"])}
    return sorted(out.values(), key=lambda n: (n["start"], n["key"])), moved


def fit_to_chords(notes: list[dict[str, Any]], timeline: list[tuple[int, int, set[int]]], on: str = "beats") -> list[dict[str, Any]]:
    """Each note (on = 'beats': those starting on a beat, +-20 ticks; 'all': every one) moved to the nearest tone of
    the chord sounding at its start (a tie goes down); notes outside every chord stay."""
    if on not in ("beats", "all"):
        raise ComposeError("fit_chords on is 'beats' (the passing notes between stay) or 'all'")
    out = []
    for n in notes:
        n = dict(n)
        strong = on == "all" or min(n["start"] % PPQ, PPQ - n["start"] % PPQ) <= 20
        tones = next((pcs for a, b, pcs in timeline if a <= n["start"] < b), None)
        if strong and tones and n["key"] % 12 not in tones:
            for d in (-1, 1, -2, 2, -3, 3, -4, 4, -5, 5, -6, 6):
                if (n["key"] + d) % 12 in tones and 0 <= n["key"] + d <= 127:
                    n["key"] += d
                    break
        out.append(n)
    return out


def chord_timeline(chords: Any, r0: int, bar_q: float) -> list[tuple[int, int, set[int]]]:
    """'Am F | C G' (as cubase_write_midi takes it) from tick r0: [(start, end, pitch classes)]."""
    from cubase_ai_bridge.compose import parse_chord, parse_progression

    out = []
    for c in parse_progression(chords, bar_q):
        if not c.get("name"):
            continue
        ch = parse_chord(c["name"])
        pcs = {(ch["root"] + i) % 12 for i in ch["intervals"]} | ({ch["bass"]} if "bass" in ch else set())
        out.append((r0 + round(c["start"] * PPQ), r0 + round((c["start"] + c["length"]) * PPQ), pcs))
    return out


def thin_notes(notes: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Fewer notes: keep='beats' (on the beat, +-20 ticks), 'offbeats' (the rest), 'every' (every n-th moment - a
    chord counts once), and/or min_velocity (softer ones go)."""
    keep = spec.get("keep")
    if keep not in (None, "beats", "offbeats", "every"):
        raise ComposeError("thin keep is 'beats', 'offbeats' or 'every' (with n)")
    out = list(notes)
    if keep in ("beats", "offbeats"):
        on = lambda n: min(n["start"] % PPQ, PPQ - n["start"] % PPQ) <= 20  # noqa: E731
        out = [n for n in out if on(n) == (keep == "beats")]
    elif keep == "every":
        step = int(spec.get("n", 2))
        if step < 2:
            raise ComposeError("thin every n: n >= 2")
        moments: list[int] = []
        for n in sorted(out, key=lambda n: n["start"]):
            if not moments or n["start"] - moments[-1] > 5:
                moments.append(n["start"])
        kept = set(moments[::step])
        out = [n for n in out if any(abs(n["start"] - m) <= 5 for m in kept)]
    if spec.get("min_velocity") is not None:
        out = [n for n in out if n["vel"] >= int(spec["min_velocity"])]
    return out


def groove_template(notes: list[dict[str, Any]], grid: int, bar_start: Any, with_velocity: bool = True) -> dict[str, Any]:
    """Timing offsets (ticks from the grid) and accents (velocity / the mean) per grid step of the bar, averaged
    over the notes - the 'feel' of a part, to lay onto another."""
    offs: dict[int, list[float]] = {}
    vels: dict[int, list[float]] = {}
    for n in notes:
        bs = bar_start(n["start"])
        i = round((n["start"] - bs) / grid)
        offs.setdefault(i, []).append(n["start"] - (bs + i * grid))
        vels.setdefault(i, []).append(n["vel"])
    if not offs:
        raise ComposeError("the groove source has no notes in that range")
    mean = sum(v for vs in vels.values() for v in vs) / sum(len(vs) for vs in vels.values())
    return {"grid": grid, "bar_start": bar_start,
            "offsets": {i: sum(v) / len(v) for i, v in offs.items()},
            "velocity": {i: (sum(v) / len(v)) / mean for i, v in vels.items()} if with_velocity and mean else {}}


def _key(n: dict[str, Any]) -> tuple[int, int, int, int]:
    return int(n["start"]), int(n["end"]), int(n["key"]), int(n["vel"])


class MidiEditOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.compose import ComposeOps

        self.pm = pm
        self.compose = ComposeOps(pm)
        self.arr = self.compose.arr
        self.media = self.compose.media
        self.Error = self.compose.Error

    @staticmethod
    def _rows(notes: list[dict[str, Any]], tempo: TempoMap) -> list[list[Any]]:
        return [[tempo.position(n["start"]), n["key"], note_name(n["key"]), round((n["end"] - n["start"]) / PPQ, 3), n["vel"]]
                for n in sorted(notes, key=lambda n: (n["start"], n["key"]))]

    @staticmethod
    def _free_point(part: tuple[int, int], parts: list[tuple[int, int]]) -> int | None:
        """A tick inside `part` that no other part covers (Select Events under Cursor takes every part there)."""
        a, b = part
        others = list(parts)
        if part in others:
            others.remove(part)  # only itself: an identical second part still counts as another one
        cuts = sorted({a, b, *(x for p in others for x in p if a < x < b)})
        for lo, hi in zip(cuts, cuts[1:]):
            mid = (lo + hi) // 2
            if hi - lo >= 2 and not any(p[0] <= mid < p[1] for p in others):
                return mid
        return None

    def plan(self, content: dict[str, Any], from_bar: int, to_bar: int | None, action: str,
             pitch_low: Any = None, pitch_high: Any = None, mods: dict[str, Any] | None = None,
             new: dict[str, Any] | None = None, ctrl: Any = None) -> dict[str, Any]:
        """What the edit changes: affected parts, their new contents, and the notes the track must hold afterwards.
        ctrl(r0, r1) -> (events, lane keys): controller events that replace those lanes' events in the range (every
        part overlapping the range is rewritten then); mods=None leaves the notes as they are."""
        tempo: TempoMap = content["tempo"]
        notes, parts, events = content["notes"], content["parts"], content["events"]
        r0 = tempo.bar_start(from_bar)
        lo = pitch(pitch_low) if pitch_low is not None else 0
        hi = pitch(pitch_high) if pitch_high is not None else 127
        added: list[dict[str, Any]] = []
        if action == "replace":
            entry = tempo._bar_entry(r0)
            built = build(bar_q=entry[2] * 4 / entry[3], **(new or {}))
            added = [{"start": r0 + round(s * PPQ), "end": r0 + round((s + l) * PPQ), "key": k, "vel": v, "channel": 0}
                     for s, l, k, v in built["notes"]]
            r1 = tempo.bar_start(to_bar + 1) if to_bar else r0 + round(built["length_q"] * PPQ)
            added = [n for n in added if n["start"] < r1]
        else:
            r1 = tempo.bar_start(to_bar + 1) if to_bar else max([n["end"] for n in notes] + [r0]) + 1
        def holder(t: int) -> tuple[int, int] | None:
            return next((p for p in parts if p[0] <= t < p[1]), None)

        chosen = [n for n in notes if r0 <= n["start"] < r1 and lo <= n["key"] <= hi and holder(n["start"]) is not None]
        if action == "modify" and mods is None:
            chosen = []  # controllers only
        affected = {holder(n["start"]) for n in chosen}
        if action == "replace":
            affected |= {p for p in parts if p[0] < r1 and p[1] > r0}
        affected_list = sorted(affected)
        chosen_ids = {id(n) for n in chosen}

        def kept(p: tuple[int, int]) -> list[dict[str, Any]]:
            return [n for n in notes if p[0] <= n["start"] < p[1] and id(n) not in chosen_ids]

        def evts(p: tuple[int, int]) -> list[tuple[int, Any]]:
            return [(t, m) for t, m in events if p[0] <= t < p[1]]

        groups: list[dict[str, Any]] = []
        if action == "modify":
            # Each edited note stays in its own part, inside its bounds: a rewritten part never reaches into another.
            edited = transform([{**n, "_i": i} for i, n in enumerate(chosen)], **(mods or {})) if chosen else []
            for n in edited:
                p = holder(chosen[n.pop("_i")]["start"])
                n["start"] = min(max(n["start"], p[0]), p[1] - 1)
                n["end"] = max(n["start"] + 1, min(n["end"], p[1]))
                n["_part"] = p
            added = edited
            for p in affected_list:
                groups.append({"part": p, "notes": kept(p) + [n for n in edited if n["_part"] == p], "events": evts(p)})
            for n in edited:
                n.pop("_part")
        elif action == "delete":
            added = []
            groups = [{"part": p, "notes": kept(p), "events": evts(p)} for p in affected_list]
        else:
            # Replace: what remains of the parts overlapping the range and the new notes become one part.
            added = [{**n, "end": min(n["end"], r1)} for n in added]
            span = (min([p[0] for p in affected_list] + [r0]), max([p[1] for p in affected_list] + [r1]))
            groups = [{"part": span, "notes": [n for p in affected_list for n in kept(p)] + added,
                       "events": [e for p in affected_list for e in evts(p)]}]
        new_events: list[tuple[int, Any]] = []
        dropped = 0
        if ctrl is not None:
            from cubase_ai_bridge.controllers import lane_key

            new_events, keys = ctrl(r0, r1)
            extra = [p for p in parts if p[0] < r1 and p[1] > r0 and p not in affected]
            groups += [{"part": p, "notes": [n for n in notes if p[0] <= n["start"] < p[1]], "events": evts(p)} for p in extra]
            affected |= set(extra)
            affected_list = sorted(affected)
            for g in groups:
                a, b = g["part"]
                g["events"] = [(t, m) for t, m in g["events"] if not (r0 <= t < r1 and lane_key(m) in keys)] + \
                              [(t, m) for t, m in new_events if a <= t < b]
            placed = [(t, m) for t, m in new_events if any(g["part"][0] <= t < g["part"][1] for g in groups)]
            dropped = len(new_events) - len(placed)
            new_events = placed
        untouched = [n for n in notes if holder(n["start"]) not in affected]
        expected = untouched + [n for g in groups for n in g["notes"]]
        return {"range": (r0, r1), "chosen": chosen, "added": added, "affected": affected_list,
                "groups": [g for g in groups if g["notes"] or g["events"]], "expected": expected,
                "new_events": new_events, "events_outside_parts": dropped}

    def edit(self, track: str, from_bar: int, to_bar: int | None = None, action: str = "modify",
             pitch_low: Any = None, pitch_high: Any = None, transpose: int = 0, quantize: Any = None,
             strength: float = 100.0, quantize_ends: bool = False, velocity: int | None = None,
             velocity_scale: float | None = None, velocity_add: int | None = None, humanize_timing: int = 0,
             humanize_velocity: int = 0, seed: int = 1, length: Any = None, length_scale: float | None = None,
             new: dict[str, Any] | None = None, verify: bool = True, dry_run: bool = False,
             controllers: list[dict[str, Any]] | None = None, sustain: Any = None, swing: float | None = None,
             groove_from: str | None = None, groove_bars: list[int] | None = None,
             groove_velocity: bool = True, scale: str | None = None, harmonize: list[int] | None = None,
             velocity_ramp: dict[str, Any] | None = None, arpeggiate: dict[str, Any] | None = None,
             strum: int = 0, strum_direction: str = "up", double: list[int] | None = None,
             thin: dict[str, Any] | None = None, fit_chords: Any = None, fold_range: Any = None,
             revoice: Any = None, cleanup: Any = None, velocity_compress: float | None = None,
             nudge_ms: float | None = None, ghosts: Any = None) -> dict[str, Any]:
        if action not in ACTIONS:
            raise self.Error(f"action is one of {', '.join(ACTIONS)}")
        if from_bar < 1 or (to_bar is not None and to_bar < from_bar):
            raise self.Error("bars: from_bar >= 1 and to_bar >= from_bar")
        mods: dict[str, Any] | None = dict(
            transpose=transpose, quantize=quantize, strength=strength, quantize_ends=quantize_ends, velocity=velocity,
            velocity_scale=velocity_scale, velocity_add=velocity_add, humanize_timing=humanize_timing,
            humanize_velocity=humanize_velocity, seed=seed, length=length, length_scale=length_scale, swing=swing,
            scale=scale, harmonize=harmonize, velocity_ramp=velocity_ramp, arpeggiate=arpeggiate, strum=strum,
            strum_direction=strum_direction, double=double, thin=thin, fold_range=fold_range, revoice=revoice,
            cleanup=cleanup, velocity_compress=velocity_compress, ghosts=ghosts)
        if fold_range is not None:
            try:
                parse_range(fold_range)
            except ComposeError as e:
                raise self.Error(str(e)) from None
        note_change = bool(transpose or quantize is not None or velocity is not None or velocity_scale is not None
                           or velocity_add is not None or humanize_timing or humanize_velocity or length is not None
                           or length_scale is not None or scale or harmonize or velocity_ramp or arpeggiate or strum
                           or double or thin or fit_chords or fold_range is not None or revoice is not None
                           or bool(cleanup) or velocity_compress is not None or bool(nudge_ms) or bool(ghosts))
        if nudge_ms and mods is not None:
            if not -200 <= float(nudge_ms) <= 200:
                raise self.Error("nudge_ms is -200..200 (+ later, - earlier)")
            mods["nudge_ms"] = float(nudge_ms)
        if action == "modify" and not note_change:
            if not (controllers or sustain):
                raise self.Error("modify needs at least one change: transpose, quantize, velocity*, humanize_*, length*, "
                                 "controllers or sustain")
            mods = None
        if swing is not None and quantize is None:
            raise self.Error("swing goes with quantize (the grid it swings, e.g. quantize='1/16', swing=60)")
        if groove_from and quantize is None:
            raise self.Error("groove_from goes with quantize (the grid the groove is measured on, e.g. '1/16')")
        if action == "replace" and not new:
            raise self.Error("replace needs new={chords / bass / drums / notes ...} like cubase_write_midi")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        cursor = ops.transport().get("position")
        content = self.arr.track_content(ops, track)
        tempo = content["tempo"]
        target = content["channel"]
        groove_info = None
        if fit_chords and mods is not None:
            spec = fit_chords if isinstance(fit_chords, dict) else {"chords": fit_chords}
            source = spec.get("chords", "chord_track")
            if source == "chord_track":
                from cubase_ai_bridge.chords import ChordTrackOps
                from cubase_ai_bridge.compose import parse_chord

                rows = ChordTrackOps(self.pm).read(from_bar, to_bar).get("chords", [])
                timeline = []
                for r in rows:
                    if r["chord"] in ("?", "", None):
                        continue
                    try:
                        ch = parse_chord(r["chord"])
                    except ComposeError:
                        continue
                    a = tempo.parse_position(r["position"])
                    timeline.append((a, a + round(r["beats"] * PPQ),
                                     {(ch["root"] + i) % 12 for i in ch["intervals"]} | ({ch["bass"]} if "bass" in ch else set())))
                if not timeline:
                    raise self.Error("the chord track has no chords in that range: give fit_chords='Am F C G'")
            else:
                r0 = tempo.bar_start(from_bar)
                entry = tempo._bar_entry(r0)
                try:
                    timeline = chord_timeline(source, r0, entry[2] * 4 / entry[3])
                except ComposeError as e:
                    raise self.Error(str(e)) from None
            mods["chord_tones"] = timeline
            mods["chords_on"] = str(spec.get("on", "beats"))
        if mods is not None and "nudge_ms" in mods:  # milliseconds at the tempo where the range starts
            bpm = tempo.bpm_at(tempo.bar_start(from_bar))
            mods["nudge"] = round(mods.pop("nudge_ms") * bpm * PPQ / 60000)
        if groove_from and mods is not None:
            lo_t = tempo.bar_start(groove_bars[0]) if groove_bars else 0
            hi_t = tempo.bar_start(groove_bars[1] + 1) if groove_bars and len(groove_bars) > 1 else float("inf")
            source = self.compose._find(self.compose._mixer(ops), groove_from)
            if source is not None and source["type"] == "audio":  # a drum loop: its hits are the groove
                from cubase_ai_bridge.audiomidi import AudioMidiOps

                end_t = int(hi_t) if hi_t != float("inf") else 10 ** 9
                notes_src = AudioMidiOps(self.pm).hit_notes(ops, source["name"], int(lo_t), end_t)
                src = {"channel": {"name": source["name"]}}
            else:
                src = self.arr.track_content(ops, groove_from, with_parts=False)
                notes_src = [n for n in src["notes"] if lo_t <= n["start"] < hi_t]

            def bar_start(t: float) -> int:
                return tempo.bar_start(int(tempo.position(t).split(".")[0]))

            try:
                mods["groove"] = groove_template(notes_src, grid_ticks(quantize), bar_start, groove_velocity)
            except ComposeError as e:
                raise self.Error(str(e)) from None
            groove_info = {"from": src["channel"]["name"], "notes": len(notes_src), "steps": {
                str(i + 1): {"offset_ticks": round(o, 1), **({"accent": round(mods["groove"]["velocity"][i], 2)}
                                                            if i in mods["groove"]["velocity"] else {})}
                for i, o in sorted(mods["groove"]["offsets"].items())}}
        ctrl = None
        lanes: list[dict[str, Any]] = []
        if controllers or sustain:
            from cubase_ai_bridge.controllers import build_events, lane_key

            def ctrl(r0: int, r1: int) -> tuple[list[tuple[int, Any]], set[tuple[str, int]]]:
                chord_starts = sorted({n["start"] for n in content["notes"] if r0 <= n["start"] < r1})
                ev, info = build_events(controllers, sustain, tempo, r0, r1, chord_starts)
                lanes.extend(info)
                return ev, {lane_key(m) for _, m in ev}

        try:
            plan = self.plan(content, from_bar, to_bar, action, pitch_low, pitch_high, mods, new, ctrl)
        except ComposeError as e:
            raise self.Error(str(e)) from None
        result: dict[str, Any] = {
            "track": target["name"], "action": action,
            "range": [tempo.position(plan["range"][0]), tempo.position(plan["range"][1])],
            "notes_in_range": len(plan["chosen"]),
            "before": self._rows(plan["chosen"], tempo)[:100],
            "after": self._rows(plan["added"], tempo)[:100],
            "parts_rewritten": [[tempo.position(a), tempo.position(b)] for a, b in plan["affected"]],
            "controller_events_kept": sum(len(g["events"]) for g in plan["groups"]) - len(plan["new_events"]),
            "note_columns": ["position", "key", "name", "length_quarters", "velocity"],
        }
        if groove_info:
            result["groove"] = groove_info
        if lanes:
            result["controllers"] = lanes
            result["controller_events_written"] = len(plan["new_events"])
            if plan["events_outside_parts"]:
                result["controllers_note"] = (f"{plan['events_outside_parts']} controller events fall between parts and "
                                              "were left out (controllers live in parts)")
        if not plan["chosen"] and not plan["added"] and not plan["new_events"]:
            result.update(ok=True, changed=0, note="no notes in that range (and pitch range): nothing to do")
            return result
        if dry_run:
            result.update(ok=True, dry_run="nothing was changed in Cubase")
            return result
        for p in plan["affected"]:
            if self._free_point(p, content["parts"]) is None:
                raise self.Error("overlapping parts on this track: a part to rewrite has no spot of its own to select it",
                                 {"part": [tempo.position(p[0]), tempo.position(p[1])]})
        steps: list[str] = []
        mixer = self.compose._mixer(ops)
        channel = next(c for c in mixer if c["id"] == target["id"])
        for p in plan["affected"]:
            ops.run_command("Edit/Select None")
            self.compose._select(ops, channel, mixer)
            ops.set_transport(position=tempo.position(self._free_point(p, content["parts"])))
            ops.run_command("Edit/Select Events under Cursor")
            time.sleep(0.2)
            ops.run_command("Edit/Delete", confirm=True)
            time.sleep(0.3)
        if plan["affected"]:
            steps.append(f"deleted {len(plan['affected'])} part(s) of {target['name']!r}")
        groups = plan["groups"]
        if groups:
            entry = tempo._bar_entry(plan["range"][0])
            data = midi_file_tracks([{"name": f"ai_edit_{i + 1}",
                                      "notes": [(n["start"], n["end"], n["key"], n["vel"], n.get("channel", 0)) for n in g["notes"]],
                                      "events": g["events"]} for i, g in enumerate(groups)],
                                    tempo.bpm, (entry[2], entry[3]))
            self.compose.place(ops, channel, data, len(groups), steps)
        if cursor:
            ops.set_transport(position=cursor)
        result["steps"] = steps
        result["changed"] = len(plan["chosen"]) + len(plan["added"])
        if verify:
            after = self.arr.track_content(ops, target["name"], with_parts=False)
            got = sorted(_key(n) for n in after["notes"])
            want = sorted(_key(n) for n in plan["expected"])
            missing = [k for k in want if k not in got]
            extra = [k for k in got if k not in want]
            result["verified"] = got == want
            if not result["verified"]:
                result["read_back"] = {
                    "missing": [[tempo.position(k[0]), k[2], note_name(k[2]), round((k[1] - k[0]) / PPQ, 3), k[3]] for k in missing[:20]],
                    "unexpected": [[tempo.position(k[0]), k[2], note_name(k[2]), round((k[1] - k[0]) / PPQ, 3), k[3]] for k in extra[:20]],
                    "undo": "Edit/Undo steps back through the deletes, the import and the moves",
                }
            else:
                result["read_back"] = {"notes_on_track": len(got)}
            if plan["new_events"]:
                from cubase_ai_bridge.controllers import missing_events

                lost = missing_events(plan["new_events"], after["events"])
                result["read_back"]["controller_events_missing"] = len(lost)
                result["verified"] = result["verified"] and not lost
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result.get("verified", True) is not False
        return result
