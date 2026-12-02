"""
Making room with the channel EQ, measured on solo exports before and after.

- Unmask (cubase_unmask): the masking pairs of cubase_mix_check (two tracks carrying the same 1/3-octave bands at
  levels within 6 dB). In each pair one track yields: the one lower in `priority`, or else the one for which the
  range matters less (further below its own strongest band) - a vocal / lead part never yields to another part
  then. It gets a cut over the range on a free EQ band
  (deeper for wider ranges, at most max_cut_db); several cuts on one track that touch are merged, at most two per
  track. pan=true also pulls masking pairs apart in the stereo field when both sit in the middle and neither is a
  low or lead part (kick, bass, snare, vocal, lead - those stay centred). Afterwards the cut tracks are exported
  again: the level drop in each range is compared with the EQ model's prediction. A channel whose strip section
  (where the EQ sits) was inactive gets it switched on, and the project is saved and opened again before the check
  - Cubase builds a strip's processing only when a project loads.
- Resonances (cubase_tame_resonances): narrow peaks of a track's long-term spectrum (>= min_excess_db above the
  median of the 1.5 octaves around them, 500 Hz .. 10 kHz - below, the fundamentals of the notes crowd the
  envelope - at least 0.08 octave wide) of the spectral envelope - the
  floor between a note's partials, which a resonance lifts and a partial does not - that stay in most of the loud
  stretches; each cut by 1.5 x its excess (at most max_cut_db) with a Q matching its width, then measured again.
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.mixcheck import CENTERS, _r, masking, profile

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

CENTRE_NAMES = re.compile(r"kick|bass|sub|808|snare|vox|vocal|voice|lead|人声|主唱|底鼓|贝斯", re.I)
LEAD_NAMES = re.compile(r"vox|vocal|voice|lead|人声|主唱", re.I)
LOW_PART_HZ = 160
FREE_GAIN_DB = 0.05
BAND_ORDER = (2, 3, 1, 4)  # the middle bands first: 1 and 4 are the shelves by default
MAX_CUTS_PER_TRACK = 2
GRID_PER_OCT = 48
CHUNKS = 8
ENV_HZ = 64.0  # the floor between partials: a note's partials lie further apart than this
ENV_PCT = 20
SPAN = GRID_PER_OCT * 3 // 2 | 1  # 1.5 octaves, odd: a broad resonance must not lift its own reference
MIN_WIDTH_OCT = 0.08  # narrower peaks are notes' partials falling together
LINE_DB = 40.0  # the spectrum this far over its envelope: a pure line (a clean synth tone ~47 dB), not a lifted floor


# ----------------------------------------------------------------- helpers --

def display_q(octaves: float, kind: str = "peak") -> float:
    """Cubase's display Q for a cut about `octaves` wide (its bandwidth), through the measured channel EQ model:
    Parametric II acts like RBJ Q = 1.55 * display ** 0.82 and does nothing below display 1."""
    octaves = max(0.05, float(octaves))
    rbj = 1.0 / (2.0 * math.sinh(math.log(2) / 2 * octaves))
    if kind == "broad":
        return 1.0
    return round(min(12.0, max(1.0, (rbj / 1.55) ** (1 / 0.82))), 1)


def _band_index(lo: float, hi: float) -> list[int]:
    return [k for k, fc in enumerate(CENTERS) if lo <= fc <= hi]


def _num(text: Any) -> float:
    m = re.search(r"-?\d+(?:\.\d+)?", str(text or ""))
    return float(m.group()) if m else 0.0


def free_bands(eq_bands: list[dict[str, Any]]) -> list[int]:
    """Channel EQ bands not doing anything (off, or on at 0 dB), the middle ones first."""
    idle = {b["band"] for b in eq_bands if not b.get("on") or abs(_num(b.get("gain"))) < FREE_GAIN_DB}
    return [k for k in BAND_ORDER if k in idle]


def predicted_drop(cut: dict[str, Any]) -> float:
    """The EQ model's mean level change (dB, negative) over the cut's own 1/3-octave bands."""
    from cubase_ai_bridge.eqmatch import band_db

    kind = "broad" if cut.get("type") == "Parametric I" else "peak"
    curve = band_db(kind, cut["freq_hz"], cut["gain_db"], cut["q"])
    ks = _band_index(cut["from_hz"], cut["to_hz"]) or [min(range(len(CENTERS)), key=lambda k: abs(CENTERS[k] - cut["freq_hz"]))]
    return float(sum(curve[k] for k in ks) / len(ks))


# ------------------------------------------------------------------ unmask --

def plan_unmask(levels: dict[str, list[float | None]], priority: list[str] | None = None, max_cut_db: float = 4.0,
                max_pairs: int = 6) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(cuts per track, the masking pairs treated) from 1/3-octave band levels per track."""
    pairs = masking(levels)[:max_pairs]
    rank = {n: i for i, n in enumerate(priority or [])}
    cuts: list[dict[str, Any]] = []
    for m in pairs:
        a, b = m["tracks"]
        ks = _band_index(m["from_hz"], m["to_hz"])

        def matters(n: str) -> float:  # 0 = the range is the track's strongest part, more negative = less
            vals = [v for v in levels[n] if v is not None]
            return max(levels[n][k] for k in ks if levels[n][k] is not None) - max(vals)

        if a in rank or b in rank:
            yields = b if rank.get(a, len(rank)) <= rank.get(b, len(rank)) else a
            why = "lower in priority"
        elif bool(LEAD_NAMES.search(a)) != bool(LEAD_NAMES.search(b)):
            yields = b if LEAD_NAMES.search(a) else a
            why = "the other is the lead part (vocal / lead)"
        else:
            yields = a if matters(a) < matters(b) else b
            why = "the range matters less to it (further below its strongest band)"
        keeps = b if yields == a else a
        depth = min(float(max_cut_db), 2.0 + 0.75 * m["bands"])
        m["yields"], m["keeps"], m["why"] = yields, keeps, why
        cuts.append({"track": yields, "for": [keeps], "from_hz": m["from_hz"], "to_hz": m["to_hz"],
                     "gain_db": -round(depth, 1)})
    merged: dict[str, list[dict[str, Any]]] = {}
    for c in sorted(cuts, key=lambda c: (c["track"], c["from_hz"])):
        row = merged.setdefault(c["track"], [])
        last = row[-1] if row else None
        if last is not None and c["from_hz"] <= last["to_hz"] * 2 ** (1 / 3):  # touching: one wider cut
            last["to_hz"] = max(last["to_hz"], c["to_hz"])
            last["gain_db"] = min(last["gain_db"], c["gain_db"])
            last["for"] = sorted(set(last["for"]) | set(c["for"]))
        else:
            row.append(dict(c))
    out = []
    for track, row in merged.items():
        row.sort(key=lambda c: (c["gain_db"], -(c["to_hz"] / c["from_hz"])))
        for c in row[:MAX_CUTS_PER_TRACK]:
            octaves = math.log2(c["to_hz"] / c["from_hz"])
            kind = "broad" if octaves > 1.4 else "peak"
            c.update(freq_hz=round(math.sqrt(c["from_hz"] * c["to_hz"])), q=display_q(octaves, kind),
                     type="Parametric I" if kind == "broad" else "Parametric II")
            out.append(c)
    return out, pairs


