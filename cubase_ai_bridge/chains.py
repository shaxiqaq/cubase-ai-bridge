"""
Effect chains: the insert plug-ins of a channel with every parameter value (and optionally the channel's
pre-filter and EQ, and its instrument), saved as a template and applied to other channels - or copied straight
from one channel to another. Cubase's own FX-chain presets load through a custom-drawn browser; this goes through
direct access: the plug-ins are loaded into free slots in order and their parameters written by tag (twice:
some parameters move others), then read back.

Templates: %LOCALAPPDATA%/CubaseAIBridge/chains/<name>.json. A plug-in whose sound lives outside its parameters
(samplers, loaded files, internal programs) comes back with its parameters but not that content.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

FORMAT = 1
READ_ONLY = re.compile(r"(?i)\bvu\b|meter|gain\s*red|reduction|\bmax\b|peak|clip|reset|analysis|\bin(put)?\s*vu|out(put)?\s*vu|"
                       r"level\s*display|^gr\b|latency")
TOLERANCE = 1e-4
SLOT_ON, SLOT_BYPASS = 4098, 4102
HOST_TAGS = 0x40000000  # parameters from here on are Cubase's own (bypass, program change, 'Internal')


def folder() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CubaseAIBridge" / "chains"
    base.mkdir(parents=True, exist_ok=True)
    return base


def safe(name: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(name)).strip(" .")
    if not s:
        raise ValueError("give a chain name")
    return s


def writable(title: str) -> bool:
    return not READ_ONLY.search(title or "")


class ChainOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.Error = ProjectError

    # ------------------------------------------------------------- capture --

    def _plugin(self, d: Any, obj: int) -> dict[str, Any]:
        rows = d.pack([obj], titles=True).get(obj, [])
        return {str(r["tag"]): [r["p"], r.get("title", "")] for r in rows}

    def capture(self, ops: Any, channel: Any, strip: bool = False, instrument: bool = False) -> dict[str, Any]:
        d = ops.direct
        ref, cid, slots = d._channel(channel)
        vendor = lambda s: d._vendor(s["uid"], s["id"], "instrument" if s["slot"] == "instrument" else None)  # noqa: E731
        chain = []
        for s in slots:
            if not s["plugin"]:
                continue
            _, on = d._slot_flag(s["id"], 0)
            bypass = float(d.call("getParameterProcessValue", s["id"], SLOT_BYPASS)) >= 0.5
            chain.append({"slot": s["slot"], "plugin": s["plugin"], "vendor": vendor(s), "uid": s["uid"], "on": on,
                          "bypass": bypass, "params": self._plugin(d, s["plugin_id"])})
        out: dict[str, Any] = {"format": FORMAT, "from": ref.name, "saved": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                               "inserts": chain}
        if instrument:
            inst = d.instrument_slot(cid)
            if inst and inst.get("plugin"):
                out["instrument"] = {"plugin": inst["plugin"], "vendor": vendor(inst), "uid": inst["uid"],
                                     "params": self._plugin(d, inst["plugin_id"])}
        if strip:
            from cubase_ai_bridge.snapshot import SnapshotOps

            objs = {k: r for k, r, _ in SnapshotOps._objects(d, cid) if k == "filter" or (k.startswith("strip/") and k.endswith("/module"))}
            out["strip"] = {k: {"tname": r["tname"], "title": r["title"], "params": self._plugin(d, r["id"])} for k, r in objs.items()}
        return out

    # --------------------------------------------------------------- apply --

    def _write(self, d: Any, obj: int, params: dict[str, list[Any]]) -> dict[str, Any]:
        """Write the writable parameters that differ, read back, write what still differs (linked parameters
        settle), compare. Host-defined parameters (tags from 0x40000000: bypass, program, 'Internal') are left
        alone - writing one reset others (an instrument's output volume went to 0)."""
        todo = {int(t): float(v) for t, (v, title) in params.items() if writable(title) and int(t) < HOST_TAGS}

        def current() -> dict[int, float]:
            return {int(r["tag"]): float(r["p"]) for r in d.pack([obj]).get(obj, [])}

        written = 0
        for _ in range(2):
            now = current()
            diff = {t: v for t, v in todo.items() if now.get(t) is None or abs(now[t] - v) > TOLERANCE}
            for tag, value in diff.items():
                try:
                    d.call("setParameterProcessValue", obj, tag, value)
                    written += 1
                except Exception:  # noqa: BLE001 - a parameter that refuses writes
                    pass
            if not diff:
                break
        now = current()
        off = [(tag, value, now.get(tag)) for tag, value in todo.items()
               if now.get(tag) is None or abs(now[tag] - value) > TOLERANCE]
        return {"parameters": len(todo), "written": written, "differ": len(off),
                "first_differences": [{"tag": t, "want": round(float(w), 4), "got": None if g is None else round(float(g), 4),
                                       "title": params[str(t)][1]} for t, w, g in off[:8]]}

    def apply(self, ops: Any, channel: Any, chain: dict[str, Any], replace: bool = False) -> dict[str, Any]:
        d = ops.direct
        ref, cid, slots = d._channel(channel)
        used = [s for s in slots if s["plugin"]]
        if used and not replace:
            free = sum(1 for s in slots if not s["plugin"])
            if free < len(chain.get("inserts", [])):
                raise self.Error(f"{ref.name!r} has {free} free insert slots for {len(chain['inserts'])} plug-ins "
                                 "(replace=true clears the inserts first)")
        steps = []
        if replace:
            for s in used:
                ops.remove_plugin(ref.name, s["slot"])
            steps.append(f"removed {len(used)} insert(s)")
        report = []
        for item in chain.get("inserts", []):
            loaded = ops.load_plugin(ref.name, item["plugin"], None, item.get("vendor"))
            if not loaded.get("ok"):
                report.append({"plugin": item["plugin"], "ok": False, "error": loaded.get("error")})
                continue
            slot = next(s for s in d.insert_slots(cid) if s["slot"] == loaded["slot"])
            if slot["uid"] != item["uid"]:
                report.append({"plugin": item["plugin"], "ok": False, "error": f"loaded {slot['plugin']} (another UID)"})
                continue
            res = self._write(d, slot["plugin_id"], item["params"])
            d.call("setParameterProcessValue", slot["id"], SLOT_BYPASS, 1.0 if item.get("bypass") else 0.0)
            if item.get("on") is False:
                d.call("setParameterProcessValue", slot["id"], SLOT_ON, 0.0)
            report.append({"plugin": item["plugin"], "slot": slot["slot"], "ok": res["differ"] == 0, **res})
        if chain.get("instrument"):
            inst = chain["instrument"]
            cur = d.instrument_slot(cid)
            if cur is None:
                report.append({"plugin": inst["plugin"], "ok": False, "error": f"{ref.name!r} has no instrument slot"})
            else:
                if cur.get("uid") != inst["uid"]:
                    loaded = ops.load_plugin(ref.name, inst["plugin"], "instrument", inst.get("vendor"), True)
                    if not loaded.get("ok"):
                        report.append({"plugin": inst["plugin"], "ok": False, "error": loaded.get("error")})
                    cur = d.instrument_slot(cid)
                if cur and cur.get("uid") == inst["uid"]:
                    res = self._write(d, cur["plugin_id"], inst["params"])
                    report.append({"plugin": inst["plugin"], "slot": "instrument", "ok": res["differ"] == 0, **res})
        if chain.get("strip"):
            from cubase_ai_bridge.snapshot import SnapshotOps

            here = {k: r for k, r, _ in SnapshotOps._objects(d, cid)}
            for k, saved in chain["strip"].items():
                r = here.get(k)
                if r is None or r["tname"] != saved["tname"]:
                    report.append({"strip": k, "ok": False, "error": "this channel has no such strip module loaded"})
                    continue
                res = self._write(d, r["id"], saved["params"])
                report.append({"strip": k, "ok": res["differ"] == 0, **res})
        return {"channel": ref.name, "steps": steps, "applied": report,
                "ok": all(r.get("ok") for r in report) if report else True}

    # ---------------------------------------------------------------- tool --

    def run(self, action: str, channel: Any = None, name: str | None = None, from_channel: Any = None,
            strip: bool = False, instrument: bool = False, replace: bool = False, overwrite: bool = False) -> dict[str, Any]:
        if action == "list":
            rows = []
            for p in sorted(folder().glob("*.json")):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                rows.append({"name": p.stem, "from": data.get("from"), "saved": data.get("saved"),
                             "inserts": [i["plugin"] for i in data.get("inserts", [])],
                             **({"instrument": data["instrument"]["plugin"]} if data.get("instrument") else {})})
            return {"ok": True, "chains": rows, "folder": str(folder())}
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("effect chains need Cubase 15.0.20+ (direct access)")
        t0 = time.monotonic()
        if action == "save":
            if channel is None or not name:
                raise self.Error("save needs channel and name")
            path = folder() / f"{safe(name)}.json"
            if path.exists() and not overwrite:
                raise self.Error(f"chain {name!r} exists; pass overwrite=true to replace it")
            chain = self.capture(ops, channel, strip, instrument)
            if not chain["inserts"] and not chain.get("instrument") and not chain.get("strip"):
                raise self.Error("nothing to save: the channel has no insert plug-ins")
            path.write_text(json.dumps(chain, ensure_ascii=False, indent=1), encoding="utf-8")
            return {"ok": True, "name": name, "file": str(path), "inserts": [i["plugin"] for i in chain["inserts"]],
                    "parameters": sum(len(i["params"]) for i in chain["inserts"]), "took_s": round(time.monotonic() - t0, 1)}
        if action in ("apply", "copy"):
            if channel is None:
                raise self.Error(f"{action} needs channel (the target)")
            if action == "copy":
                if from_channel is None:
                    raise self.Error("copy needs from_channel")
                chain = self.capture(ops, from_channel, strip, instrument)
            else:
                if not name:
                    raise self.Error("apply needs the chain's name (cubase_fx_chain action='list')")
                path = folder() / f"{safe(name)}.json"
                if not path.is_file():
                    raise self.Error(f"no chain {name!r}", [p.stem for p in folder().glob("*.json")])
                chain = json.loads(path.read_text(encoding="utf-8"))
            result = self.apply(ops, channel, chain, replace)
            result["took_s"] = round(time.monotonic() - t0, 1)
            return result
        raise self.Error("action is save, apply, copy or list")
