"""
Tempo track and time signatures (Windows, Cubase 15).

The MIDI Remote API only sets one tempo (the transport's). Cubase's own File > Export / Import Master Track does the
rest, both through standard file pickers (checked in Cubase 15):

- The export (.smt) is XML: MTempoTrackEvent > TempoEvent list of MTempoEvent {BPM, PPQ = position in ticks of 480
  per quarter, Func = 1 when the tempo ramps linearly from the previous event to this one}; MSignatureTrackEvent >
  SignatureEvent list of MTimeSignatureEvent {Bar (0 = bar 1), Numerator, Denominator, Position (ticks)}.
- The import replaces both tracks with the file's events; a minimal file (no IDs that mean anything, no attributes,
  no Position: Cubase works it out from Bar) is enough. Each import keeps the previous tempo / signature track as an
  inactive track version ("v1" in the tempo track's version menu); Edit > Undo takes an import back.
- Parts, notes and automation keep their bar positions; audio events on tracks in linear time keep their seconds.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import TempoMap

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

SIGNATURE = re.compile(r"^\s*(\d{1,2})\s*/\s*(1|2|4|8|16|32)\s*$")
MIN_BPM, MAX_BPM = 20.0, 300.0
BPM_TOLERANCE = 0.01


class TempoError(ValueError):
    pass


# ------------------------------------------------------------- file format --

def parse_master(xml: bytes | str) -> dict[str, Any]:
    """Tempo events [(tick, bpm, ramp)] and signatures [(bar 1-based, numerator, denominator)] of a .smt file
    (the active tracks only; the copies kept in track versions are left out)."""
    root = ET.fromstring(xml)
    tempos: list[tuple[int, float, bool]] = []
    for ev in root.findall("obj[@class='MTempoTrackEvent']/list[@name='TempoEvent']/obj[@class='MTempoEvent']"):
        fields = {e.get("name"): e.get("value") for e in ev if e.tag in ("float", "int")}
        tempos.append((round(float(fields.get("PPQ", 0))), float(fields.get("BPM", 120)), fields.get("Func") == "1"))
    sigs: list[tuple[int, int, int]] = []
    for ev in root.findall("obj[@class='MSignatureTrackEvent']/list[@name='SignatureEvent']/obj[@class='MTimeSignatureEvent']"):
        fields = {e.get("name"): e.get("value") for e in ev if e.tag == "int"}
        sigs.append((int(fields.get("Bar", 0)) + 1, int(fields.get("Numerator", 4)), int(fields.get("Denominator", 4))))
    rehearsal = root.find("obj[@class='MTempoTrackEvent']/float[@name='RehearsalTempo']")
    return {"tempos": sorted(tempos), "signatures": sorted(sigs),
            "rehearsal_bpm": float(rehearsal.get("value")) if rehearsal is not None else None}


def master_xml(tempos: list[tuple[int, float, bool]], signatures: list[tuple[int, int, int]]) -> str:
    """A minimal master track file Cubase imports: tempo events (tick, bpm, ramp into it), signatures (bar, n, d)."""
    rows = []
    oid = 100
    for tick, bpm, ramp in tempos:
        oid += 1
        func = '\n            <int name="Func" value="1"/>' if ramp else ""
        rows.append(f'         <obj class="MTempoEvent" ID="{oid}">\n            <float name="BPM" value="{bpm:.6f}"/>\n'
                    f'            <float name="PPQ" value="{int(tick)}"/>{func}\n         </obj>')
    sig_rows = []
    for bar, num, den in signatures:
        oid += 1
        sig_rows.append(f'         <obj class="MTimeSignatureEvent" ID="{oid}">\n            <int name="Bar" value="{bar - 1}"/>\n'
                        f'            <int name="Numerator" value="{num}"/>\n            <int name="Denominator" value="{den}"/>\n'
                        '         </obj>')
    return ('<?xml version="1.0" encoding="utf-8"?>\n<MasterTrack>\n   <rootObjects>\n'
            '      <root name="Tempo Track" ID="1"/>\n      <root name="Signature Track" ID="2"/>\n   </rootObjects>\n'
            '   <obj class="MTempoTrackEvent" ID="1">\n      <list name="TempoEvent" type="obj">\n' + "\n".join(rows) +
            '\n      </list>\n   </obj>\n   <obj class="MSignatureTrackEvent" ID="2">\n'
            '      <list name="SignatureEvent" type="obj">\n' + "\n".join(sig_rows) + '\n      </list>\n   </obj>\n'
            '</MasterTrack>\n')


def signature_ticks(signatures: list[tuple[int, int, int]]) -> TempoMap:
    """A TempoMap with these signatures (bar, n, d) and any tempo: for bar <-> tick conversions."""
    rows: list[tuple[int, int, int]] = []
    for bar, num, den in sorted(signatures):
        rows.append((TempoMap([(0, 120)], rows).bar_start(bar) if rows else 0, num, den))
    return TempoMap([(0, 120)], rows or [(0, 4, 4)])


def tempo_map_of(master: dict[str, Any]) -> TempoMap:
    """TempoMap of parse_master() output."""
    smap = signature_ticks(master["signatures"])
    return TempoMap(master["tempos"], [(t, n, d) for t, _, n, d in smap.bars])


def parse_signature(value: Any) -> tuple[int, int]:
    m = SIGNATURE.match(str(value))
    if not m or int(m.group(1)) < 1:
        raise TempoError(f"time signature {value!r}: use 'numerator/denominator', e.g. '4/4', '3/4', '6/8', '7/8'")
    return int(m.group(1)), int(m.group(2))


def plan(current: dict[str, Any], tempo: Any = None, signature: Any = None, mode: str = "replace") -> dict[str, Any]:
    """The new tempo events and signatures. tempo: a number (one tempo throughout) or a list of
    {bar | position, bpm, ramp}; signature: 'n/d' (whole song) or a list of {bar, signature}. replace: the lists
    become the tracks (a list without bar 1 keeps the current value there); merge: they are added, replacing events
    at the same place. What is not given (tempo / signature) stays as it is."""
    if mode not in ("replace", "merge"):
        raise TempoError("mode is 'replace' or 'merge'")
    if tempo is None and signature is None:
        raise TempoError("give tempo and / or signature")
    notes: list[str] = []
    sigs = list(current["signatures"]) or [(1, 4, 4)]
    if signature is not None:
        items = [{"bar": 1, "signature": signature}] if isinstance(signature, str) else list(signature)
        given: dict[int, tuple[int, int]] = {}
        for item in items:
            if not isinstance(item, dict) or "signature" not in item:
                raise TempoError("signature list items are {bar, signature}")
            bar = int(item.get("bar", 1))
            if bar < 1:
                raise TempoError("bars start at 1")
            given[bar] = parse_signature(item["signature"])
        if mode == "replace":
            merged = dict(given)
            if 1 not in given:
                merged[1] = next(((n, d) for b, n, d in sigs if b == 1), (4, 4))
                notes.append(f"bar 1 keeps {merged[1][0]}/{merged[1][1]}")
        else:
            merged = {b: (n, d) for b, n, d in sigs}
            merged.update(given)
        sigs = sorted((b, n, d) for b, (n, d) in merged.items())
        # a signature equal to the one before it is no change
        sigs = [s for k, s in enumerate(sigs) if k == 0 or s[1:] != sigs[k - 1][1:]]
    smap = signature_ticks(sigs)
    tempos = list(current["tempos"]) or [(0, 120.0, False)]
    if tempo is not None:
        items = [{"bar": 1, "bpm": tempo}] if isinstance(tempo, (int, float)) else list(tempo)
        given_t: dict[int, tuple[float, bool]] = {}
        for item in items:
            if not isinstance(item, dict) or "bpm" not in item:
                raise TempoError("tempo list items are {bar or position, bpm, ramp}")
            bpm = float(item["bpm"])
            if not MIN_BPM <= bpm <= MAX_BPM:
                raise TempoError(f"tempo {bpm} BPM: Cubase takes {MIN_BPM:.0f}..{MAX_BPM:.0f}")
            if "position" in item and item["position"] is not None:
                tick = smap.parse_position(str(item["position"]))
                if tick is None:
                    raise TempoError(f"position {item['position']!r}: use bars+beats like '17. 3. 1.  0'")
            else:
                bar = item.get("bar", 1)
                whole = int(float(bar))
                if whole < 1:
                    raise TempoError("bars start at 1")
                start = smap.bar_start(whole)
                frac = float(bar) - whole
                tick = start + round(frac * (smap.bar_start(whole + 1) - start))
            given_t[int(tick)] = (bpm, bool(item.get("ramp", False)))
        if mode == "replace":
            if 0 not in given_t:
                first = next((b for t, b, _ in tempos if t == 0), tempos[0][1])
                given_t[0] = (first, False)
                notes.append(f"bar 1 keeps {round(first, 3)} BPM")
            merged_t = given_t
        else:
            merged_t = {t: (b, r) for t, b, r in tempos}
            merged_t.update(given_t)
        tempos = sorted((t, b, r if t > 0 else False) for t, (b, r) in merged_t.items())
    return {"tempos": tempos, "signatures": sigs, "notes": notes}


def describe(master: dict[str, Any]) -> dict[str, Any]:
    tm = tempo_map_of(master)
    return {"tempo_bpm": round(tm.bpm, 3), "time_signature": tm.signature, **{
        f"{k}_changes": v for k, v in tm.changes().items() if v}}


def compare(want: dict[str, Any], got: dict[str, Any]) -> list[str]:
    issues = []
    wt, gt = want["tempos"], got["tempos"]
    if len(wt) != len(gt):
        issues.append(f"{len(gt)} tempo events, expected {len(wt)}")
    for (t1, b1, r1), (t2, b2, r2) in zip(wt, gt):
        if t1 != t2 or abs(b1 - b2) > BPM_TOLERANCE or r1 != r2:
            issues.append(f"tempo event at tick {t2}: {round(b2, 3)} BPM{' ramp' if r2 else ''}, expected tick {t1}, "
                          f"{round(b1, 3)} BPM{' ramp' if r1 else ''}")
    if list(want["signatures"]) != list(got["signatures"]):
        issues.append(f"signatures {got['signatures']}, expected {want['signatures']}")
    return issues


# ------------------------------------------------------------ Cubase side --

class MasterTrackOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps

        self.pm = pm
        self.desk = pm.desk
        self.arr = ArrangementOps(pm)
        self.Error = self.arr.Error

    @staticmethod
    def _valid(path: Path) -> bool:
        try:
            ET.parse(path)
            return True
        except (OSError, ET.ParseError):
            return False

    def export(self, ops: Any) -> dict[str, Any]:
        """The project's tempo / signature tracks, read from File > Export Master Track."""
        path = self.arr._temp(".smt")
        try:
            self.arr._save_as(ops, "File/Export Master Track", path, "exporting the tempo track", self._valid)
            return parse_master(path.read_bytes())
        finally:
            try:
                path.unlink()
            except OSError:
                pass

    def import_file(self, ops: Any, path: Path) -> None:
        known = {d.hwnd for d in self.desk.dialogs()}
        ops.run_command("File/Import Master Track", confirm=True)
        picker = self.desk.wait_for(lambda: next((d for d in self.desk.dialogs() if d.hwnd not in known and d.standard), None), 10.0)
        if picker is None:
            d = self.pm._dialog()
            raise self.pm._pending(d, "importing the tempo track") if d else self.Error("Cubase did not open the tempo track file picker")
        edit = self.desk.child_edit(picker.hwnd, 1148) or self.desk.child_edit(picker.hwnd)
        if edit is None:
            raise self.Error("the tempo track file picker has no file name box", picker.describe())
        self.desk.set_text(edit, str(path))
        self.desk.press(edit, 0x0D)
        if not self.desk.wait_for(lambda: all(d.hwnd != picker.hwnd for d in self.desk.dialogs()), 6.0):
            raise self.Error("the tempo track file picker is still open (file refused?)", {"file": str(path)})
        time.sleep(0.3)
        d = next((d for d in self.desk.dialogs() if d.hwnd not in known), None)
        if d is not None:
            raise self.pm._pending(d, "importing the tempo track")

    def read(self) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        master = self.export(ops)
        return {**describe(master), "signatures": [f"{n}/{d} from bar {b}" for b, n, d in master["signatures"]]}

    def write(self, tempo: Any = None, signature: Any = None, mode: str = "replace", dry_run: bool = False,
              verify: bool = True) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        current = self.export(ops)
        try:
            new = plan(current, tempo, signature, mode)
        except TempoError as e:
            raise self.Error(str(e)) from None
        want = {"tempos": new["tempos"], "signatures": new["signatures"]}
        result: dict[str, Any] = {"before": describe(current), "after": describe(want), "mode": mode}
        if new["notes"]:
            result["kept"] = new["notes"]
        if dry_run:
            return {**result, "dry_run": "nothing was changed"}
        if compare(want, current) == []:
            return {**result, "ok": True, "note": "the tempo track already holds exactly this"}
        folder = Path(tempfile.gettempdir()) / "cubase_ai_bridge"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"tempo_{os.getpid()}_{int(time.time() * 1000)}.smt"
        path.write_text(master_xml(want["tempos"], want["signatures"]), encoding="utf-8")
        cursor = ops.transport().get("position")
        try:
            self.import_file(ops, path)
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        if verify:
            got = self.export(ops)
            issues = compare(want, got)
            result["verified"] = not issues
            if issues:
                result["read_back"] = {"differences": issues[:20], "undo": "Edit/Undo takes the import back"}
            else:
                result.update(self._check_transport(ops, want))
        if cursor:
            ops.set_transport(position=cursor)
        result["notes"] = ("parts, notes and automation keep their bars; audio events on linear-time tracks keep their "
                           "seconds (they are not stretched). The previous tempo track stays as an inactive track version "
                           "(Edit/Undo also takes this back)")
        result["took_s"] = round(time.monotonic() - t0, 1)
        result["ok"] = result.get("verified", True) is not False
        return result

    def _check_transport(self, ops: Any, want: dict[str, Any]) -> dict[str, Any]:
        """Does Cubase play the tempo track (not a fixed rehearsal tempo)? The transport tempo at the last event."""
        tm = TempoMap(want["tempos"], [(0, 4, 4)])
        tick, _, bpm = tm.tempos[-1]
        smap = signature_ticks(want["signatures"])
        ops.set_transport(position=smap.position(tick))
        deadline = time.monotonic() + 1.0
        now = None
        while time.monotonic() < deadline:
            now = ops.transport().get("tempo_bpm")
            if now is not None and abs(now - bpm) <= 0.05:
                return {"playing_tempo": round(now, 3)}
            time.sleep(0.1)
        return {"playing_tempo": now, "warning": (f"the transport shows {now} BPM at {smap.position(tick)} instead of "
                                                  f"{round(bpm, 3)}: Cubase may play a fixed tempo (Transport/Tempo Track "
                                                  "Rehearsal Mode On/Off)")}
