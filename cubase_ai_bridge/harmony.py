"""
Harmony of the notes already in a project: key, chords per bar (or half bar / beat) with Roman numerals, and a
range / density summary per track. Pure analysis of cubase_read_arrangement's notes (no Cubase window involved).

- Key: duration-weighted pitch classes against the Krumhansl-Kessler major / minor profiles (best correlation).
- Chords: in each window, every root x quality template is scored on the duration-weighted pitch classes sounding
  there (tones in the chord count, tones outside cost half, missing chord tones cost); the bass (lowest sounding
  note) breaks ties and gives slash chords. Drum tracks (by name, or MIDI channel 10) are left out.
"""

from __future__ import annotations

import math
import re
from typing import Any

from cubase_ai_bridge.arrangement import PPQ, TempoMap, note_name
from cubase_ai_bridge.compose import CHORD_QUALITIES

NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
MAJOR = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)
QUALITIES = ("", "m", "7", "maj7", "m7", "dim", "sus4", "sus2", "m7b5", "aug", "6", "m6", "dim7", "add9")
TEMPLATES = [(q, sorted({i % 12 for i in CHORD_QUALITIES[q]})) for q in QUALITIES]
DRUM_WORDS = re.compile(r"(?i)drum|kick|snare|hat|perc|clap|cymbal|tom|鼓|打击")
ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII")
MAJOR_STEPS = (0, 2, 4, 5, 7, 9, 11)
MINOR_STEPS = (0, 2, 3, 5, 7, 8, 10)


def _corr(a: list[float], b: tuple[float, ...]) -> float:
    ma, mb = sum(a) / 12, sum(b) / 12
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    den = math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))
    return num / den if den else 0.0


def key_of(weights: list[float]) -> dict[str, Any] | None:
    """Best key of 12 pitch-class weights, with the runner-up."""
    if sum(weights) <= 0:
        return None
    scores = []
    for tonic in range(12):
        rot = weights[tonic:] + weights[:tonic]
        scores.append((_corr(rot, MAJOR), tonic, "major"))
        scores.append((_corr(rot, MINOR), tonic, "minor"))
    scores.sort(reverse=True)
    best, second = scores[0], scores[1]
    return {"key": f"{NAMES[best[1]]} {best[2]}", "tonic": best[1], "mode": best[2], "confidence": round(best[0], 2),
            "runner_up": f"{NAMES[second[1]]} {second[2]} ({second[0]:.2f})"}


def chord_of(weights: list[float], bass: int | None) -> tuple[str | None, float]:
    """Best chord symbol for pitch-class weights (and the bass pitch class), with a 0..1 fit."""
    total = sum(weights)
    if total <= 0:
        return None, 0.0
    best: tuple[float, int, str] | None = None
    for root in range(12):
        for q, tpl in TEMPLATES:
            tones = {(root + i) % 12 for i in tpl}
            inside = sum(weights[p] for p in tones)
            outside = total - inside
            missing = sum(1 for p in tones if weights[p] <= total * 0.03)
            score = inside - 0.5 * outside - 0.25 * total * missing / len(tones) - 0.02 * total * (len(tones) - 3)
            if bass is not None and root == bass:
                score += 0.05 * total
            if best is None or score > best[0]:
                best = (score, root, q)
    score, root, q = best
    name = NAMES[root] + q
    tones = {(root + i) % 12 for i in dict(TEMPLATES)[q]}
    if bass is not None and bass != root and bass in tones:
        name += f"/{NAMES[bass]}"
    return name, max(0.0, min(1.0, score / total))


def roman(name: str, key: dict[str, Any]) -> str | None:
    """Roman numeral of a chord symbol in a key ('Am7' in C major -> 'vi7'); None outside the scale."""
    m = re.match(r"^([A-G][#b]?)(.*?)(?:/.*)?$", name or "")
    if not m or key is None:
        return None
    root = NAMES.index(m.group(1)) if m.group(1) in NAMES else None
    if root is None:
        return None
    steps = MAJOR_STEPS if key["mode"] == "major" else MINOR_STEPS
    rel = (root - key["tonic"]) % 12
    if rel not in steps:
        return None
    numeral = ROMAN[steps.index(rel)]
    q = m.group(2)
    minor_like = q.startswith("m") and not q.startswith("maj") or q.startswith("dim") or q == "m7b5"
    numeral = numeral.lower() if minor_like else numeral
    suffix = {"": "", "m": "", "7": "7", "maj7": "maj7", "m7": "7", "dim": "°", "dim7": "°7", "m7b5": "ø7", "aug": "+",
              "sus4": "sus4", "sus2": "sus2", "6": "6", "m6": "6", "add9": "add9"}.get(q, q)
    return numeral + suffix


