"""
Level-matching an insert (cubase_gain_match): a plug-in that makes a track louder sounds 'better' for that alone. The
track is exported solo with the insert bypassed and active, the loudness difference measured (integrated LUFS), and
the plug-in's own output / gain parameter moved by minus that difference, so switching it on and off compares the
sound at the same level; exported again to check (within 0.5 dB). Without such a parameter the difference is reported.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps

OUTPUT_NAMES = re.compile(r"^(output|out|output gain|out gain|gain out|outgain|output level|out level|makeup|make-up|"
                          r"master|master gain|volume|level|trim|out\s*\(db\))$", re.I)


def output_param(params: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The plug-in's output level parameter shown in dB (an exact name first, then any 'output ... dB')."""
    db = [p for p in params if str(p.get("d", "")).strip().lower().endswith("db")]
    exact = [p for p in db if OUTPUT_NAMES.match(str(p["title"]).strip())]
    if exact:
        return exact[0]
    loose = [p for p in db if re.search(r"out|make.?up", str(p["title"]), re.I)]
    return loose[0] if loose else None


class GainMatchOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def _lufs(self, ops: Any, track: str, start: Any, end: Any, stamp: str) -> float:
        from cubase_ai_bridge.analysis import loudness, read_wav

        folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        folder.mkdir(parents=True, exist_ok=True)
        got: dict[str, Any] = {}

        def measure(n: str, file: str) -> dict[str, Any]:
            x, rate, _ = read_wav(file)
            got["lufs"] = loudness(x, rate)["integrated_lufs"]
            try:
                Path(file).unlink()
            except OSError:
                pass
            return {}

        self.mc.solo_exports(ops, [track], start, end, folder, stamp, measure)
        if got.get("lufs") is None:
            raise self.Error(f"{track!r} is silent over that range")
        return float(got["lufs"])

    def run(self, track: str, insert: Any, start: Any = None, end: Any = None, apply: bool = True) -> dict[str, Any]:
        from cubase_ai_bridge.protocol import parse_number

        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        d = ops.direct
        if d is None:
            raise self.Error("gain matching needs Cubase 15.0.20+ (direct access)")
        t0 = time.monotonic()
        name = ops.resolve(track).name
        cid = d.channel_id(ops.resolve(name))
        slots = [s for s in d.insert_slots(cid) if s["plugin"]]
        if isinstance(insert, int) or str(insert).isdigit():
            slot = next((s for s in slots if s["slot"] == int(insert)), None)
        else:
            slot = next((s for s in slots if str(insert).casefold() in s["plugin"].casefold()), None)
        if slot is None:
            raise self.Error(f"no insert {insert!r} on {name!r}", [s["plugin"] for s in slots])
        stamp = time.strftime("%Y%m%d-%H%M%S")
        ops.set_insert_state(name, slot["slot"], bypass=True)
        try:
            off = self._lufs(ops, name, start, end, f"gm_{stamp}_off")
        finally:
            ops.set_insert_state(name, slot["slot"], bypass=False)
        on = self._lufs(ops, name, start, end, f"gm_{stamp}_on")
        diff = round(on - off, 2)
        result: dict[str, Any] = {"track": name, "insert": {"slot": slot["slot"], "plugin": slot["plugin"]},
                                  "lufs": {"bypassed": round(off, 2), "active": round(on, 2)}, "difference_db": diff}
        if abs(diff) < 0.3:
            return {**result, "ok": True, "verified": True, "note": "already within 0.3 dB: nothing to match",
                    "took_s": round(time.monotonic() - t0, 1)}
        params = d.params(slot["plugin_id"])
        out = output_param(params)
        if out is None or not apply:
            return {**result, "ok": True, "verified": False,
                    "note": ("no output gain parameter in dB found on the plug-in: lower its output by "
                             f"{diff:+.1f} dB yourself (or the fader after A/B)") if out is None else "measured only",
                    "took_s": round(time.monotonic() - t0, 1)}
        now = parse_number(str(out["d"])) or 0.0
        target = round(now - diff, 2)
        ok, method = d.write_value(slot["plugin_id"], int(out["tag"]), target)
        shown = next((p["d"] for p in d.params(slot["plugin_id"]) if p["tag"] == out["tag"]), None)
        after = self._lufs(ops, name, start, end, f"gm_{stamp}_after")
        result.update(parameter={"name": out["title"], "from": out["d"], "to": shown, "ok": bool(ok)},
                      lufs_after=round(after, 2), left_db=round(after - off, 2),
                      verified=bool(ok and abs(after - off) <= 0.5), ok=True,
                      took_s=round(time.monotonic() - t0, 1))
        return result
