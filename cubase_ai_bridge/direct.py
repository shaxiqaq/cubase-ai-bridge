"""
Cubase 15.0.20+ direct access (MIDI Remote API 1.3): the mixer object tree,
parameters by tag and the plug-in manager (load / remove plug-ins).

Object IDs are the host's runtime IDs, so a MixConsole bank channel and its
node in the tree share one ID. Tree shape seen on Cubase 15.0.30:

    VST Mixer
      OutputChannel "Stereo Out" / AudioChannel / MidiChannel ...
        Inserts (MIDI channels: "inserts")
          Slot "1" .. Slot "16"      params: on, edit, bypass, effect type, ...
            <plug-in>                 uname "<UID>-<n>", title = plug-in name
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.client import BridgeTimeout
from cubase_ai_bridge.protocol import parse_number

_NUMERIC_TEXT = re.compile(r"\s*[-+−]?\d+(?:[.,]\d+)?\s*[A-Za-z%]*\s*")

if TYPE_CHECKING:
    from cubase_ai_bridge.ops import BridgeOps, ChannelRef

# Parameter indexes of an insert slot object (titles are localized).
SLOT_ON, SLOT_BYPASS = 0, 2
# Words that address the instrument slot of an instrument track ("Synth" channel).
INSTRUMENT_WORDS = {"instrument", "inst", "synth", "vsti", "乐器"}
# Light stand-ins used to silently clear an instrument slot (see remove_plugin).
INSTRUMENT_STAND_INS = ("DecentSampler", "Surge XT", "Retrologue", "HALion Sonic", "HALion Sonic SE")


def _shown(p: dict[str, Any]) -> str:
    d = (p.get("d") or "").strip()
    return f"{d} {p['u']}".strip() if p.get("u") else d



def _plugin_dialogs(words: list[str]) -> list[dict[str, Any]]:
    """Visible standard message boxes of any process that name the plug-in (or its vendor) in their title or text:
    plug-ins can open theirs outside Cubase's windows."""
    try:
        import win32gui

        from cubase_ai_bridge import desktop
    except ImportError:  # not on Windows
        return []
    found: list[int] = []
    win32gui.EnumWindows(lambda h, acc: acc.append(h) if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770" else True, found)
    out = []
    for h in found:
        texts = [desktop._get_text(k) for k in desktop._children(h) if win32gui.GetClassName(k) == "Static"]
        buttons = [desktop._get_text(k).replace("&", "") for k in desktop._children(h) if win32gui.GetClassName(k) == "Button"]
        title = win32gui.GetWindowText(h)
        blob = (title + " " + " ".join(texts)).casefold()
        if any(texts) and any(w and w.casefold() in blob for w in words):
            out.append({"title": title, "text": " ".join(t for t in texts if t)[:400], "buttons": buttons})
    return out

class DirectOps:
    def __init__(self, ops: "BridgeOps") -> None:
        from cubase_ai_bridge.ops import OpError

        self.ops = ops
        self.c = ops.c
        self.OpError = OpError
        if not hasattr(self.c, "plugin_objects"):
            self.c.plugin_objects = set()  # plug-in instances seen in slots: their parameters are no routing
        # Plug-in lists are cached on the client so they survive across tool calls (one fetch takes ~2 s).
        if not hasattr(self.c, "plugin_catalogs"):
            self.c.plugin_catalogs = {}
        self._catalogs: dict[str, list[dict[str, Any]]] = self.c.plugin_catalogs
        self._last_kind = ""
        self._last_channel = 0

    # ---------------------------------------------------------- primitives --

    LOAD_TIMEOUT_S = 90.0  # big instruments (sample players, XO ...) take well over 10 s to load

    def call(self, fn: str, *args: Any, timeout: float = 10.0) -> Any:
        return self.c.request("da", d="mix", fn=fn, a=list(args), timeout=timeout)["r"]

    def tree(self, obj: int, depth: int = 1, max_rows: int = 400) -> list[dict[str, Any]]:
        # Right after a MIDI import Cubase can hand out the new channel twice (getChildObjectID gives the same id at
        # two indexes), so a diff of the mixer saw two new tracks where there was one: keep each object once.
        rows = self.c.rows("datree", d="mix", obj=obj, depth=depth, max=max_rows, timeout=15)
        seen: set[int] = set()
        out = []
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"])
                out.append(r)
        return out

    def params(self, obj: int, query: str | None = None) -> list[dict[str, Any]]:
        # Script 1.3+ filters by title itself (q); older scripts ignore q and send everything.
        fields = {"q": query} if query else {}
        rows = self.c.rows("dapar", d="mix", obj=obj, timeout=60, **fields)
        return [r for r in rows if not query or query.casefold() in r["title"].casefold()]

    def pack(self, objs: list[int], titles: bool = False) -> dict[int, list[dict[str, Any]]]:
        """Values of many objects at once: {obj: [{tag, p, d(, title)}]}. Script 1.4+ packs them ('dapack',
        ~10x faster for big plug-ins); older scripts are read parameter by parameter ('dapar')."""
        from cubase_ai_bridge.client import BridgeError

        out: dict[int, list[dict[str, Any]]] = {int(o): [] for o in objs}
        ids = list(out)
        try:
            for i in range(0, len(ids), 40):
                for r in self.c.rows("dapack", d="mix", objs=ids[i:i + 40], t=1 if titles else 0, timeout=120):
                    for item in r["v"]:
                        entry = {"tag": int(item[0]), "p": item[1], "d": item[2]}
                        if titles:
                            entry["title"] = item[3]
                        out[int(r["o"])].append(entry)
        except BridgeError as e:
            if "unknown op" not in str(e):
                raise
            for o in ids:
                out[o] = [{"tag": int(p["tag"]), "p": p["p"], "d": p["d"], **({"title": p["title"]} if titles else {})}
                          for p in self.params(o)]
        return out

    def channel_id(self, ref: "ChannelRef") -> int:
        return int(self.c.request("rid", ref=f"{ref.g}:{ref.i}")["rid"])

    CHANNEL_TYPES = {"audiochannel": "audio", "synth": "instrument", "midichannel": "midi", "outputchannel": "output",
                     "inputchannel": "input", "groupchannel": "group", "fxchannel": "fx", "vcachannel": "vca",
                     "samplerchannel": "sampler"}

    def channel_types(self, refs: list[tuple[str, int]]) -> dict[tuple[str, int], str]:
        """Channel type per bank position (mixer object type names mapped to short words)."""
        root = int(self.call("getBaseObjectID"))
        kinds = {r["id"]: r["tname"] for r in self.tree(root, depth=1)[1:]}
        out = {}
        for g, i in refs:
            rid = int(self.c.request("rid", ref=f"{g}:{i}")["rid"])
            tname = kinds.get(rid, "").lower()
            out[(g, i)] = self.CHANNEL_TYPES.get(tname, tname or "unknown")
        return out

    # -------------------------------------------------------------- inserts --

    def instrument_slot(self, channel_obj: int) -> dict[str, Any] | None:
        """The instrument plug-in slot: a 'Slot' directly below an instrument channel."""
        rows = self.tree(channel_obj, depth=2)
        slot = next((r for r in rows if r["parent"] == channel_obj and r["tname"] == "Slot"), None)
        if slot is None:
            return None
        plug = next((r for r in rows if r["parent"] == slot["id"]), None)
        if plug:
            self.c.plugin_objects.add(plug["id"])
        return {
            "slot": "instrument", "id": slot["id"],
            "plugin_id": plug["id"] if plug else None, "plugin": plug["title"] if plug else None,
            "uid": plug["uname"].rsplit("-", 1)[0] if plug else None, "params": plug["npar"] if plug else 0,
        }

    def insert_slots(self, channel_obj: int) -> list[dict[str, Any]]:
        rows = self.tree(channel_obj, depth=1)
        self._last_kind = rows[0]["tname"] if rows else ""
        self._last_channel = channel_obj
        children = rows[1:]
        folder = next((r for r in children if r["uname"].strip().casefold() == "inserts"), None)
        if folder is None:
            raise self.OpError("this channel has no insert slots")
        rows = self.tree(folder["id"], depth=2)
        slots = [r for r in rows if r["parent"] == folder["id"]]
        out = []
        for n, slot in enumerate(slots):
            plug = next((r for r in rows if r["parent"] == slot["id"]), None)
            if plug:
                self.c.plugin_objects.add(plug["id"])
            out.append({
                "slot": n + 1,
                "id": slot["id"],
                "plugin_id": plug["id"] if plug else None,
                "plugin": plug["title"] if plug else None,
                "uid": plug["uname"].rsplit("-", 1)[0] if plug else None,
                "params": plug["npar"] if plug else 0,
            })
        return out

    def _slot_flag(self, slot_id: int, index: int) -> tuple[int, bool]:
        tag = int(self.call("getParameterTagByIndex", slot_id, index))
        return tag, float(self.call("getParameterProcessValue", slot_id, tag)) >= 0.5

    def _channel(self, spec: Any) -> tuple["ChannelRef", int, list[dict[str, Any]]]:
        ref = self.ops.resolve(spec)
        cid = self.channel_id(ref)
        return ref, cid, self.insert_slots(cid)

    def _pick_slot(self, slots: list[dict[str, Any]], insert: Any, loaded: bool = True) -> dict[str, Any]:
        if isinstance(insert, str) and insert.strip().casefold() in INSTRUMENT_WORDS:
            slot = self.instrument_slot(self._last_channel)
            if slot is None:
                raise self.OpError("this channel has no instrument slot (only instrument tracks have one)")
            if loaded and not slot["plugin"]:
                raise self.OpError("the instrument slot is empty")
            return slot
        if isinstance(insert, int) or (isinstance(insert, str) and insert.strip().isdigit()):
            n = int(insert)
            if not 1 <= n <= len(slots):
                raise self.OpError(f"insert slot must be 1..{len(slots)}")
            slot = slots[n - 1]
        else:
            want = str(insert).strip().casefold()
            used = [s for s in slots if s["plugin"]]
            hits = [s for s in used if s["plugin"].casefold() == want] or [s for s in used if want in s["plugin"].casefold()]
            if len(hits) != 1:
                raise self.OpError(
                    f"{'several' if hits else 'no'} inserts match {insert!r}",
                    [{"slot": s["slot"], "plugin": s["plugin"]} for s in used],
                )
            slot = hits[0]
        if loaded and not slot["plugin"]:
            raise self.OpError(f"insert slot {slot['slot']} is empty")
        return slot

    def _vendor(self, uid: str | None, slot_id: int | None = None, kind: str | None = None) -> str | None:
        if uid is None:
            return None
        for attempt in range(2):
            for catalog in self._catalogs.values():
                for entry in catalog:
                    if entry["uid"] == uid:
                        return entry["vendor"]
            if attempt == 0 and slot_id is not None and kind and kind not in self._catalogs:
                self.catalog(slot_id, kind)
        return None

    def list_inserts(self, spec: Any) -> dict[str, Any]:
        ref, cid, slots = self._channel(spec)
        inst = self.instrument_slot(cid)
        inserts = []
        for s in slots:
            if not s["plugin"]:
                continue
            _, on = self._slot_flag(s["id"], SLOT_ON)
            _, bypass = self._slot_flag(s["id"], SLOT_BYPASS)
            inserts.append({
                "slot": s["slot"], "plugin": s["plugin"], "vendor": self._vendor(s["uid"], slots[0]["id"], self._last_kind or "audio"),
                "uid": s["uid"], "on": on, "bypass": bypass, "parameters": s["params"],
            })
        result: dict[str, Any] = {"channel": ref.label(), "inserts": inserts, "empty_slots": [s["slot"] for s in slots if not s["plugin"]]}
        if inst is not None:
            result["instrument"] = ({"plugin": inst["plugin"], "vendor": self._vendor(inst["uid"], inst["id"], "instrument"), "uid": inst["uid"],
                                     "parameters": inst["params"]} if inst["plugin"] else None)
        return result

    def set_insert_state(self, spec: Any, insert: Any, on: bool | None = None, bypass: bool | None = None) -> dict[str, Any]:
        ref, _, slots = self._channel(spec)
        slot = self._pick_slot(slots, insert)
        changes: dict[str, Any] = {}
        for field, index, wanted in (("on", SLOT_ON, on), ("bypass", SLOT_BYPASS, bypass)):
            if wanted is None:
                continue
            tag, current = self._slot_flag(slot["id"], index)
            if current == wanted:
                changes[field] = {"ok": True, "was_already": True}
                continue
            self.call("setParameterProcessValue", slot["id"], tag, 1.0 if wanted else 0.0)
            changes[field] = {"ok": self._slot_flag(slot["id"], index)[1] == wanted}
        _, now_on = self._slot_flag(slot["id"], SLOT_ON)
        _, now_bypass = self._slot_flag(slot["id"], SLOT_BYPASS)
        return {"channel": ref.label(), "slot": slot["slot"], "plugin": slot["plugin"],
                "on": now_on, "bypass": now_bypass, "changes": changes}

    # -------------------------------------------------------------- catalog --

    def catalog(self, slot_id: int, kind: str) -> list[dict[str, Any]]:
        if kind not in self._catalogs:
            self._catalogs[kind] = self.c.rows("daplug", d="mix", slot=slot_id, timeout=20)
        return self._catalogs[kind]

    def _master_catalog(self) -> list[dict[str, Any]]:
        from cubase_ai_bridge.ops import ChannelRef

        slots = self.insert_slots(self.channel_id(ChannelRef("out", 0, "")))
        return self.catalog(slots[0]["id"], self._last_kind or "audio")

    @staticmethod
    def _public_entry(e: dict[str, Any]) -> dict[str, Any]:
        return {"name": e["name"], "vendor": e["vendor"], "category": e["sub"], "format": e["fmt"], "uid": e["uid"]}

    def list_plugins(self, query: str = "", vendor: str | None = None, category: str | None = None, limit: int = 50) -> dict[str, Any]:
        terms = [t for t in query.casefold().split() if t]
        hits = []
        catalog = self._master_catalog()
        for e in catalog:
            hay = f"{e['name']} {e['vendor']} {e['sub']} {e['path']}".casefold()
            if not all(t in hay for t in terms):
                continue
            if vendor and vendor.casefold() not in (e["vendor"] or "").casefold():
                continue
            if category and category.casefold() not in f"{e['sub']} {e['path']}".casefold():
                continue
            hits.append(self._public_entry(e))
        return {"total_installed": len(catalog), "matches": len(hits), "plugins": hits[:limit]}

    def resolve_plugin(self, catalog: list[dict[str, Any]], name: str, vendor: str | None) -> dict[str, Any]:
        pool = [e for e in catalog if not vendor or vendor.casefold() in (e["vendor"] or "").casefold()]
        want = name.strip().casefold()
        for hits in (
            [e for e in pool if e["uid"].casefold() == want],
            [e for e in pool if e["name"].casefold() == want],
            [e for e in pool if want in e["name"].casefold()],
        ):
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise self.OpError(f"several plug-ins match {name!r}; give the exact name or vendor",
                                   [self._public_entry(e) for e in hits[:20]])
        kind = self._last_kind or "this channel"
        raise self.OpError(
            f"no plug-in matching {name!r} can go into {kind} insert slots "
            "(MIDI channels take MIDI plug-ins; audio effects go on audio, instrument, group, FX or output channels)"
        )

    # ------------------------------------------------------- load / remove --

    def _slot_now(self, channel_obj: int, slot_no: Any) -> dict[str, Any]:
        if slot_no == "instrument":
            return self.instrument_slot(channel_obj) or {}
        return self.insert_slots(channel_obj)[int(slot_no) - 1]

    def _wait_slot(self, channel_obj: int, slot_no: Any, want_loaded: bool, timeout: float = 3.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            slot = self._slot_now(channel_obj, slot_no)
            if bool(slot.get("plugin")) == want_loaded or time.monotonic() > deadline:
                return slot
            time.sleep(0.15)

    def _slot_catalog(self, slots: list[dict[str, Any]], target: dict[str, Any]) -> list[dict[str, Any]]:
        # The plug-in list depends on the slot type (audio / MIDI inserts, instruments).
        if target["slot"] == "instrument":
            return self.catalog(target["id"], "instrument")
        return self.catalog(slots[0]["id"], self._last_kind or "audio")

    def load_plugin(self, spec: Any, plugin: str, slot: Any = None, vendor: str | None = None, replace: bool = False) -> dict[str, Any]:
        ref, cid, slots = self._channel(spec)
        if slot is None:
            target = next((s for s in slots if not s["plugin"]), None)
            if target is None:
                raise self.OpError("all insert slots are in use")
        else:
            target = self._pick_slot(slots, slot, loaded=False)
            if target["plugin"] and not replace:
                raise self.OpError(
                    f"insert slot {target['slot']} already holds {target['plugin']}; pass replace=true to swap it "
                    "(its current settings are discarded)"
                )
        entry = self.resolve_plugin(self._slot_catalog(slots, target), plugin, vendor)
        try:
            ok = bool(self.call("pm.trySetSlotPlugin", target["id"], entry["uid"], True, timeout=15))
        except BridgeTimeout:
            ok = self._await_load(entry)
        after = self._wait_slot(cid, target["slot"], True)
        loaded = after["uid"] == entry["uid"]
        result = {
            "ok": ok and loaded, "channel": ref.label(), "slot": target["slot"],
            "plugin": entry["name"], "vendor": entry["vendor"], "replaced": target["plugin"] if target["plugin"] else None,
            "parameters": after["params"],
        }
        if not result["ok"]:
            result["error"] = f"Cubase did not load {entry['name']} (trySetSlotPlugin returned {ok})"
        return result

    def _await_load(self, entry: dict[str, Any]) -> bool:
        """A load that takes longer than the request: watch for a window the plug-in opens (a missing-content warning
        blocks Cubase until someone answers it) and wait until Cubase answers again."""
        deadline = time.monotonic() + self.LOAD_TIMEOUT_S
        while time.monotonic() < deadline:
            shown = _plugin_dialogs([entry["name"], entry.get("vendor", "")])
            if shown:
                raise self.OpError(f"loading {entry['name']}: a window waits for an answer and blocks Cubase; answer it "
                                   "there (it is not Cubase's own dialog)", shown)
            try:
                self.call("getBaseObjectID", timeout=3)
                return True
            except BridgeTimeout:
                continue
        raise self.OpError(f"loading {entry['name']}: Cubase has not answered for {self.LOAD_TIMEOUT_S:.0f} s")

    def remove_plugin(self, spec: Any, insert: Any) -> dict[str, Any]:
        ref, cid, slots = self._channel(spec)
        slot = self._pick_slot(slots, insert)
        # resetSlotPlugin opens a modal "Discard / Keep" dialog when the plug-in was edited.
        # trySetSlotPlugin(dontAskDiscard=True) swaps without asking, and resetting a freshly
        # loaded (unedited) plug-in does not ask either.
        catalog = self._slot_catalog(slots, slot)
        preferred = INSTRUMENT_STAND_INS if slot["slot"] == "instrument" else ("StudioEQ",)
        stand_in = next((e for name in preferred for e in catalog if e["name"] == name and e["uid"] != slot["uid"]), None) or \
            next((e for e in catalog if e["uid"] != slot["uid"]), None)
        if stand_in is not None:
            self.call("pm.trySetSlotPlugin", slot["id"], stand_in["uid"], True, timeout=self.LOAD_TIMEOUT_S)
        self.call("pm.resetSlotPlugin", slot["id"])
        after = self._wait_slot(cid, slot["slot"], False)
        return {"ok": not after["plugin"], "channel": ref.label(), "slot": slot["slot"], "removed": slot["plugin"]}

    # ----------------------------------------------------------- parameters --

    def _plugin_params(self, spec: Any, insert: Any, query: str | None = None) -> tuple["ChannelRef", dict[str, Any], list[dict[str, Any]]]:
        ref, _, slots = self._channel(spec)
        slot = self._pick_slot(slots, insert)
        return ref, slot, self.params(slot["plugin_id"], query)

    @staticmethod
    def _public_param(p: dict[str, Any]) -> dict[str, Any]:
        return {"index": p["index"] + 1, "name": p["title"], "value": p["p"], "display": _shown(p),
                "type": p["type"], "automatable": p["auto"]}

    def plugin_params(self, spec: Any, insert: Any, query: str | None = None, limit: int | None = None) -> dict[str, Any]:
        ref, slot, shown = self._plugin_params(spec, insert, query)
        kind = "instrument" if slot["slot"] == "instrument" else (self._last_kind or "audio")
        result = {"channel": ref.label(), "slot": slot["slot"],
                  "plugin": {"name": slot["plugin"], "vendor": self._vendor(slot["uid"], slot["id"], kind)},
                  "total_parameters": slot["params"], "matches": len(shown),
                  "parameters": [self._public_param(p) for p in shown[: limit or 400]]}
        if len(shown) > (limit or 400):
            result["note"] = "list truncated; narrow it with query or raise limit"
        return result

    @staticmethod
    def _find(params: list[dict[str, Any]], param: Any) -> dict[str, Any] | None:
        if isinstance(param, int) or (isinstance(param, str) and param.strip().isdigit()):
            n = int(param)
            return next((p for p in params if p["index"] + 1 == n), None)
        want = str(param).strip().casefold()
        exact = [p for p in params if p["title"].casefold() == want]
        if len(exact) == 1:
            return exact[0]
        part = [p for p in params if want in p["title"].casefold()]
        return part[0] if len(part) == 1 else None

    def _read(self, obj: int, tag: int) -> dict[str, Any]:
        d = self.call("getParameterDisplayValue", obj, tag)
        u = self.call("getParameterDisplayUnits", obj, tag)
        return {"p": float(self.call("getParameterProcessValue", obj, tag)), "d": d, "u": u}

    def set_plugin_param(self, spec: Any, insert: Any, param: Any, value: float | None = None, display: Any = None) -> dict[str, Any]:
        if isinstance(value, str):  # a text given as value ("Off", "-3 dB") is a display value
            try:
                value = float(value)
            except ValueError:
                value, display = None, value
        if value is None and display is None:
            raise self.OpError("give value (0-1) or display (number in display units, or text)")
        by_index = isinstance(param, int) or (isinstance(param, str) and param.strip().isdigit())
        ref, _, slots = self._channel(spec)
        slot = self._pick_slot(slots, insert)
        # Large instruments have thousands of parameters: fetch only the ones whose title matches.
        params = [] if by_index else self.params(slot["plugin_id"], str(param).strip())
        if by_index:
            n = int(param)
            if not 1 <= n <= slot["params"]:
                raise self.OpError(f"parameter index must be 1..{slot['params']}")
            tag = int(self.call("getParameterTagByIndex", slot["plugin_id"], n - 1))
            now = self._read(slot["plugin_id"], tag)
            target = {"index": n - 1, "tag": tag, "title": self.call("getParameterTitle", slot["plugin_id"], tag, 128), **now}
        else:
            target = self._find(params, param)
        if target is None:
            raise self.OpError(f"parameter {param!r} not found (or ambiguous) on {slot['plugin']}", [p["title"] for p in params][:120])
        obj, tag = slot["plugin_id"], target["tag"]
        before = _shown(target)
        if value is not None:
            self.call("setParameterProcessValue", obj, tag, min(1.0, max(0.0, float(value))))
            method, ok = "value", True
        else:
            ok, method = self.write_value(obj, tag, display)
        after = self._read(obj, tag)
        result = {
            "ok": ok, "channel": ref.label(), "slot": slot["slot"], "plugin": slot["plugin"],
            "parameter": target["title"], "index": target["index"] + 1, "method": method,
            "before": before, "after": _shown(after), "value": after["p"],
        }
        if not ok:
            result["error"] = f"could not reach {display!r}; Cubase shows {_shown(after)!r}"
        return result

    def write_value(self, obj: int, tag: int, display: Any, choice: bool = False) -> tuple[bool, str]:
        """Reach a display value; returns (reached, method).

        Numbers ("2.5", "-3.5 dB", "1200 Hz", "50%"; "1/16" or "Low Shelf" are texts) go through Cubase's
        text parser, then plain-value conversion, then bisection; texts through the parser, then a sweep
        for the matching display. choice=True sweeps straight away: for some option lists Cubase's parser
        picks a wrong entry (pre-filter slope '24 dB/Oct' -> '48 dB/Oct')."""
        text = str(display).strip()
        number = None
        if isinstance(display, (int, float)) and not isinstance(display, bool):
            number = float(display)
        elif _NUMERIC_TEXT.fullmatch(text):
            number = parse_number(text)
        if choice:
            return self._sweep(obj, tag, text, None), "sweep"
        self.call("setParameterDisplayValue", obj, tag, text)
        if self._matches(self._read(obj, tag), text, number):
            return True, "display_text"
        if number is None:
            return self._sweep(obj, tag, text, None), "sweep"
        p = self.call("convertParameterPlainToProcessValue", obj, tag, number)
        if p is not None:  # None: the number is outside the parameter's range
            self.call("setParameterProcessValue", obj, tag, min(1.0, max(0.0, float(p))))
            if self._matches(self._read(obj, tag), text, number):
                return True, "plain_value"
        return self._bisect(obj, tag, number), "bisect"

    def flag(self, obj: int, tag: int) -> bool:
        return float(self.call("getParameterProcessValue", obj, tag)) >= 0.5

    def set_flag(self, obj: int, tag: int, on: bool) -> dict[str, Any]:
        """On/off parameters ignore display texts such as 'On'; their process value is 0 or 1."""
        if self.flag(obj, tag) == bool(on):
            return {"ok": True, "was_already": True}
        self.call("setParameterProcessValue", obj, tag, 1.0 if on else 0.0)
        return {"ok": self.flag(obj, tag) == bool(on)}

    def is_index_param(self, obj: int, tag: int) -> bool:
        """Parameters whose process value is an index instead of 0..1: output routing and send destinations
        (e.g. 49 = 'Stereo Out'), mute, select. Their plain value converts to itself. Sweeping or bisecting one
        walks through every choice -- a sweep of a channel's output once left it on 'no bus' -- so both refuse."""
        p = float(self.call("getParameterProcessValue", obj, tag))
        if not -1e-9 <= p <= 1.0 + 1e-9:
            return True
        if obj in self.c.plugin_objects:
            return False  # many plug-ins convert plain = normalized: that says nothing about routing
        two = self.call("convertParameterPlainToProcessValue", obj, tag, 2.0)
        return two is not None and abs(float(two) - 2.0) < 1e-9

    def _refuse_index_param(self, obj: int, tag: int) -> None:
        if self.is_index_param(obj, tag):
            title = self.call("getParameterTitle", obj, tag, 64)
            raise self.OpError(f"parameter {title!r} holds an index (routing, selection or a switch), not a 0-1 value; "
                               "it is not swept or bisected (that would step through every routing choice)")

    @staticmethod
    def _matches(now: dict[str, Any], text: str, number: float | None) -> bool:
        if number is not None:
            got = parse_number(now["d"])
            return got is not None and abs(got - number) <= max(abs(number) * 0.01, 0.011)
        shown = (now["d"] or "").strip().casefold()
        want = text.casefold()
        return shown == want or shown == want.replace(" ", "")

    def _bisect(self, obj: int, tag: int, number: float, iterations: int = 24) -> bool:
        """Find the value whose display shows `number` (displays are monotonic in the value)."""
        def shown_at(p: float) -> float | None:
            self.call("setParameterProcessValue", obj, tag, p)
            return parse_number(self.call("getParameterDisplayValue", obj, tag))

        self._refuse_index_param(obj, tag)
        original = float(self.call("getParameterProcessValue", obj, tag))
        lo_v, hi_v = shown_at(0.0), shown_at(1.0)
        if lo_v is None or hi_v is None or not (min(lo_v, hi_v) - 1e-9 <= number <= max(lo_v, hi_v) + 1e-9):
            self.call("setParameterProcessValue", obj, tag, original)
            return False
        rising = hi_v >= lo_v
        lo, hi = 0.0, 1.0
        best = (abs(lo_v - number), 0.0)
        for _ in range(iterations):
            mid = (lo + hi) / 2
            v = shown_at(mid)
            if v is None:
                break
            best = min(best, (abs(v - number), mid))
            if abs(v - number) <= max(abs(number) * 0.001, 1e-6):
                break
            if (v < number) == rising:
                lo = mid
            else:
                hi = mid
        self.call("setParameterProcessValue", obj, tag, best[1])
        return self._matches(self._read(obj, tag), str(number), number)

    @staticmethod
    def _step_value(ranges: list[tuple[Any, float, float]], lo: float, hi: float) -> list[float]:
        """Values to try for the option shown from lo (scanned) to hi: first option k of n at exactly k/(n-1),
        the value a discrete parameter stores, then lo. Cubase's display and its audio can round differently (the
        channel EQ type shows floor(v*7) but plays round(v*7): the middle of 'Low Shelf I' played High Pass I), and
        k/(n-1) is the same option under both. The scan steps in 1/128, so k/(n-1) may lie just below lo; a value
        nearer the neighbouring options means the scan missed some, and only lo is tried."""
        n = len(ranges)
        k = next(i for i, (_, a, _) in enumerate(ranges) if a == lo)
        prev = ranges[k - 1][1] if k else 0.0
        if n > 1:
            v = k / (n - 1)
            if (prev < v or k == 0) and v <= hi + 1e-9:
                return [v, lo] if abs(v - lo) > 1e-9 else [v]
        return [lo]

    def _sweep(self, obj: int, tag: int, text: str, number: float | None) -> bool:
        self._refuse_index_param(obj, tag)
        steps = self.c.rows("dascan", d="mix", obj=obj, tag=tag, timeout=15)
        if not steps:
            return False
        bounds = [s["p"] for s in steps[1:]] + [1.0]
        ranges = [(s["d"], s["p"], hi) for s, hi in zip(steps, bounds)]
        if number is not None:
            scored = [(abs(parse_number(d) - number), lo, hi, d) for d, lo, hi in ranges if parse_number(d) is not None]
            if not scored:
                return False
            _, lo, hi, chosen = min(scored)
        else:
            want = text.casefold()
            hits = [(d, lo, hi) for d, lo, hi in ranges if (d or "").strip().casefold() == want] or \
                   [(d, lo, hi) for d, lo, hi in ranges if want in (d or "").casefold()]
            if not hits:
                raise self.OpError(f"no value displays {text!r}", {"available": [d for d, _, _ in ranges][:60]})
            chosen, lo, hi = hits[0]  # a part of the name picks the first option that contains it
        tries = self._step_value(ranges, lo, hi)
        for n, value in enumerate(tries):
            self.call("setParameterProcessValue", obj, tag, value)
            if self._matches(self._read(obj, tag), (chosen or "").strip(), None):
                return True
            if number is not None and n == len(tries) - 1:
                return True  # a number reached as near as the options allow
        return False

    # ------------------------------------------------------------ raw access --

    def raw(self, action: str, obj: int | None = None, depth: int = 1, fn: str | None = None, args: list[Any] | None = None) -> Any:
        if action == "tree":
            root = obj if obj is not None else int(self.call("getBaseObjectID"))
            return self.tree(root, depth=depth)
        if action == "params":
            return self.params(int(obj))
        if action == "call":
            return self.call(str(fn), *(args or []))
        raise self.OpError(f"unknown action {action!r}")