def plan_pan(pairs: list[dict[str, Any]], pans: dict[str, float], strongest_hz: dict[str, float],
             spread: float = 30.0) -> dict[str, float]:
    """New pan positions for masking pairs both near the middle (|pan| < 15) and neither a centre part."""
    def centre(n: str) -> bool:
        return bool(CENTRE_NAMES.search(n)) or strongest_hz.get(n, 1e9) <= LOW_PART_HZ

    moves: dict[str, float] = {}
    for m in pairs:
        a, b = m["tracks"]
        if centre(a) or centre(b) or a in moves or b in moves:
            continue
        if abs(pans.get(a, 0.0)) < 15 and abs(pans.get(b, 0.0)) < 15:
            moves[a], moves[b] = -float(spread), float(spread)
    return moves


# -------------------------------------------------------------- resonances --

def _log_grid(lo: float, hi: float) -> Any:
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    return lo * 2 ** (np.arange(int(math.log2(hi / lo) * GRID_PER_OCT) + 1) / GRID_PER_OCT)


def _on_grid(np: Any, f: Any, power: Any, grid: Any) -> Any:
    """Linear power spectrum (bins) averaged over each log-grid cell (interpolated where a cell holds no bin)."""
    half = 2 ** (1 / (2 * GRID_PER_OCT))
    lo_i = np.searchsorted(f, grid / half)
    hi_i = np.searchsorted(f, grid * half)
    cs = np.concatenate([[0.0], np.cumsum(power)])
    count = hi_i - lo_i
    avg = (cs[hi_i] - cs[lo_i]) / np.maximum(count, 1)
    return np.where(count > 0, avg, np.interp(grid, f, power))


