"""
Routing to channels that already exist (Windows, Cubase 15): send destinations and channel outputs.

The MIDI Remote API has no send destination, and direct access refuses to write one (the destination parameter's
value is the target's bus UID, read-only). The project file stores it plainly, so the route is changed there:
the project is saved and closed, the values are patched in place, and it is opened again (checked in Cubase 15):

- The .cpr is a RIFF file of object archives whose members are written as [u32 name length][name\\0][u16 type]
  [value]; an int is type 0x0001 followed by 8 bytes, big-endian. Objects carry byte sizes, so only values of the
  same size are changed: the file keeps its length.
- Every channel has DeviceAttributes { RuntimeID = its direct-access object ID at save time, ... SendFolder { Slot
  items { RuntimeID = the send slot's object ID, On, Volume, Output { Value = destination bus UID } ... } },
  OwnInputBus { Name, Bus UID }, OutputBusValue { Value = output bus UID }, RecorderBus { ... } }. Some channels are
  stored twice (instrument tracks): every copy is patched.
- A send that is newly routed stays as it was (usually off): it is switched on afterwards through direct access.

A copy of the project file is kept in %LOCALAPPDATA%\\CubaseAIBridge\\backups first; when the reopened project does
not show the new routing, the copy is put back.
"""

from __future__ import annotations

import os
import shutil
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

INT = b"\x00\x01"
SEND_DEST = 4099
OUTPUT = 4102
TARGET_TYPES = {"send": ("fx", "group"), "output": ("group", "fx", "output")}


class ProjectFileError(ValueError):
    pass


def _member(name: str) -> bytes:
    raw = name.encode("ascii") + b"\x00"
    return struct.pack(">I", len(raw)) + raw


def int_values(b: bytes | bytearray, name: str) -> list[tuple[int, int]]:
    """(offset of the 8-byte value, value) of every int member called name."""
    key = _member(name) + INT
    out, i = [], 0
    while True:
        i = b.find(key, i)
        if i < 0:
            return out
        off = i + len(key)
        out.append((off, struct.unpack(">q", bytes(b[off:off + 8]))[0]))
        i = off


def _next_int(b: bytes | bytearray, start: int, container: str, field: str, stop: int) -> int | None:
    """Offset of `field`'s int value in the first `container` member after start, if both lie before stop."""
    c = b.find(_member(container), start, stop)
    if c < 0:
        return None
    key = _member(field) + INT
    f = b.find(key, c, stop)
    return f + len(key) if f >= 0 else None


