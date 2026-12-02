"""
Spreading a mix across the stereo field (cubase_spread_pan): each track exported solo once and placed the way a
mixing engineer starts -

- centred: the low end and the focus (kick, snare, bass, sub, 808, lead vocal by name; anything whose energy sits
  low - spectral centroid under 250 Hz), and tracks already stereo (left / right correlation under 0.9: panning
  one narrows it and throws half of it away);
- pairs (two tracks named alike but for L / R, 1 / 2, A / B, or a 'Dbl' / 'Double' beside its source): mirrored,
  width x 100 out to each side;
- the rest, louder first, to whichever side holds less energy so far, further out the brighter they are
  (centroid 500 Hz: about 20, 4 kHz: about 60; hats, shakers and percussion at least 55), x width / 0.8.

Only tracks still in the centre are moved unless overwrite=true (a pan someone set is kept); group buses are left
alone unless named in `tracks`, and so are tracks silent over the range (under -80 dB). Reports each track's
reason, pan before / after (read back) and the left-right energy balance before / after.
"""

from __future__ import annotations

import math
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

CENTRE_NAMES = re.compile(r"kick|\bbd\b|snare|\bsn\b|bass|\bsub\b|808|lead|vocal|vox|人声|主唱|底鼓|军鼓|贝斯", re.I)
EDGE_NAMES = re.compile(r"hat|\bhh\b|shaker|tamb|perc|conga|bongo|cymbal|ride|镲|沙锤", re.I)
PAIR = re.compile(r"^(.*?)(?:[\s_\-]+\(?|\()(l|r|left|right|1|2|a|b)\)?$", re.I)  # 'Gtr L', 'Keys (R)', 'Synth_2'
DOUBLE = re.compile(r"^(.*?)[\s_\-]*(?:dbl|double|doubled|dt)$", re.I)
LOW_CENTROID_HZ = 250.0
SILENT_DB = -80.0  # quieter than this over the range: nothing to place
STEREO_CORR = 0.9


def measure(x: Any, rate: int) -> dict[str, Any]:
    """Centroid, left / right correlation and power (dB) of a solo export."""
    from cubase_ai_bridge.analysis import _libs

    np = _libs()[0]
    st = x if x.ndim == 2 and x.shape[1] >= 2 else np.stack([x.reshape(len(x))] * 2, axis=1)
    mono = st[:, :2].mean(axis=1)
    spec = np.abs(np.fft.rfft(mono[: min(len(mono), rate * 30)])) ** 2
    f = np.fft.rfftfreq(min(len(mono), rate * 30), 1 / rate)
    total = float(spec.sum())
    centroid = float((f * spec).sum() / total) if total > 0 else 0.0
    l, r = st[:, 0], st[:, 1]
    den = math.sqrt(float((l * l).sum()) * float((r * r).sum()))
    corr = float((l * r).sum()) / den if den > 0 else 1.0
    power = float((st[:, :2] ** 2).mean())
    return {"centroid_hz": round(centroid), "correlation": round(corr, 3),
            "power_db": round(10 * math.log10(power), 1) if power > 0 else None}


def _pairs(names: list[str]) -> dict[str, tuple[str, int]]:
    """{name: (pair stem, side -1 / +1)} for tracks named alike but for L / R, 1 / 2, A / B, or source + 'Dbl'."""
    by_stem: dict[str, list[tuple[str, str]]] = {}
    for n in names:
        m = PAIR.match(n.strip())
        if m and m.group(1):
            by_stem.setdefault(m.group(1).lower(), []).append((n, m.group(2).lower()))
    out: dict[str, tuple[str, int]] = {}
    for stem, rows in by_stem.items():
        if len(rows) != 2:
            continue
        (a, ta), (b, tb) = sorted(rows, key=lambda r: r[1])
        first = {"l": a, "left": a, "1": a, "a": a}.get(ta, a)
        out[first] = (stem, -1)
        out[b if first == a else a] = (stem, +1)
    for n in names:
        m = DOUBLE.match(n.strip())
        if m and m.group(1) and n not in out:
            src = next((o for o in names if o.strip().lower() == m.group(1).strip().lower() and o not in out), None)
            if src:
                out[src], out[n] = (m.group(1).lower(), -1), (m.group(1).lower(), +1)
    return out


def _amount(centroid: float, edge: bool, width: float) -> float:
    amt = 20 + 13.3 * math.log2(max(centroid, 125.0) / 500.0)
    amt = max(15.0, min(70.0, amt))
    if edge:
        amt = max(amt, 55.0)
    return round(min(100.0, amt * width / 0.8))


