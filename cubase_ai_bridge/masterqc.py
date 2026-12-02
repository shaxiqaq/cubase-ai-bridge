"""
Delivery QC of a master (cubase_master_qc): the mix exported (or a given WAV) and checked the way a mastering engineer
or a distributor would - every check 'pass', 'warn' or 'fail' with its number:

- format: 44.1 kHz or more, 24-bit or float (16-bit: warn - dither matters);
- clipping: no full-scale samples; true peak at most -1 dBTP (streaming encoders overshoot otherwise);
- DC offset: under 0.001 on each channel;
- dropouts: no digital silence of 30 ms or more inside the music (start and end excluded);
- clicks: none found (the declick detector);
- mono: the mono sum loses less than 4.5 dB in any 1/3-octave band within 30 dB of the loudest, overall correlation
  above 0;
- loudness: integrated LUFS against Spotify / YouTube (-14), Apple Music (-16), Amazon (-14), Tidal (-14) - each
  platform turns a louder master down (warn when by more than 3 dB: the loudness bought with limiting is lost) and
  some do not turn a quieter one up;
- dynamics: PLR (true peak - loudness) under 6 dB: warn (squashed).
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

PLATFORMS = (("Spotify", -14.0), ("YouTube", -14.0), ("Apple Music", -16.0), ("Amazon Music", -14.0), ("Tidal", -14.0))
DROPOUT_S = 0.03


def dropouts(x: Any, rate: int) -> list[tuple[float, float]]:
    """Stretches of exact digital silence (both channels 0) of DROPOUT_S or more between the first and last sound."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    zero = np.all(x == 0, axis=1) if x.ndim == 2 else x == 0
    sound = np.flatnonzero(~zero)
    if not len(sound):
        return []
    a, b = int(sound[0]), int(sound[-1])
    z = zero[a:b]
    out, k = [], 0
    n = len(z)
    while k < n:
        if not z[k]:
            k += 1
            continue
        j = k
        while j < n and z[j]:
            j += 1
        if (j - k) / rate >= DROPOUT_S:
            out.append((round((a + k) / rate, 3), round((a + j) / rate, 3)))
        k = j
    return out


def qc(path: Path) -> dict[str, Any]:
    from cubase_ai_bridge.analysis import analyze, read_wav
    from cubase_ai_bridge.audiofx import find_clicks
    from cubase_ai_bridge.monocheck import mono_loss, problems

    a = analyze(path)
    x, rate, fmt = read_wav(path)
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, detail: str, **numbers: Any) -> None:
        checks.append({"check": name, "status": status, "detail": detail, **numbers})

    bits = fmt.get("bits")
    float_fmt = fmt.get("encoding") == "float"
    if rate < 44100:
        add("format", "fail", f"{rate} Hz: below 44.1 kHz", rate=rate, bits=bits)
    elif bits == 16 and not float_fmt:
        add("format", "warn", "16-bit: dither before the last step matters", rate=rate, bits=bits)
    else:
        add("format", "pass", f"{rate} Hz, {bits or '?'}-bit{' float' if float_fmt else ''}", rate=rate, bits=bits)
    clipped = a["peak"]["clipped_samples"]
    tp = a["peak"]["true_peak_dbtp"]
    if clipped:
        add("clipping", "fail", f"{clipped} full-scale samples", clipped_samples=clipped)
    else:
        add("clipping", "pass", "no full-scale samples", clipped_samples=0)
    if tp is not None and tp > -1.0:
        add("true peak", "fail" if tp > 0 else "warn", f"{tp} dBTP: over -1 dBTP (encoders overshoot)", true_peak_dbtp=tp)
    else:
        add("true peak", "pass", f"{tp} dBTP", true_peak_dbtp=tp)
    dc = a["level"]["dc_offset"]
    worst = max(abs(v) for v in dc) if dc else 0.0
    add("DC offset", "warn" if worst >= 0.001 else "pass", f"{worst:.5f}", dc_offset=dc)
    gaps = dropouts(x, rate)
    add("dropouts", "fail" if gaps else "pass", f"{len(gaps)} digital silence(s) of 30 ms+" + (f" at {gaps[:5]} s" if gaps else ""),
        dropouts=gaps[:20])
    clicks = find_clicks(x, rate)
    add("clicks", "warn" if clicks else "pass", f"{len(clicks)} click(s)" + (f" at {[round(c[0] / rate, 3) for c in clicks[:5]]} s" if clicks else ""),
        clicks=len(clicks))
    m = mono_loss(x, rate)
    mp = problems(m)
    if m.get("mono_source"):
        add("mono", "pass", "mono master")
    elif mp or (m["correlation"] is not None and m["correlation"] < 0):
        add("mono", "warn", f"overall {m['overall_db']} dB, correlation {m['correlation']}, cancelling in "
            f"{[(p['from_hz'], p['to_hz']) for p in mp]}", overall_db=m["overall_db"], correlation=m["correlation"])
    else:
        add("mono", "pass", f"overall {m['overall_db']} dB, correlation {m['correlation']}", overall_db=m["overall_db"])
    lufs = a["loudness"]["integrated_lufs"]
    plat = []
    if lufs is not None:
        for name, target in PLATFORMS:
            change = round(target - lufs, 1)
            plat.append({"platform": name, "target_lufs": target, "playback_change_db": min(0.0, change),
                         "note": "turned down" if change < 0 else "played as is (most do not turn up)"})
        down = max(-p["playback_change_db"] for p in plat)
        add("loudness", "warn" if down > 3 else "pass",
            f"{lufs} LUFS: up to {down:.1f} dB turned down on the platforms" if down > 0 else f"{lufs} LUFS",
            integrated_lufs=lufs, lra_lu=a["loudness"].get("loudness_range_lu"))
    else:
        add("loudness", "fail", "too short or silent to measure")
    plr = round(tp - lufs, 1) if tp is not None and lufs is not None else None
    if plr is not None:
        add("dynamics", "warn" if plr < 6 else "pass", f"PLR {plr} dB" + (" (squashed)" if plr < 6 else ""), plr_db=plr)
    worst_status = "fail" if any(c["status"] == "fail" for c in checks) else "warn" if any(
        c["status"] == "warn" for c in checks) else "pass"
    return {"verdict": worst_status, "checks": checks, "platforms": plat,
            "duration_s": a["format"]["duration_s"]}


class MasterQcOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def run(self, start: Any = None, end: Any = None, file: str | None = None) -> dict[str, Any]:
        t0 = time.monotonic()
        if file:
            p = Path(file).expanduser()
            if not p.is_file():
                raise self.Error(f"no such file: {p}")
            return {**qc(p), "file": str(p), "ok": True, "verified": True, "took_s": round(time.monotonic() - t0, 1)}
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        self.pm.guard_single_project()
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        exp = self.mc.media.export_mixdown(name=time.strftime("qc_%Y%m%d-%H%M%S"), start=start, end=end,
                                           folder=str(folder), overwrite=True)
        if not exp.get("ok"):
            raise self.Error("the export failed", exp)
        try:
            out = qc(Path(exp["file"]))
        finally:
            try:
                Path(exp["file"]).unlink()
            except OSError:
                pass
        return {**out, "ok": True, "verified": True, "took_s": round(time.monotonic() - t0, 1),
                "note": "the export uses Cubase's export settings (format, rate); the master inserts are included"}
