"""
Balance by loudness: faders set so each track, soloed, measures its target loudness (LUFS) over a range - the
balance an engineer hears, in numbers an AI can plan with ("bass 2 LU under the kick, pad 8 LU under").

Each track is soloed and exported with the main output's inserts bypassed (a limiter there would bend the
measurement), its integrated loudness measured, the fader moved by the difference (a fader is linear after the
pre-fader inserts), then measured again and corrected once more if it missed. Tracks whose volume automation is
being read are measured but left alone (the automation would override the fader): the result says by how much to
move their automation.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge import analysis as A

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

TOLERANCE_LU = 0.3
FADER_MAX_DB = 6.0
SLOT_BYPASS = 4102
READ_TAG = 4014


class BalanceOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.mixcheck import MixCheckOps

        self.pm = pm
        self.mc = MixCheckOps(pm)
        self.Error = self.mc.Error

    def _measure(self, ops: Any, names: list[str], start: Any, end: Any, folder: Path, stamp: str) -> dict[str, float | None]:
        """Integrated loudness of each track soloed, the main output's inserts bypassed; solos and bypasses put back."""
        d = ops.direct
        _, _, master_slots = d._channel("master")
        bypassed = [s for s in master_slots if s["plugin"] and float(d.call("getParameterProcessValue", s["id"], SLOT_BYPASS)) < 0.5]
        solos = {t["name"]: bool(t.get("solo")) for t in ops.list_channels()["tracks"] if t["name"]}
        out: dict[str, float | None] = {}
        try:
            for s in bypassed:
                d.call("setParameterProcessValue", s["id"], SLOT_BYPASS, 1.0)
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=False)
            for n in names:
                ops.set_channel(n, solo=True)
                try:
                    exp = self.mc.media.export_mixdown(name=f"balance_{stamp}", start=start, end=end, folder=str(folder),
                                                       overwrite=True)
                finally:
                    ops.set_channel(n, solo=False)
                if not exp.get("ok"):
                    raise self.Error("the export failed", exp)
                out[n] = A.analyze(exp["file"])["loudness"]["integrated_lufs"]
        finally:
            for s in bypassed:
                d.call("setParameterProcessValue", s["id"], SLOT_BYPASS, 0.0)
            for n, on in solos.items():
                if on:
                    ops.set_channel(n, solo=True)
        return out

    def run(self, targets: dict[str, Any], start: Any = None, end: Any = None, dry_run: bool = False,
            passes: int = 2) -> dict[str, Any]:
        if not isinstance(targets, dict) or not targets:
            raise self.Error('targets maps tracks to LUFS, e.g. {"Kick": -14, "Bass": -16, "Pad": -24}')
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("balancing needs Cubase 15.0.20+ (direct access)")
        t0 = time.monotonic()
        want: dict[str, float] = {}
        for spec, value in targets.items():
            name = ops.resolve(spec).name
            try:
                lufs = float(value)
            except (TypeError, ValueError):
                raise self.Error(f"{spec!r}: the target is a number (LUFS)") from None
            if not -60 <= lufs <= 0:
                raise self.Error(f"{spec!r}: targets are -60..0 LUFS")
            want[name] = lufs
        names = list(want)
        rows = {t["name"]: t for t in ops.list_channels()["tracks"]}
        d = ops.direct
        reading = {n: float(d.call("getParameterProcessValue", d._channel(n)[1], READ_TAG)) >= 0.5 for n in names}
        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        fader = {n: rows[n].get("volume_db") for n in names}
        measured = self._measure(ops, names, start, end, folder, stamp)
        history = [{"pass": 1, "lufs": dict(measured)}]
        report: dict[str, dict[str, Any]] = {}
        for n in names:
            m = measured.get(n)
            row: dict[str, Any] = {"target": want[n], "measured": m, "fader_db": [fader[n]]}
            if m is None:
                row["note"] = "silent in the range: left alone"
            elif fader[n] is None:
                row["note"] = "the fader reads no dB value (a MIDI channel?): left alone"
            elif reading[n]:
                row["note"] = (f"automation read is on: if its volume is automated, that sets the level - move the "
                               f"volume automation by {want[n] - m:+.1f} dB (the fader was left alone)")
            report[n] = row
        movable = [n for n in names if "note" not in report[n] and abs(want[n] - (measured[n] or 0.0)) > TOLERANCE_LU]
        result: dict[str, Any] = {"tracks": report, "how": "each track soloed and exported with the main output's inserts "
                                                           "bypassed; integrated loudness (LUFS)"}
        if dry_run:
            for n in movable:
                report[n]["would_move_db"] = round(want[n] - measured[n], 1)
            return {**result, "ok": True, "dry_run": "measured only; nothing was changed"}
        for k in range(max(1, int(passes))):
            if not movable:
                break
            for n in movable:
                new = fader[n] + (want[n] - measured[n])
                if new > FADER_MAX_DB:
                    report[n]["note"] = f"the fader would need {new:+.1f} dB (max +{FADER_MAX_DB:g}): raise the track's input gain"
                    new = FADER_MAX_DB
                ops.set_channel(n, volume_db=round(new, 2))
                fader[n] = round(new, 2)
                report[n]["fader_db"].append(fader[n])
            again = self._measure(ops, movable, start, end, folder, stamp)
            measured.update(again)
            history.append({"pass": k + 2, "lufs": dict(again)})
            movable = [n for n in movable if again.get(n) is not None and abs(want[n] - again[n]) > TOLERANCE_LU
                       and fader[n] < FADER_MAX_DB]
        for n in names:
            report[n]["final"] = measured.get(n)
            if measured.get(n) is not None and "note" not in report[n]:
                report[n]["off_by"] = round(measured[n] - want[n], 1)
        ok = all(abs(r.get("off_by", 0.0)) <= TOLERANCE_LU + 0.1 for r in report.values())
        result.update(ok=True, verified=ok, passes=history, took_s=round(time.monotonic() - t0, 1))
        try:
            next(folder.glob(f"balance_{stamp}*")).unlink()
        except (StopIteration, OSError):
            pass
        return result
