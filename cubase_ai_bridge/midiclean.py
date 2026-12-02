"""
Cleaning MIDI that was played in or converted from audio (cubase_edit_midi cleanup / velocity_compress):

- doubles: notes of the same pitch starting within 10 ticks of each other (a double trigger) - the longer, then the
  louder, kept;
- overlaps: a note still sounding when the same pitch starts again - cut to end just before it (synths retrigger
  cleanly, no hanging voice);
- blips: notes shorter than min_ticks (30 = a 64th at 480 PPQ) - the stray glitches of a conversion or a brushed
  key - removed;
- stuck notes: with max_quarters, notes longer than that are cut to it (a lost note-off).

velocity_compress pulls every velocity toward the part's mean by `amount` % (100: all equal), the dynamics of a
heavy-handed take evened out while its shape stays.
"""

from __future__ import annotations

from typing import Any

PPQ = 480


class CleanError(ValueError):
    pass


def cleanup(notes: list[dict[str, Any]], min_ticks: int = 30, max_quarters: float | None = None,
            together: int = 10) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if not 1 <= min_ticks <= 480:
        raise CleanError("cleanup min_ticks is 1..480 (30: a 64th)")
    if max_quarters is not None and not 0.25 <= max_quarters <= 256:
        raise CleanError("cleanup max_quarters is 0.25..256")
    out = sorted((dict(n) for n in notes), key=lambda n: (n["key"], n["start"], -(n["end"] - n["start"]), -n["vel"]))
    kept: list[dict[str, Any]] = []
    doubles = overlaps = blips = stuck = 0
    for n in out:
        last = kept[-1] if kept and kept[-1]["key"] == n["key"] else None
        if last is not None and n["start"] - last["start"] <= together:
            doubles += 1  # one of a double trigger: the longer (then the louder) of the two stays
            if (n["end"] - n["start"], n["vel"]) > (last["end"] - last["start"], last["vel"]):
                kept[-1] = n
            continue
        if last is not None and last["end"] > n["start"]:
            last["end"] = max(last["start"] + 1, n["start"] - 1)
            overlaps += 1
        kept.append(n)
    result = []
    for n in kept:
        if max_quarters is not None and n["end"] - n["start"] > max_quarters * PPQ:
            n["end"] = n["start"] + int(max_quarters * PPQ)
            stuck += 1
        if n["end"] - n["start"] < min_ticks:
            blips += 1
            continue
        result.append(n)
    result.sort(key=lambda n: (n["start"], n["key"]))
    return result, {"doubles": doubles, "overlaps_cut": overlaps, "blips": blips, "stuck_cut": stuck,
                    "notes": [len(notes), len(result)]}


def velocity_compress(notes: list[dict[str, Any]], amount: float) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not 0 < amount <= 100:
        raise CleanError("velocity_compress is 1..100 % (how far every velocity moves toward the mean)")
    if not notes:
        return [], {"range": [None, None]}
    mean = sum(n["vel"] for n in notes) / len(notes)
    out = []
    for n in notes:
        v = round(mean + (n["vel"] - mean) * (1 - amount / 100))
        out.append({**n, "vel": max(1, min(127, v))})
    before = [min(n["vel"] for n in notes), max(n["vel"] for n in notes)]
    after = [min(n["vel"] for n in out), max(n["vel"] for n in out)]
    return out, {"mean": round(mean), "range": [before, after]}
