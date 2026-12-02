"""
Mix check: export a section, measure it, compare it with a reference track and with the previous check, and find
frequency ranges where solo-exported tracks mask each other (Windows for the Cubase part; the analysis is numpy/scipy).

- Profile of a WAV: everything cubase_analyze_audio measures, plus 1/3-octave band levels (25 Hz .. 16 kHz, Welch
  PSD of the mid signal), the short-term loudness distribution (10th / 50th / 95th percentile), PLR (true peak minus
  integrated loudness) and side-to-mid level per region.
- Tonal balance against a reference: each band relative to the file's own integrated loudness, so the two are
  loudness matched; differences are summarised per region and the largest 1/3-octave deviations are listed.
- Masking: per stem, a band 'carries' the track when it is within 9 dB of the track's strongest band; two stems mask
  each other in a band both carry at levels within 6 dB of each other. Neighbouring bands are merged into ranges.
- Each check is kept as <project>/.ai_mixchecks/<time>_<label>.json; the next check reports the change.
"""

from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge import analysis as A

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

CENTERS = (25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600, 2000,
           2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500, 16000)
REGIONS = A.BANDS  # sub, bass, low_mid, mid, high_mid, presence, air
FLOOR_DB = -80.0   # bands below this (relative to the loudness) are left out of comparisons
CARRY_DB = 9.0
MASK_DB = 6.0
NOTICE_DB = 2.0


def _r(v: float | None, nd: int = 1) -> float | None:
    return None if v is None else round(float(v), nd)


def band_levels(x: Any, rate: int) -> list[float | None]:
    """Level (dB, full scale) of each 1/3-octave band of the mid signal."""
    np, signal, _ = A._libs()
    mono = x.mean(axis=1)
    if mono.size < 4096:
        return [None] * len(CENTERS)
    freqs, psd = signal.welch(mono, fs=rate, nperseg=min(16384, mono.size))
    df = float(freqs[1] - freqs[0])
    out: list[float | None] = []
    for fc in CENTERS:
        lo, hi = fc / 2 ** (1 / 6), fc * 2 ** (1 / 6)
        if lo >= rate / 2:
            out.append(None)
            continue
        power = float(psd[(freqs >= lo) & (freqs < hi)].sum()) * df
        out.append(10 * math.log10(power) if power > 0 else None)
    return out


def _region_side_to_mid(x: Any, rate: int) -> dict[str, float | None]:
    np, signal, _ = A._libs()
    if x.shape[1] != 2 or x.shape[0] < 4096:
        return {}
    mid, side = (x[:, 0] + x[:, 1]) / 2, (x[:, 0] - x[:, 1]) / 2
    n = min(16384, mid.size)
    f, pm = signal.welch(mid, fs=rate, nperseg=n)
    _, ps = signal.welch(side, fs=rate, nperseg=n)
    out = {}
    for name, lo, hi in REGIONS:
        sel = (f >= lo) & (f < min(hi, rate / 2))
        m, s = float(pm[sel].sum()), float(ps[sel].sum())
        out[name] = _r(10 * math.log10(s / m)) if m > 0 and s > 0 else None
    return out


def _short_term(x: Any, rate: int) -> dict[str, float | None]:
    np, signal, _ = A._libs()
    y = x
    for b, a in A.k_weighting(rate):
        y = signal.lfilter(b, a, y, axis=0)
    short = A._block_powers(y, rate, 3.0, 0.5) @ np.array(A.channel_weights(x.shape[1]))
    loud = A._to_lufs(short) if short.size else short
    loud = loud[loud > A.ABS_GATE] if short.size else loud
    if not getattr(loud, "size", 0):
        return {"p10": None, "p50": None, "p95": None}
    return {f"p{q}": _r(float(np.percentile(loud, q))) for q in (10, 50, 95)}