class CprPatch:
    """The routing fields of a saved project file, found through the runtime IDs of its channels and send slots."""

    def __init__(self, data: bytes, channel_ids: set[int]) -> None:
        self.b = bytearray(data)
        self.rids = int_values(self.b, "RuntimeID")
        self.channel_ids = channel_ids
        self.changes: list[dict[str, Any]] = []

    def _value(self, off: int) -> int:
        return struct.unpack(">q", bytes(self.b[off:off + 8]))[0]

    def _stop_after(self, off: int, ids: set[int]) -> int:
        """Where the next RuntimeID of one of ids starts after off (the end of this structure, roughly)."""
        nxt = [o for o, v in self.rids if o > off and v in ids]
        return min(nxt) - 16 if nxt else len(self.b)

    def _copies(self, rid: int) -> list[int]:
        return [o for o, v in self.rids if v == rid]

    def own_bus(self, channel_id: int) -> int:
        uids = set()
        for o in self._copies(channel_id):
            f = _next_int(self.b, o, "OwnInputBus", "Bus UID", self._stop_after(o, self.channel_ids - {channel_id}))
            if f is not None:
                uids.add(self._value(f))
        if len(uids) != 1:
            raise ProjectFileError(f"cannot tell the bus of channel {channel_id} in the project file ({sorted(uids)})")
        return uids.pop()

    def _patch(self, offs: list[int], value: int, what: str) -> list[int]:
        if not offs:
            raise ProjectFileError(f"{what} is not in the project file")
        olds = []
        for f in offs:
            if self.b[f:f + 4] != b"\x00\x00\x00\x00":
                raise ProjectFileError(f"{what}: unexpected value bytes in the project file")
            olds.append(self._value(f))
            self.b[f:f + 8] = struct.pack(">q", value)
        return olds

    def set_send(self, slot_id: int, slot_ids: set[int], bus: int, what: str) -> list[int]:
        offs = []
        for o in self._copies(slot_id):
            f = _next_int(self.b, o, "Output", "Value", self._stop_after(o, (slot_ids | self.channel_ids) - {slot_id}))
            if f is not None:
                offs.append(f)
        return self._patch(offs, bus, what)

    def sidechain_bus(self, plugin_id: int) -> int:
        """The side-chain input bus of a plug-in ('Sidechain Bus Id 0' in its entry, before its state)."""
        uids = set()
        for o in self._copies(plugin_id):
            ac = self.b.rfind(_member("audioComponent"), 0, o)
            uid_at = self.b.rfind(_member("Plugin UID"), 0, ac)
            sc = self.b.rfind(_member("Sidechain Bus Id 0") + INT, uid_at, ac)
            if ac > 0 and uid_at > 0 and sc > 0:
                uids.add(self._value(sc + len(_member("Sidechain Bus Id 0")) + 2))
        if len(uids) != 1:
            raise ProjectFileError("the plug-in has no side-chain input in the project file" if not uids else
                                   f"several side-chain buses for the plug-in ({sorted(uids)})")
        return uids.pop()

    def plugin_state(self, plugin_id: int, class_id: str) -> dict[str, tuple[int, int]]:
        """(offset of the length field, length) of the audioComponent / editController blobs of the plug-in
        instance whose RuntimeID is plugin_id; its IDString must start with class_id (one copy only)."""
        hits = []
        for o in self._copies(plugin_id):
            ac = self.b.rfind(_member("audioComponent") + b"\x00\x02\x00\x07", 0, o)
            if ac < 0:
                continue
            ident = self.b.find(_member("IDString"), ac, o)  # the plug-in's own, right after its state (not a Quick Control's)
            if ident < 0 or class_id.upper().encode() not in bytes(self.b[ident:ident + 80]).upper():
                continue
            blobs = {}
            for name in ("audioComponent", "editController"):
                key = _member(name) + b"\x00\x02\x00\x07"
                f = self.b.find(key, ac, ident)
                if f >= 0:
                    lo = f + len(key)
                    blobs[name] = (lo, struct.unpack(">I", bytes(self.b[lo:lo + 4]))[0])
            others = [v for oo, v in self.rids if ac < oo < o and v in self.channel_ids]
            if "audioComponent" in blobs and not others:
                hits.append(blobs)
        if len(hits) != 1:
            raise ProjectFileError(f"cannot tell the plug-in's state in the project file ({len(hits)} candidates)")
        return hits[0]

    def blob(self, field: tuple[int, int]) -> bytes:
        lo, n = field
        return bytes(self.b[lo + 4:lo + 4 + n])

    def set_blob(self, field: tuple[int, int], data: bytes, what: str) -> None:
        lo, n = field
        if len(data) != n:
            raise ProjectFileError(f"{what}: {len(data)} bytes where the project holds {n}")
        self.b[lo + 4:lo + 4 + n] = data

    def set_output(self, channel_id: int, bus: int, what: str) -> list[int]:
        offs = []
        for o in self._copies(channel_id):
            f = _next_int(self.b, o, "OutputBusValue", "Value", self._stop_after(o, self.channel_ids - {channel_id}))
            if f is not None:
                offs.append(f)
        return self._patch(offs, bus, what)


