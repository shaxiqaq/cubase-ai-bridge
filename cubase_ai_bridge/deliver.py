"""
A delivery folder in one call: (optionally) the master brought to a loudness target, the mix, the stems, the MIDI,
and a summary - tempo, metre, key and chords, length, loudness and true peak, the form - as summary.json and a
README (说明.md) listing every file. Everything is exported over the same bars and read back.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge import analysis as A

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps


def _safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\s]+', "_", name).strip("_") or "song"


def readme(s: dict[str, Any]) -> str:
    """The summary as a short Chinese README for the people the folder goes to."""
    lines = [f"# {s['project']}", "", f"导出时间：{s['made']}", ""]
    lines += ["| 项目 | 值 |", "|---|---|",
              f"| 速度 | {s['tempo_bpm']} BPM{'（有变化）' if s.get('tempo_changes') else ''} |",
              f"| 拍号 | {s['time_signature']} |",
              f"| 小节 | {s['bars'][0]}–{s['bars'][1]}（{s['length_s']} 秒） |"]
    if s.get("key"):
        lines.append(f"| 调性 | {s['key']} |")
    mix = s.get("mix") or {}
    if mix.get("lufs") is not None:
        lines.append(f"| 响度 | {mix['lufs']} LUFS，真峰值 {mix['true_peak_dbtp']} dBTP |")
    if s.get("form"):
        lines.append(f"| 结构 | {s['form']} |")
    lines.append("")
    if s.get("sections"):
        lines += ["## 段落", "", "| 段 | 小节 | 响度 (LUFS) |", "|---|---|---|"]
        lines += [f"| {x['label']} | {x['bars'][0]}–{x['bars'][1]} | {x['lufs'] if x['lufs'] is not None else '静音'} |"
                  for x in s["sections"]]
        lines.append("")
    if s.get("chords"):
        lines += ["## 和弦（每小节）", "", " ".join(f"{c['bar']}:{c['chord']}" for c in s["chords"]), ""]
    lines += ["## 文件", ""]
    lines += [f"- `{f['file']}`" + (f"：{f['what']}" if f.get("what") else "") for f in s["files"]]
    if s.get("stems_note"):
        lines += ["", s["stems_note"] + "。"]
    if s.get("master"):
        m = s["master"]
        lines += ["", f"母带：目标 {m['target_lufs']} LUFS / {m['ceiling_dbtp']} dBTP，"
                      f"{'达到' if m.get('ok') else '未完全达到'}（{m.get('passes')} 轮）。"]
    return "\n".join(lines) + "\n"


class DeliverOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.mixcheck import MixCheckOps

        self.pm = pm
        self.mc = MixCheckOps(pm)
        self.Error = self.mc.Error

    def run(self, folder: str | None = None, start: int | None = None, end: int | None = None,
            master_lufs: float | None = None, ceiling_dbtp: float = -1.0, stems: bool = True,
            midi: bool = True) -> dict[str, Any]:
        from cubase_ai_bridge.arrangement import ArrangementOps

        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        arr = ArrangementOps(self.pm)
        read = arr.read(notes="none", markers=True)
        tempo = arr.last_tempo
        if not read.get("end"):
            raise self.Error("the project is empty")
        end_tick = tempo.parse_position(str(read["end"]))
        last_bar = int(tempo.position(max(0, end_tick - 1)).split(".")[0])
        first = int(start) if start else 1
        last = int(end) if end else last_bar
        if last < first:
            raise self.Error("end is before start")
        project = read.get("project") or "song"
        out = Path(folder).expanduser() if folder else Path(self.pm.project_folder()) / "Deliver" / time.strftime("%Y%m%d-%H%M%S")
        out.mkdir(parents=True, exist_ok=True)
        files: list[dict[str, Any]] = []
        summary: dict[str, Any] = {
            "project": project, "made": time.strftime("%Y-%m-%d %H:%M"), "bars": [first, last],
            "tempo_bpm": round(tempo.bpm_at(tempo.bar_start(first)), 3), "time_signature": read.get("time_signature"),
            "length_s": round(tempo.ticks_to_seconds(tempo.bar_start(last + 1)) - tempo.ticks_to_seconds(tempo.bar_start(first)), 2),
        }
        ch = tempo.changes()
        if ch.get("tempo") or ch.get("time_signature"):
            summary["tempo_changes"] = ch
        steps = []
        if master_lufs is not None:
            m = self.mc.master(float(master_lufs), float(ceiling_dbtp), first, last + 1)
            summary["master"] = {"target_lufs": master_lufs, "ceiling_dbtp": ceiling_dbtp, "ok": m.get("ok"),
                                 "passes": len(m.get("passes", [])), "steps": m.get("steps")}
            steps.append(f"mastered to {master_lufs} LUFS / {ceiling_dbtp} dBTP")
        base = _safe(project)
        exp = self.mc.media.export_mixdown(name=f"{base}_mix", start=first, end=last + 1, folder=str(out), overwrite=True)
        if not exp.get("ok"):
            raise self.Error("the mix export failed", exp)
        a = A.analyze(exp["file"])
        summary["mix"] = {"lufs": a["loudness"]["integrated_lufs"], "true_peak_dbtp": a["peak"]["true_peak_dbtp"],
                          "lra_lu": a["loudness"]["loudness_range_lu"]}
        files.append({"file": Path(exp["file"]).name, "what": "混音"})
        steps.append("mix exported")
        try:
            from cubase_ai_bridge import songmap

            m = songmap.analyze(exp["file"], tempo.bpm_at(tempo.bar_start(first)), 0.0)
            summary["form"] = m["form"]
            summary["sections"] = [{"label": x["label"], "bars": [x["bars"][0] + first - 1, x["bars"][1] + first - 1],
                                    "lufs": x["lufs"]} for x in m["sections"]]
            if m.get("key") and m["key"].get("key"):
                summary["key"] = m["key"]["key"]
        except ValueError:
            pass
        if stems:  # stems without the main output's processing (limiter, bus EQ ...): put back afterwards
            d = ops.direct
            bypassed = []
            if d is not None:
                _, _, slots = d._channel("master")
                bypassed = [x for x in slots if x["plugin"] and float(d.call("getParameterProcessValue", x["id"], 4102)) < 0.5]
            try:
                for x in bypassed:
                    d.call("setParameterProcessValue", x["id"], 4102, 1.0)
                st = self.mc.export_stems("all", first, last + 1, str(out / "stems"), True, False)
            finally:
                for x in bypassed:
                    d.call("setParameterProcessValue", x["id"], 4102, 0.0)
            if bypassed:
                summary["stems_note"] = ("分轨导出时旁通了总输出上的插件（" + "、".join(x["plugin"] for x in bypassed)
                                         + "），混音文件里有")
            for r in st.get("stems", []):
                if r.get("file"):
                    files.append({"file": f"stems/{Path(r['file']).name}", "what": f"分轨：{r['track']}"
                                  + (f"（{r['lufs']} LUFS）" if r.get("lufs") is not None else "（静音）")})
            steps.append(f"{len(st.get('stems', []))} stems exported")
        if midi:
            try:
                from cubase_ai_bridge.midifile import MidiFileOps

                mf = MidiFileOps(self.pm).export(str(out / f"{base}.mid"), None, first, last, True)
                files.append({"file": f"{base}.mid", "what": "MIDI（" + "、".join(t["track"] for t in mf["tracks"]) + "）"})
                steps.append("MIDI exported")
            except self.Error as e:
                steps.append(f"no MIDI: {e}")
        try:
            from cubase_ai_bridge.harmony import HarmonyOps

            h = HarmonyOps(self.pm).analyze(None, first, last, "bar")
            if h.get("key") and h["key"].get("key"):
                summary["key"] = h["key"]["key"]
            summary["chords"] = [{"bar": int(str(c.get("position", c.get("bar", "0"))).split(".")[0]), "chord": c.get("chord")}
                                 for c in h.get("chords", []) if c.get("chord") and c.get("chord") != "-"]
        except Exception:  # noqa: BLE001 - no notes to read harmony from: the audio key stands
            pass
        summary["files"] = files + [{"file": "summary.json", "what": "以上信息（机器可读）"}, {"file": "说明.md"}]
        (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "说明.md").write_text(readme(summary), encoding="utf-8")
        missing = [f["file"] for f in files if not (out / f["file"]).is_file()]
        return {"ok": not missing, "verified": not missing, "folder": str(out), "files": [f["file"] for f in summary["files"]],
                "summary": {k: v for k, v in summary.items() if k not in ("files", "chords")},
                **({"missing": missing} if missing else {}), "steps": steps, "took_s": round(time.monotonic() - t0, 1)}
