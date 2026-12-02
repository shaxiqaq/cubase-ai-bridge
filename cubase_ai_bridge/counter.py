"""
A counter-melody (cubase_write_midi counter_to=<melody track>): a second voice against a melody over a chord
progression, the way an arranger writes a string or horn line:

- on every chord a guide tone - its third or seventh (a sixth, sus or ninth; the fifth, the root only when nothing
  else fits) - chosen over the whole line at once (dynamic programming) for the smoothest voice leading;
- below the melody (above=true: over it), never crossing it, no unison with it, no minor second / major seventh
  against the melody note sounding at the same time, no parallel fifths or octaves with it; contrary motion
  preferred;
- where the melody rests or holds into a chord change, the line moves: steps of the key (found from the melody
  and the chords) walking into the next chord's guide tone; where the melody is busy, it holds.
"""

from __future__ import annotations

from statistics import median
from typing import Any

MAJOR_STEPS = (0, 2, 4, 5, 7, 9, 11)
MINOR_STEPS = (0, 2, 3, 5, 7, 8, 10)
ROLE_COST = {"third": 0.0, "seventh": 0.3, "sixth": 0.4, "sus": 0.4, "ninth": 0.8, "fifth": 1.2, "root": 2.0}
ROLE_OF = {0: "root", 1: "ninth", 2: "ninth", 3: "third", 4: "third", 5: "sus", 6: "fifth", 7: "fifth", 8: "fifth",
           9: "sixth", 10: "seventh", 11: "seventh"}


class CounterError(ValueError):
    pass


def _roles(chord: dict[str, Any]) -> dict[int, str]:
    """{pitch class: role} of a parsed chord (a 5 in a sus chord is its 'third'; a fifth beside a b5 / #5 kept)."""
    out: dict[int, str] = {}
    for i in chord["intervals"]:
        role = ROLE_OF[i % 12]
        pc = (chord["root"] + i) % 12
        if pc not in out or ROLE_COST[role] < ROLE_COST[out[pc]]:
            out[pc] = role
    return out


def _segments(prog: list[dict[str, Any]], total_q: float) -> list[dict[str, Any]]:
    cycle = sum(c["length"] for c in prog)
    out, base = [], 0.0
    while base < total_q - 1e-6:
        for c in prog:
            s = base + c["start"]
            if s >= total_q - 1e-6:
                break
            out.append({"start": s, "end": min(total_q, s + c["length"]), "name": c["name"], "roles": _roles(c)})
        base += cycle
    return out


def _sounding(melody: list[tuple[float, float, int, int]], t: float) -> int | None:
    """The melody note sounding at t (the one starting within an eighth after t when none is)."""
    for s, length, k, _ in melody:
        if s <= t + 1e-6 < s + length:
            return k
    soon = [k for s, _, k, _ in melody if t <= s < t + 0.5]
    return soon[0] if soon else None


def _held(melody: list[tuple[float, float, int, int]], t: float) -> int | None:
    """The melody note sounding at t (no look-ahead)."""
    for s, length, k, _ in melody:
        if s <= t + 1e-6 < s + length:
            return k
    return None


def _scale(melody: list[tuple[float, float, int, int]], segs: list[dict[str, Any]]) -> tuple[int, tuple[int, ...], str]:
    from cubase_ai_bridge.harmony import key_of

    w = [0.0] * 12
    for _, length, k, _ in melody:
        w[k % 12] += length
    for sg in segs:
        for pc in sg["roles"]:
            w[pc] += 0.5 * (sg["end"] - sg["start"])
    key = key_of(w) or {"tonic": 0, "mode": "major", "key": "C major"}
    return key["tonic"], (MAJOR_STEPS if key["mode"] == "major" else MINOR_STEPS), key["key"]


def _spaces(melody: list[tuple[float, float, int, int]], total_q: float) -> list[tuple[float, float]]:
    """Where the melody leaves room: rests of a quarter or more, and holds - from a beat after a note that lasts two
    quarters or more without another starting - to the next note."""
    onsets = sorted(melody)
    out = []
    for i, (s, length, _, _) in enumerate(onsets):
        nxt = onsets[i + 1][0] if i + 1 < len(onsets) else total_q
        end = s + length
        if nxt - end >= 1.0 - 1e-6:
            out.append((end, nxt))
        if nxt - s >= 2.0 - 1e-6:
            out.append((s + 1.0, nxt))
    if onsets and onsets[0][0] >= 1.0:
        out.append((0.0, onsets[0][0]))
    if not onsets:
        out.append((0.0, total_q))
    return out