class CheckpointOps:
    """Named copies of the project file to go back to after a run of edits: save (the project is saved, then its
    .cpr copied to <project>/.ai_checkpoints/<name>.cpr), list, restore (the project is closed without saving, the
    copy put back and opened again). Audio written since stays on disk; the restored project simply does not use it."""

    def __init__(self, pm: "ProjectOps") -> None:
        self.routing = RoutingOps(pm)
        self.pm = pm
        self.desk = pm.desk
        self.Error = self.routing.Error

    def _paths(self) -> tuple[Path, Path]:
        names = self.desk.project_windows()
        if len(names) != 1:
            raise self.Error("open exactly one project first", {"open_projects": names})
        project = Path(self.pm.project_folder()) / f"{names[0]}.cpr"
        folder = project.parent / ".ai_checkpoints"
        folder.mkdir(exist_ok=True)
        return project, folder

    @staticmethod
    def _safe(name: str) -> str:
        import re

        safe = re.sub(r'[<>:"/\\|?*\s]+', "_", name).strip("._")
        if not safe:
            raise ValueError("give a checkpoint name")
        return safe

    def save(self, name: str, overwrite: bool = False) -> dict[str, Any]:
        self.pm.guard_single_project()
        project, folder = self._paths()
        target = folder / f"{self._safe(name)}.cpr"
        if target.exists() and not overwrite:
            raise self.Error(f"checkpoint {name!r} exists; pass overwrite=true to replace it")
        mtime = project.stat().st_mtime
        self.pm.save_project()
        self.routing._wait_saved(project, mtime)
        shutil.copyfile(project, target)
        return {"ok": True, "checkpoint": name, "file": str(target), "saved_project": str(project),
                "note": "the project was saved first (the checkpoint is its state now)"}

    def list(self) -> dict[str, Any]:
        _, folder = self._paths()
        rows = [{"checkpoint": p.stem, "saved": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                 "bytes": p.stat().st_size} for p in sorted(folder.glob("*.cpr"), key=lambda p: p.stat().st_mtime)]
        return {"ok": True, "checkpoints": rows}

    def restore(self, name: str, confirm: bool = False) -> dict[str, Any]:
        self.pm.guard_single_project()
        project, folder = self._paths()
        source = folder / f"{self._safe(name)}.cpr"
        if not source.is_file():
            raise self.Error(f"no checkpoint {name!r}", [p.stem for p in folder.glob("*.cpr")])
        if not confirm:
            raise self.Error("restoring closes the project WITHOUT saving (changes since the checkpoint are lost) and "
                             "opens the checkpoint; pass confirm=true if the user asked for it")
        t0 = time.monotonic()
        keep = backup_folder() / f"{project.stem}-before-restore-{datetime.now():%Y%m%d-%H%M%S}.cpr"
        shutil.copyfile(project, keep)  # the last saved state, in case the restore was a mistake
        self.routing._close()
        deadline = time.monotonic() + 20
        while not self.desk.file_released(project) and time.monotonic() < deadline:
            time.sleep(0.3)
        shutil.copyfile(source, project)
        opened = self.pm.open_project(str(project))
        return {"ok": bool(opened.get("ok")), "checkpoint": name, "project": str(project),
                "previous_saved_state": str(keep), "took_s": round(time.monotonic() - t0, 1)}


def backup_folder() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CubaseAIBridge" / "backups"
    base.mkdir(parents=True, exist_ok=True)
    return base


class RoutingOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.compose import ComposeOps

        self.pm = pm
        self.desk = pm.desk
        self.compose = ComposeOps(pm)
        self.Error = self.compose.Error

    def _channels(self, ops: Any) -> list[dict[str, Any]]:
        return self.compose._mixer(ops)

    def _slots(self, ops: Any, channel_id: int) -> list[int]:
        rows = ops.direct.tree(channel_id, depth=2)
        sends = next((r for r in rows if r["parent"] == channel_id and r["uname"] == "Sends"), None)
        return [r["id"] for r in rows if sends and r["parent"] == sends["id"]]

    def _resolve(self, ops: Any, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        mixer = self._channels(ops)
        plan = []
        for ch in changes:
            if not isinstance(ch, dict) or "channel" not in ch or "to" not in ch:
                raise self.Error("each change is {channel, send (1-8) or output: true, to}")
            src = self.compose._find(mixer, str(ch["channel"]))
            dst = self.compose._find(mixer, str(ch["to"]))
            if src is None or dst is None:
                raise self.Error(f"no channel {ch['channel'] if src is None else ch['to']!r}",
                                 [m["name"] for m in mixer])
            if src["id"] == dst["id"]:
                raise self.Error(f"{src['name']!r} cannot be routed to itself")
            kind = "send" if ch.get("send") is not None else "output" if ch.get("output") else None
            if kind is None:
                raise self.Error("give send (1-8) or output: true")
            sidechain = ch.get("sidechain")
            if sidechain is not None:
                if kind != "send":
                    raise self.Error("a side-chain input is fed by a send: give send (1-8)")
                _, _, slots_to = ops.direct._channel(dst["name"])
                plug = ops.direct._pick_slot(slots_to, sidechain)
            elif dst["type"] not in TARGET_TYPES[kind]:
                raise self.Error(f"a {kind} goes to {' / '.join(TARGET_TYPES[kind])} channels; {dst['name']!r} is "
                                 f"a {dst['type']} channel (or give sidechain=<insert> for a plug-in's side-chain)")
            row = {"kind": kind, "channel": src, "to": dst, "on": ch.get("on", True), "level_db": ch.get("level_db")}
            if sidechain is not None:
                row["sidechain"] = {"slot": plug["slot"], "plugin": plug["plugin"], "plugin_id": plug["plugin_id"]}
            if kind == "send":
                n = int(ch["send"])
                slots = self._slots(ops, src["id"])
                if not 1 <= n <= len(slots):
                    raise self.Error(f"{src['name']!r} has sends 1..{len(slots)}" if slots else
                                     f"{src['name']!r} has no sends (an output channel?)")
                row.update(send=n, slot=slots[n - 1], before=ops.direct.call("getParameterDisplayValue", slots[n - 1], SEND_DEST))
            else:
                if src["type"] == "output":
                    raise self.Error("the main output's routing is the audio hardware: change it in Studio > Audio Connections")
                row["before"] = ops.direct.call("getParameterDisplayValue", src["id"], OUTPUT)
            plan.append(row)
        return plan

    def _wait_saved(self, path: Path, mtime: float, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if path.stat().st_mtime > mtime and self.desk.file_released(path):
                    time.sleep(0.5)
                    return
            except OSError:
                pass
            time.sleep(0.3)
        raise self.Error("Cubase did not finish saving the project", {"file": str(path)})

    def _close(self) -> None:
        for _ in range(4):
            r = self.pm.close_project(False)
            if r.get("ok"):
                return
            time.sleep(1.5)
        raise self.Error("the project did not close (nothing was changed in its file)")

    def rewrite(self, ops: Any, locate: Any, check: Any, why: str, t0: float) -> dict[str, Any]:
        """Save, let locate(CprPatch) change values in the saved file (raising ProjectFileError leaves everything
        as it is), keep a backup, close, write, reopen, check(ops) -> rows with 'ok'; on failure the backup goes
        back and is reopened."""
        path = Path(self.pm.project_folder()) / f"{self.desk.project_windows()[0]}.cpr"
        mixer = self._channels(ops)
        channel_ids = {m["id"] for m in mixer}
        mtime = path.stat().st_mtime
        self.pm.save_project()
        self._wait_saved(path, mtime)
        patch = CprPatch(path.read_bytes(), channel_ids)
        try:  # everything is located before anything is closed
            located = locate(patch)
        except ProjectFileError as e:
            raise self.Error(f"{e} (nothing was changed)") from None
        backup = backup_folder() / f"{path.stem}-{datetime.now():%Y%m%d-%H%M%S}.cpr"
        shutil.copyfile(path, backup)
        self._close()
        deadline = time.monotonic() + 20
        while not self.desk.file_released(path) and time.monotonic() < deadline:
            time.sleep(0.3)
        path.write_bytes(bytes(patch.b))
        result: dict[str, Any] = {"backup": str(backup)}
        if located:
            result["located"] = located
        try:
            self.pm.open_project(str(path))
            result["now"] = check(self.pm._ops())
        except Exception as e:  # noqa: BLE001 - put the saved project back
            result["error"] = str(e)
        bad = "error" in result or any(not row["ok"] for row in result.get("now", []))
        if bad:
            self._restore(path, backup)
            result["restored"] = f"{why} did not come through: the saved project file was put back and reopened"
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = not bad
        return result

    def route(self, changes: list[dict[str, Any]], confirm: bool = False, dry_run: bool = False) -> dict[str, Any]:
        if not changes:
            raise self.Error("give changes: [{channel, send or output, to}]")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if ops.direct is None:
            raise self.Error("routing needs Cubase 15.0.20+ (direct access)")
        t0 = time.monotonic()
        plan = self._resolve(ops, changes)
        report = [{"channel": r["channel"]["name"], **({"send": r["send"]} if r["kind"] == "send" else {"output": True}),
                   "from": r["before"], "to": r["to"]["name"] + (f" ({r['sidechain']['plugin']} side-chain)" if r.get("sidechain") else "")}
                  for r in plan]
        if dry_run:
            return {"ok": True, "changes": report, "dry_run": "nothing was changed"}
        if not confirm:
            raise self.Error("routing to an existing channel saves the project, closes it, changes the project file "
                             "and opens it again; pass confirm=true if the user asked for it", {"changes": report})
        mixer = self._channels(ops)
        slot_ids = {s for m in mixer for s in self._slots(ops, m["id"])} if any(r["kind"] == "send" for r in plan) else set()

        def locate(patch: CprPatch) -> None:
            for r in plan:
                r["bus"] = (patch.sidechain_bus(r["sidechain"]["plugin_id"]) if r.get("sidechain")
                            else patch.own_bus(r["to"]["id"]))
                what = f"{r['channel']['name']} send {r['send']}" if r["kind"] == "send" else f"{r['channel']['name']} output"
                if r["kind"] == "send":
                    patch.set_send(r["slot"], slot_ids, r["bus"], what)
                else:
                    patch.set_output(r["channel"]["id"], r["bus"], what)

        return {"changes": report, **self.rewrite(ops, locate, lambda o: self._check(o, plan), "the routing", t0)}

    def _check(self, ops: Any, plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
        mixer = self._channels(ops)
        rows = []
        for r in plan:
            ch = self.compose._find(mixer, r["channel"]["name"])
            if ch is None:
                rows.append({"channel": r["channel"]["name"], "ok": False, "error": "channel missing after reopening"})
                continue
            if r["kind"] == "send":
                slot = self._slots(ops, ch["id"])[r["send"] - 1]
                now = ops.direct.call("getParameterDisplayValue", slot, SEND_DEST)
                want = r["to"]["name"]
                if r.get("sidechain"):  # Cubase shows '<channel>: Ins. <n> - <plug-in>'
                    ok = now.startswith(f"{want}:") and r["sidechain"]["plugin"] in now
                else:
                    ok = now == want
                row = {"channel": ch["name"], "send": r["send"], "destination": now, "ok": ok}
                if ok and r.get("sidechain"):
                    row["note"] = ("routed to the plug-in's side-chain input; switch the side-chain on once in the "
                                   "plug-in window (Cubase keeps that switch where the bridge cannot reach)")
                if row["ok"] and (r["on"] is not None or r["level_db"] is not None):
                    setting = ops.strip.set_send(ch["name"], r["send"], None if r["on"] is None else bool(r["on"]),
                                                 r["level_db"])
                    row["send_state"] = setting.get("after", setting)
            else:
                now = ops.direct.call("getParameterDisplayValue", ch["id"], OUTPUT)
                row = {"channel": ch["name"], "output": now, "ok": now == r["to"]["name"]}
            rows.append(row)
        return rows

    def _restore(self, path: Path, backup: Path) -> None:
        try:
            if self.desk.project_windows():
                self.pm.close_project(False)
            deadline = time.monotonic() + 20
            while not self.desk.file_released(path) and time.monotonic() < deadline:
                time.sleep(0.3)
            shutil.copyfile(backup, path)
            self.pm.open_project(str(path))
        except Exception:  # noqa: BLE001 - the backup path is in the result
            pass
