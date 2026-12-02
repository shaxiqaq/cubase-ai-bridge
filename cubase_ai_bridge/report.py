"""
A project report (cubase_project_report): the session written up as a Markdown file in the project folder - for a
hand-over to a mixing engineer, a collaborator, or the next session: tempo and signatures, sections (cycle markers),
the chord track, every track (type, fader, pan, mute / solo, inserts with on / bypass, sends and where they go,
the channel EQ bands in use, the pre-filter), the outputs, and (mix=true) the mix's loudness, true peak and tonal
balance over start..end.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps


def _row(*cells: Any) -> str:
    return "| " + " | ".join("" if c is None else str(c).replace("|", "/") for c in cells) + " |"


def render(info: dict[str, Any]) -> str:
    """The Markdown of a gathered project description."""
    out = [f"# {info['project']}", "", f"Written {info['when']} by cubase-ai-bridge.", ""]
    out += ["## Tempo and metre", "", f"- Tempo: {info['tempo']}", f"- Signature: {info['signature']}"]
    if info.get("tempo_changes"):
        out.append("- Changes: " + ", ".join(f"bar {c['position'].split('.')[0]}: {c['bpm']}" for c in info["tempo_changes"][:20]))
    out.append("")
    if info.get("sections"):
        out += ["## Sections", "", _row("Cycle marker", "From", "To"), _row("---", "---", "---")]
        out += [_row(s["id"], s["start"], s["end"]) for s in info["sections"]]
        out.append("")
    if info.get("chords"):
        out += ["## Chord track", "", " | ".join(f"{str(c['position']).split('.')[0].strip()}: {c['chord']}"
                                                for c in info["chords"][:64]), ""]
    out += ["## Tracks", "", _row("Track", "Type", "Events", "Fader (dB)", "Pan", "Mute / solo", "Inserts", "Sends", "EQ",
                                  "Low / high cut"), _row(*["---"] * 10)]
    for t in info["tracks"]:
        inserts = ", ".join(f"{i['plugin']}{'' if i.get('on', True) else ' (off)'}{' (bypassed)' if i.get('bypass') else ''}"
                            for i in t.get("inserts", [])) or "-"
        sends = ", ".join(f"{s['destination']} {s['level']}" for s in t.get("sends", [])) or "-"
        eq = ", ".join(f"{b['band']}: {b['type']} {b['freq']} {b['gain']}" for b in t.get("eq", [])) or "-"
        cuts = t.get("cuts") or "-"
        flags = "/".join(x for x, on in (("M", t.get("mute")), ("S", t.get("solo"))) if on) or "-"
        out.append(_row(t["name"], t["type"], t.get("events") or "-", t.get("volume"), t.get("pan"), flags, inserts, sends,
                        eq, cuts))
    out.append("")
    if info.get("outputs"):
        out += ["## Outputs", ""]
        for o in info["outputs"]:
            ins = ", ".join(i["plugin"] for i in o.get("inserts", [])) or "no inserts"
            out.append(f"- {o['name']}: {o.get('volume')} ({ins})")
        out.append("")
    if info.get("mix"):
        m = info["mix"]
        if m.get("lufs") is None:
            out += ["## Mix", "", f"- Silent over {m.get('range')}", ""]
            return "\n".join(out)
        out += ["## Mix", "", f"- Loudness: {m.get('lufs')} LUFS, true peak {m.get('true_peak_dbtp')} dBTP, "
                f"loudness range {m.get('lra_lu')} LU", f"- Measured over: {m.get('range')}"]
        if m.get("regions"):
            out.append("- Energy by region: " + ", ".join(f"{k} {v} %" for k, v in m["regions"].items()))
        out.append("")
    return "\n".join(out)


class ReportOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps

        self.pm = pm
        self.arr = ArrangementOps(pm)
        self.Error = self.arr.Error

    def gather(self, chords: bool = True, mix: bool = False, start: Any = None, end: Any = None) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        read = self.arr.read(notes="none", markers=True)
        info: dict[str, Any] = {"project": read.get("project"), "when": time.strftime("%Y-%m-%d %H:%M"),
                                "tempo": read.get("tempo_bpm"), "signature": read.get("time_signature"),
                                "tempo_changes": read.get("tempo_changes") or [],
                                "sections": read.get("cycle_markers") or []}
        if chords:
            try:
                from cubase_ai_bridge.chords import ChordTrackOps

                info["chords"] = ChordTrackOps(self.pm).read().get("chords", [])
            except Exception as e:  # noqa: BLE001 - no chord track is no failure of the report
                info["chords_note"] = str(e)
        listed = ops.list_channels()
        events = {}
        for t in read.get("tracks", []):
            clips = t.get("clips") or []
            if clips:
                bar = lambda pos: str(pos).split(".")[0].strip()  # noqa: E731
                events[t["name"]] = f"{len(clips)} (bar {bar(clips[0]['start'])}-{bar(clips[-1].get('end') or clips[-1]['start'])})"
        tracks = []
        d = ops.direct
        for t in listed["tracks"]:
            row: dict[str, Any] = {"name": t["name"], "type": t.get("type"), "events": events.get(t["name"]), "volume": t.get("volume"),
                                   "pan": t.get("pan"), "mute": t.get("mute"), "solo": t.get("solo")}
            if d is not None and t.get("type") not in ("midi",):
                try:
                    st = ops.strip.read(t["name"])
                    row["sends"] = st.get("sends", [])
                    eq = st.get("eq") or {}
                    row["eq"] = [b for b in eq.get("bands", []) if b.get("on")]
                    pf = st.get("pre_filter") or {}
                    cuts = [f"{k.replace('_', ' ')} {v['freq']}" for k, v in pf.items() if isinstance(v, dict) and v.get("on")]
                    row["cuts"] = ", ".join(cuts) or None
                    row["inserts"] = ops.list_inserts(t["name"]).get("inserts", [])
                except Exception:  # noqa: BLE001 - a channel that will not read stays in the list without detail
                    pass
            tracks.append(row)
        info["tracks"] = tracks
        outs = []
        for o in listed.get("outputs", []):
            row = {"name": o["name"], "volume": o.get("volume")}
            try:
                row["inserts"] = ops.list_inserts("master" if o.get("position") == 1 else o["name"]).get("inserts", [])
            except Exception:  # noqa: BLE001
                pass
            outs.append(row)
        info["outputs"] = outs
        if mix:
            from cubase_ai_bridge.mixcheck import MixCheckOps, profile

            mc = MixCheckOps(self.pm)
            folder = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
            folder.mkdir(parents=True, exist_ok=True)
            exp = mc.media.export_mixdown(name=time.strftime("report_%H%M%S"), start=start, end=end, folder=str(folder),
                                          overwrite=True)
            try:
                p = profile(exp["file"])
                info["mix"] = {"lufs": p["lufs"], "true_peak_dbtp": p["true_peak_dbtp"], "lra_lu": p["lra_lu"],
                               "regions": p["regions_pct"],
                               "range": f"bar {start} to bar {end}" if start is not None else "the cycle"}
            finally:
                try:
                    Path(exp["file"]).unlink()
                except OSError:
                    pass
        return info

    def run(self, chords: bool = True, mix: bool = False, start: Any = None, end: Any = None,
            path: str | None = None) -> dict[str, Any]:
        t0 = time.monotonic()
        info = self.gather(chords, mix, start, end)
        text = render(info)
        target = Path(path).expanduser() if path else Path(self.pm.project_folder()) / f"{info['project']}_report_{time.strftime('%Y%m%d-%H%M')}.md"
        target.write_text(text, encoding="utf-8")
        return {"ok": True, "verified": target.is_file(), "file": str(target), "tracks": len(info["tracks"]),
                "sections": len(info.get("sections") or []), "chords": len(info.get("chords") or []),
                **({"mix": info["mix"]} if info.get("mix") else {}), "took_s": round(time.monotonic() - t0, 1)}