def counter_line(melody: list[tuple[float, float, int, int]], chords: Any, total_q: float, bar_q: float,
                 above: bool = False, velocity: int | None = None, fill: bool = True) -> tuple[list[list[Any]], dict[str, Any]]:
    """The counter-melody to melody ((start_q, length_q, key, velocity), quarters from the start) over chords
    (repeating over total_q): notes [key, start_q, length_q, velocity] and what was done."""
    from cubase_ai_bridge.compose import ComposeError, parse_progression

    try:
        prog = parse_progression(chords, bar_q)
    except ComposeError as e:
        raise CounterError(str(e)) from None
    if not prog:
        raise CounterError("a counter-melody follows chords: give chords (or a chord track)")
    melody = sorted((float(s), float(l), int(k), int(v)) for s, l, k, v in melody if 0 <= s < total_q)
    if not melody:
        raise CounterError("the melody has no notes in that range")
    segs = _segments(prog, total_q)
    center = round(median(k for _, _, k, _ in melody)) + (5 if above else -8)
    lo, hi = center - 7, center + 7

    def node(sg: dict[str, Any], k: int) -> float:
        cost = ROLE_COST[sg["roles"][k % 12]]
        mel = _sounding(melody, sg["start"])
        if mel is not None:
            gap = (k - mel) if above else (mel - k)
            if gap <= 0:
                cost += 10.0  # crossing or unison
            iv = abs(mel - k) % 12
            cost += {1: 4.0, 11: 4.0, 6: 1.0, 0: 1.5}.get(iv, 0.0)
            if abs(mel - k) > 19:
                cost += 1.0
        return cost

    def edge(a: dict[str, Any], ka: int, b: dict[str, Any], kb: int) -> float:
        step = abs(kb - ka)
        cost = 0.3 if step == 0 else 0.0 if step <= 2 else 0.8 if step <= 4 else 1.5 if step == 5 else 3.0 + 0.5 * (step - 5)
        ma, mb = _sounding(melody, a["start"]), _sounding(melody, b["start"])
        if ma is not None and mb is not None:
            motion = (mb - ma) * (kb - ka)
            if (ma - ka) % 12 == (mb - kb) % 12 and (mb - kb) % 12 in (0, 7) and motion > 0:
                cost += 8.0  # parallel fifths / octaves
            cost += -0.3 if motion < 0 else 0.1 if motion > 0 else 0.0
        return cost

    cands = []
    for sg in segs:
        row = [k for k in range(lo, hi + 1) if k % 12 in sg["roles"]]
        if not row:
            raise CounterError(f"no chord tone of {sg['name']} in range")
        cands.append(row)
    # Viterbi over the chords: the cheapest line through every chord's candidates
    cost = [{k: node(segs[0], k) for k in cands[0]}]
    back: list[dict[int, int]] = [{}]
    for i in range(1, len(segs)):
        row, bk = {}, {}
        for k in cands[i]:
            best = min(cands[i - 1], key=lambda p: cost[-1][p] + edge(segs[i - 1], p, segs[i], k))
            row[k] = cost[-1][best] + edge(segs[i - 1], best, segs[i], k) + node(segs[i], k)
            bk[k] = best
        cost.append(row)
        back.append(bk)
    k = min(cost[-1], key=cost[-1].get)
    line = [k]
    for i in range(len(segs) - 1, 0, -1):
        k = back[i][k]
        line.append(k)
    line.reverse()

    tonic, steps, key_name = _scale(melody, segs)
    in_key = sorted(k for k in range(lo - 4, hi + 5) if (k - tonic) % 12 in steps)
    vel = velocity or max(30, min(110, round(0.8 * sum(v for *_, v in melody) / len(melody))))
    spaces = _spaces(melody, total_q) if fill else []
    notes: list[list[Any]] = []
    fills = 0
    for i, (sg, k) in enumerate(zip(segs, line)):
        end = sg["end"]
        walk: list[int] = []
        room = None
        if i + 1 < len(segs):
            target = line[i + 1]
            # the room the melody leaves that runs into the next chord (a beat of it at least, after this chord's first)
            for a, b in spaces:
                if b >= end - 1e-6 and a < end - 1.0 + 1e-6:
                    a = max(a, sg["start"] + 1.0)
                    if end - a >= 1.0 - 1e-6 and (room is None or a < room):
                        room = a
            if room is not None:
                if target > k:
                    walk = [p for p in in_key if k < p < target]
                elif target < k:
                    walk = [p for p in reversed(in_key) if target < p < k]
                if not walk and target != k:
                    # a step away: approach the target from its far side (A3 -> F3 -> G3)
                    side = [p for p in in_key if (p < target if target < k else p > target)]
                    if side:
                        walk = [min(side, key=lambda p: abs(p - target))]
                elif not walk:
                    above_k = [p for p in in_key if p > k]  # a common tone: its upper neighbour and back
                    if above_k:
                        walk = [above_k[0]]
        if walk:
            span = end - room
            unit = 1.0 if len(walk) <= span else 0.5
            walk = walk[-int(span / unit):]
            first = end - unit * len(walk)
            clash = any(m is not None and abs(m - p) % 12 in (0, 1, 11)
                        for j, p in enumerate(walk) for m in [_held(melody, first + j * unit)])
            if first - sg["start"] >= 0.5 and not clash:
                notes.append([k, round(sg["start"], 4), round((first - sg["start"]) * 0.95, 4), vel])
                for j, p in enumerate(walk):
                    notes.append([p, round(first + j * unit, 4), round(unit * 0.9, 4), max(1, vel - 8)])
                fills += len(walk)
                continue
        notes.append([k, round(sg["start"], 4), round((end - sg["start"]) * 0.95, 4), vel])
    return notes, {"guide_tones": len(segs), "passing_notes": fills, "key": key_name,
                   "range": [lo, hi], "below_melody": not above}
