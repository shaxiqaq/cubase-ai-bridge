"""
Mix snapshots: save, compare and restore the mix state of the open project.

A snapshot holds, for every channel of the mixer tree (all of them, not just the 64 in the bridge's
bank), the parameters of: the channel (volume, mute, solo ...), its panner, pre-filter, strip slots and
their modules, sends and their panners, insert slots and their plug-ins (name + UID) and the instrument
slot -- each as {tag: [value, display, title]}. Files: <project>/.ai_snapshots/<name>.json.

Restoring writes raw process values by tag, and only where they differ. It never writes routing (output,
send destinations), names, selection / record / monitor, a slot's 'edit' switch (that opens the plug-in
editor) or index parameters, and it does not load plug-ins: a slot whose plug-in (UID) differs from the
snapshot is reported and left alone.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

FOLDER = ".ai_snapshots"
FORMAT = 1
CHANNEL_TAGS = {1025, 1027, 1028, 1033}            # volume, mute, solo, solo defeat
SLOT_TAGS = {4098, 4102}                           # insert / strip / instrument slot: on, bypass (never 4101 'edit')
SEND_TAGS = {4096, 4097, 4098}                     # send: on, level, pre-fader (never 4099 destination)
SELECT_TAG = 4000
TOLERANCE = 1e-6
MAX_LISTED = 300


def _safe_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(".")
    if not cleaned:
        raise ValueError("snapshot name is empty")
    return cleaned


def _uid(row: dict[str, Any]) -> str:
    return row["uname"].rsplit("-", 1)[0]


class SnapshotOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.Error = ProjectError

    # ------------------------------------------------------------- capture --

    @staticmethod
    def _objects(d: Any, cid: int) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        """(key, row, extra) for every object of a channel that a snapshot keeps."""
        rows = d.tree(cid, depth=3, max_rows=600)
        kids = {}
        for r in rows:
            kids.setdefault(r["parent"], []).append(r)
        out: list[tuple[str, dict[str, Any], dict[str, Any]]] = [("channel", rows[0], {})]
        for top in kids.get(cid, []):
            name = top["uname"].strip().casefold()
            if name == "panner":
                out.append(("panner", top, {}))
                out += [(f"panner/{c['title']}", c, {}) for c in kids.get(top["id"], []) if c["npar"]]
            elif name == "inputfilter":
                out.append(("filter", top, {}))
            elif name in ("strips", "inserts", "sends"):
                label = {"strips": "strip", "inserts": "insert", "sends": "send"}[name]
                for n, slot in enumerate(kids.get(top["id"], []), 1):
                    out.append((f"{label}/{n}", slot, {}))
                    for c in kids.get(slot["id"], []):
                        if label == "send":
                            out.append((f"send/{n}/panner", c, {}))
                        else:
                            out.append((f"{label}/{n}/{'module' if label == 'strip' else 'plugin'}", c,
                                        {"name": c["title"], "uid": _uid(c)}))
            elif top["tname"] == "Slot":  # an instrument channel's instrument
                out.append(("instrument", top, {}))
                out += [("instrument/plugin", c, {"name": c["title"], "uid": _uid(c)}) for c in kids.get(top["id"], [])]
        return out

    def capture(self, ops: Any) -> dict[str, Any]:
        """The live mix state, with object IDs (`_id`) for restoring."""
        d = ops.direct
        root = int(d.call("getBaseObjectID"))
        channels, seen = [], {}
        layout = []
        for row in d.tree(root, depth=1, max_rows=2000)[1:]:
            seen[row["title"]] = seen.get(row["title"], 0) + 1
            key = row["title"] if seen[row["title"]] == 1 else f"{row['title']}#{seen[row['title']]}"
            layout.append((key, row, self._objects(d, row["id"])))
        ids = [r["id"] for _, _, objs in layout for _, r, _ in objs if r["npar"]]
        values = d.pack(ids)
        titles = self._titles(d, [(okey, r, extra) for _, _, objs in layout for okey, r, extra in objs if r["npar"]])
        for key, row, objs in layout:
            entry = {"key": key, "title": row["title"], "type": row["tname"], "objects": {}}
            for okey, r, extra in objs:
                names = titles.get(self._kind(okey, r, extra), {})
                params = {str(p["tag"]): [p["p"], p["d"], names.get(int(p["tag"]), "")] for p in values.get(r["id"], [])}
                entry["objects"][okey] = {**extra, "params": params, "_id": r["id"]}
            channels.append(entry)
        return {"format": FORMAT, "channels": channels}

    @staticmethod
    def _kind(okey: str, row: dict[str, Any], extra: dict[str, Any]) -> str:
        """Objects of one kind share parameter titles by tag: a plug-in (UID) or a mixer object type."""
        place = re.sub(r"\d+", "#", okey)  # insert/3/plugin -> insert/#/plugin
        return extra.get("uid") or f"{place}|{row['tname']}|{row['npar']}"

    def _titles(self, d: Any, objs: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> dict[str, dict[int, str]]:
        """Parameter titles per kind, read from one object of each kind and kept on the client."""
        cache = getattr(self.pm.c, "param_titles", None)
        if cache is None:
            cache = self.pm.c.param_titles = {}
        wanted: dict[str, int] = {}
        for okey, r, extra in objs:
            kind = self._kind(okey, r, extra)
            if kind not in cache and kind not in wanted:
                wanted[kind] = r["id"]
        if wanted:
            got = d.pack(list(wanted.values()), titles=True)
            for kind, obj in wanted.items():
                cache[kind] = {int(p["tag"]): p.get("title", "") for p in got.get(obj, [])}
        return cache

    # ---------------------------------------------------------------- files --

    def _folder(self) -> Path:
        if not hasattr(self, "_folder_cache"):  # one window / process listing per tool call (~0.5 s each)
            self._folder_cache = self.pm.project_folder() / FOLDER
        return self._folder_cache

    def _path(self, name: str) -> Path:
        try:
            return self._folder() / f"{_safe_name(name)}.json"
        except ValueError as e:
            raise self.Error(str(e)) from None

    def _load(self, name: str) -> dict[str, Any]:
        path = self._path(name)
        if not path.is_file():
            have = sorted(p.stem for p in self._folder().glob("*.json")) if self._folder().is_dir() else []
            raise self.Error(f"no snapshot {name!r}", {"snapshots": have})
        return json.loads(path.read_text(encoding="utf-8"))

    def save(self, name: str, overwrite: bool = False) -> dict[str, Any]:
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("mix snapshots need Cubase 15.0.20 or newer (direct access)")
        path = self._path(name)
        if path.exists() and not overwrite:
            raise self.Error(f"snapshot {name!r} exists; pass overwrite=true to replace it")
        snap = self.capture(ops)
        for ch in snap["channels"]:
            for obj in ch["objects"].values():
                obj.pop("_id", None)
        snap.update(name=name, project=Path(getattr(self.pm.c, "project_path", None) or path.parent.parent).stem,
                    created=datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
                    script=(ops.c.hello or {}).get("ver"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        plugins = [o["name"] for ch in snap["channels"] for k, o in ch["objects"].items() if k.endswith("/plugin")]
        return {"ok": True, "file": str(path), "channels": len(snap["channels"]), "plugins": len(plugins),
                "parameters": sum(len(o["params"]) for ch in snap["channels"] for o in ch["objects"].values())}

    def list_snapshots(self) -> dict[str, Any]:
        folder = self._folder()
        out = []
        for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            try:
                meta = json.loads(p.read_text(encoding="utf-8"))
                out.append({"name": meta.get("name", p.stem), "created": meta.get("created"), "channels": len(meta.get("channels", []))})
            except (OSError, ValueError):
                out.append({"name": p.stem, "error": "unreadable"})
        return {"folder": str(folder), "snapshots": out}

    # -------------------------------------------------------------- compare --

    @staticmethod
    def _compared(okey: str, tag: int) -> bool:
        """Slots compare only on / bypass (their effect type repeats the plug-in swap listed in structure,
        'edit' is just an open editor); a channel's selection is not part of the mix."""
        if re.fullmatch(r"(insert|strip)/\d+|instrument", okey):
            return tag in SLOT_TAGS
        return not (okey == "channel" and tag == SELECT_TAG)

    @staticmethod
    def _where(okey: str, obj: dict[str, Any]) -> str:
        return f"{okey} {obj['name']}" if obj.get("name") else okey

    def _compare(self, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        """Differences a -> b: channels, plug-ins, parameters (by tag)."""
        ach = {c["key"]: c for c in a["channels"]}
        bch = {c["key"]: c for c in b["channels"]}
        changes: list[dict[str, Any]] = []
        structure: list[str] = []
        per_channel: dict[str, int] = {}
        for key in ach.keys() - bch.keys():
            structure.append(f"channel {key!r} only in the first")
        for key in bch.keys() - ach.keys():
            structure.append(f"channel {key!r} only in the second")
        for key in [k for k in ach if k in bch]:
            ao, bo = ach[key]["objects"], bch[key]["objects"]
            for okey in [k for k in ao if k not in bo]:
                structure.append(f"{key}: {self._where(okey, ao[okey])} only in the first")
            for okey in [k for k in bo if k not in ao]:
                structure.append(f"{key}: {self._where(okey, bo[okey])} only in the second")
            for okey in [k for k in ao if k in bo]:
                x, y = ao[okey], bo[okey]
                if x.get("uid") != y.get("uid"):
                    structure.append(f"{key}: {okey} {x.get('name')} -> {y.get('name')}")
                    continue
                for tag, (pa, da, title) in x["params"].items():
                    if tag not in y["params"] or not self._compared(okey, int(tag)):
                        continue
                    pb, db = y["params"][tag][0], y["params"][tag][1]
                    if abs(float(pa) - float(pb)) > TOLERANCE or da != db:
                        per_channel[key] = per_channel.get(key, 0) + 1
                        changes.append({"channel": key, "where": self._where(okey, x), "param": title or tag,
                                        "tag": int(tag), "from": da, "to": db})
        result = {"changed_parameters": len(changes), "per_channel": per_channel, "structure": structure,
                  "changes": changes[:MAX_LISTED]}
        if len(changes) > MAX_LISTED:
            result["note"] = f"first {MAX_LISTED} of {len(changes)} changes listed"
        return result

    def diff(self, a: str, b: str | None = None) -> dict[str, Any]:
        first = self._load(a)
        if b is None:
            ops = self.pm._ops()
            if ops.direct is None:
                raise self.Error("comparing with the live mix needs Cubase 15.0.20 or newer")
            second, label = self.capture(ops), "current mix"
        else:
            second, label = self._load(b), b
        return {"from": a, "to": label, **self._compare(first, second)}

    # -------------------------------------------------------------- restore --

    @staticmethod
    def _writable(okey: str, tag: int) -> bool:
        if okey == "channel":
            return tag in CHANNEL_TAGS
        if re.fullmatch(r"(insert|strip)/\d+|instrument", okey):
            return tag in SLOT_TAGS
        if re.fullmatch(r"send/\d+", okey):
            return tag in SEND_TAGS
        return True  # panners, pre-filter, strip modules, plug-ins, send panners

    def _plan(self, snap: dict[str, Any], live: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        writes, skipped = [], []
        lch = {c["key"]: c for c in live["channels"]}
        for ch in snap["channels"]:
            cur = lch.get(ch["key"])
            if cur is None:
                skipped.append(f"channel {ch['key']!r} is not in the project")
                continue
            for okey, obj in ch["objects"].items():
                now = cur["objects"].get(okey)
                if now is None:
                    if obj.get("uid"):
                        skipped.append(f"{ch['key']}: {okey} {obj.get('name')} is empty now (not loaded automatically)")
                    continue
                if obj.get("uid") != now.get("uid"):
                    skipped.append(f"{ch['key']}: {okey} holds {now.get('name') or 'nothing'} instead of "
                                   f"{obj.get('name') or 'nothing'} (not replaced)")
                    continue
                for tag, (p, d, title) in obj["params"].items():
                    if tag not in now["params"] or not self._writable(okey, int(tag)):
                        continue
                    p_now = float(now["params"][tag][0])
                    target = float(p)
                    if target < 0 or target > 1 or p_now < 0 or p_now > 1:
                        continue  # index parameters (routing ...) and unloaded slots
                    if abs(target - p_now) > TOLERANCE:
                        writes.append({"channel": ch["key"], "where": self._where(okey, obj), "param": title or tag,
                                       "obj": now["_id"], "tag": int(tag), "value": target,
                                       "from": now["params"][tag][1], "to": d})
        return writes, skipped

    def restore(self, name: str, confirm: bool = False) -> dict[str, Any]:
        snap = self._load(name)
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("restoring a mix snapshot needs Cubase 15.0.20 or newer")
        writes, skipped = self._plan(snap, self.capture(ops))
        public = [{k: w[k] for k in ("channel", "where", "param", "from", "to")} for w in writes]
        if not confirm:
            return {"ok": True, "dry_run": True, "snapshot": name, "would_change": len(writes),
                    "changes": public[:MAX_LISTED], "skipped": skipped,
                    "note": "nothing was changed; pass confirm=true to write these values"}
        d = ops.direct
        for w in writes:
            d.call("setParameterProcessValue", w["obj"], w["tag"], w["value"])
        after = d.pack(sorted({w["obj"] for w in writes}))
        now = {(o, int(p["tag"])): float(p["p"]) for o, plist in after.items() for p in plist}
        failed = [{**pub, "now": now.get((w["obj"], w["tag"]))} for w, pub in zip(writes, public)
                  if now.get((w["obj"], w["tag"])) is None or abs(now[(w["obj"], w["tag"])] - w["value"]) > 1e-4]
        result = {"ok": not failed, "snapshot": name, "changed": len(writes) - len(failed),
                  "changes": public[:MAX_LISTED], "skipped": skipped}
        if failed:
            result["failed"] = failed[:MAX_LISTED]
        return result