def profile(path: str | Path) -> dict[str, Any]:
    """cubase_analyze_audio's measurements plus band levels, short-term distribution, PLR, width per region."""
    base = A.analyze(path)
    x, rate, _ = A.read_wav(path)
    lufs = base["loudness"]["integrated_lufs"]
    tp = base["peak"]["true_peak_dbtp"]
    bands = band_levels(x, rate)
    return {
        "file": base["file"], "duration_s": base["format"]["duration_s"],
        "lufs": lufs, "true_peak_dbtp": tp, "lra_lu": base["loudness"]["loudness_range_lu"],
        "plr_db": _r(tp - lufs) if lufs is not None and tp is not None else None,
        "crest_db": base["level"]["crest_factor_db"], "short_term_lufs": _short_term(x, rate),
        "correlation": (base.get("stereo") or {}).get("correlation"),
        "side_to_mid_db": (base.get("stereo") or {}).get("side_to_mid_db"),
        "side_to_mid_by_region": _region_side_to_mid(x, rate),
        "regions_pct": {b["band"]: b["share_pct"] for b in base["spectrum"]["bands"]},
        "centroid_hz": base["spectrum"]["centroid_hz"],
        "bands_db": [_r(b) for b in bands],
    }


def _relative(p: dict[str, Any]) -> list[float | None]:
    lufs = p["lufs"]
    if lufs is None:
        return [None] * len(CENTERS)
    return [None if b is None or b - lufs < FLOOR_DB else b - lufs for b in p["bands_db"]]


def _band_name(i: int) -> str:
    fc = CENTERS[i]
    return f"{fc / 1000:g} kHz" if fc >= 1000 else f"{fc:g} Hz"


