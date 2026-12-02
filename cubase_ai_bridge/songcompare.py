"""
This song against a reference, as an arranger compares them: the form side by side, how far the sections spread
in loudness, how much the main section (the loudest recurring letter) lifts over what comes before it, how the
brightness moves, section lengths, overall level, tempo and key - with the differences that matter worded.
"""

from __future__ import annotations

from typing import Any

LIFT_GAP_LU = 1.5
SPAN_GAP_LU = 3.0
BRIGHT_GAP = 0.15


def main_letter(sections: list[dict[str, Any]]) -> str | None:
    """The loudest letter that comes back (marks ignored); else the loudest one."""
    by: dict[str, list[float]] = {}
    for s in sections:
        if s.get("lufs") is None or s["label"] == "-":
            continue
        by.setdefault(s["label"].rstrip("'"), []).append(s["lufs"])
    if not by:
        return None
    recurring = {k: v for k, v in by.items() if len(v) > 1} or by
    return max(recurring, key=lambda k: sum(recurring[k]) / len(recurring[k]))


def profile(m: dict[str, Any]) -> dict[str, Any]:
    secs = [s for s in m["sections"] if s.get("lufs") is not None and s["label"] != "-"]
    out: dict[str, Any] = {"form": m["form"], "sections": len(m["sections"]),
                           "bars": m["bars"], "tempo": (m.get("tempo") or {}).get("bpm"),
                           "key": (m.get("key") or {}).get("key"), "song_lufs": m.get("song_lufs")}
    if not secs:
        return out
    louds = [s["lufs"] for s in secs]
    out["span_lu"] = round(max(louds) - min(louds), 1)
    lead = main_letter(m["sections"])
    out["main_letter"] = lead
    first = next((i for i, s in enumerate(m["sections"]) if s["label"].rstrip("'") == lead and s.get("lufs") is not None), None)
    if first is not None:
        before = next((s for s in reversed(m["sections"][:first]) if s.get("lufs") is not None and s["label"] != "-"), None)
        if before is not None:
            out["lift_lu"] = round(m["sections"][first]["lufs"] - before["lufs"], 1)
        out["main_first_bar"] = m["sections"][first]["bars"][0]
    cents = [s["centroid_hz"] for s in secs if s.get("centroid_hz")]
    if cents:
        out["brightness_spread"] = round((max(cents) - min(cents)) / (sum(cents) / len(cents)), 2)
    out["section_lengths"] = [s["length_bars"] for s in m["sections"]]
    return out


def compare(mine: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    a, b = profile(mine), profile(ref)
    findings: list[str] = []
    if a.get("lift_lu") is not None and b.get("lift_lu") is not None and b["lift_lu"] - a["lift_lu"] >= LIFT_GAP_LU:
        findings.append(f"the main section ({a.get('main_letter')}) lifts {a['lift_lu']:+.1f} LU over the section before it; "
                        f"the reference's lifts {b['lift_lu']:+.1f} LU - thin what comes before it or add to it")
    if a.get("span_lu") is not None and b.get("span_lu") is not None:
        if b["span_lu"] - a["span_lu"] >= SPAN_GAP_LU:
            findings.append(f"the sections spread {a['span_lu']:.1f} LU in loudness, the reference's {b['span_lu']:.1f}: "
                            "the song is flatter - a sparser intro / break, a fuller main section")
        elif a["span_lu"] - b["span_lu"] >= SPAN_GAP_LU:
            findings.append(f"the sections spread {a['span_lu']:.1f} LU, the reference's only {b['span_lu']:.1f}: "
                            "the quiet parts may drop out on small speakers")
    if a.get("brightness_spread") is not None and b.get("brightness_spread") is not None and \
            b["brightness_spread"] - a["brightness_spread"] >= BRIGHT_GAP:
        findings.append("the reference changes brightness more between sections (filtering, adding / removing top "
                        "end); here the colour stays the same")
    if a.get("main_first_bar") and b.get("main_first_bar") and b.get("tempo") and a.get("tempo"):
        sa = (a["main_first_bar"] - 1) * 4 * 60 / a["tempo"]
        sb = (b["main_first_bar"] - 1) * 4 * 60 / b["tempo"]
        if sa - sb >= 15:
            findings.append(f"the main section first arrives after {sa:.0f} s, in the reference after {sb:.0f} s")
    if a.get("song_lufs") is not None and b.get("song_lufs") is not None and abs(a["song_lufs"] - b["song_lufs"]) >= 3:
        findings.append(f"overall level {a['song_lufs']:.1f} vs {b['song_lufs']:.1f} LUFS (before mastering that is expected)")
    if len(a.get("section_lengths", [])) and len(b.get("section_lengths", [])) and \
            len(set(a["section_lengths"])) == 1 and len(set(b["section_lengths"])) > 1:
        findings.append("every section here has the same length; the reference varies them")
    return {"this_song": a, "reference": b, "findings": findings or ["no big difference in form or dynamics"]}