def is_drum_track(name: str, notes: list[dict[str, Any]]) -> bool:
    return bool(DRUM_WORDS.search(name or "")) or (bool(notes) and all(n.get("channel") == 9 for n in notes))


def analyze(tracks: list[dict[str, Any]], tempo: TempoMap, start: int, end: int, per: str = "bar",
            exclude: list[str] | None = None) -> dict[str, Any]:
    """tracks: [{'name', 'notes': [{'start', 'end', 'key', 'vel', 'channel'} ticks]}]."""
    if per not in ("bar", "half", "beat"):
        raise ValueError("per is 'bar', 'half' or 'beat'")
    excluded = [t["name"] for t in tracks if is_drum_track(t["name"], t["notes"]) or
                any(e.casefold() in t["name"].casefold() for e in (exclude or []))]
    used = [t for t in tracks if t["name"] not in excluded and t["notes"]]
    notes = [n for t in used for n in t["notes"] if n["end"] > start and n["start"] < end]
    weights = [0.0] * 12
    for n in notes:
        weights[n["key"] % 12] += (min(n["end"], end) - max(n["start"], start)) / PPQ
    key = key_of(weights)
    windows: list[tuple[int, int]] = []
    t = start
    while t < end:
        bar = int(tempo.position(t).split(".")[0])
        nxt = min(end, tempo.bar_start(bar + 1))
        entry = tempo._bar_entry(t)
        beat = PPQ * 4 // entry[3]
        step = {"bar": nxt - t, "half": max(beat, (nxt - t) // 2), "beat": beat}[per]
        while t < nxt:
            windows.append((t, min(nxt, t + step)))
            t += step
    chords = []
    for a, b in windows:
        w = [0.0] * 12
        lows = []
        for n in notes:
            overlap = min(n["end"], b) - max(n["start"], a)
            if overlap > 0:
                w[n["key"] % 12] += overlap / PPQ
                lows.append(n["key"])
        name, fit = chord_of(w, min(lows) % 12 if lows else None)
        row: dict[str, Any] = {"position": tempo.position(a), "chord": name or "-"}
        if name:
            row["fit"] = round(fit, 2)
            rn = roman(name, key)
            if rn:
                row["roman"] = rn
        if chords and chords[-1]["chord"] == row["chord"]:
            chords[-1]["windows"] = chords[-1].get("windows", 1) + 1
            continue
        chords.append(row)
    summary = []
    for tr in used:
        sel = [n for n in tr["notes"] if n["end"] > start and n["start"] < end]
        if not sel:
            continue
        span_q = (end - start) / PPQ
        poly = max(sum(1 for m in sel if m["start"] <= n["start"] < m["end"]) for n in sel)
        summary.append({"track": tr["name"], "notes": len(sel), "range": f"{note_name(min(n['key'] for n in sel))}.."
                        f"{note_name(max(n['key'] for n in sel))}", "notes_per_bar": round(len(sel) / span_q * 4, 1),
                        "max_polyphony": poly})
    return {"key": key, "chords": chords, "per": per, "tracks": summary, "excluded": excluded}


class HarmonyOps:
    def __init__(self, pm: Any) -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps

        self.pm = pm
        self.arr = ArrangementOps(pm)
        self.Error = self.arr.Error

    def analyze(self, tracks: list[str] | None = None, from_bar: int | None = None, to_bar: int | None = None,
                per: str = "bar", exclude: list[str] | None = None) -> dict[str, Any]:
        if per not in ("bar", "half", "beat"):
            raise self.Error("per is 'bar', 'half' or 'beat'")
        read = self.arr.read(tracks=tracks, from_bar=from_bar, to_bar=to_bar, notes="all", max_notes=10**6, markers=False)
        tempo = self.arr.last_tempo
        rows = []
        for t in read["tracks"]:
            notes = []
            for pos, key, _, length_q, vel in t.get("notes", []):
                s = tempo.parse_position(pos)
                notes.append({"start": s, "end": s + round(length_q * PPQ), "key": key, "vel": vel, "channel": 0})
            if notes:
                rows.append({"name": t["name"], "notes": notes})
        if not rows:
            raise self.Error("no notes to analyse in that range (instrument / MIDI tracks)")
        start = tempo.bar_start(from_bar) if from_bar else 0
        last = max(n["end"] for r in rows for n in r["notes"])
        end = tempo.bar_start(to_bar + 1) if to_bar else tempo.bar_start(int(tempo.position(max(0, last - 1)).split(".")[0]) + 1)
        out = analyze(rows, tempo, start, end, per, exclude)
        out["range"] = [tempo.position(start), tempo.position(end)]
        out["ok"] = True
        return out
