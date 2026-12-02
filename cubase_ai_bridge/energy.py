"""
Energy map: how a song moves, bar by bar and section by section - what an arranger listens for when judging a build,
a drop or a chorus that does not lift. One export of the range; per bar its loudness (K-weighted, like LUFS),
brightness (spectral centroid), width (side against mid) and low end (share below 120 Hz), and from the
arrangement how many tracks play and how many notes start. Sections are the cycle markers (or the position
markers, or the bars given); between neighbouring sections the change is reported, with the ones an ear would
flag: no lift (under 1 LU louder and no more tracks), a drop of 4 LU or more, a jump of 6 LU or more.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge import analysis as A

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

LOW_HZ = 120.0
FLAT_LU, DROP_LU, JUMP_LU = 1.0, 4.0, 6.0
SILENT_LUFS = -60.0  # quieter bars (a filter tail, a fading reverb) count as silent


def bar_metrics(x: Any, rate: int, bounds_s: list[float]) -> list[dict[str, Any]]:
    """Loudness (LUFS-like, K-weighted mean power), centroid, side/mid and low share for each [a, b) in seconds."""
    import numpy as np
    from scipy import signal

    y = x
    for b, a in A.k_weighting(rate):
        y = signal.lfilter(b, a, y, axis=0)
    weights = np.array(A.channel_weights(x.shape[1]))
    out = []
    for a_s, b_s in zip(bounds_s, bounds_s[1:]):
        a, b = max(0, int(round(a_s * rate))), min(len(x), int(round(b_s * rate)))
        if b - a < rate // 20:
            out.append({"lufs": None})
            continue
        power = float((np.mean(y[a:b] ** 2, axis=0) * weights).sum())
        lufs = -0.691 + 10 * math.log10(power) if power > 1e-12 else None
        seg = x[a:b]
        mono = seg.mean(axis=1)
        spec = np.abs(np.fft.rfft(mono * np.hanning(len(mono)))) ** 2
        freqs = np.fft.rfftfreq(len(mono), 1 / rate)
        total = float(spec.sum())
        row: dict[str, Any] = {"lufs": None if lufs is None or lufs < SILENT_LUFS else round(lufs, 1)}
        if row["lufs"] is not None and total > 0:
            row["centroid_hz"] = int(round(float((freqs * spec).sum() / total)))
            row["low_pct"] = round(100 * float(spec[freqs < LOW_HZ].sum()) / total, 1)
            if seg.shape[1] == 2:
                mid, side = (seg[:, 0] + seg[:, 1]) / 2, (seg[:, 0] - seg[:, 1]) / 2
                m2, s2 = float((mid ** 2).sum()), float((side ** 2).sum())
                row["side_db"] = round(10 * math.log10(s2 / m2), 1) if m2 > 0 and s2 > 0 else None
        out.append(row)
    return out


def _mean_lufs(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    return round(10 * math.log10(sum(10 ** (v / 10) for v in vals) / len(vals)), 1)


def sections_of(rows: list[dict[str, Any]], spans: list[tuple[int, int, str]]) -> list[dict[str, Any]]:
    """Per section (first bar, last bar, label): mean loudness (power mean), brightness, width, tracks, notes;
    and against the section before: the change and what stands out."""
    out = []
    by_bar = {r["bar"]: r for r in rows}
    for first, last, label in spans:
        sel = [by_bar[b] for b in range(first, last + 1) if b in by_bar]
        if not sel:
            continue
        lit = [r for r in sel if r.get("centroid_hz") is not None]
        sec: dict[str, Any] = {"section": label, "bars": [first, last], "lufs": _mean_lufs([r["lufs"] for r in sel])}
        if lit:
            sec["centroid_hz"] = int(round(sum(r["centroid_hz"] for r in lit) / len(lit)))
            widths = [r["side_db"] for r in lit if r.get("side_db") is not None]
            sec["side_db"] = round(sum(widths) / len(widths), 1) if widths else None
            sec["low_pct"] = round(sum(r.get("low_pct", 0.0) for r in lit) / len(lit), 1)
        sec["tracks"] = max((r["tracks"] for r in sel), default=0)
        sec["notes_per_bar"] = round(sum(r["notes"] for r in sel) / len(sel), 1)
        out.append(sec)
    for prev, cur in zip(out, out[1:]):
        if prev["lufs"] is None or cur["lufs"] is None:
            continue
        d = round(cur["lufs"] - prev["lufs"], 1)
        cur["vs_previous"] = {"lu": d, "tracks": cur["tracks"] - prev["tracks"],
                              "brightness_hz": cur.get("centroid_hz", 0) - prev.get("centroid_hz", 0)}
        if d <= -DROP_LU:
            cur["flag"] = f"drops {-d:.1f} LU"
        elif d >= JUMP_LU:
            cur["flag"] = f"jumps {d:.1f} LU"
        elif abs(d) < FLAT_LU and cur["tracks"] <= prev["tracks"] and abs(cur["vs_previous"]["brightness_hz"]) < 300:
            cur["flag"] = "no lift: about as loud, as full and as bright as the section before"
    return out


class EnergyOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.mixcheck import MixCheckOps

        self.pm = pm
        self.mc = MixCheckOps(pm)
        self.Error = self.mc.Error

    def run(self, start: int | None = None, end: int | None = None, sections: Any = None,
            bars_per_section: int | None = None) -> dict[str, Any]:
        from cubase_ai_bridge.arrangement import ArrangementOps
        from cubase_ai_bridge.structure import _state

        self.pm.guard_single_project()
        t0 = time.monotonic()
        arr = ArrangementOps(self.pm)
        read = arr.read(notes="all", max_notes=10 ** 6, markers=True)
        tempo = arr.last_tempo
        state = _state(read, tempo)
        last_tick = max([e for t in state["tracks"].values() for k in ("notes", "clips") for _, e, _ in t[k]] + [0])
        if last_tick <= 0:
            raise self.Error("the project is empty")
        bar_of = lambda tick: int(tempo.position(tick).split(".")[0])  # noqa: E731
        first = int(start) if start else 1
        last = int(end) if end else bar_of(last_tick - 1)
        if last < first:
            raise self.Error("end is before start")
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        exp = self.mc.media.export_mixdown(name=f"energy_{time.strftime('%Y%m%d-%H%M%S')}", start=first, end=last + 1,
                                           folder=str(folder), overwrite=True)
        if not exp.get("ok"):
            raise self.Error("the export failed", exp)
        x, rate, _ = A.read_wav(exp["file"])
        s0 = tempo.ticks_to_seconds(tempo.bar_start(first))
        bounds_t = [tempo.bar_start(b) for b in range(first, last + 2)]
        metrics = bar_metrics(x, rate, [tempo.ticks_to_seconds(t) - s0 for t in bounds_t])
        rows = []
        for i, b in enumerate(range(first, last + 1)):
            a, z = bounds_t[i], bounds_t[i + 1]
            playing = sum(1 for t in state["tracks"].values()
                          if any(s < z and e > a for s, e, _ in t["notes"]) or any(s < z and e > a for s, e, _ in t["clips"]))
            notes = sum(1 for t in state["tracks"].values() for s, _, _ in t["notes"] if a <= s < z)
            rows.append({"bar": b, **metrics[i], "tracks": playing, "notes": notes})
        spans = self._spans(sections, bars_per_section, state, tempo, first, last, bar_of)
        sec = sections_of(rows, spans)
        song = _mean_lufs([r.get("lufs") for r in rows])
        louds = [(s["lufs"], s["section"]) for s in sec if s["lufs"] is not None]
        result: dict[str, Any] = {
            "range": [first, last], "song_lufs": song,
            "sections": sec,
            "bars": [[r["bar"], r.get("lufs"), r.get("centroid_hz"), r.get("side_db"), r.get("low_pct"), r["tracks"], r["notes"]]
                     for r in rows],
            "bar_columns": ["bar", "lufs", "centroid_hz", "side_db", "low_pct", "tracks_playing", "notes_starting"],
            "how": "one export of the range; loudness per bar is K-weighted mean power (LUFS scale), brightness the "
                   "spectral centroid, width the side level against the mid, tracks those with notes or audio in the bar",
            "took_s": round(time.monotonic() - t0, 1),
        }
        if louds:
            result["loudest_section"] = max(louds)[1]
            result["quietest_section"] = min(louds)[1]
            result["dynamic_span_lu"] = round(max(louds)[0] - min(louds)[0], 1)
        try:
            Path(exp["file"]).unlink()
        except OSError:
            pass
        return result

    def _spans(self, sections: Any, per: int | None, state: dict[str, Any], tempo: Any, first: int, last: int,
               bar_of: Any) -> list[tuple[int, int, str]]:
        if sections:
            spans = []
            for name, rng in (sections.items() if isinstance(sections, dict) else enumerate(sections, 1)):
                a, b = int(rng[0]), int(rng[-1])
                spans.append((a, b, str(name)))
            return sorted(spans)
        if per:
            return [(b, min(last, b + per - 1), f"bars {b}-{min(last, b + per - 1)}") for b in range(first, last + 1, per)]
        cycles = sorted(state["cycles"])
        if cycles:
            return [(bar_of(a), bar_of(b - 1), f"cycle marker {i + 1} (bars {bar_of(a)}-{bar_of(b - 1)})")
                    for i, (a, b) in enumerate(cycles) if bar_of(b - 1) >= first and bar_of(a) <= last]
        marks = sorted({bar_of(m) for m in state["markers"] if first <= bar_of(m) <= last} | {first})
        if len(marks) > 1:
            ends = marks[1:] + [last + 1]
            return [(a, b - 1, f"from marker at bar {a}" if a != first or a in marks[1:] else f"bars {a}-{b - 1}")
                    for a, b in zip(marks, ends)]
        return [(b, min(last, b + 7), f"bars {b}-{min(last, b + 7)}") for b in range(first, last + 1, 8)]