def tonal_difference(mix: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    """Loudness-matched band differences (mix minus reference, dB): per region and the largest single bands."""
    a, b = _relative(mix), _relative(ref)
    diffs = [None if x is None or y is None else x - y for x, y in zip(a, b)]
    regions = {}
    for name, lo, hi in REGIONS:
        vals = [d for d, fc in zip(diffs, CENTERS) if d is not None and lo <= fc < hi]
        regions[name] = _r(sum(vals) / len(vals)) if vals else None
    largest = sorted((i for i, d in enumerate(diffs) if d is not None), key=lambda i: -abs(diffs[i]))[:5]
    return {"by_region_db": regions,
            "largest_bands_db": [{"band": _band_name(i), "difference_db": _r(diffs[i])} for i in largest],
            "by_band_db": {_band_name(i): _r(d) for i, d in enumerate(diffs) if d is not None}}


def compare(mix: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    """Mix against a reference: loudness, peak, dynamics, width and tonal balance, with the clearest differences."""
    def delta(key: str) -> float | None:
        x, y = mix.get(key), ref.get(key)
        return _r(x - y) if x is not None and y is not None else None

    tonal = tonal_difference(mix, ref)
    out: dict[str, Any] = {
        "reference": ref["file"],
        "loudness_lufs": {"mix": mix["lufs"], "reference": ref["lufs"], "difference": delta("lufs")},
        "true_peak_dbtp": {"mix": mix["true_peak_dbtp"], "reference": ref["true_peak_dbtp"]},
        "plr_db": {"mix": mix["plr_db"], "reference": ref["plr_db"], "difference": delta("plr_db")},
        "lra_lu": {"mix": mix["lra_lu"], "reference": ref["lra_lu"], "difference": delta("lra_lu")},
        "side_to_mid_db": {"mix": mix["side_to_mid_db"], "reference": ref["side_to_mid_db"],
                           "difference": delta("side_to_mid_db")},
        "tonal_balance": tonal,
    }
    # A boost in one region lowers all others once loudness is matched: the outliers stand out against the median.
    vals = sorted(d for d in tonal["by_region_db"].values() if d is not None)
    median = (vals[len(vals) // 2] + vals[(len(vals) - 1) // 2]) / 2 if vals else 0.0
    tonal["by_region_vs_rest_db"] = {k: (_r(d - median) if d is not None else None) for k, d in tonal["by_region_db"].items()}
    findings = []
    for name, d in tonal["by_region_vs_rest_db"].items():
        if d is not None and abs(d) >= NOTICE_DB:
            findings.append((abs(d), f"{name.replace('_', '-')} {d:+.1f} dB vs the reference, against the rest of the spectrum"))
    for key, label, unit in (("plr_db", "peak-to-loudness ratio", "dB"), ("lra_lu", "loudness range", "LU"),
                             ("side_to_mid_db", "side vs mid (width)", "dB")):
        d = out[key]["difference"]
        if d is not None and abs(d) >= NOTICE_DB:
            findings.append((abs(d), f"{label} {d:+.1f} {unit} vs the reference"))
    if out["loudness_lufs"]["difference"] is not None and abs(out["loudness_lufs"]["difference"]) >= 1:
        findings.append((abs(out["loudness_lufs"]["difference"]) / 2,
                         f"{out['loudness_lufs']['difference']:+.1f} LU louder than the reference" if
                         out["loudness_lufs"]["difference"] > 0 else
                         f"{-out['loudness_lufs']['difference']:.1f} LU quieter than the reference"))
    out["main_differences"] = [text for _, text in sorted(findings, key=lambda f: -f[0])[:5]]
    return out


def change(prev: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """What moved since the previous check (same measures, now minus then)."""
    out: dict[str, Any] = {"previous": prev.get("label") or prev.get("time")}
    for key in ("lufs", "true_peak_dbtp", "plr_db", "lra_lu", "side_to_mid_db", "centroid_hz"):
        a, b = prev["mix"].get(key), now.get(key)
        if a is not None and b is not None:
            out[key] = _r(b - a)
    tonal = tonal_difference(now, prev["mix"])["by_region_db"]
    out["tonal_by_region_db"] = tonal
    return out


def masking(stems: dict[str, list[float | None]]) -> list[dict[str, Any]]:
    """Pairs of stems that carry the same bands at similar levels, merged into frequency ranges."""
    names = list(stems)
    carries: dict[str, list[bool]] = {}
    for n in names:
        vals = [v for v in stems[n] if v is not None]
        top = max(vals) if vals else None
        carries[n] = [v is not None and top is not None and v >= top - CARRY_DB and v > -90 for v in stems[n]]
    found = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            hits = [k for k in range(len(CENTERS)) if carries[a][k] and carries[b][k]
                    and abs(stems[a][k] - stems[b][k]) <= MASK_DB]
            run: list[int] = []
            for k in hits + [None]:
                if k is not None and (not run or k == run[-1] + 1):
                    run.append(k)
                    continue
                if run:
                    lo, hi = CENTERS[run[0]] / 2 ** (1 / 6), CENTERS[run[-1]] * 2 ** (1 / 6)
                    level = max(max(stems[a][j], stems[b][j]) for j in run)
                    found.append({"tracks": [a, b], "from_hz": round(lo), "to_hz": round(hi), "bands": len(run),
                                  "level_db": _r(level),
                                  "levels_db": {a: _r(max(stems[a][j] for j in run)), b: _r(max(stems[b][j] for j in run))}})
                run = [k] if k is not None else []
    return sorted(found, key=lambda m: (-m["bands"], -(m["level_db"] or -999)))


def _summary(p: dict[str, Any]) -> dict[str, Any]:
    return {k: p[k] for k in ("duration_s", "lufs", "true_peak_dbtp", "plr_db", "lra_lu", "crest_db", "short_term_lufs",
                              "correlation", "side_to_mid_db", "side_to_mid_by_region", "regions_pct", "centroid_hz")}


# ------------------------------------------------------------ Cubase side --

STEM_TYPES = ("audio", "instrument", "sampler", "group")
READ_TAG = 4014  # a channel's automation read switch
ACTIVE_BLOCK_S, ACTIVE_RANGE_DB = 0.4, 20.0


def active_rms_db(x: Any, rate: int, block_s: float = ACTIVE_BLOCK_S, range_db: float = ACTIVE_RANGE_DB) -> float | None:
    """RMS (dBFS) of the passages where the track plays: 400 ms blocks of the louder channel, keeping those
    within `range_db` of the loudest block - rests and silent bars do not pull the level down."""
    import numpy as np

    power = A._block_powers(x, rate, block_s, block_s)
    if power.size == 0:
        power = np.mean(x * x, axis=0, keepdims=True) if x.size else power
    if power.size == 0:
        return None
    loud = power.max(axis=1)
    top = float(loud.max())
    if top <= 0:
        return None
    kept = loud[loud >= top * 10 ** (-range_db / 10)]
    return 10 * math.log10(float(kept.mean()))
LIMIT_MARGIN_DB = 0.3


class MixCheckOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.media import MediaOps
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.Error = ProjectError
        self.media = MediaOps(pm)

    def _folder(self) -> Path:
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks"
        (folder / "audio").mkdir(parents=True, exist_ok=True)
        return folder

    @staticmethod
    def _checks(folder: Path) -> list[Path]:
        return sorted(folder.glob("*.json"))

    def _stem_tracks(self, ops: Any, wanted: Any) -> list[str]:
        listed = ops.list_channels()["tracks"]
        usable = [t["name"] for t in listed if t.get("type") in STEM_TYPES and t["name"]]
        if wanted in (True, "all"):
            return usable
        names = [wanted] if isinstance(wanted, str) else list(wanted)
        out = []
        for n in names:
            ref = ops.resolve(n)
            out.append(ref.name)
        return out

    def check(self, start: Any, end: Any, reference: str | None = None, label: str | None = None,
              snapshot: str | None = None, stems: Any = None, keep_stems: bool = False) -> dict[str, Any]:
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        ref_path = Path(reference).expanduser() if reference else None
        if ref_path is not None and not ref_path.is_file():
            raise self.Error(f"no such reference file: {ref_path}")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        folder = self._folder()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        tag = re.sub(r"[^\w\-]+", "_", label).strip("_") if label else ""
        result: dict[str, Any] = {"label": label, "time": stamp}
        if snapshot:
            from cubase_ai_bridge.snapshot import SnapshotOps

            result["snapshot"] = SnapshotOps(self.pm).save(snapshot)["file"]
        exp = self.media.export_mixdown(name=f"mixcheck_{stamp}{'_' + tag if tag else ''}", start=start, end=end,
                                        folder=str(folder / "audio"))
        if not exp.get("ok"):
            raise self.Error("the mixdown export failed", exp)
        result["range"] = exp["range"]
        result["file"] = exp["file"]
        try:
            mix = profile(exp["file"])
        except (OSError, ValueError, RuntimeError) as e:
            raise self.Error(f"cannot analyse the export: {e}") from None
        if mix["lufs"] is None:
            result["note"] = "the exported section is silent"
        result["mix"] = _summary(mix)
        if ref_path is not None:
            try:
                result["vs_reference"] = compare(mix, profile(ref_path))
            except (OSError, ValueError, RuntimeError) as e:
                raise self.Error(f"cannot analyse the reference: {e}") from None
        earlier = self._checks(folder)
        if earlier:
            try:
                prev = json.loads(earlier[-1].read_text(encoding="utf-8"))
                result["vs_previous"] = change(prev, mix)
            except (OSError, ValueError, KeyError):
                pass
        if stems:
            result["stems"] = self._stems(ops, stems, start, end, folder, stamp, keep_stems)
        saved = {"label": label, "time": stamp, "range": result["range"], "file": result["file"],
                 "mix": {**_summary(mix), "bands_db": mix["bands_db"], "file": mix["file"]}}
        if "stems" in result:
            saved["stems"] = result["stems"]
        name = f"{stamp}{'_' + tag if tag else ''}.json"
        (folder / name).write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")
        result["saved"] = str(folder / name)
        result["took_s"] = round(time.monotonic() - t0, 1)
        return result

    def export_stems(self, tracks: Any = "all", start: Any = None, end: Any = None, folder: str | None = None,
                     analyze: bool = True, mix: bool = False) -> dict[str, Any]:
        """Each track soloed and exported over the same range into one folder (<project>/Stems/<time> unless
        folder): files named after the tracks; the solo states are put back."""
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        names = self._stem_tracks(ops, tracks)
        if not names:
            raise self.Error("no audio / instrument / group tracks to export")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_dir = Path(folder).expanduser() if folder else Path(self.pm.project_folder()) / "Stems" / stamp
        out_dir.mkdir(parents=True, exist_ok=True)
        before = {t["name"]: bool(t.get("solo")) for t in ops.list_channels()["tracks"] if t["name"]}
        rows: list[dict[str, Any]] = []
        used: set[str] = set()
        rng = None
        try:
            for n, on in before.items():
                if on:
                    ops.set_channel(n, solo=False)
            if mix:
                exp = self.media.export_mixdown(name="mix", start=start, end=end, folder=str(out_dir), overwrite=True)
                rows.append(self._stem_row("(mix)", exp, analyze))
                rng = exp.get("range")
            for n in names:
                safe = re.sub(r'[<>:"/\\|?*\s]+', "_", n).strip("_") or "track"
                while safe.casefold() in used:
                    safe += "_"
                used.add(safe.casefold())
                ops.set_channel(n, solo=True)
                try:
                    exp = self.media.export_mixdown(name=safe, start=start, end=end, folder=str(out_dir), overwrite=True)
                finally:
                    ops.set_channel(n, solo=False)
                rows.append(self._stem_row(n, exp, analyze))
                rng = rng or exp.get("range")
        finally:
            for n, on in before.items():
                if on:
                    ops.set_channel(n, solo=True)
        return {"ok": all(r.get("file") for r in rows), "folder": str(out_dir), "range": rng, "stems": rows,
                "note": "each track soloed: its sends to FX channels play along (Cubase's solo), so stems are wet",
                "took_s": round(time.monotonic() - t0, 1)}

    def master(self, target_lufs: float = -14.0, ceiling_dbtp: float = -1.0, start: Any = None, end: Any = None,
               limiter: str = "Brickwall Limiter", max_passes: int = 5, tolerance: float = 0.5) -> dict[str, Any]:
        """Bring the mix to target_lufs with true peaks under ceiling_dbtp: a limiter on the main output (loaded
        into a free slot if none is there; threshold = the ceiling, intersample detection on), the output's input
        gain moved by the measured difference, export - measure - again until both hold."""
        if not -40 <= target_lufs <= -3 or not -12 <= ceiling_dbtp <= 0:
            raise self.Error("target_lufs is -40..-3 and ceiling_dbtp -12..0")
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        steps: list[str] = []
        listed = ops.list_inserts("master")
        lim = next((i for i in listed.get("inserts", []) if "limit" in (i.get("plugin") or "").casefold()), None)
        if lim is None:
            loaded = ops.load_plugin("master", limiter, None, "Steinberg" if limiter in ("Brickwall Limiter", "Limiter") else None)
            if not loaded.get("ok"):
                raise self.Error(f"could not load {limiter!r} on the main output", loaded)
            lim_slot = loaded["slot"]
            steps.append(f"loaded {loaded.get('plugin', limiter)} into output insert {lim_slot}")
        else:
            lim_slot = lim["slot"]
            steps.append(f"using {lim.get('plugin')} in output insert {lim_slot}")
        params = {p["name"].casefold(): p for p in ops.plugin_params("master", lim_slot, None, 200)["parameters"]}
        limit_at = ceiling_dbtp - LIMIT_MARGIN_DB  # the limiter's own peak detection and the BS.1770 true peak differ a little
        for name in ("threshold", "output", "ceiling"):
            if name in params:
                ops.set_plugin_param("master", lim_slot, params[name]["name"], None, f"{limit_at:.1f}")
                steps.append(f"{params[name]['name']} {limit_at:.1f} dB")
                break
        for name, p in params.items():
            if "intersample" in name or "true peak" in name or name == "dic":
                ops.set_plugin_param("master", lim_slot, p["name"], 1.0, None)
                steps.append(f"{p['name']} on")
        strip = ops.strip
        gain = float(re.sub(r"[^\d.\-]", "", strip.read("master")["pre_filter"]["pre_gain"]) or 0)
        passes = []
        stamp = time.strftime("%Y%m%d-%H%M%S")
        exp = None
        for k in range(max(1, int(max_passes))):
            exp = self.media.export_mixdown(name=f"master_{stamp}", start=start, end=end, overwrite=True)
            if not exp.get("ok"):
                raise self.Error("the mixdown export failed", exp)
            a = A.analyze(exp["file"])
            lufs, tp = a["loudness"]["integrated_lufs"], a["peak"]["true_peak_dbtp"]
            passes.append({"pass": k + 1, "input_gain_db": round(gain, 1), "lufs": lufs, "true_peak_dbtp": tp})
            if lufs is None:
                raise self.Error("the export is silent", passes)
            if abs(lufs - target_lufs) <= tolerance and tp <= ceiling_dbtp + 0.05:
                break
            slope = 1.0  # loudness gained per dB of input gain: 1 until the limiter works, then measured
            if len(passes) >= 2:
                dg = passes[-1]["input_gain_db"] - passes[-2]["input_gain_db"]
                if abs(dg) > 0.05:
                    slope = max(0.15, min(1.0, (passes[-1]["lufs"] - passes[-2]["lufs"]) / dg))
            gain = max(-50.0, min(24.0, gain + (target_lufs - lufs) / slope))
            strip.set_filter("master", pre_gain_db=round(gain, 1))
        final = passes[-1]
        ok = abs(final["lufs"] - target_lufs) <= tolerance and final["true_peak_dbtp"] <= ceiling_dbtp + 0.05
        gained = final["lufs"] - passes[0]["lufs"]
        pushed = final["input_gain_db"] - passes[0]["input_gain_db"]
        result: dict[str, Any] = {"ok": ok, "target": {"lufs": target_lufs, "ceiling_dbtp": ceiling_dbtp},
                                  "passes": passes, "steps": steps, "file": exp["file"] if exp else None,
                                  "limiting_db": round(pushed - gained, 1), "took_s": round(time.monotonic() - t0, 1)}
        if pushed - gained > 6:
            result["warning"] = (f"about {pushed - gained:.0f} dB of limiting: the mix is being squashed - consider "
                                 "a lower target or taming the loudest elements")
        if not ok:
            result["note"] = "not reached within max_passes (the limiter takes back part of each gain step)"
        return result

    def gain_stage(self, tracks: Any = "all", measure: str = "rms", target: float = -18.0, start: Any = None,
                   end: Any = None, keep_balance: bool = True, dry_run: bool = False) -> dict[str, Any]:
        """Set each track's input gain so the signal entering its inserts sits at `target` (rms dBFS over the
        passages where it plays, peak dBFS or lufs): measured from solo exports with the fader at 0 dB, the inserts
        bypassed, the sends and automation read off (all put back afterwards); keep_balance moves the fader the
        other way so the mix stays where it was."""
        if measure not in ("rms", "peak", "lufs"):
            raise self.Error("measure is rms, peak or lufs")
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("gain staging needs Cubase 15.0.20+ (direct access)")
        t0 = time.monotonic()
        names = self._stem_tracks(ops, tracks)
        d, strip = ops.direct, ops.strip
        rows = {t["name"]: t for t in ops.list_channels()["tracks"]}
        saved: dict[str, dict[str, Any]] = {}
        for n in names:
            _, cid, slots = d._channel(n)
            sends = strip.read(n).get("sends", [])
            pg = re.sub(r"[^\d.\-]", "", strip.read(n)["pre_filter"]["pre_gain"]) or "0"
            saved[n] = {"fader": rows[n].get("volume_db"), "pre_gain": float(pg), "cid": cid,
                        "read": float(d.call("getParameterProcessValue", cid, READ_TAG)) >= 0.5,
                        "bypass": {s["slot"]: float(d.call("getParameterProcessValue", s["id"], 4102)) >= 0.5
                                   for s in slots if s["plugin"]},
                        "sends_on": [s["send"] for s in sends if s.get("on")]}
        measured: dict[str, float | None] = {}
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_dir = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        out_dir.mkdir(parents=True, exist_ok=True)
        solos = {t["name"]: bool(t.get("solo")) for t in rows.values() if t["name"]}
        try:
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=False)
            for n in names:
                st = saved[n]
                _, _, slots = d._channel(n)
                for s in slots:
                    if s["plugin"]:
                        d.call("setParameterProcessValue", s["id"], 4102, 1.0)
                for k in st["sends_on"]:
                    strip.set_send(n, k, False, None, None)
                if st["read"]:  # volume automation would override the fader during the export
                    d.call("setParameterProcessValue", st["cid"], READ_TAG, 0.0)
                ops.set_channel(n, volume_db=0.0, solo=True)
                try:
                    exp = self.media.export_mixdown(name=f"gainstage_{stamp}", start=start, end=end,
                                                    folder=str(out_dir), overwrite=True)
                finally:
                    ops.set_channel(n, solo=False)
                    if st["fader"] is not None:
                        ops.set_channel(n, volume_db=st["fader"])
                    for s in slots:
                        if s["plugin"]:
                            d.call("setParameterProcessValue", s["id"], 4102, 1.0 if st["bypass"].get(s["slot"]) else 0.0)
                    for k in st["sends_on"]:
                        strip.set_send(n, k, True, None, None)
                    if st["read"]:
                        d.call("setParameterProcessValue", st["cid"], READ_TAG, 1.0)
                if measure == "rms":
                    x, rate, _ = A.read_wav(exp["file"])
                    measured[n] = active_rms_db(x, rate)
                else:
                    a = A.analyze(exp["file"])
                    measured[n] = (a["peak"]["sample_peak_dbfs"] if measure == "peak"
                                   else a["loudness"]["integrated_lufs"])
        finally:
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=True)
        plan = []
        for n in names:
            m = measured.get(n)
            st = saved[n]
            if m is None or m == float("-inf") or m < -90:
                plan.append({"track": n, "measured": None, "note": "silent in the range: left alone"})
                continue
            delta = target - m
            new_gain = max(-50.0, min(24.0, st["pre_gain"] + delta))
            applied = new_gain - st["pre_gain"]
            row: dict[str, Any] = {"track": n, "measured": round(m, 1), "input_gain_db": [st["pre_gain"], round(new_gain, 1)]}
            if keep_balance and st["read"] and abs(applied) >= 0.1:
                row["note"] = (f"automation read is on: if the volume is automated, that sets the level - lower the "
                               f"volume automation by {applied:+.1f} dB to keep the balance (the fader was left alone)")
            elif keep_balance and not st["read"] and st["fader"] is not None:
                fader = st["fader"] - applied
                row["fader_db"] = [st["fader"], round(max(-80.0, min(6.0, fader)), 1)]
                if fader > 6.0:
                    row["note"] = f"the fader would need {fader:+.1f} dB (max +6): the track ends up {fader - 6:.1f} dB quieter"
            plan.append(row)
        result: dict[str, Any] = {"measure": measure, "target": target, "tracks": plan}
        if dry_run:
            return {**result, "ok": True, "dry_run": "measured only; nothing was changed"}
        for row in plan:
            if "input_gain_db" in row:
                strip.set_filter(row["track"], pre_gain_db=row["input_gain_db"][1])
                if "fader_db" in row:
                    ops.set_channel(row["track"], volume_db=row["fader_db"][1])
        result.update(ok=True, took_s=round(time.monotonic() - t0, 1),
                      how="each track soloed and exported with its fader at 0 dB, inserts bypassed, sends and "
                          "automation read off (all put back): the level entering its inserts")
        return result

    @staticmethod
    def _stem_row(name: str, exp: dict[str, Any], analyze: bool) -> dict[str, Any]:
        row: dict[str, Any] = {"track": name, "file": exp.get("file")}
        if analyze and exp.get("file"):
            try:
                p = profile(exp["file"])
                row.update(lufs=p["lufs"], true_peak_dbtp=p["true_peak_dbtp"]) if p["lufs"] is not None else row.update(silent=True)
            except (OSError, ValueError, RuntimeError) as e:
                row["analysis_error"] = str(e)
        return row

    def solo_exports(self, ops: Any, names: list[str], start: Any, end: Any, folder: Path, stamp: str,
                     measure: Any = None) -> dict[str, Any]:
        """Solo each track in turn and export the section to folder; measure(name, file) -> a row per track (the
        file is left for the caller). Solo states are put back afterwards."""
        before = {t["name"]: bool(t.get("solo")) for t in ops.list_channels()["tracks"] if t["name"]}
        rows: dict[str, Any] = {}
        try:
            for n, on in before.items():
                if on:
                    ops.set_channel(n, solo=False)
            for n in names:
                safe = re.sub(r"[^\w\-]+", "_", n)
                ops.set_channel(n, solo=True)
                try:
                    exp: dict[str, Any] = {}
                    for attempt in range(2):  # an export now and then finds no file (Cubase busy): once more
                        try:
                            exp = self.media.export_mixdown(name=f"stem_{stamp}_{safe}", start=start, end=end,
                                                            folder=str(folder), overwrite=True)
                        except self.Error as e:
                            if attempt:
                                raise
                            exp = {"ok": False, "error": str(e)}
                        if exp.get("ok") and exp.get("file"):
                            break
                finally:
                    ops.set_channel(n, solo=False)
                if not exp.get("ok") or not exp.get("file"):
                    raise self.Error(f"the export of {n!r} failed (twice)", exp)
                rows[n] = measure(n, exp["file"]) if measure else {"file": exp["file"]}
        finally:
            for n, on in before.items():
                if on:
                    ops.set_channel(n, solo=True)
        return rows

    def _stems(self, ops: Any, wanted: Any, start: Any, end: Any, folder: Path, stamp: str,
               keep: bool) -> dict[str, Any]:
        """Solo each track in turn, export the section, measure it; the solo states are put back afterwards."""
        names = self._stem_tracks(ops, wanted)
        if not names:
            raise self.Error("no audio / instrument / group tracks to export as stems")
        levels: dict[str, list[float | None]] = {}

        def measure(n: str, file: str) -> dict[str, Any]:
            p = profile(file)
            if p["lufs"] is None:
                row: dict[str, Any] = {"silent": True}
            else:
                top = max((i for i, v in enumerate(p["bands_db"]) if v is not None), key=lambda i: p["bands_db"][i])
                row = {"lufs": p["lufs"], "true_peak_dbtp": p["true_peak_dbtp"],
                       "strongest_band": _band_name(top), "regions_pct": p["regions_pct"]}
                levels[n] = p["bands_db"]
            if keep:
                row["file"] = file
            else:
                try:
                    Path(file).unlink()
                except OSError:
                    pass
            return row

        per_track = self.solo_exports(ops, names, start, end, folder / "audio", stamp, measure)
        return {"tracks": per_track, "masking": masking(levels)[:8],
                "how": f"each track soloed and exported over the same range; a range masks when both tracks are within "
                       f"{CARRY_DB:g} dB of their own strongest band and within {MASK_DB:g} dB of each other there"}
