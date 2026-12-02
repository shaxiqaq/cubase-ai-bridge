"""
Front to back (cubase_reverb_depth): one reverb, every track sent to it by how far back it should sit -

- dry (no send): kick, bass, sub, 808 - the low end stays tight;
- front (-24 dB): the lead vocal and the snap of the kit (snare, hats);
- middle (-16 dB): everything else (keys, guitars, backing vocals, synths, percussion);
- back (-9 dB): pads, strings, choirs, ambiences, FX;

`layers` overrides any track ({'Gtr': 'back'}); levels can be given per layer. The reverb is the FX channel already
holding a reverb insert (or `reverb`), else a new FX channel 'Reverb' (with `plugin`, or the one Cubase's Add FX
Track dialog offers). Sends that exist get their level; tracks without one are routed in one go (project file patch,
the project saved and reopened). Its pre-delay is set to a note value at the song's tempo (`predelay`, '1/64' -
the dry attack before the room: closer without being wetter). Every send read back.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

LEVELS = {"dry": None, "front": -24.0, "middle": -16.0, "back": -9.0}
DRY = re.compile(r"kick|\bbd\b|bass|\bsub\b|808|底鼓|贝斯", re.I)
FRONT = re.compile(r"lead|vocal|vox|主唱|人声|snare|\bsn\b|军鼓|hat|\bhh\b", re.I)
BACK = re.compile(r"pad|string|choir|atmo|ambien|\bfx\b|drone|swell|铺底|弦乐|合唱|氛围|音效", re.I)
REVERB_PLUGINS = re.compile(r"rever|room|(?<![a-z])hall|plate|verb|valhalla(room|vintage|plate|shimmer|supermassive)|"
                            r"seventh|pro-r|raum|spring|chamber", re.I)


def layer_of(name: str) -> str:
    if DRY.search(name):
        return "dry"
    if BACK.search(name):
        return "back"
    if FRONT.search(name):
        return "front"
    return "middle"


def plan(names: list[str], layers: dict[str, str] | None = None,
         levels: dict[str, float | None] | None = None) -> dict[str, dict[str, Any]]:
    """{track: {layer, level_db (None: no send), why}}."""
    lv = {**LEVELS, **(levels or {})}
    out = {}
    for n in names:
        given = (layers or {}).get(n)
        if given is not None and given not in LEVELS:
            raise ValueError(f"layer for {n!r} is one of {', '.join(LEVELS)}")
        layer = given or layer_of(n)
        out[n] = {"layer": layer, "level_db": lv[layer], "why": "as asked" if given else "by name"}
    return out


class DepthOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.compose import ComposeOps

        self.pm = pm
        self.compose = ComposeOps(pm)
        self.Error = self.compose.Error

    def _find_reverb(self, ops: Any, mixer: list[dict[str, Any]], wanted: str | None) -> str | None:
        fx = [c for c in mixer if c["type"] in ("fx", "group")]
        if wanted:
            hit = next((c for c in fx if c["name"] == wanted), None)
            if hit is None:
                raise self.Error(f"no FX channel {wanted!r}", [c["name"] for c in fx])
            return hit["name"]
        for c in fx:
            try:
                inserts = ops.list_inserts(c["name"]).get("inserts", [])
            except Exception:  # noqa: BLE001 - a channel that does not list stays out
                continue
            if any(REVERB_PLUGINS.search(str(i.get("plugin", ""))) for i in inserts):
                return c["name"]
        return None

    def run(self, tracks: list[str] | None = None, layers: dict[str, str] | None = None,
            levels: dict[str, float | None] | None = None, reverb: str | None = None, plugin: str | None = None,
            predelay: str | None = "1/64", dry_run: bool = False) -> dict[str, Any]:
        from cubase_ai_bridge.protocol import parse_number

        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        mixer = self.compose._mixer(ops)
        names = [c["name"] for c in mixer if c["type"] in ("audio", "instrument", "sampler") and c["name"]]
        if tracks:
            names = [n for n in names if n in tracks]
        if not names:
            raise self.Error("no audio / instrument track to place")
        try:
            placed = plan(names, layers, levels)
        except ValueError as e:
            raise self.Error(str(e)) from None
        bus = self._find_reverb(ops, mixer, reverb)
        result: dict[str, Any] = {"reverb": bus or "a new FX channel 'Reverb'", "tracks": placed}
        if dry_run:
            return {**result, "ok": True, "dry_run": "planned only; nothing was changed", "took_s": round(time.monotonic() - t0, 1)}
        steps: list[str] = []
        wet = [n for n, r in placed.items() if r["level_db"] is not None]
        if bus is None:
            if not wet:
                raise self.Error("every track is dry: no reverb to make")
            first = wet[0]
            made = self.pm.create_bus(first, "fx", "Reverb", plugin, None, placed[first]["level_db"], None)
            if not made.get("ok"):
                raise self.Error("the reverb channel could not be made", made)
            bus = made.get("bus") or "Reverb"
            steps.append(f"FX channel {bus!r} made ({made.get('effect') or 'no effect'}), fed by {first!r}")
            ops = self.pm._ops()
        strip = ops.strip
        to_route = []
        for n, r in placed.items():
            sends = strip.sends(n)
            mine = next((s for s in sends if (s.get("destination") or "") == bus), None)
            if r["level_db"] is None:
                if mine is not None and mine.get("on"):
                    strip.set_send(n, mine["send"], on=False)
                    r["send"] = "switched off"
                continue
            if mine is not None:
                strip.set_send(n, mine["send"], level_db=r["level_db"])
                r["send"] = f"send {mine['send']}"
                continue
            free = next((s for s in sends if not s.get("destination")), None)
            if free is None:
                r["send"] = "no free send slot"
                continue
            to_route.append({"channel": n, "send": free["send"], "to": bus, "level_db": r["level_db"]})
            r["send"] = f"send {free['send']} (routed)"
        if to_route:
            from cubase_ai_bridge.projectfile import RoutingOps

            routed = RoutingOps(self.pm).route(to_route, True, False)
            steps.append(f"{len(to_route)} send(s) routed to {bus!r} (project saved and reopened: {routed.get('ok')})")
            if not self.pm.desk.project_windows():
                return {**result, "ok": False, "steps": steps, "routing": routed,
                        "error": "the project did not open again after the routing (it is saved: open it)"}
            ops = self.pm._ops()
            strip = ops.strip
            for c in to_route:  # the patch writes the level too; set it live once more to be sure
                mine = next((s for s in strip.sends(c["channel"]) if (s.get("destination") or "") == bus), None)
                if mine is not None:
                    strip.set_send(c["channel"], mine["send"], level_db=c["level_db"])
        if predelay:
            try:
                from cubase_ai_bridge.delaysync import DelaySyncOps

                pd = DelaySyncOps(self.pm).run(bus, predelay)
                result["predelay"] = {k: pd.get(k) for k in ("note", "ms", "how", "verified") if k in pd}
            except Exception as e:  # noqa: BLE001 - a reverb without a pre-delay parameter keeps its own
                result["predelay"] = {"skipped": str(e)}
        ok = True
        for n, r in placed.items():
            mine = next((s for s in strip.sends(n) if (s.get("destination") or "") == bus), None)
            if r["level_db"] is None:
                r["read_back"] = "no send" if mine is None or not mine.get("on") else f"on at {mine.get('level')}"
                ok &= mine is None or not mine.get("on")
            else:
                r["read_back"] = None if mine is None else {"on": mine.get("on"), "level": mine.get("level")}
                got = None if mine is None else parse_number(str(mine.get("level") or ""))
                ok &= mine is not None and bool(mine.get("on")) and got is not None and abs(got - r["level_db"]) <= 0.6
        return {**result, "reverb": bus, "steps": steps, "ok": True, "verified": bool(ok),
                "took_s": round(time.monotonic() - t0, 1)}
