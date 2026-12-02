"""
Comping takes (cubase_comp_takes): several audio tracks holding takes of the same part (lined up in time) are cut
into phrases, each phrase scored in every take, and the best take of each phrase joined into one new track.

- Phrases: the louder of the takes in 20 ms steps; above a threshold between their floor and their loud level is
  sound; gaps shorter than 250 ms are bridged, phrases shorter than 0.3 s dropped. Each cut lies in the middle of
  a gap, so the joins fall in near silence (20 ms crossfades).
- Score (lower is better): pitch - the mean distance in cents of the take's notes from the scale (or from the nearest
  semitone without a scale), weighted by note length; plus 100 per % of clipped samples; a take more than 15 dB
  under the loudest take there (a missing or half-sung phrase) is not chosen.
- The comp goes onto a new track ('<first take> Comp'); the takes stay (mute_takes=true mutes their tracks).
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

GAP_S = 0.25
MIN_PHRASE_S = 0.3
MISSING_DB = 15.0
XFADE_S = 0.02


def _np() -> Any:
    from cubase_ai_bridge.analysis import _libs

    return _libs()[0]


def phrases(takes: list[Any], rate: int) -> list[tuple[int, int]]:
    """[(start, end)] samples of the phrases over all takes (frames x channels, same length)."""
    np = _np()
    hop = max(1, int(rate * 0.02))
    n = min(len(t) for t in takes) // hop
    if n < 5:
        return []
    lv = np.max([20 * np.log10(np.sqrt(np.mean(np.abs(t[: n * hop]).max(axis=1).reshape(n, hop) ** 2, axis=1)) + 1e-9)
                 for t in takes], axis=0)
    live = lv[lv > lv.max() - 70]
    p10, p90 = float(np.percentile(live, 10)), float(np.percentile(live, 90))
    on = lv > p10 + 0.3 * (p90 - p10)
    runs, k = [], 0
    while k < n:
        if on[k]:
            j = k
            while j < n and on[j]:
                j += 1
            runs.append([k, j])
            k = j
        else:
            k += 1
    merged: list[list[int]] = []
    for a, b in runs:
        if merged and (a - merged[-1][1]) * hop / rate < GAP_S:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return [(a * hop, b * hop) for a, b in merged if (b - a) * hop / rate >= MIN_PHRASE_S]


def score(seg: Any, rate: int, loudest_db: float, scale: str | None) -> dict[str, Any]:
    np = _np()
    from cubase_ai_bridge.audioedit import nearest_in_scale
    from cubase_ai_bridge.audiomidi import melody
    from cubase_ai_bridge.midiedit import parse_scale

    level = 20 * math.log10(float(np.sqrt(np.mean(seg ** 2))) + 1e-12)
    clip = 100.0 * float(np.mean(np.abs(seg) >= 0.999))
    if level < loudest_db - MISSING_DB:
        return {"score": math.inf, "level_db": round(level, 1), "why": "missing / much quieter than the other takes"}
    notes = melody(seg, rate)
    if not notes:
        return {"score": math.inf, "level_db": round(level, 1), "why": "no notes found"}
    sc = parse_scale(scale) if scale else None
    total = sum(n["end_s"] - n["start_s"] for n in notes) or 1.0
    cents = 0.0
    for n in notes:
        target = nearest_in_scale(n["pitch"], *sc) if sc else round(n["pitch"])
        cents += abs(n["pitch"] - target) * 100 * (n["end_s"] - n["start_s"]) / total
    return {"score": round(cents + 100 * clip, 1), "cents_off": round(cents, 1), "clipped_pct": round(clip, 3),
            "level_db": round(level, 1), "notes": len(notes)}


def comp(takes: list[Any], rate: int, scale: str | None = None) -> tuple[Any, list[dict[str, Any]]]:
    """(the comp, per phrase {from_s, to_s, take, scores}). takes: frames x channels, lined up, same length."""
    np = _np()
    found = phrases(takes, rate)
    if not found:
        raise ValueError("no phrases found in the takes")
    # cuts in the middle of the gaps (and at the ends)
    cuts = [0] + [(found[i][1] + found[i + 1][0]) // 2 for i in range(len(found) - 1)] + [len(takes[0])]
    rows, choice = [], []
    for (a, b) in found:
        segs = [t[a:b] for t in takes]
        loud = max(20 * math.log10(float(np.sqrt(np.mean(s ** 2))) + 1e-12) for s in segs)
        scores = [score(s, rate, loud, scale) for s in segs]
        best = min(range(len(takes)), key=lambda i: scores[i]["score"])
        choice.append(best)
        rows.append({"from_s": round(a / rate, 3), "to_s": round(b / rate, 3), "take": best, "scores": scores})
    out = np.zeros_like(takes[0])
    fade = max(1, int(XFADE_S * rate))
    for k, best in enumerate(choice):
        a, b = cuts[k], cuts[k + 1]
        lo, hi = max(0, a - fade // 2), min(len(out), b + fade // 2)
        w = np.ones(hi - lo)
        if k > 0:
            w[:fade] = np.linspace(0.0, 1.0, fade)[: len(w)]
        if k < len(choice) - 1:
            w[-fade:] = np.linspace(1.0, 0.0, fade)[-len(w[-fade:]):]
        out[lo:hi] += takes[best][lo:hi] * w[:, None]
    return out, rows


class CompOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.beats import FollowOps

        self.pm = pm
        self.follow = FollowOps(pm)
        self.edits = self.follow.edits
        self.Error = self.edits.Error

    def run(self, tracks: list[str], scale: str | None = None, name: str | None = None, mute_takes: bool = False,
            dry_run: bool = False) -> dict[str, Any]:
        np = _np()
        from cubase_ai_bridge.audioedit import write_wav

        if len(tracks) < 2:
            raise self.Error("give two or more tracks holding takes of the same part")
        if scale:
            from cubase_ai_bridge.compose import ComposeError
            from cubase_ai_bridge.midiedit import parse_scale

            try:
                parse_scale(scale)
            except ComposeError as e:
                raise self.Error(str(e)) from None
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        chans = [self.edits._channel(ops, t)[0] for t in tracks]
        exp = self.edits.arr._exports(ops, keep_files=True)
        try:
            tempo = exp["tempo"]
            clips = self.edits._clips(exp["dp"])
            got = []
            for ch in chans:
                if ch["type"] != "audio" or not clips.get(ch["name"]):
                    raise self.Error(f"{ch['name']!r} holds no audio event")
                ev = clips[ch["name"]][0]
                x, rate = self.follow._audio(exp, ev)
                got.append((ch["name"], tempo.ticks_to_seconds(ev["start"]), x, rate))
        finally:
            for f in exp["files"]:
                try:
                    Path(f).unlink()
                except OSError:
                    pass
        rate = got[0][3]
        if any(r != rate for _, _, _, r in got):
            raise self.Error("the takes have different sample rates")
        t_start = min(s for _, s, _, _ in got)
        length = max(int(round((s - t_start) * rate)) + len(x) for _, s, x, _ in got)
        lined = []
        for _, s, x, _ in got:
            buf = np.zeros((length, 2))
            a = int(round((s - t_start) * rate))
            xs = x if x.shape[1] == 2 else np.repeat(x[:, :1], 2, axis=1)
            buf[a:a + len(xs)] = xs[:, :2]
            lined.append(buf)
        try:
            y, rows = comp(lined, rate, scale)
        except ValueError as e:
            raise self.Error(str(e)) from None
        names = [g[0] for g in got]
        start_tick = round(tempo.seconds_to_ticks(t_start))
        phrases_out = [{"from": tempo.position(round(tempo.seconds_to_ticks(t_start + r["from_s"]))),
                        "to": tempo.position(round(tempo.seconds_to_ticks(t_start + r["to_s"]))),
                        "take": names[r["take"]],
                        "scores": {names[i]: (s["score"] if math.isfinite(s["score"]) else s.get("why")) for i, s in enumerate(r["scores"])}}
                       for r in rows]
        per_take = []
        for i in range(len(names)):
            sc = [r["scores"][i]["score"] for r in rows]
            per_take.append(sum(v for v in sc if math.isfinite(v)) / max(1, sum(1 for v in sc if math.isfinite(v))))
        chosen = [r["scores"][r["take"]]["score"] for r in rows]
        result: dict[str, Any] = {"takes": names, "phrases": phrases_out,
                                  "mean_score": {"comp": round(sum(chosen) / len(chosen), 1),
                                                 **{n: round(v, 1) for n, v in zip(names, per_take)}},
                                  "how": "score = mean cents off the scale (nearest semitone without one) + 100 per % clipped"}
        if dry_run:
            return {**result, "ok": True, "dry_run": "scored only; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        folder = self.pm.project_folder() / "Audio"
        folder.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^\w\-]+", "_", names[0])[:30] or "comp"
        path = folder / f"{stem}_comp_{int(time.time()) % 10**6}.wav"
        write_wav(path, y, rate)
        present = {m["name"] for m in self.edits.compose._mixer(ops)}
        track = name or next(n for n in (f"{names[0]} Comp" + (f" {k}" if k > 1 else "") for k in range(1, 50))
                             if n not in present)
        if track not in present:
            self.pm.add_track("audio", track)
        self.edits.media.import_audio(str(path), channel=track, position=tempo.position(start_tick))
        placed = self.edits._placed(self.pm._ops(), track, path.name, start_tick)
        if mute_takes:
            ops = self.pm._ops()
            for n in names:
                ops.set_channel(n, mute=True)
            result["muted"] = names
        result.update(track=track, file=str(path), verified=placed is not None, ok=True,
                      took_s=round(time.monotonic() - t0, 1))
        return result
