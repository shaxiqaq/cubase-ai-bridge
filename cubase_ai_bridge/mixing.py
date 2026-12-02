"""
Channel strip of a Cubase 15 channel through direct access (MIDI Remote API 1.3):
pre-filter, channel EQ, strip modules and sends. Tags seen on Cubase 15.0.30
(they do not depend on the UI language):

    <channel>     1024 name (text, writable), 4102 output routing (an index, read-only)
      InputFilter 4201 pre-gain, 4202 phase, 4203/4204/4210 low cut on/freq/slope, 4205/4206/4211 high cut
      Strips      Slot 1..6: 4098 on, 4102 bypass, 4125 module ('未加载' = none loaded)
                    <module>  'EQ': band b (0-3) 4224+b on, 4228+b type, 4232+b gain, 4236+b freq, 4240+b Q
      Sends       Slot 1..8: 4096 on, 4097 level, 4098 pre-fader, 4099 destination (an index, 0 = no bus)

Limits of the API: strip modules cannot be loaded (trySetSlotPlugin refuses them, the module list of an
empty strip slot is empty) and routing cannot be changed (writes to 4099/4102 are ignored, or fall back to
'no bus'). Loaded modules and existing sends are fully readable and writable. New FX / group channels with
their routing come from Cubase's "Add Track To Selected" commands (ProjectOps.create_bus).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.protocol import parse_number

if TYPE_CHECKING:
    from cubase_ai_bridge.direct import DirectOps
    from cubase_ai_bridge.ops import ChannelRef

NAME, OUTPUT = 1024, 4102
PRE_GAIN, PHASE = 4201, 4202
FILTERS = {"low_cut": (4203, 4204, 4210), "high_cut": (4205, 4206, 4211)}  # on, frequency, slope
SLOPES = (6, 12, 24, 36, 48)
EQ_BANDS = 4
EQ_ON, EQ_TYPE, EQ_GAIN, EQ_FREQ, EQ_Q = 4224, 4228, 4232, 4236, 4240
MODULE_ON, MODULE_BYPASS = 4098, 4102
# The Strip section as a whole (its folder object): bypass and 'activate'. A channel's strip section starts
# inactive; the modules in it (the channel EQ included) do nothing until it is active. Switched on through the API
# it reads active at once, but Cubase only builds its processing when the project loads (measured in Cubase 15:
# an EQ cut on a freshly activated strip changed nothing until the project was saved and opened again; toggling
# the EQ / strip bypass did not help). Once loaded active, EQ changes are heard immediately.
STRIP_BYPASS, STRIP_ACTIVE = 4096, 4097
# Channel objects whose strip section was switched on through the API since a project last loaded: changes on them
# are not heard until it loads again (ProjectOps.open_project clears this).
_PENDING: set[int] = set()


def pending_reload() -> bool:
    return bool(_PENDING)


def clear_pending() -> None:
    _PENDING.clear()


RELOAD_NOTE = ("the channel's strip section (where the channel EQ sits) was inactive: it is switched on now, but "
               "Cubase builds its processing only when the project loads - until the project is saved and opened "
               "again (reload=true does that) the EQ / module changes are not heard")
SEND_ON, SEND_LEVEL, SEND_PRE, SEND_DEST = 4096, 4097, 4098, 4099

# Words for strip modules -> parts of the module names Cubase shows ("Standard Compressor", "Noise Gate" ...).
_GATE, _COMP, _EQ = ("gate",), ("compressor",), ("eq",)
_TOOLS, _SAT, _LIMIT = ("envshaper", "deesser", "de-esser", "tools"), ("saturation", "magneto"), ("limiter", "maximizer")
MODULE_WORDS = {
    "gate": _GATE, "noise gate": _GATE, "门": _GATE, "噪声门": _GATE,
    "compressor": _COMP, "comp": _COMP, "压缩": _COMP, "压缩器": _COMP,
    "eq": _EQ, "equalizer": _EQ, "均衡": _EQ, "均衡器": _EQ,
    "tools": _TOOLS, "工具": _TOOLS, "deesser": _TOOLS, "de-esser": _TOOLS, "envshaper": _TOOLS,
    "saturation": _SAT, "saturator": _SAT, "饱和": _SAT, "饱和器": _SAT,
    "limiter": _LIMIT, "limit": _LIMIT, "限制": _LIMIT, "限制器": _LIMIT, "限幅": _LIMIT,
}


def _flag(p: dict[str, Any] | None) -> bool | None:
    return None if p is None or p.get("p") is None or float(p["p"]) < 0 else float(p["p"]) >= 0.5


def _text(p: dict[str, Any] | None) -> str | None:
    if p is None:
        return None
    d, u = (p.get("d") or "").strip(), (p.get("u") or "").strip()
    return f"{d} {u}" if u and u.casefold() not in d.casefold() else d  # '24 dB/Oct' already names its unit


class ChannelStrip:
    def __init__(self, direct: "DirectOps") -> None:
        self.d = direct
        self.OpError = direct.OpError

    # -------------------------------------------------------------- layout --

    def _layout(self, spec: Any) -> dict[str, Any]:
        ref = self.d.ops.resolve(spec)
        cid = self.d.channel_id(ref)
        rows = self.d.tree(cid, depth=3)
        folders = {r["uname"].strip().casefold(): r["id"] for r in rows if r["parent"] == cid}

        def slots(folder: str) -> list[dict[str, Any]]:
            fid = folders.get(folder)
            found = [r for r in rows if r["parent"] == fid] if fid is not None else []
            return [{"n": n + 1, "id": s["id"], "child": next((r for r in rows if r["parent"] == s["id"]), None)}
                    for n, s in enumerate(found)]

        return {"ref": ref, "id": cid, "kind": rows[0]["tname"] if rows else "", "filter": folders.get("inputfilter"),
                "strips": slots("strips"), "sends": slots("sends"), "strip_folder": folders.get("strips")}

    def _section(self, lay: dict[str, Any]) -> dict[str, Any] | None:
        if lay.get("strip_folder") is None:
            return None
        v = self._vals(lay["strip_folder"])
        return {"active": _flag(v.get(STRIP_ACTIVE)), "bypass": _flag(v.get(STRIP_BYPASS))}

    def _ensure_active(self, lay: dict[str, Any], result: dict[str, Any]) -> None:
        """Switch an inactive strip section on (reported: the project must load again for it to be heard)."""
        sec = self._section(lay)
        if sec is None:
            return
        if sec["active"] is False:
            self.d.set_flag(lay["strip_folder"], STRIP_ACTIVE, True)
            _PENDING.add(lay["id"])
            result["strip_activated"] = True
            result["reload_needed"] = True
            result["note"] = RELOAD_NOTE
        elif lay["id"] in _PENDING:  # switched on earlier in this session, not loaded since
            result["reload_needed"] = True
            result["note"] = RELOAD_NOTE.replace("was inactive: it is switched on now", "was switched on earlier")
        if sec["bypass"]:
            result["strip_bypassed"] = True
            result["note"] = ((result.get("note") or "") + "; " if result.get("note") else "") + (
                "the channel's whole strip section is bypassed: nothing in it is heard")

    def _vals(self, obj: int) -> dict[int, dict[str, Any]]:
        return {int(p["tag"]): p for p in self.d.params(obj)}

    def _write(self, obj: int, tag: int, value: Any, choice: bool = False) -> dict[str, Any]:
        ok, method = self.d.write_value(obj, tag, value, choice=choice)
        now = _text(self.d._read(obj, tag))
        out: dict[str, Any] = {"ok": ok, "method": method, "now": now}
        if not ok:
            out["error"] = f"could not reach {value!r}; Cubase shows {now!r}"
        return out

    # ---------------------------------------------------------------- read --

    def _filter_state(self, obj: int) -> dict[str, Any]:
        v = self._vals(obj)
        out: dict[str, Any] = {name: {"on": _flag(v.get(on)), "freq": _text(v.get(freq)), "slope": _text(v.get(slope))}
                               for name, (on, freq, slope) in FILTERS.items()}
        out["pre_gain"] = _text(v.get(PRE_GAIN))
        out["phase_invert"] = _flag(v.get(PHASE))
        return out

    @staticmethod
    def _eq_slot(lay: dict[str, Any]) -> dict[str, Any] | None:
        return next((s for s in lay["strips"] if s["child"] and "eq" in (s["child"]["tname"].casefold(), s["child"]["title"].casefold())), None)

    def _eq_state(self, slot: dict[str, Any]) -> dict[str, Any]:
        v, sv = self._vals(slot["child"]["id"]), self._vals(slot["id"])
        bands = [{"band": b + 1, "on": _flag(v.get(EQ_ON + b)), "type": _text(v.get(EQ_TYPE + b)),
                  "gain": _text(v.get(EQ_GAIN + b)), "freq": _text(v.get(EQ_FREQ + b)), "q": _text(v.get(EQ_Q + b))}
                 for b in range(EQ_BANDS)]
        return {"strip_slot": slot["n"], "on": _flag(sv.get(MODULE_ON)), "bypass": _flag(sv.get(MODULE_BYPASS)), "bands": bands}

    def _modules(self, lay: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for s in lay["strips"]:
            if s["child"] is None:
                out.append({"slot": s["n"], "module": None})
                continue
            sv = self._vals(s["id"])
            out.append({"slot": s["n"], "module": s["child"]["title"], "on": _flag(sv.get(MODULE_ON)),
                        "bypass": _flag(sv.get(MODULE_BYPASS)), "parameters": s["child"]["npar"]})
        return out

    def _send_state(self, slot: dict[str, Any]) -> dict[str, Any]:
        v = self._vals(slot["id"])
        dest = v.get(SEND_DEST)
        routed = dest is not None and float(dest["p"]) >= 1  # index 0 = no bus
        return {"send": slot["n"], "destination": dest["d"] if routed else None, "on": _flag(v.get(SEND_ON)),
                "level": _text(v.get(SEND_LEVEL)), "pre_fader": _flag(v.get(SEND_PRE))}

    def read(self, spec: Any) -> dict[str, Any]:
        from cubase_ai_bridge.direct import DirectOps

        lay = self._layout(spec)
        result: dict[str, Any] = {"channel": lay["ref"].label(),
                                  "type": DirectOps.CHANNEL_TYPES.get(lay["kind"].lower(), lay["kind"] or "unknown"),
                                  "output": self.d.call("getParameterDisplayValue", lay["id"], OUTPUT) or None}
        if lay["filter"] is not None:
            result["pre_filter"] = self._filter_state(lay["filter"])
        eq = self._eq_slot(lay)
        result["eq"] = self._eq_state(eq) if eq else None
        section = self._section(lay)
        if section is not None:
            result["strip_section"] = section
        result["strip_modules"] = self._modules(lay)
        sends = [self._send_state(s) for s in lay["sends"]]
        result["sends"] = [s for s in sends if s["destination"] or s["on"]]
        result["free_sends"] = [s["send"] for s in sends if not s["destination"]]
        return result

    # --------------------------------------------------------- pre-filter --

    @staticmethod
    def _slope_text(slope: Any) -> str:
        n = parse_number(str(slope)) if not isinstance(slope, (int, float)) else float(slope)
        if n is None or int(n) not in SLOPES:
            raise ValueError(f"slope must be one of {', '.join(map(str, SLOPES))} dB/oct")
        return f"{int(n)} dB/Oct"

    def set_filter(self, spec: Any, low_cut: bool | None = None, low_cut_hz: float | None = None, low_cut_slope: Any = None,
                   high_cut: bool | None = None, high_cut_hz: float | None = None, high_cut_slope: Any = None,
                   pre_gain_db: float | None = None, phase_invert: bool | None = None) -> dict[str, Any]:
        lay = self._layout(spec)
        if lay["filter"] is None:
            raise self.OpError("this channel has no pre-filter (MIDI and VCA channels have none)")
        obj = lay["filter"]
        if phase_invert is not None:
            before = self._filter_state(obj)
            flip = self.d.set_flag(obj, PHASE, bool(phase_invert))
            if pre_gain_db is None and all(v is None for v in (low_cut, low_cut_hz, low_cut_slope, high_cut,
                                                                high_cut_hz, high_cut_slope)):
                return {"channel": lay["ref"].label(), "before": before, "after": self._filter_state(obj),
                        "changes": {"phase_invert": flip}}
        pg_change = None
        if pre_gain_db is not None:
            before = self._filter_state(obj)
            pg_change = change = self._write(obj, PRE_GAIN, float(pre_gain_db))
            if all(v is None for v in (low_cut, low_cut_hz, low_cut_slope, high_cut, high_cut_hz, high_cut_slope)):
                return {"channel": lay["ref"].label(), "before": before, "after": self._filter_state(obj),
                        "changes": {"pre_gain_db": change}}
        try:
            wanted = [(name, on, hz, None if slope is None else self._slope_text(slope))
                      for name, on, hz, slope in (("low_cut", low_cut, low_cut_hz, low_cut_slope),
                                                  ("high_cut", high_cut, high_cut_hz, high_cut_slope))]
        except ValueError as e:
            raise self.OpError(str(e)) from None
        if all(on is None and hz is None and slope is None for _, on, hz, slope in wanted):
            raise self.OpError("nothing to set: give low_cut / low_cut_hz / low_cut_slope or the high_cut ones")
        before = self._filter_state(obj)
        changes: dict[str, Any] = {} if pg_change is None else {"pre_gain_db": pg_change}
        for name, on, hz, slope in wanted:
            t_on, t_freq, t_slope = FILTERS[name]
            if hz is not None:
                changes[f"{name}_hz"] = self._write(obj, t_freq, float(hz))
            if slope is not None:
                changes[f"{name}_slope"] = self._write(obj, t_slope, slope, choice=True)
            if on is None and (hz is not None or slope is not None):
                on = True  # setting a filter means using it
            if on is not None:
                changes[name] = self.d.set_flag(obj, t_on, bool(on))
        return {"channel": lay["ref"].label(), "before": before, "after": self._filter_state(obj), "changes": changes}

    # ---------------------------------------------------------------- EQ --

    def set_eq(self, spec: Any, band: int, on: bool | None = None, type: str | None = None, gain_db: float | None = None,
               freq_hz: float | None = None, q: float | None = None) -> dict[str, Any]:
        b = int(band)
        if not 1 <= b <= EQ_BANDS:
            raise self.OpError(f"band must be 1..{EQ_BANDS}")
        if on is None and type is None and gain_db is None and freq_hz is None and q is None:
            raise self.OpError("nothing to set: give on, type, gain_db, freq_hz or q")
        lay = self._layout(spec)
        slot = self._eq_slot(lay)
        if slot is None:
            raise self.OpError("this channel has no channel EQ in its strip (MIDI channels have none)",
                               {"strip_modules": self._modules(lay)})
        obj, off = slot["child"]["id"], b - 1
        before = self._eq_state(slot)["bands"][off]
        changes: dict[str, Any] = {}
        if type is not None:
            changes["type"] = self._write(obj, EQ_TYPE + off, str(type), choice=True)
        for field, tag, value in (("freq_hz", EQ_FREQ, freq_hz), ("gain_db", EQ_GAIN, gain_db), ("q", EQ_Q, q)):
            if value is not None:
                changes[field] = self._write(obj, tag + off, float(value))
        if on is None and changes:
            on = True  # shaping a band means hearing it
        if on is not None:
            changes["on"] = self.d.set_flag(obj, EQ_ON + off, bool(on))
        state = self._eq_state(slot)
        result = {"channel": lay["ref"].label(), "band": b, "before": before, "after": state["bands"][off],
                  "eq_on": state["on"], "eq_bypass": state["bypass"], "changes": changes}
        if state["on"] is False or state["bypass"]:
            result["note"] = "the channel EQ itself is off or bypassed; switch it with cubase_set_strip_module module='eq'"
        if on:
            self._ensure_active(lay, result)
        return result

    # ------------------------------------------------------- strip modules --

    def _pick_module(self, lay: dict[str, Any], module: Any) -> dict[str, Any]:
        loaded = [{"slot": s["n"], "module": s["child"]["title"]} for s in lay["strips"] if s["child"]]
        name = lay["ref"].name
        if isinstance(module, int) or str(module).strip().isdigit():
            n = int(module)
            slot = next((s for s in lay["strips"] if s["n"] == n), None)
            if slot is None:
                raise self.OpError(f"strip slot must be 1..{len(lay['strips'])}" if lay["strips"] else "this channel has no strip")
            if slot["child"] is None:
                raise self.OpError(f"strip slot {n} of {name} is empty. " + self._cannot_load(), {"loaded_modules": loaded})
            return slot
        key = str(module).strip().casefold()
        words = MODULE_WORDS.get(key, (key,))
        hits = [s for s in lay["strips"] if s["child"] and any(w in s["child"]["title"].casefold() for w in words)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise self.OpError(f"several strip modules match {module!r}; give the strip slot number", {"loaded_modules": loaded})
        raise self.OpError(f"no strip module matching {module!r} is loaded on {name}. " + self._cannot_load(),
                           {"loaded_modules": loaded})

    @staticmethod
    def _cannot_load() -> str:
        return ("Cubase's MIDI Remote API cannot load strip modules: load it once in the MixConsole (Channel Strip), "
                "or use an insert plug-in instead (cubase_load_plugin, e.g. plugin='Compressor', then cubase_set_plugin_param)")

    def set_module(self, spec: Any, module: Any, on: bool | None = None, bypass: bool | None = None,
                   params: dict[str, Any] | None = None) -> dict[str, Any]:
        if on is None and bypass is None and not params:
            raise self.OpError("nothing to set: give on, bypass or params")
        lay = self._layout(spec)
        slot = self._pick_module(lay, module)
        obj = slot["child"]["id"]
        targets = []
        if params:
            plist = self.d.params(obj)
            for pname, value in params.items():
                p = self.d._find(plist, pname)
                if p is None:
                    raise self.OpError(f"parameter {pname!r} not found (or ambiguous) on {slot['child']['title']}",
                                       [x["title"] for x in plist])
                targets.append((pname, p, value))
        changes: dict[str, Any] = {}
        if on is not None:
            changes["on"] = self.d.set_flag(slot["id"], MODULE_ON, bool(on))
        if bypass is not None:
            changes["bypass"] = self.d.set_flag(slot["id"], MODULE_BYPASS, bool(bypass))
        for pname, p, value in targets:
            before = _text(p)
            if isinstance(value, bool):
                r = self.d.set_flag(obj, int(p["tag"]), value)
                r["now"] = _text(self.d._read(obj, int(p["tag"])))
            else:
                r = self._write(obj, int(p["tag"]), value)
            changes[p["title"]] = {"before": before, **r}
        sv = self._vals(slot["id"])
        result = {"channel": lay["ref"].label(), "slot": slot["n"], "module": slot["child"]["title"],
                  "on": _flag(sv.get(MODULE_ON)), "bypass": _flag(sv.get(MODULE_BYPASS)), "changes": changes}
        if on or params:
            self._ensure_active(lay, result)
        return result

    # --------------------------------------------------------------- sends --

    def _pick_send(self, lay: dict[str, Any], send: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        if not lay["sends"]:
            raise self.OpError("this channel has no sends")
        states = [(s, self._send_state(s)) for s in lay["sends"]]
        routed = [st for _, st in states if st["destination"]]
        if isinstance(send, int) or str(send).strip().isdigit():
            n = int(send)
            if not 1 <= n <= len(states):
                raise self.OpError(f"send must be 1..{len(states)} or a destination name")
            return states[n - 1]
        want = str(send).strip().casefold()
        hits = [x for x in states if x[1]["destination"] and x[1]["destination"].casefold() == want]
        ops = self.d.ops
        named = any((ops.st.title("ch", i) or "").casefold() == want for i in range(ops.nch))
        if not hits and not named:  # '混响' must not pick the send to '人声混响' when a channel '混响' exists
            hits = [x for x in states if x[1]["destination"] and want in x[1]["destination"].casefold()]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise self.OpError(f"several sends go to channels matching {send!r}; give the send number", {"sends": routed})
        raise self.OpError(
            f"no send of {lay['ref'].name} goes to {send!r}. " + self._cannot_route(), {"sends": routed})

    @staticmethod
    def _cannot_route() -> str:
        return ("Cubase's MIDI Remote API cannot change send destinations: route it with cubase_set_routing (saves and "
                "reopens the project), pick it once in the MixConsole, or create a "
                "new FX channel together with its send (cubase_create_bus type='fx')")

    def _level(self, obj: int, db: float) -> dict[str, Any]:
        if db <= -120:  # -inf
            self.d.call("setParameterProcessValue", obj, SEND_LEVEL, 0.0)
            now = self.d._read(obj, SEND_LEVEL)
            return {"ok": float(now["p"]) <= 1e-6, "method": "value", "now": _text(now)}
        return self._write(obj, SEND_LEVEL, db)

    def set_send(self, spec: Any, send: Any, on: bool | None = None, level_db: float | None = None,
                 pre_fader: bool | None = None) -> dict[str, Any]:
        if on is None and level_db is None and pre_fader is None:
            raise self.OpError("nothing to set: give on, level_db or pre_fader")
        lay = self._layout(spec)
        slot, before = self._pick_send(lay, send)
        if before["destination"] is None:
            raise self.OpError(f"send {slot['n']} of {lay['ref'].name} has no destination. " + self._cannot_route(),
                               {"sends": [st for _, st in ((s, self._send_state(s)) for s in lay["sends"]) if st["destination"]]})
        changes: dict[str, Any] = {}
        if level_db is not None:
            changes["level_db"] = self._level(slot["id"], float(level_db))
        if pre_fader is not None:
            changes["pre_fader"] = self.d.set_flag(slot["id"], SEND_PRE, bool(pre_fader))
        if on is None and level_db is not None and float(level_db) > -120:
            on = True  # a send level is meant to be heard
        if on is not None:
            changes["on"] = self.d.set_flag(slot["id"], SEND_ON, bool(on))
        return {"channel": lay["ref"].label(), "send": slot["n"], "destination": before["destination"],
                "before": before, "after": self._send_state(slot), "changes": changes}

    def sends(self, spec: Any) -> list[dict[str, Any]]:
        return [self._send_state(s) for s in self._layout(spec)["sends"]]

    # -------------------------------------------------------------- naming --

    def rename(self, ref: "ChannelRef", name: str) -> bool:
        """Writes the channel's name parameter; True when Cubase reports the new name."""
        cid = self.d.channel_id(ref)
        return self.rename_obj(cid, name)

    def rename_obj(self, cid: int, name: str) -> bool:
        self.d.call("setParameterDisplayValue", cid, NAME, name)
        return (self.d.call("getParameterDisplayValue", cid, NAME) or "") == name
