"""
A harmony check of the written parts (cubase_check_harmony): at every beat, the notes sounding on the instrument /
MIDI tracks (drum tracks left out), and

- clashes: two parts a semitone apart (a minor 2nd, major 7th or minor 9th) where at least one of the two starts on
  that beat and both last an eighth or more (passing notes are left alone); on beat 1 (and the middle of the bar)
  'strong';
- bass: the lowest part's note outside the chord the parts above make (three or more different pitch classes);
- parallels (parallels=true): the lowest and the highest part moving the same way into a fifth or an octave after
  a fifth or an octave - the classical rule (pop music often does it on purpose);
- out of key: notes outside `key` (or the key the notes themselves suggest);
- low intervals: two neighbouring notes closer than the low interval limit (a major 3rd with its lower note under
  Bb2, a minor 3rd under C3, a 5th under Bb1 ... the arranger's table) - mud in the low end; a warning, not a fault.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

DRUM_NAMES = re.compile(r"drum|kick|snare|hat|perc|beat|鼓", re.I)
NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
# the lowest MIDI note (C4 = 60) a voicing's lower note of each interval sounds clear on (low interval limits)
LOW_LIMITS = {1: (52, "minor 2nd"), 2: (51, "major 2nd"), 3: (48, "minor 3rd"), 4: (46, "major 3rd"), 5: (45, "4th"),
              6: (47, "tritone"), 7: (34, "5th"), 8: (43, "minor 6th"), 9: (41, "major 6th"), 10: (41, "minor 7th"),
              11: (41, "major 7th")}
PPQ = 480


def _sounding(notes: list[tuple[int, int, int]], t: int) -> list[tuple[int, int, int]]:
    return [n for n in notes if n[0] <= t < n[1]]


def check(parts: dict[str, list[tuple[int, int, int]]], start: int, end: int, beat_ticks: int, bar_ticks: int,
          scale: tuple[int, tuple[int, ...]] | None = None, parallels: bool = False,
          position: Any = None) -> dict[str, Any]:
    """parts: track -> [(start, end, key)] in ticks. position(ticks) -> text for the report."""
    pos = position or (lambda t: str(t))
    min_len = PPQ // 2
    clashes, bass_out, para, outside, muddy = [], [], [], [], []
    muddy_seen: set[tuple[int, int, int]] = set()
    medians = {n: sorted(k for _, _, k in ns)[len(ns) // 2] for n, ns in parts.items() if ns}
    low_part = min(medians, key=medians.get) if medians else None
    high_part = max(medians, key=medians.get) if medians else None
    prev_pair = None
    t = start - (start % beat_ticks)
    while t < end:
        sounding = {n: _sounding(ns, t) for n, ns in parts.items()}
        flat = [(n, s, e, k) for n, ss in sounding.items() for s, e, k in ss if e - s >= min_len]
        strong = (t % bar_ticks) in (0, bar_ticks // 2)
        seen = set()
        for i, (n1, s1, e1, k1) in enumerate(flat):
            for n2, s2, e2, k2 in flat[i + 1:]:
                if n1 == n2:
                    continue
                if abs(k1 - k2) % 12 in (1, 11) and (s1 == t or s2 == t):
                    key = (min(k1, k2), max(k1, k2))
                    if key in seen:
                        continue
                    seen.add(key)
                    clashes.append({"at": pos(t), "strong": strong, "tracks": [n1, n2],
                                    "notes": [NAMES[k1 % 12] + str(k1 // 12 - 2), NAMES[k2 % 12] + str(k2 // 12 - 2)]})
        stack = sorted({(k, s) for _, s, _, k in flat})
        for (k1, s1), (k2, s2) in zip(stack, stack[1:]):
            iv = k2 - k1
            if 0 < iv < 12 and k1 < LOW_LIMITS[iv][0] and (k1, k2, max(s1, s2)) not in muddy_seen:
                muddy_seen.add((k1, k2, max(s1, s2)))
                lim = LOW_LIMITS[iv][0]
                muddy.append({"at": pos(t), "interval": LOW_LIMITS[iv][1],
                              "notes": [NAMES[k1 % 12] + str(k1 // 12 - 2), NAMES[k2 % 12] + str(k2 // 12 - 2)],
                              "lowest_clear": NAMES[lim % 12] + str(lim // 12 - 2)})
        if low_part:
            lows = sounding.get(low_part) or []
            above = {k % 12 for n, ss in sounding.items() if n != low_part for _, _, k in ss}
            if lows and len(above) >= 3:
                b = min(k for _, _, k in lows)
                started = any(s == t for s, _, _ in lows) or any(s == t for n, ss in sounding.items() if n != low_part for s, _, _ in ss)
                if b % 12 not in above and started:
                    bass_out.append({"at": pos(t), "bass": NAMES[b % 12], "chord": " ".join(NAMES[p] for p in sorted(above))})
        if parallels and low_part and high_part and low_part != high_part:
            lo, hi = sounding.get(low_part) or [], sounding.get(high_part) or []
            pair = (min(k for _, _, k in lo), max(k for _, _, k in hi)) if lo and hi else None
            if pair and prev_pair and pair != prev_pair:
                iv0, iv1 = (prev_pair[1] - prev_pair[0]) % 12, (pair[1] - pair[0]) % 12
                d_lo, d_hi = pair[0] - prev_pair[0], pair[1] - prev_pair[1]
                if iv0 == iv1 and iv1 in (0, 7) and d_lo * d_hi > 0:
                    para.append({"at": pos(t), "kind": "octaves" if iv1 == 0 else "fifths",
                                 "tracks": [low_part, high_part]})
            prev_pair = pair or prev_pair
        t += beat_ticks
    if scale is not None:
        root, steps = scale
        pcs = {(root + s) % 12 for s in steps}
        for n, ns in parts.items():
            for s, e, k in ns:
                if start <= s < end and k % 12 not in pcs:
                    outside.append({"at": pos(s), "track": n, "note": NAMES[k % 12] + str(k // 12 - 2)})
    strong_clashes = [c for c in clashes if c["strong"]]
    return {"clashes": clashes, "strong_clashes": len(strong_clashes), "bass_outside_chord": bass_out,
            "parallels": para, "out_of_key": outside, "low_intervals": muddy[:40], "bass_part": low_part, "top_part": high_part,
            "clean": not strong_clashes and not bass_out and not outside and not para}


class HarmonyCheckOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps

        self.pm = pm
        self.arr = ArrangementOps(pm)
        self.Error = self.arr.Error

    def run(self, tracks: list[str] | None = None, from_bar: int | None = None, to_bar: int | None = None,
            key: str | None = None, parallels: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.harmony import key_of
        from cubase_ai_bridge.midiedit import parse_scale

        read = self.arr.read(tracks=tracks, from_bar=from_bar, to_bar=to_bar, notes="all", markers=False, max_notes=5000)
        tempo = self.arr.last_tempo
        parts: dict[str, list[tuple[int, int, int]]] = {}
        skipped = []
        for t in read["tracks"]:
            if t["type"] not in ("instrument", "midi") or not t.get("notes"):
                continue
            if tracks is None and DRUM_NAMES.search(t["name"]):
                skipped.append(t["name"])
                continue
            rows = parts.setdefault(t["name"], [])
            for p, k, _, length_q, _ in t["notes"]:
                s = tempo.parse_position(p)
                rows.append((s, s + round(float(length_q) * PPQ), int(k)))
        if not parts:
            raise self.Error("no instrument / MIDI parts with notes to check", {"skipped_as_drums": skipped})
        all_notes = [n for ns in parts.values() for n in ns]
        start = tempo.bar_start(from_bar) if from_bar else min(s for s, _, _ in all_notes)
        end = tempo.bar_start(to_bar + 1) if to_bar else max(e for _, e, _ in all_notes)
        entry = tempo._bar_entry(start)
        beat_ticks = PPQ * 4 // entry[3]
        bar_ticks = beat_ticks * entry[2]
        scale_used = None
        if key:
            scale_used = key
        else:
            weights = [0.0] * 12
            for s, e, k in all_notes:
                weights[k % 12] += (e - s) / PPQ
            found = key_of(weights)
            scale_used = found["key"] if found else None
        sc = None
        if scale_used:
            from cubase_ai_bridge.compose import ComposeError

            try:
                sc = parse_scale(scale_used)
            except ComposeError as e:
                raise self.Error(str(e)) from None
        result = check(parts, start, end, beat_ticks, bar_ticks, sc, parallels, tempo.position)
        result["clashes"] = result["clashes"][:40]
        result["out_of_key"] = result["out_of_key"][:40]
        result["bass_outside_chord"] = result["bass_outside_chord"][:40]
        return {"tracks": sorted(parts), **({"skipped_as_drums": skipped} if skipped else {}),
                "key": scale_used + ("" if key else " (from the notes)") if scale_used else None,
                **result, "ok": True, "verified": True}
