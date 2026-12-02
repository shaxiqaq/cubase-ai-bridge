"""
Re-voicing chords already written (cubase_edit_midi revoice): the notes that start together (3 or more within a
32nd) are a chord; its pitch classes are kept and laid out again -

- smooth: close position, the inversion and octave nearest the chord before it (the least total movement of the
  voices), so a block-chord part in root position becomes a voice-led one;
- drop2 / drop3: the close voicing with its second / third voice from the top dropped an octave (the guitar and
  big-band sound; a triad's drop2 is the open triad); open: every other voice from the top dropped (wide,
  pad-like);

the lowest note stays where it is (keep_bass, default: the bass of the chord is part of the harmony), the top note
stays too with keep_top=true (a melody on top of the chords). Lengths and velocities stay with the voices (lowest
to highest); single notes and two-note intervals are left alone. Every chord kept within lo..hi (default: the span
the part's chords used, 2 semitones either side - for the spread styles 9 below and 4 above), near the part's centre
(no drifting up or down).
"""

from __future__ import annotations

from typing import Any

STYLES = ("smooth", "drop2", "drop3", "open")
TOGETHER_TICKS = 60  # a 32nd at 480 PPQ: notes starting this close are one chord


class VoicingError(ValueError):
    pass


def chords_of(notes: list[dict[str, Any]], together: int = TOGETHER_TICKS) -> list[list[int]]:
    """Indexes of notes grouped into chords (3 or more starting within `together` ticks of the first)."""
    order = sorted(range(len(notes)), key=lambda i: (notes[i]["start"], notes[i]["key"]))
    groups, cur = [], []
    for i in order:
        if cur and notes[i]["start"] - notes[cur[0]]["start"] > together:
            groups.append(cur)
            cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    return [g for g in groups if len({notes[i]["key"] for i in g}) >= 3]


def _close(pcs: list[int], bottom: int) -> list[int]:
    """The pitch classes stacked upward from the first one at or above `bottom`, each within an octave."""
    out = []
    k = bottom
    for pc in pcs:
        while k % 12 != pc:
            k += 1
        out.append(k)
        k += 1
    return out


def _inversions(pcs: list[int]) -> list[list[int]]:
    return [pcs[i:] + pcs[:i] for i in range(len(pcs))]


def _shape(close: list[int], style: str) -> list[int]:
    v = sorted(close)
    if style == "drop2" and len(v) >= 3:  # a triad's middle voice down: the open triad
        v[-2] -= 12
    elif style == "drop3" and len(v) >= 4:
        v[-3] -= 12
    elif style == "open":
        for j in range(len(v) - 2, -1, -2):
            v[j] -= 12
    return sorted(v)


def voicings(pcs: list[int], style: str, lo: int, hi: int) -> list[list[int]]:
    """Every layout of the pitch classes in `style` inside lo..hi."""
    out = []
    for inv in _inversions(pcs):
        for bottom in range(lo - 24, hi + 1):
            if bottom % 12 != inv[0]:
                continue
            v = _shape(_close(inv, bottom), style)
            if v[0] >= lo and v[-1] <= hi:
                out.append(v)
    return out


def _cost(a: list[int], b: list[int]) -> float:
    """Voice movement from a to b: nearest pairing of sorted voices (counts may differ)."""
    if not a:
        return 0.0
    if len(a) == len(b):
        return float(sum(abs(x - y) for x, y in zip(a, b)))
    return float(sum(min(abs(x - y) for y in b) for x in a) + sum(min(abs(y - x) for x in a) for y in b)) / 2


def revoice(notes: list[dict[str, Any]], style: str = "smooth", keep_bass: bool = True, keep_top: bool = False,
            lo: int | None = None, hi: int | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """notes ({'start', 'end', 'key', 'vel', ...}) with every chord laid out again in `style`."""
    if style not in STYLES:
        raise VoicingError(f"revoice style is one of {', '.join(STYLES)}")
    out = [dict(n) for n in notes]
    groups = chords_of(out)
    if not groups:
        raise VoicingError("no chords there (3 or more notes starting together)")
    prev: list[int] = []  # the chord before, all its notes (for the movement report)
    prev_up: list[int] = []  # its re-laid voices (what the next one leads from)
    moved_before = moved_after = 0.0
    prev_orig: list[int] = []

    def uppers(g: list[int]) -> list[int]:
        idx = sorted(g, key=lambda i: out[i]["key"])
        return idx[1 if keep_bass else 0: len(idx) - 1 if keep_top else len(idx)]

    every = [out[i]["key"] for g in groups for i in uppers(g)]
    below, above = (2, 2) if style == "smooth" else (9, 4)  # the spread styles reach about an octave further down
    lo_all = (min(every) - below) if lo is None else lo
    hi_all = (max(every) + above) if hi is None else hi
    centre = sum(every) / len(every)
    for g in groups:
        idx = sorted(g, key=lambda i: out[i]["key"])
        keys = [out[i]["key"] for i in idx]
        fixed_lo = keys[0] if keep_bass else None
        fixed_hi = keys[-1] if keep_top else None
        upper = idx[1:] if keep_bass else idx
        if keep_top:
            upper = upper[:-1]
        if len(upper) < 2:
            prev_orig, prev, prev_up = keys, keys, [out[i]["key"] for i in upper]
            continue
        pcs: list[int] = []
        for i in upper:
            pc = out[i]["key"] % 12
            if pc not in pcs:
                pcs.append(pc)
        lo_g, hi_g = lo_all, hi_all
        if fixed_lo is not None:
            lo_g = max(lo_g, fixed_lo + 1)
        if fixed_hi is not None:
            hi_g = min(hi_g, fixed_hi - 1)
        cands = [v for v in voicings(pcs, style, lo_g, hi_g)]
        if len(upper) > len(pcs):  # doubled pitch classes: double the lowest voices an octave up where it fits
            cands = [sorted(v + [v[j] + 12 for j in range(len(upper) - len(pcs))]) for v in cands]
            cands = [v for v in cands if v[-1] <= hi_g]
        if not cands:
            prev_orig, prev, prev_up = keys, keys, [out[i]["key"] for i in upper]
            continue
        best = min(cands, key=lambda v: (_cost(prev_up, v) if prev_up else 0.0) + 0.1 * len(v) * abs(sum(v) / len(v) - centre))
        moved_before += _cost(prev_orig, keys) if prev_orig else 0.0
        for i, k in zip(upper, best):
            out[i]["key"] = k
        new_keys = sorted(out[i]["key"] for i in idx)
        moved_after += _cost(prev, new_keys) if prev else 0.0
        prev_orig, prev, prev_up = keys, new_keys, list(best)
    return out, {"chords": len(groups), "style": style, "voice_movement": [round(moved_before), round(moved_after)]}
