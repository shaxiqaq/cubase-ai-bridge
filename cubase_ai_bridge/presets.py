"""
VST3 presets (.vstpreset) for plug-ins in the project: list, save, load (Windows, Cubase 15).

Cubase's preset browsers are custom-drawn and MIDI Remote has no preset API, so (checked in Cubase 15):
- Saving: the DAWproject export carries every plug-in's state as a .vstpreset ('VST3' header, class ID, chunk list
  'Comp' = component state, 'Cont' = controller state). It is copied into Documents/VST3 Presets/<vendor>/<plug-in>,
  where Cubase's own preset browser finds it too. The project is not saved for this.
- Loading: the state lives in the project file as the plug-in's audioComponent / editController blobs, inside
  objects that carry byte sizes. So a preset goes in only when its component state has the same length as the
  plug-in's current one (true for plug-ins with a fixed parameter set, e.g. FabFilter Twin 3: 5176 bytes whatever
  the settings); the project is saved, closed, patched and reopened (projectfile.RoutingOps.rewrite), and the
  plug-in's state is compared with the preset afterwards. Variable-size states are refused (nothing is changed).
- Listing: .vstpreset files in the standard folders whose header names the plug-in's class ID.
"""

from __future__ import annotations

import os
import re
import struct
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.projectfile import ProjectFileError, RoutingOps

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

MAX_LIST = 400


def preset_dirs() -> list[Path]:
    home = Path.home()
    dirs = [home / "Documents" / "VST3 Presets"]
    for env in ("APPDATA", "PROGRAMDATA"):
        if os.environ.get(env):
            dirs.append(Path(os.environ[env]) / "VST3 Presets")
    dirs.append(Path(os.environ.get("COMMONPROGRAMFILES", r"C:\Program Files\Common Files")) / "VST3" / "Presets")
    return [d for d in dirs if d.is_dir()]


def read_vstpreset(data: bytes) -> dict[str, Any]:
    """Class ID and chunks of a .vstpreset file."""
    if len(data) < 48 or data[:4] != b"VST3":
        raise ProjectFileError("not a .vstpreset file (no VST3 header)")
    class_id = data[8:40].decode("ascii", "replace")
    list_at = struct.unpack("<q", data[40:48])[0]
    if data[list_at:list_at + 4] != b"List":
        raise ProjectFileError("the .vstpreset file has no chunk list")
    n = struct.unpack("<i", data[list_at + 4:list_at + 8])[0]
    chunks = {}
    for k in range(n):
        e = data[list_at + 8 + 20 * k:list_at + 28 + 20 * k]
        off, size = struct.unpack("<qq", e[4:20])
        chunks[e[:4].decode("ascii", "replace")] = data[off:off + size]
    return {"class_id": class_id, "chunks": chunks}


def class_of(path: Path) -> str | None:
    try:
        with open(path, "rb") as f:
            head = f.read(40)
    except OSError:
        return None
    return head[8:40].decode("ascii", "replace") if head[:4] == b"VST3" else None


