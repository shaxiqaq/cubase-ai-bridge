"""
A song set up in one call: tempo and metre, the tracks (with an instrument each where given), the sections as named
cycle markers laid end to end (bar 1 on), and optionally a reverb FX channel the listed tracks send to - last,
since routing to it reopens the project. Markers are added without reading the arrangement between them; one read
at the end checks them all.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

TRACK_TYPES = ("audio", "instrument", "midi", "group", "fx")


def plan_sections(sections: list[Any], start_bar: int = 1) -> list[dict[str, Any]]:
    """[{name, bars}] or ['Intro:4', 'Verse:8'] -> [{name, from_bar, to_bar}] end to end."""
    out = []
    bar = int(start_bar)
    for i, item in enumerate(sections):
        if isinstance(item, str):
            name, _, n = item.partition(":")
            spec = {"name": name.strip(), "bars": n.strip() or "4"}
        else:
            spec = dict(item)
        try:
            bars = int(spec.get("bars", 4))
        except (TypeError, ValueError):
            raise ValueError(f"section {i + 1}: bars is a whole number") from None
        if not 1 <= bars <= 256 or not str(spec.get("name", "")).strip():
            raise ValueError(f"section {i + 1}: a name and 1..256 bars, e.g. {{'name': 'Verse', 'bars': 8}} or 'Verse:8'")
        out.append({"name": str(spec["name"]).strip(), "from_bar": bar, "to_bar": bar + bars - 1})
        bar += bars
    return out


class SetupOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.structure import StructureOps

        self.pm = pm
        self.st = StructureOps(pm)
        self.Error = self.st.Error

    def run(self, tempo: float | None = None, signature: str | None = None, sections: list[Any] | None = None,
            tracks: list[Any] | None = None, reverb: Any = None, dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.structure import _state

        try:
            secs = plan_sections(sections or [])
        except ValueError as e:
            raise self.Error(str(e)) from None
        want_tracks = []
        for i, t in enumerate(tracks or []):
            spec = {"name": t} if isinstance(t, str) else dict(t)
            kind = str(spec.get("type", "instrument" if spec.get("instrument") else "audio"))
            if kind not in TRACK_TYPES or not str(spec.get("name", "")).strip():
                raise self.Error(f"track {i + 1}: a name and a type ({', '.join(TRACK_TYPES)})")
            want_tracks.append({"name": str(spec["name"]).strip(), "type": kind, "instrument": spec.get("instrument")})
        rv = None
        if reverb:
            rv = reverb if isinstance(reverb, dict) else {"from": reverb}
            senders = rv.get("from") or []
            if isinstance(senders, str):
                senders = [senders]
            rv = {"name": rv.get("name", "Reverb"), "plugin": rv.get("plugin"), "from": list(senders),
                  "level_db": float(rv.get("level_db", -12.0))}
            if not rv["from"]:
                raise self.Error("reverb needs from=[tracks that send to it]")
        result: dict[str, Any] = {"tempo": tempo, "signature": signature, "sections": secs, "tracks": want_tracks,
                                  **({"reverb": rv} if rv else {})}
        if dry_run:
            return {**result, "ok": True, "dry_run": "planned only; nothing was changed"}
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        steps: list[str] = []
        if tempo is not None or signature is not None:
            from cubase_ai_bridge.mastertrack import MasterTrackOps

            r = MasterTrackOps(self.pm).write(tempo, signature, "replace", False, True)
            steps.append(f"tempo / metre set (verified: {r.get('verified')})")
        made = []
        existing = {c["name"] for c in self.st.compose._mixer(ops)}
        for t in want_tracks:
            if t["name"] in existing:
                steps.append(f"{t['name']!r} exists: left as it is")
                continue
            self.pm.add_track(t["type"], t["name"])
            row = {"name": t["name"], "type": t["type"]}
            if t["instrument"]:
                try:  # an instrument that is not there leaves the track empty; the rest of the song still gets set up
                    loaded = ops.load_plugin(t["name"], t["instrument"], "instrument")
                    row["instrument"] = loaded.get("plugin") if loaded.get("ok") else f"not loaded: {loaded.get('error')}"
                except Exception as e:  # noqa: BLE001
                    row["instrument"] = f"not loaded: {e}"
                if str(row["instrument"]).startswith("not loaded"):
                    result.setdefault("warnings", []).append(f"{t['name']}: instrument {row['instrument']}")
            made.append(row)
        if made:
            steps.append(f"{len(made)} track(s) added")
        tempo_map = None
        if secs:
            tr0 = ops.transport()
            tempo_map, _ = self.st.arr.tempo_map(ops)
            try:
                for sec in secs:
                    a, b = tempo_map.bar_start(sec["from_bar"]), tempo_map.bar_start(sec["to_bar"] + 1)
                    self.st._locators(ops, tempo_map, a, b)
                    self.st._name_marker(ops, "Marker/Add and Edit Cycle Marker", sec["name"])
                    time.sleep(0.2)
            finally:
                ops.set_transport(position=tr0["position"], cycle_left=tr0["cycle_left"], cycle_right=tr0["cycle_right"])
            steps.append(f"{len(secs)} named cycle markers")
            read = self.st._read()
            got = sorted(_state(read, self.st.arr.last_tempo)["cycles"])
            want = [(tempo_map.bar_start(s["from_bar"]), tempo_map.bar_start(s["to_bar"] + 1)) for s in secs]
            missing = [s["name"] for s, w in zip(secs, want) if w not in got]
            result["markers_verified"] = not missing
            if missing:
                result["markers_missing"] = missing
        if rv:
            first, rest = rv["from"][0], rv["from"][1:]
            bus = self.pm.create_bus(first, "fx", rv["name"], rv["plugin"], None, rv["level_db"], None)
            bus_name = bus.get("bus") or rv["name"]
            steps.append(f"FX channel {bus_name!r} fed by {first!r}")
            if rest:
                from cubase_ai_bridge.projectfile import RoutingOps

                changes = [{"channel": n, "send": 1, "to": bus_name, "level_db": rv["level_db"]} for n in rest]
                routed = RoutingOps(self.pm).route(changes, True, False)
                steps.append(f"sends from {', '.join(rest)} (project reopened: {routed.get('ok')})")
                if not self.pm.desk.project_windows():
                    result.update(ok=False, made=made, steps=steps, error="the project did not open again after the "
                                  "routing (the file is saved; open it with cubase_open_project)", routing=routed)
                    return result
        result.update(ok=result.get("markers_verified", True), made=made, steps=steps,
                      took_s=round(time.monotonic() - t0, 1))
        return result
