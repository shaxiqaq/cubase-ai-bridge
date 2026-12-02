"""
Delays (and reverb pre-delays) in time with the song (cubase_sync_delay): a note value ('1/8.', '1/4', '1/8T') set on
a delay insert - through the plug-in's own tempo sync where it has one (Steinberg StereoDelay / PingPongDelay /
MonoDelay: TempoSync + SyncNote; ValhallaDelay: Sync = Note / Dotted / Triplet + Note), else as milliseconds at the
project tempo on its delay-time parameter; a reverb's pre-delay likewise. Feedback and mix can be set in the same
call. Every value is read back.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

NOTE = re.compile(r"^\s*1\s*/\s*(1|2|4|8|16|32|64)\s*([.dDtT]?)\s*$")


def parse_note(text: str) -> tuple[int, str]:
    """'1/8.' -> (8, 'dotted'), '1/8T' -> (8, 'triplet'), '1/4' -> (4, 'plain')."""
    m = NOTE.match(str(text))
    if not m:
        raise ValueError(f"note {text!r}: 1/1 .. 1/64, '.' (or D) for dotted, T for triplet - e.g. '1/8.', '1/4', '1/16T'")
    kind = {".": "dotted", "d": "dotted", "t": "triplet"}.get(m.group(2).lower(), "plain")
    return int(m.group(1)), kind


def note_ms(text: str, bpm: float) -> float:
    den, kind = parse_note(text)
    ms = 60000.0 / bpm * 4.0 / den
    return ms * (1.5 if kind == "dotted" else 2 / 3 if kind == "triplet" else 1.0)


def steinberg_option(text: str) -> str:
    den, kind = parse_note(text)
    return f"1 / {den}" + {"dotted": " D", "triplet": " T"}.get(kind, "")


def valhalla_options(text: str) -> tuple[str, str]:
    den, kind = parse_note(text)
    return {"dotted": "Dotted", "triplet": "Triplet"}.get(kind, "Note"), f"1/{den}"


class DelaySyncOps:
    def __init__(self, pm: "ProjectOps") -> None:
        self.pm = pm

    def run(self, track: str, note: str = "1/8.", insert: Any = None, right_note: str | None = None,
            feedback_pct: float | None = None, mix_pct: float | None = None, bar: int = 1) -> dict[str, Any]:
        from cubase_ai_bridge.arrangement import ArrangementOps
        from cubase_ai_bridge.ops import OpError

        for n in [note] + ([right_note] if right_note else []):
            try:
                parse_note(n)
            except ValueError as e:
                raise OpError(str(e)) from None
        self.pm.guard_single_project()
        ops = self.pm._ops()
        d = ops.direct
        if d is None:
            raise OpError("syncing a delay needs Cubase 15.0.20+ (direct access)")
        ref = ops.resolve(track)
        cid = d.channel_id(ref)
        slots = [s for s in d.insert_slots(cid) if s["plugin"]]
        if insert is None:
            slot = next((s for s in slots if re.search(r"delay|echo|verb|rever|room|hall|plate", s["plugin"], re.I)), None)
            if slot is None:
                raise OpError(f"{ref.name!r} has no delay / reverb insert: load one (cubase_load_plugin) or name it",
                              [s["plugin"] for s in slots])
        elif isinstance(insert, int) or str(insert).isdigit():
            slot = next((s for s in slots if s["slot"] == int(insert)), None)
        else:
            slot = next((s for s in slots if str(insert).casefold() in s["plugin"].casefold()), None)
        if slot is None:
            raise OpError(f"no insert {insert!r} on {ref.name!r}", [s["plugin"] for s in slots])
        pid = slot["plugin_id"]
        tm, _ = ArrangementOps(self.pm).tempo_map(ops)
        bpm = round(tm.bpm_at(tm.bar_start(int(bar))), 3)
        params = {p["title"]: p for p in d.params(pid)}
        changes: dict[str, Any] = {}

        def put(title: str, value: Any, choice: bool = False) -> None:
            p = params[title]
            ok, method = d.write_value(pid, int(p["tag"]), value, choice=choice)
            now = next((q["d"] for q in d.params(pid) if q["tag"] == p["tag"]), None)
            changes[title] = {"ok": bool(ok), "now": now, "want": value}

        notes = [note, right_note or note]
        how = None
        sync_pairs = [(f"TempoSync{i}", f"SyncNote{i}") for i in ("", "1", "2")]
        steinberg = [(s, n) for s, n in sync_pairs if s in params and n in params]
        if steinberg:
            how = "the plug-in's tempo sync"
            for k, (s, n) in enumerate(steinberg):
                put(s, "On", True)
                put(n, steinberg_option(notes[min(k, 1)]), True)
        elif "DelayLSync" in params and "DelayLNote" in params:
            how = "the plug-in's tempo sync"
            for k, side in enumerate(("L", "R")):
                if f"Delay{side}Sync" in params:
                    mode, val = valhalla_options(notes[k])
                    put(f"Delay{side}Sync", mode, True)
                    put(f"Delay{side}Note", val, True)
        else:
            ms_params = [t for t, p in params.items() if str(p.get("d", "")).strip().endswith("ms")
                         and re.search(r"pre.?delay|delay|time", t, re.I) and not re.search(r"spread|mod|lfo", t, re.I)]
            pre = [t for t in ms_params if re.search(r"pre", t, re.I)]
            target = pre[:1] if pre else ms_params[:2]
            if not target:
                raise OpError(f"{slot['plugin']}: no tempo sync and no delay time in ms found",
                              sorted(params)[:40])
            how = "milliseconds at the project tempo" + (" (pre-delay)" if pre else "")
            for k, t in enumerate(target):
                put(t, round(note_ms(notes[min(k, 1)], bpm), 1))
        if feedback_pct is not None:
            fb = [t for t in params if re.match(r"(?i)feedback", t)]
            for t in fb[:2]:
                put(t, float(feedback_pct))
        if mix_pct is not None:
            mx = [t for t in params if re.match(r"(?i)mix\d?$|^mix$|wet", t)]
            for t in mx[:2]:
                put(t, float(mix_pct))
        ok = all(c["ok"] for c in changes.values())
        return {"ok": True, "verified": ok, "track": ref.name, "insert": {"slot": slot["slot"], "plugin": slot["plugin"]},
                "bpm": bpm, "note": note, **({"right_note": right_note} if right_note else {}),
                "ms": round(note_ms(note, bpm), 1), "how": how, "changes": changes}