def safe_name(text: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", text).strip(" .") or "preset"


class PresetOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps

        self.pm = pm
        self.desk = pm.desk
        self.routing = RoutingOps(pm)
        self.arr = ArrangementOps(pm)
        self.Error = self.routing.Error

    def _slot(self, ops: Any, channel: Any, insert: Any) -> tuple[Any, dict[str, Any], int]:
        """Channel ref, slot (plugin_id, plugin, uid) and which copy of that class it is on the channel (0 = first)."""
        d = ops.direct
        if d is None:
            raise self.Error("presets need Cubase 15.0.20+ (direct access)")
        ref, cid, slots = d._channel(channel)
        slot = d._pick_slot(slots, insert)
        uid = (slot.get("uid") or "").upper()
        same = [s for s in ([d.instrument_slot(cid)] if d.instrument_slot(cid) else []) + slots
                if s and s.get("plugin_id") and (s.get("uid") or "").upper() == uid]
        nth = next((k for k, s in enumerate(same) if s["plugin_id"] == slot["plugin_id"]), 0)
        return ref, slot, nth

    def _exported(self, ops: Any, channel: str, uid: str, nth: int) -> bytes:
        """The plug-in's state as a .vstpreset, from a DAWproject export."""
        path = self.arr._temp(".dawproject")
        try:
            self.arr._save_as(ops, "Export/DAWproject", path, "exporting the plug-in states", self.arr._valid_dawproject)
            with zipfile.ZipFile(path) as z:
                root = ET.fromstring(z.read("project.xml"))
                for ch in root.iter("Channel"):
                    if ch.get("name") != channel:
                        continue
                    states = [p.find("State") for p in ch.iter("Vst3Plugin") if (p.get("deviceID") or "").upper() == uid]
                    states = [s for s in states if s is not None]
                    if len(states) > nth:
                        return z.read(states[nth].get("path"))
            raise self.Error(f"the DAWproject export has no state of that plug-in on {channel!r}")
        finally:
            try:
                path.unlink()
            except OSError:
                pass

    # -------------------------------------------------------------- list --

    def list_presets(self, channel: Any, insert: Any, words: str | None = None) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        ref, slot, _ = self._slot(ops, channel, insert)
        uid = slot["uid"].upper()
        found = []
        for base in preset_dirs():
            for p in base.rglob("*.vstpreset"):
                if class_of(p) == uid and (not words or all(w.casefold() in p.stem.casefold() for w in words.split())):
                    found.append(p)
                    if len(found) >= MAX_LIST:
                        break
        return {"ok": True, "channel": ref.name, "plugin": slot["plugin"], "presets": [
            {"name": p.stem, "file": str(p)} for p in sorted(found, key=lambda p: p.stem.casefold())],
            "searched": [str(d) for d in preset_dirs()]}

    # -------------------------------------------------------------- save --

    def save(self, channel: Any, insert: Any, name: str, folder: str | None = None, overwrite: bool = False) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        ref, slot, nth = self._slot(ops, channel, insert)
        vendor = ops.direct._vendor(slot["uid"], slot.get("id"), "instrument" if slot["slot"] == "instrument" else None) or "Unknown"
        target = Path(folder).expanduser() if folder else Path.home() / "Documents" / "VST3 Presets" / safe_name(vendor) / safe_name(slot["plugin"])
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{safe_name(name)}.vstpreset"
        if path.exists() and not overwrite:
            raise self.Error(f"{path} exists; pass overwrite=true to replace it")
        data = self._exported(ops, ref.name, slot["uid"].upper(), nth)
        info = read_vstpreset(data)
        path.write_bytes(data)
        return {"ok": True, "channel": ref.name, "plugin": slot["plugin"], "file": str(path),
                "state_bytes": len(info["chunks"].get("Comp", b""))}

    # -------------------------------------------------------------- load --

    def _preset_file(self, preset: str, uid: str) -> Path:
        p = Path(preset).expanduser()
        if p.suffix.casefold() == ".vstpreset" and p.is_file():
            return p
        hits = []
        for base in preset_dirs():
            for f in base.rglob("*.vstpreset"):
                if class_of(f) == uid and preset.casefold() in f.stem.casefold():
                    hits.append(f)
        exact = [f for f in hits if f.stem.casefold() == preset.casefold()]
        if len(exact) == 1 or len(hits) == 1:
            return (exact or hits)[0]
        raise self.Error(f"{'several' if hits else 'no'} presets of this plug-in match {preset!r}",
                         [str(f) for f in hits[:30]])

    def load(self, channel: Any, insert: Any, preset: str, confirm: bool = False, dry_run: bool = False) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        ref, slot, nth = self._slot(ops, channel, insert)
        uid = slot["uid"].upper()
        path = self._preset_file(preset, uid)
        try:
            info = read_vstpreset(path.read_bytes())
        except ProjectFileError as e:
            raise self.Error(f"{path.name}: {e}") from None
        if info["class_id"].upper() != uid:
            raise self.Error(f"{path.name} is a preset of another plug-in (class {info['class_id']}, the slot holds "
                             f"{slot['plugin']} {uid})")
        comp = info["chunks"].get("Comp")
        if comp is None:
            raise self.Error(f"{path.name} holds no component state")
        report = {"channel": ref.name, "plugin": slot["plugin"], "preset": str(path), "state_bytes": len(comp)}
        if dry_run:
            return {**report, "ok": True, "dry_run": "nothing was changed"}
        if not confirm:
            raise self.Error("loading a preset saves the project, closes it, changes the plug-in's state in the project "
                             "file and opens it again; pass confirm=true if the user asked for it", report)
        notes: list[str] = []

        def locate(patch: Any) -> dict[str, Any]:
            st = patch.plugin_state(slot["plugin_id"], uid)
            have = st["audioComponent"][1]
            if have != len(comp):
                raise ProjectFileError(f"the preset's state is {len(comp)} bytes and the plug-in's {have}: this plug-in "
                                       "writes states of different sizes, which the project file cannot take in place "
                                       "(load it in Cubase's preset browser)")
            patch.set_blob(st["audioComponent"], comp, "the component state")
            cont = info["chunks"].get("Cont")
            if cont is not None and "editController" in st:
                if len(cont) == st["editController"][1]:
                    patch.set_blob(st["editController"], cont, "the controller state")
                else:
                    notes.append("the controller state kept its size, so the plug-in's own was left (it follows the "
                                 "component state when loading)")
            return {"state_bytes": have}

        def check(ops2: Any) -> list[dict[str, Any]]:
            _, now, k = self._slot(ops2, ref.name, slot["slot"])
            got = read_vstpreset(self._exported(ops2, ref.name, uid, k))["chunks"].get("Comp", b"")
            return [{"plugin": now["plugin"], "ok": got == comp,
                     "state": "matches the preset" if got == comp else "differs from the preset after loading"}]

        result = self.routing.rewrite(ops, locate, check, "loading the preset", t0)
        if notes:
            result["notes"] = notes
        return {**report, **result}