def chunk_excess(x: Any, rate: int, lo: float = 100.0, hi: float = 12000.0) -> tuple[Any, Any, Any] | None:
    """(log grid, excess per stretch, line height per stretch): the loud frames (within 20 dB of the loudest) in up
    to 8 stretches, each averaged; per stretch the spectral envelope - the 20th percentile over 64 Hz, the floor
    between a note's partials, which a resonance lifts and a partial does not - minus its median over 1.5 octaves;
    and how far the spectrum itself stands above that envelope (a few dB over noise, tens of dB at a pure line)."""
    from scipy.ndimage import median_filter, percentile_filter
    from scipy.signal import stft

    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    mono = x.mean(axis=1) if x.ndim == 2 else x
    n = 8192 if rate <= 48000 else 16384
    if len(mono) < n * 2:
        return None
    f, _, z = stft(mono, fs=rate, nperseg=n, noverlap=n * 3 // 4, window="hann")
    power = np.abs(z) ** 2
    energy = power.sum(axis=0)
    loud = np.flatnonzero(energy >= energy.max() * 10 ** (-20 / 10))
    if len(loud) < 4:
        return None
    grid = _log_grid(lo, min(hi, rate / 2 * 0.9))
    groups = [g for g in np.array_split(loud, min(CHUNKS, len(loud) // 2)) if len(g)]
    width = max(5, round(ENV_HZ / (f[1] - f[0])) | 1)
    env, full = [], []
    for g in groups:
        mean = power[:, g].mean(axis=1)
        floor = percentile_filter(10 * np.log10(mean + 1e-20), ENV_PCT, size=width, mode="nearest")
        env.append(10 * np.log10(_on_grid(np, f, 10 ** (floor / 10), grid) + 1e-20))
        full.append(10 * np.log10(_on_grid(np, f, mean, grid) + 1e-20))
    env = np.stack(env)
    return grid, env - median_filter(env, size=(1, SPAN), mode="nearest"), np.stack(full) - env


def find_resonances(x: Any, rate: int, min_excess_db: float = 5.0, lo: float = 500.0, hi: float = 10000.0,
                    max_n: int = 3, min_share: float = 0.75) -> list[dict[str, Any]]:
    """Peaks of the spectral envelope that stand out of the 1.5 octaves around them and stay in most loud stretches."""
    from scipy.signal import find_peaks, peak_widths

    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    got = chunk_excess(x, rate, lo, hi)
    if got is None:
        return []
    grid, per_chunk, lines = got
    excess = per_chunk.mean(axis=0)
    peaks, props = find_peaks(excess, height=min_excess_db, distance=GRID_PER_OCT // 6)
    if not len(peaks):
        return []
    widths = peak_widths(excess, peaks, rel_height=0.5)[0]
    found = []
    for p, h, w in zip(peaks, props["peak_heights"], widths):
        lo_k, hi_k = max(0, p - 1), min(len(grid), p + 2)
        share = float(np.mean(per_chunk[:, lo_k:hi_k].max(axis=1) > min_excess_db * 0.6))
        if share < min_share or w / GRID_PER_OCT < MIN_WIDTH_OCT:
            continue  # comes and goes with the music, or as narrow as partials: not a resonance
        if float(np.median(lines[:, lo_k:hi_k].max(axis=1))) > LINE_DB:
            continue  # a pure line over no floor (a clean synth tone): nothing to judge a resonance by
        found.append({"freq_hz": round(float(grid[p])), "excess_db": round(float(h), 1),
                      "width_octaves": round(max(float(w), 1.0) / GRID_PER_OCT, 3), "share": round(share, 2)})
    found.sort(key=lambda r: -r["excess_db"] * r["share"])
    return found[:max_n]


def excess_at(x: Any, rate: int, freqs: list[float]) -> list[float | None]:
    """The envelope's excess (as find_resonances measures it) at given frequencies."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    got = chunk_excess(x, rate)
    if got is None:
        return [None for _ in freqs]
    grid, per_chunk, _ = got
    excess = per_chunk.mean(axis=0)
    out: list[float | None] = []
    for fr in freqs:
        k = int(np.argmin(np.abs(grid - fr)))
        out.append(round(float(excess[max(0, k - 1):k + 2].max()), 1))
    return out


def plan_resonance_cuts(found: list[dict[str, Any]], max_cut_db: float = 6.0) -> list[dict[str, Any]]:
    cuts = []
    for r in found:
        # the envelope's excess is about half the resonance's own boost (the floor and the 1.5-octave median both
        # take some of it): cut by 1.5 x the excess
        gain = -round(min(float(max_cut_db), r["excess_db"] * 1.5), 1)
        cuts.append({"freq_hz": r["freq_hz"], "gain_db": gain, "q": display_q(r["width_octaves"] * 1.5),
                     "type": "Parametric II", "excess_db": r["excess_db"], "share": r["share"]})
    return cuts


# ------------------------------------------------------------ Cubase side --

class EqCarveOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def _folder(self) -> tuple[Path, str]:
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        return folder, time.strftime("%Y%m%d-%H%M%S")

    @staticmethod
    def _drop_files(rows: dict[str, Any]) -> None:
        for row in rows.values():
            try:
                Path(row["file"]).unlink()
            except (OSError, KeyError, TypeError):
                pass

    def _write_cuts(self, strip: Any, track: str, cuts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        eq = strip.read(track).get("eq")
        if not eq:
            return [{**c, "skipped": "no channel EQ"} for c in cuts]
        free = free_bands(eq["bands"])
        done = []
        for c in cuts:
            if not free:
                done.append({**c, "skipped": "no free EQ band (all four in use)"})
                continue
            band = free.pop(0)
            r = strip.set_eq(track, band, on=True, type=c["type"], gain_db=c["gain_db"], freq_hz=c["freq_hz"], q=c["q"])
            done.append({**c, "band": band, **({"strip_activated": True} if r.get("reload_needed") else {})})
        return done

    def _reload_if_needed(self, written: list[dict[str, Any]], result: dict[str, Any]) -> Any:
        """Strip sections switched on for the cuts are heard only after the project loads again: reload, and
        return fresh ops."""
        if any(c.get("strip_activated") for c in written):
            result["reloaded"] = self.pm.reload("strip sections switched on for the EQ cuts")
        return self.pm._ops()

    def unmask(self, tracks: Any = None, start: Any = None, end: Any = None, priority: list[str] | None = None,
               max_cut_db: float = 4.0, pan: bool = False, spread: float = 30.0, dry_run: bool = False) -> dict[str, Any]:
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        if not 1 <= max_cut_db <= 9 or not 10 <= spread <= 80:
            raise self.Error("max_cut_db is 1..9 and spread 10..80")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        names = self.mc._stem_tracks(ops, tracks if tracks else True)
        if len(names) < 2:
            raise self.Error("unmasking needs two or more audio / instrument / group tracks")
        prio = [ops.resolve(n).name for n in priority or []]
        folder, stamp = self._folder()
        profiles: dict[str, Any] = {}

        def measure(n: str, file: str) -> dict[str, Any]:
            p = profile(file)
            profiles[n] = p
            return {"file": file}

        rows = self.mc.solo_exports(ops, names, start, end, folder, stamp, measure)
        self._drop_files(rows)
        levels = {n: p["bands_db"] for n, p in profiles.items() if p["lufs"] is not None}
        silent = [n for n in names if n not in levels]
        cuts, pairs = plan_unmask(levels, prio, max_cut_db)
        result: dict[str, Any] = {
            "tracks": names, **({"silent": silent} if silent else {}),
            "masking": [{"tracks": m["tracks"], "range_hz": [m["from_hz"], m["to_hz"]], "bands": m["bands"],
                         "levels_db": m["levels_db"], "yields": m["yields"], "why": m["why"]} for m in pairs],
        }
        moves: dict[str, float] = {}
        if pan and pairs:
            listed = {t["name"]: t for t in ops.list_channels()["tracks"]}
            pans = {}
            for n in names:
                shown = str(listed.get(n, {}).get("pan", "C"))
                m = re.match(r"([LR])\s*(\d+)", shown)
                pans[n] = 0.0 if not m else float(m.group(2)) * (-1 if m.group(1) == "L" else 1)
            strongest = {n: CENTERS[max((k for k, v in enumerate(lv) if v is not None), key=lambda k: lv[k])]
                         for n, lv in levels.items()}
            moves = plan_pan(pairs, pans, strongest, spread)
        result["cuts"] = [{k: c[k] for k in ("track", "for", "type", "freq_hz", "gain_db", "q", "from_hz", "to_hz")}
                          for c in cuts]
        if moves:
            result["pan"] = moves
        if not pairs:
            return {**result, "ok": True, "note": "no two tracks mask each other in this range: nothing to do",
                    "took_s": round(time.monotonic() - t0, 1)}
        if dry_run:
            return {**result, "ok": True, "dry_run": "measured and planned; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        strip = ops.strip
        written: list[dict[str, Any]] = []
        for track in sorted({c["track"] for c in cuts}):
            written += self._write_cuts(strip, track, [c for c in cuts if c["track"] == track])
        for n, v in moves.items():
            ops.set_channel(n, pan=v)
        ops = self._reload_if_needed(written, result)
        applied = [c for c in written if "band" in c]
        after_rows: dict[str, Any] = {}
        if applied:
            after: dict[str, Any] = {}

            def measure2(n: str, file: str) -> dict[str, Any]:
                after[n] = profile(file)
                return {"file": file}

            after_rows = self.mc.solo_exports(ops, sorted({c["track"] for c in applied}), start, end, folder,
                                              stamp + "_after", measure2)
            self._drop_files(after_rows)
            checks = []
            for c in applied:
                ks = _band_index(c["from_hz"], c["to_hz"]) or [min(range(len(CENTERS)), key=lambda k: abs(CENTERS[k] - c["freq_hz"]))]
                b0 = [levels[c["track"]][k] for k in ks]
                b1 = [after[c["track"]]["bands_db"][k] for k in ks]
                got = [y - x for x, y in zip(b0, b1) if x is not None and y is not None]
                measured = float(sum(got) / len(got)) if got else None
                want = float(predicted_drop(c))
                checks.append({"track": c["track"], "band": c["band"], "range_hz": [c["from_hz"], c["to_hz"]],
                               "predicted_db": _r(want), "measured_db": _r(measured),
                               "ok": bool(measured is not None and measured <= min(-0.75, want * 0.5))})
            result["checks"] = checks
            still = masking({n: (after[n]["bands_db"] if n in after else lv) for n, lv in levels.items()})
            result["masking_after"] = [{"tracks": m["tracks"], "range_hz": [m["from_hz"], m["to_hz"]], "bands": m["bands"]}
                                       for m in still[:6]]
        skipped = [c for c in written if "skipped" in c]
        if skipped:
            result["skipped"] = [{"track": c["track"], "freq_hz": c["freq_hz"], "why": c["skipped"]} for c in skipped]
        if moves:
            listed = {t["name"]: t.get("pan") for t in ops.list_channels()["tracks"]}
            result["pan_now"] = {n: listed.get(n) for n in moves}
        result["verified"] = all(ch["ok"] for ch in result.get("checks", [])) and bool(applied or moves)
        result["ok"] = True
        result["took_s"] = round(time.monotonic() - t0, 1)
        return result

    def resonances(self, tracks: Any, start: Any = None, end: Any = None, min_excess_db: float = 5.0,
                   max_cut_db: float = 6.0, max_bands: int = 2, dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav

        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        if not 3 <= min_excess_db <= 15 or not 1 <= max_cut_db <= 12 or not 1 <= int(max_bands) <= 4:
            raise self.Error("min_excess_db is 3..15, max_cut_db 1..12, max_bands 1..4")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        names = self.mc._stem_tracks(ops, tracks)
        if not names:
            raise self.Error("give the tracks to look at (audio / instrument / group)")
        folder, stamp = self._folder()
        found: dict[str, list[dict[str, Any]]] = {}

        def measure(n: str, file: str) -> dict[str, Any]:
            x, rate, _ = read_wav(file)
            found[n] = find_resonances(x, rate, min_excess_db, max_n=int(max_bands))
            return {"file": file}

        rows = self.mc.solo_exports(ops, names, start, end, folder, stamp, measure)
        self._drop_files(rows)
        plan = {n: plan_resonance_cuts(rs, max_cut_db) for n, rs in found.items()}
        result: dict[str, Any] = {"tracks": {n: {"resonances": found[n], "cuts": plan[n]} for n in names}}
        if not any(plan.values()):
            return {**result, "ok": True, "note": "no narrow peak that stays through the loud parts: nothing to cut",
                    "took_s": round(time.monotonic() - t0, 1)}
        if dry_run:
            return {**result, "ok": True, "dry_run": "measured and planned; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        strip = ops.strip
        applied: dict[str, list[dict[str, Any]]] = {}
        for n, cuts in plan.items():
            if cuts:
                done = self._write_cuts(strip, n, cuts)
                result["tracks"][n]["cuts"] = done
                applied[n] = [c for c in done if "band" in c]
        targets = [n for n, cs in applied.items() if cs]
        ops = self._reload_if_needed([c for cs in applied.values() for c in cs], result)
        ok = True
        if targets:
            after: dict[str, list[float]] = {}

            def measure2(n: str, file: str) -> dict[str, Any]:
                x, rate, _ = read_wav(file)
                after[n] = excess_at(x, rate, [c["freq_hz"] for c in applied[n]])
                return {"file": file}

            rows = self.mc.solo_exports(ops, targets, start, end, folder, stamp + "_after", measure2)
            self._drop_files(rows)
            for n in targets:
                checks = []
                for c, e1 in zip(applied[n], after[n]):
                    good = bool(e1 is not None and e1 <= c["excess_db"] - 2.0)
                    ok &= good
                    checks.append({"freq_hz": c["freq_hz"], "excess_db": [c["excess_db"], e1], "ok": good})
                result["tracks"][n]["checks"] = checks
        result.update(ok=True, verified=ok and bool(targets), took_s=round(time.monotonic() - t0, 1))
        return result
