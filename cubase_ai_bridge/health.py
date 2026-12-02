"""
A project check: settings that silently spoil a mix or an export, read through direct access (no export unless
deep=true). Each finding names the channel, what is wrong and the tool that fixes it.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

NO_BUS = ("无总线", "no bus", "not connected", "未连接")


def _db(text: Any) -> float | None:
    if text is None:
        return None
    s = str(text).strip().lower()
    if s in ("-oo", "-inf", "-∞") or "∞" in s:
        return float("-inf")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _nobus(text: Any) -> bool:
    return str(text or "").strip().casefold() in NO_BUS or not str(text or "").strip()


def findings_for(track: dict[str, Any], strip: dict[str, Any] | None, inserts: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Findings of one channel from cubase_list_channels' row, its channel strip and its inserts."""
    out: list[dict[str, Any]] = []
    name = track["name"]

    def add(level: str, what: str, fix: str) -> None:
        out.append({"channel": name, "level": level, "issue": what, "fix": fix})

    kind = track.get("type")
    vol = track.get("volume_db")
    if track.get("solo"):
        add("warn", "solo is on: exports and the mix check hear only the soloed channels", "cubase_set_channel solo=false")
    if track.get("record_enable"):
        add("info", "record enabled", "cubase_set_channel record_enable=false")
    if track.get("monitor"):
        add("warn", "input monitoring is on (live input / feedback, latency)", "cubase_set_channel monitor=false")
    if vol is not None and vol > 6:
        add("warn", f"fader at {vol:+.1f} dB: gain stage before the fader instead", "cubase_set_channel / pre_gain_db")
    if kind != "output" and vol is None and not track.get("mute"):
        add("info", "fader at -inf but not muted: it plays nothing", "cubase_set_channel volume_db")
    if strip:
        if kind != "output" and _nobus(strip.get("output")):
            add("warn", "output goes to no bus: this channel is silent in the mix", "cubase_set_routing output=true")
        for s in strip.get("sends", []):
            if s.get("on") and _nobus(s.get("destination")):
                add("warn", f"send {s.get('send')} is on but goes nowhere", "cubase_set_routing / cubase_set_send on=false")
            elif s.get("on") and _db(s.get("level")) == float("-inf"):
                add("info", f"send {s.get('send')} to {s.get('destination')} is on at -inf", "cubase_set_send level_db")
        pg = _db((strip.get("pre_filter") or {}).get("pre_gain"))
        if pg is not None and abs(pg) > 18:
            add("info", f"input gain {pg:+.1f} dB", "cubase_set_channel_filter pre_gain_db")
    if inserts:
        for i in inserts.get("inserts", []):
            if i.get("on") is False:
                add("info", f"insert {i['slot']} ({i.get('plugin')}) is switched off (still loaded: CPU)",
                    "cubase_set_insert_state on=true, or cubase_remove_plugin")
            elif i.get("bypass"):
                add("info", f"insert {i['slot']} ({i.get('plugin')}) is bypassed", "cubase_set_insert_state bypass=false")
        if kind == "instrument" and not inserts.get("instrument"):
            add("warn", "instrument track without an instrument: its notes play nothing", "cubase_load_plugin slot='instrument'")
    if kind == "output" and vol is not None and abs(vol) > 0.05:
        add("info", f"the main output fader is at {vol:+.1f} dB (mastering usually keeps it at 0)", "cubase_set_channel")
    return out


class HealthOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.Error = ProjectError

    def check(self, deep: bool = False) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        listed = ops.list_channels()
        tracks = [t for t in listed["tracks"] if t.get("name")]
        outputs = [dict(o, type="output") for o in listed.get("outputs", [])][:1]  # the main output
        rows = tracks + outputs
        findings: list[dict[str, Any]] = []
        for t in rows:
            spec = "master" if t.get("type") == "output" else t["name"]
            strip = ins = None
            if ops.direct is not None and t.get("type") not in ("midi", "vca", "folder"):
                try:
                    strip = ops.strip.read(spec)
                except Exception:  # noqa: BLE001 - a channel without a strip
                    strip = None
                try:
                    ins = ops.list_inserts(spec)
                except Exception:  # noqa: BLE001
                    ins = None
            findings += findings_for(t, strip, ins)
        result: dict[str, Any] = {"channels_checked": len(rows)}
        if deep:
            from cubase_ai_bridge import analysis
            from cubase_ai_bridge.arrangement import ArrangementOps
            from cubase_ai_bridge.media import MediaOps

            read = ArrangementOps(self.pm).read(notes="none", markers=False)
            for t in read["tracks"]:
                if t["type"] in ("audio", "instrument", "midi") and not t.get("clips") and not t.get("note_count"):
                    findings.append({"channel": t["name"], "level": "info", "issue": "empty track (no parts / events)",
                                     "fix": "cubase_remove_track"})
            if read.get("end"):
                exp = MediaOps(self.pm).export_mixdown(name="project_check", start=1, end=read["end"], overwrite=True)
                if exp.get("ok"):
                    a = analysis.analyze(exp["file"])
                    tp, lufs = a["peak"]["true_peak_dbtp"], a["loudness"]["integrated_lufs"]
                    result["mix"] = {"lufs": lufs, "true_peak_dbtp": tp, "file": exp["file"]}
                    if tp is not None and tp > 0:
                        findings.append({"channel": "(mix)", "level": "warn", "issue": f"the mix clips: true peak {tp:+.2f} dBTP",
                                         "fix": "cubase_master_loudness, or lower the loudest channels"})
                    if a["peak"].get("clipped_samples"):
                        findings.append({"channel": "(mix)", "level": "warn",
                                         "issue": f"{a['peak']['clipped_samples']} clipped samples in the export", "fix": "lower the mix"})
        order = {"warn": 0, "info": 1}
        findings.sort(key=lambda f: (order.get(f["level"], 2), f["channel"]))
        result.update(ok=True, warnings=sum(1 for f in findings if f["level"] == "warn"), findings=findings,
                      took_s=round(time.monotonic() - t0, 1))
        return result