def plan(rows: dict[str, dict[str, Any]], width: float = 0.8, movable: set[str] | None = None) -> dict[str, dict[str, Any]]:
    """{name: {pan, why}} from measured rows ({centroid_hz, correlation, power_db, pan_now})."""
    names = list(rows)
    pairs = _pairs(names)
    out: dict[str, dict[str, Any]] = {}
    weight = {"L": 0.0, "R": 0.0}
    movable = set(names) if movable is None else movable
    for n in names:  # what is not moved still counts on its side
        if n not in movable:
            p = rows[n].get("pan_now") or 0.0
            w = 10 ** ((rows[n].get("power_db") or -120) / 10)
            weight["L" if p < 0 else "R"] += w * abs(p) / 100
    rest = []
    for n in names:
        if n not in movable:
            continue
        r = rows[n]
        if CENTRE_NAMES.search(n):
            out[n] = {"pan": 0, "why": "low end / focus (by name): centre"}
        elif (r.get("correlation") or 1.0) < STEREO_CORR:
            out[n] = {"pan": 0, "why": f"already stereo (correlation {r['correlation']}): centre"}
        elif n in pairs:
            stem, side = pairs[n]
            out[n] = {"pan": side * round(100 * width), "why": f"one of a pair ({stem}): mirrored"}
        elif (r.get("centroid_hz") or 0) < LOW_CENTROID_HZ:
            out[n] = {"pan": 0, "why": f"low (centroid {r.get('centroid_hz')} Hz): centre"}
        else:
            rest.append(n)
    rest.sort(key=lambda n: -(rows[n].get("power_db") or -120))
    for n in rest:
        r = rows[n]
        amt = _amount(float(r.get("centroid_hz") or 500), bool(EDGE_NAMES.search(n)), width)
        side = "L" if weight["L"] <= weight["R"] else "R"
        weight[side] += 10 ** ((r.get("power_db") or -120) / 10) * amt / 100
        out[n] = {"pan": -amt if side == "L" else amt,
                  "why": f"centroid {r.get('centroid_hz')} Hz{', percussion' if EDGE_NAMES.search(n) else ''}: "
                         f"{amt} {'left' if side == 'L' else 'right'}, the lighter side"}
    return out


def balance(rows: dict[str, dict[str, Any]], pans: dict[str, float]) -> float:
    """Left (-1) .. right (+1) lean of the mix's energy under equal-power panning."""
    left = right = 0.0
    for n, r in rows.items():
        w = 10 ** ((r.get("power_db") or -120) / 10)
        th = math.pi / 4 * (1 + max(-100.0, min(100.0, pans.get(n, 0.0))) / 100)
        left += w * math.cos(th) ** 2
        right += w * math.sin(th) ** 2
    total = left + right
    return round((right - left) / total, 3) if total > 0 else 0.0


class SpreadOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def run(self, tracks: Any = None, start: Any = None, end: Any = None, width: float = 0.8,
            overwrite: bool = False, dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav
        from cubase_ai_bridge.protocol import parse_pan

        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        if not 0.2 <= width <= 1:
            raise self.Error("width is 0.2..1 (1: pairs hard left / right)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        names = self.mc._stem_tracks(ops, tracks if tracks else True)
        listed = {t["name"]: t for t in ops.list_channels()["tracks"]}
        if not tracks:  # group buses stay centred: their members are what gets placed
            names = [n for n in names if listed.get(n, {}).get("type") != "group"]
        if len(names) < 2:
            raise self.Error("spreading needs two tracks or more")
        pan_now = {n: (parse_pan(str(listed[n].get("pan"))) or 0.0) if n in listed else 0.0 for n in names}
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        rows: dict[str, dict[str, Any]] = {}

        def keep(n: str, file: str) -> dict[str, Any]:
            x, rate = read_wav(file)[:2]
            rows[n] = {**measure(x, rate), "pan_now": pan_now[n]}
            try:
                Path(file).unlink()
            except OSError:
                pass
            return {}

        self.mc.solo_exports(ops, names, start, end, folder, time.strftime("pan_%Y%m%d-%H%M%S"), keep)
        silent = sorted(n for n, r in rows.items() if r.get("power_db") is None or r["power_db"] < SILENT_DB)
        rows = {n: r for n, r in rows.items() if n not in silent}
        movable = {n for n in rows if overwrite or abs(pan_now[n]) < 0.5}
        placed = plan(rows, width, movable)
        target = {**pan_now, **{n: float(p["pan"]) for n, p in placed.items()}}
        result: dict[str, Any] = {"tracks": {n: {**rows[n], **placed.get(n, {"pan": pan_now[n], "why": "already panned: kept"})}
                                             for n in rows},
                                  "balance_before": balance(rows, pan_now), "balance_after": balance(rows, target),
                                  **({"silent_left_alone": silent} if silent else {})}
        if dry_run:
            return {**result, "ok": True, "dry_run": "measured and planned; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        ok = True
        for n, p in placed.items():
            if abs(float(p["pan"]) - pan_now[n]) < 0.5:
                continue
            ops.set_channel(n, pan=float(p["pan"]))
        after = {t["name"]: t for t in ops.list_channels()["tracks"]}
        for n in placed:
            got = parse_pan(str(after.get(n, {}).get("pan")))
            result["tracks"][n]["pan_read_back"] = after.get(n, {}).get("pan")
            ok &= got is not None and abs(got - float(placed[n]["pan"])) <= 1.0
        return {**result, "ok": True, "verified": bool(ok), "took_s": round(time.monotonic() - t0, 1)}
