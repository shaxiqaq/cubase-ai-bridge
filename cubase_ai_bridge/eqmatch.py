"""
Reference EQ matching: the tonal difference between a section of the mix (or one track) and a reference WAV,
both loudness-matched in 1/3-octave bands, smoothed and scaled by `amount`, fitted with the channel EQ's four
bands (a low shelf, peaks, a high shelf), written to the channel EQ, then exported and measured again; a second
pass corrects the gains by what the EQ actually did (Cubase's curves differ a little from the model).
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.mixcheck import CENTERS, FLOOR_DB, REGIONS, _band_name, _r, profile

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

RATE = 48000.0
# Cubase's channel EQ measured against RBJ biquads (1/3-octave band levels of a mix exported with one band at a
# time): its shelves are gentler than the cookbook's (display Q 0.7 ~ RBJ Q 0.5), 'Parametric II' is narrower than
# its display Q (Q 1 ~ 1.55, Q 2 ~ 2.7, Q 4 ~ 4.85) and has no effect below Q 1, 'Parametric I' is wider (Q 1 ~ 0.8).
# kind: (Cubase type, display Q values tried, RBJ Q for a display Q, frequency factor)
TYPES: dict[str, tuple[str, tuple[float, ...], Any, float]] = {
    "low_shelf": ("Low Shelf II", (0.7,), lambda q: 0.5, 0.9),
    "high_shelf": ("High Shelf I", (0.7,), lambda q: 0.5, 1.0),
    "peak": ("Parametric II", (1.0, 1.4, 2.0, 2.8), lambda q: 1.55 * q ** 0.82, 1.0),
    "broad": ("Parametric I", (1.0,), lambda q: 0.8, 1.0),
}
LOW_SHELF_HZ = (63, 80, 100, 125, 160, 200, 250)
HIGH_SHELF_HZ = (2500, 3150, 4000, 5000, 6300, 8000)
PEAK_HZ = tuple(f for f in CENTERS if 40 <= f <= 10000)
MIN_GAIN_DB = 0.5
FIT_LO, FIT_HI = 40, 12500  # bands outside count half: little energy, content-dependent
BAND_POINTS = 9  # frequencies averaged per 1/3-octave band, as the measurement integrates the band


# ------------------------------------------------------------------ curves --

def response_db(kind: str, fc: float, gain_db: float, q: float, freqs: Any = CENTERS, rate: float = RATE) -> Any:
    """Magnitude (dB) of an RBJ biquad (peak / low_shelf / high_shelf) at the given frequencies."""
    import numpy as np

    a = 10 ** (gain_db / 40)
    w0 = 2 * math.pi * fc / rate
    cw, alpha = math.cos(w0), math.sin(w0) / (2 * q)
    if kind == "peak":
        b = (1 + alpha * a, -2 * cw, 1 - alpha * a)
        den = (1 + alpha / a, -2 * cw, 1 - alpha / a)
    else:
        s = 2 * math.sqrt(a) * alpha
        if kind == "low_shelf":
            b = (a * ((a + 1) - (a - 1) * cw + s), 2 * a * ((a - 1) - (a + 1) * cw), a * ((a + 1) - (a - 1) * cw - s))
            den = ((a + 1) + (a - 1) * cw + s, -2 * ((a - 1) + (a + 1) * cw), (a + 1) + (a - 1) * cw - s)
        elif kind == "high_shelf":
            b = (a * ((a + 1) + (a - 1) * cw + s), -2 * a * ((a - 1) + (a + 1) * cw), a * ((a + 1) + (a - 1) * cw - s))
            den = ((a + 1) - (a - 1) * cw + s, 2 * ((a - 1) - (a + 1) * cw), (a + 1) - (a - 1) * cw - s)
        else:
            raise ValueError(kind)
    z = np.exp(-1j * 2 * np.pi * np.asarray(freqs, dtype=float) / rate)
    h = (b[0] + b[1] * z + b[2] * z * z) / (den[0] + den[1] * z + den[2] * z * z)
    return 20 * np.log10(np.maximum(np.abs(h), 1e-12))


_GRID = None


def _grid() -> Any:
    global _GRID
    if _GRID is None:
        import numpy as np

        _GRID = np.array(CENTERS, dtype=float)[:, None] * 2 ** np.linspace(-1 / 6, 1 / 6, BAND_POINTS)[None, :]
    return _GRID


def band_db(kind: str, fc: float, gain_db: float, q: float) -> list[float]:
    """What a Cubase EQ band (kind as in TYPES, display Q) does to each 1/3-octave band level: the RBJ model of
    it, power-averaged over each band."""
    import numpy as np

    _, _, to_q, f_factor = TYPES[kind]
    model = "peak" if kind == "broad" else kind
    g = _grid()
    h = response_db(model, fc * f_factor, gain_db, to_q(q), g.ravel()).reshape(g.shape)
    return list(10 * np.log10(np.mean(10 ** (h / 10), axis=1)))


def total_db(bands: list[dict[str, Any]]) -> list[float]:
    tot = [0.0] * len(CENTERS)
    for b in bands:
        for i, v in enumerate(band_db(b["kind"], b["freq_hz"], b["gain_db"], b["q"])):
            tot[i] += float(v)
    return tot


# ------------------------------------------------------------------- target --

def weights() -> list[float]:
    return [1.0 if FIT_LO <= f <= FIT_HI else 0.5 for f in CENTERS]


def relative_bands(p: dict[str, Any]) -> list[float | None]:
    if p.get("lufs") is None:
        return [None] * len(CENTERS)
    return [None if b is None or b - p["lufs"] < FLOOR_DB else b - p["lufs"] for b in p["bands_db"]]


def differences(mix: dict[str, Any], ref: dict[str, Any]) -> list[float | None]:
    """Mix minus reference per band, both relative to their own loudness."""
    return [None if x is None or y is None else x - y for x, y in zip(relative_bands(mix), relative_bands(ref))]


def smooth(diffs: list[float | None]) -> list[float | None]:
    """1-2-1 smoothing over neighbouring bands: an EQ match follows the broad shape, not single-band peaks."""
    out: list[float | None] = []
    for i, d in enumerate(diffs):
        if d is None:
            out.append(None)
            continue
        acc = wsum = 0.0
        for j, w in ((i - 1, 1.0), (i, 2.0), (i + 1, 1.0)):
            if 0 <= j < len(diffs) and diffs[j] is not None:
                acc += w * diffs[j]
                wsum += w
        out.append(acc / wsum)
    return out


def target_curve(diffs: list[float | None], amount: float, max_gain_db: float) -> tuple[list[float], list[float]]:
    """The correction (dB per band) and its weights: minus the smoothed difference times `amount`, centred
    (an overall offset is a level change, not a tonal one) and clipped; missing bands weigh 0."""
    sm = smooth(diffs)
    w = [0.0 if d is None else wt for d, wt in zip(sm, weights())]
    vals = [0.0 if d is None else d for d in sm]
    total = sum(w)
    centre = sum(v * x for v, x in zip(vals, w)) / total if total else 0.0
    return [max(-max_gain_db, min(max_gain_db, -amount * (v - centre))) for v in vals], w


def centred(vals: list[float | None], w: list[float]) -> list[float]:
    """Missing values as 0, minus the weighted mean of the present ones (a level offset is not tonal)."""
    present = [(v, x) for v, x in zip(vals, w) if v is not None]
    total = sum(x for _, x in present)
    mean = sum(v * x for v, x in present) / total if total else 0.0
    return [0.0 if v is None else v - mean for v in vals]


def error_db(residual: list[float], w: list[float]) -> float:
    total = sum(w)
    return math.sqrt(sum(x * r * r for r, x in zip(residual, w)) / total) if total else 0.0


def tonal_error(diffs: list[float | None]) -> float | None:
    """Weighted RMS of the centred differences (dB): 0 = the same tonal balance as the reference."""
    w = [0.0 if d is None else x for d, x in zip(diffs, weights())]
    if not sum(w):
        return None
    vals = [0.0 if d is None else d for d in diffs]
    centre = sum(v * x for v, x in zip(vals, w)) / sum(w)
    return error_db([v - centre for v in vals], w)


# -------------------------------------------------------------------- fit --

def _candidates(low_used: bool, high_used: bool) -> list[tuple[str, float, float]]:
    out = [(kind, float(f), q) for kind in ("peak", "broad") for f in PEAK_HZ for q in TYPES[kind][1]]
    if not low_used:
        out += [("low_shelf", float(f), q) for f in LOW_SHELF_HZ for q in TYPES["low_shelf"][1]]
    if not high_used:
        out += [("high_shelf", float(f), q) for f in HIGH_SHELF_HZ for q in TYPES["high_shelf"][1]]
    return out


def _refine(bands: list[dict[str, Any]], target: list[float], w: list[float], max_gain_db: float, rounds: int = 4) -> None:
    """Joint least-squares on the gains (frequencies and Q fixed): Gauss-Newton with numeric slopes."""
    import numpy as np

    W = np.array(w)
    for _ in range(rounds):
        cur = np.array(total_db(bands))
        res = np.array(target) - cur
        J = []
        for b in bands:
            up = np.array(band_db(b["kind"], b["freq_hz"], b["gain_db"] + 0.1, b["q"]))
            dn = np.array(band_db(b["kind"], b["freq_hz"], b["gain_db"] - 0.1, b["q"]))
            J.append((up - dn) / 0.2)
        J = np.array(J).T  # bands x filters
        A = J * W[:, None] ** 0.5
        y = res * W ** 0.5
        step, *_ = np.linalg.lstsq(A, y, rcond=None)
        for b, s in zip(bands, step):
            b["gain_db"] = float(max(-max_gain_db, min(max_gain_db, b["gain_db"] + s)))


def fit(target: list[float], w: list[float], n_bands: int = 4, max_gain_db: float = 6.0) -> list[dict[str, Any]]:
    """Greedy choice of up to n_bands filters (at most one low and one high shelf), each the candidate that
    lowers the weighted error most, then the gains refined together; filters under MIN_GAIN_DB are dropped."""
    bands: list[dict[str, Any]] = []
    for _ in range(n_bands):
        residual = [t - c for t, c in zip(target, total_db(bands))]
        base = error_db(residual, w)
        best = None
        low_used = any(b["kind"] == "low_shelf" for b in bands)
        high_used = any(b["kind"] == "high_shelf" for b in bands)
        for kind, fc, q in _candidates(low_used, high_used):
            unit = band_db(kind, fc, 1.0, q)
            den = sum(x * u * u for u, x in zip(unit, w))
            if den <= 1e-9:
                continue
            g = max(-max_gain_db, min(max_gain_db, sum(x * r * u for r, u, x in zip(residual, unit, w)) / den))
            if abs(g) < MIN_GAIN_DB:
                continue
            resp = band_db(kind, fc, g, q)
            err = error_db([r - v for r, v in zip(residual, resp)], w)
            if best is None or err < best[0]:
                best = (err, {"kind": kind, "freq_hz": fc, "gain_db": g, "q": q})
        if best is None or best[0] > base * 0.95:
            break
        bands.append(best[1])
        _refine(bands, target, w, max_gain_db)
    bands = [b for b in bands if abs(b["gain_db"]) >= MIN_GAIN_DB]
    for b in bands:
        b["gain_db"] = round(b["gain_db"], 1)
    return bands


def assign_slots(bands: list[dict[str, Any]], n_slots: int = 4) -> list[dict[str, Any]]:
    """Low shelf on band 1, high shelf on the last band, peaks in rising frequency on the bands left."""
    out = []
    free = list(range(1, n_slots + 1))
    for b in bands:
        if b["kind"] == "low_shelf":
            out.append({**b, "band": 1})
            free.remove(1)
        elif b["kind"] == "high_shelf":
            out.append({**b, "band": n_slots})
            free.remove(n_slots)
    for b, slot in zip(sorted((b for b in bands if b["kind"] in ("peak", "broad")), key=lambda b: b["freq_hz"]), free):
        out.append({**b, "band": slot})
    return sorted(out, key=lambda b: b["band"])


def type_name(kind: str) -> str:
    return TYPES[kind][0]


def by_region(diffs: list[float | None]) -> dict[str, float | None]:
    out = {}
    for name, lo, hi in REGIONS:
        vals = [d for d, fc in zip(diffs, CENTERS) if d is not None and lo <= fc < hi]
        out[name] = _r(sum(vals) / len(vals)) if vals else None
    return out


# -------------------------------------------------------------------- tool --

def _num(text: Any) -> float:
    s = re.sub(r"[^\d.\-]", "", str(text or ""))
    return float(s) if s not in ("", "-", ".") else 0.0


class EqMatchOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.Error = mc.Error

    def _export(self, ops: Any, channel: str, solo: bool, start: Any, end: Any, name: str, folder: Path) -> dict[str, Any]:
        if not solo:
            exp = self.mc.media.export_mixdown(name=name, start=start, end=end, folder=str(folder), overwrite=True)
        else:
            ops.set_channel(channel, solo=True)
            try:
                exp = self.mc.media.export_mixdown(name=name, start=start, end=end, folder=str(folder), overwrite=True)
            finally:
                ops.set_channel(channel, solo=False)
        if not exp.get("ok"):
            raise self.Error("the export failed", exp)
        p = profile(exp["file"])
        if p["lufs"] is None:
            raise self.Error("the exported section is silent")
        return p

    def run(self, reference: str, channel: Any = "master", start: Any = None, end: Any = None, amount: float = 0.7,
            max_gain_db: float = 6.0, bands: int = 4, replace: bool = False, dry_run: bool = False,
            passes: int = 2) -> dict[str, Any]:
        ref_path = Path(str(reference)).expanduser()
        if not ref_path.is_file():
            raise self.Error(f"no such reference file: {ref_path}")
        if not 0 < amount <= 1 or not 1 <= max_gain_db <= 12 or not 1 <= int(bands) <= 4:
            raise self.Error("amount is 0..1, max_gain_db 1..12, bands 1..4")
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        pm = self.mc.pm
        pm.guard_single_project()
        ops = pm._ops()
        strip = ops.strip
        t0 = time.monotonic()
        state = strip.read(channel)
        eq = state.get("eq")
        if not eq:
            raise self.Error("this channel has no channel EQ")
        name = state["channel"]["name"]
        is_out = state.get("type") == "output"
        in_use = [b for b in eq["bands"] if b.get("on") and abs(_num(b.get("gain"))) >= 0.05]
        if in_use and not replace:
            raise self.Error(f"{name}'s EQ already has {len(in_use)} band(s) in use; replace=true sets all four "
                             "(the current settings are in the result to put back)", {"eq": eq["bands"]})
        try:
            ref = profile(ref_path)
        except (OSError, ValueError, RuntimeError) as e:
            raise self.Error(f"cannot analyse the reference: {e}") from None
        if ref["lufs"] is None:
            raise self.Error("the reference is silent")
        folder = Path(pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        solos = {t["name"]: bool(t.get("solo")) for t in ops.list_channels()["tracks"] if t["name"]}
        result: dict[str, Any] = {"channel": name, "reference": str(ref_path), "amount": amount,
                                  "eq_before": eq["bands"]}
        try:
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=False)
            if replace and in_use:
                for b in in_use:
                    strip.set_eq(name, b["band"], on=False)
            mix = self._export(ops, name, not is_out, start, end, f"eqmatch_{stamp}_0", folder)
            diffs = differences(mix, ref)
            target, w = target_curve(diffs, amount, max_gain_db)
            plan = assign_slots(fit(target, w, int(bands), max_gain_db))
            predicted = [d + c if d is not None else None for d, c in zip(diffs, total_db(plan))]
            result["before"] = {"tonal_error_db": _r(tonal_error(diffs)), "by_region_db": by_region(diffs)}
            result["bands"] = [{"band": b["band"], "type": type_name(b["kind"]), "freq_hz": b["freq_hz"],
                                "gain_db": b["gain_db"], "q": b["q"]} for b in plan]
            result["predicted_tonal_error_db"] = _r(tonal_error(predicted))
            if dry_run:
                if replace and in_use:
                    for b in in_use:
                        strip.set_eq(name, b["band"], on=True)
                return {**result, "ok": True, "dry_run": "measured and fitted; the EQ was not changed"}
            if not plan:
                return {**result, "ok": True, "note": "the tonal balance is already close: no band worth setting"}
            history = []
            for k in range(max(1, int(passes))):
                if self._write(strip, name, plan, len(eq["bands"])):
                    # the strip section had to be switched on: heard only after the project loads again
                    result["reloaded"] = pm.reload("the channel's strip section was switched on")
                    ops = pm._ops()
                    strip = ops.strip
                after = self._export(ops, name, not is_out, start, end, f"eqmatch_{stamp}_{k + 1}", folder)
                new = differences(after, ref)
                history.append({"pass": k + 1, "tonal_error_db": _r(tonal_error(new)),
                                "bands": [[b["band"], b["gain_db"]] for b in plan]})
                if k + 1 >= passes:
                    break
                # what the EQ did, measured, against what was asked: the gains are corrected by the part missed
                missed = centred([None if a is None or d is None else t - (a - d) for a, d, t in zip(new, diffs, target)], w)
                if error_db(missed, w) < 0.3:
                    break
                refit = [dict(b) for b in plan]
                _refine(refit, [c + m for c, m in zip(total_db(plan), missed)], w, max_gain_db)
                for b in refit:
                    b["gain_db"] = round(b["gain_db"], 1)
                if all(abs(a["gain_db"] - b["gain_db"]) < 0.15 for a, b in zip(plan, refit)):
                    break
                plan = refit
            result["passes"] = history
            result["bands"] = [{"band": b["band"], "type": type_name(b["kind"]), "freq_hz": b["freq_hz"],
                                "gain_db": b["gain_db"], "q": b["q"]} for b in plan]
            result["after"] = {"tonal_error_db": history[-1]["tonal_error_db"], "by_region_db": by_region(new)}
            read = strip.read(name)["eq"]
            result["eq_after"] = read["bands"]
            before_err = result["before"]["tonal_error_db"] or 0.0
            result["verified"] = history[-1]["tonal_error_db"] is not None and history[-1]["tonal_error_db"] < before_err
            result["ok"] = True
            if is_out:
                result["note"] = "the EQ changes the master's level: run cubase_master_loudness again if it was set"
        finally:
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=True)
        result["took_s"] = round(time.monotonic() - t0, 1)
        return result

    @staticmethod
    def _write(strip: Any, name: str, plan: list[dict[str, Any]], n_bands: int) -> bool:
        """Write the bands; True when the channel's strip section had to be switched on (a reload is needed)."""
        used = {b["band"] for b in plan}
        activated = False
        for b in plan:
            r = strip.set_eq(name, b["band"], on=True, type=type_name(b["kind"]), gain_db=b["gain_db"],
                             freq_hz=b["freq_hz"], q=b["q"])
            activated |= bool(r.get("reload_needed"))
        for k in range(1, n_bands + 1):
            if k not in used:
                strip.set_eq(name, k, on=False)
        return activated
