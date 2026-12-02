"""
MIDI files in and out.

Out (cubase_export_midi): Cubase's own MIDI export (every track, the tempo track and signatures; tempo ramps come
as steps), cut to the wanted tracks and bars, moved to start at 0 and written with mido; controller values set
before the cut (CC, pitch bend, program) are carried to its start. The written file is read back and checked.

In (cubase_write_midi midi_file=...): the notes and controller events of a file - all its tracks, or one; all of
it, or some of its bars - as the plan to write at a bar of a track. Positions are musical (quarters): the file's
own tempo does not matter.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cubase_ai_bridge.arrangement import PPQ, read_midi_file

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

CARRY = ("control_change", "pitchwheel", "program_change")
CARRY_META = ("set_tempo", "time_signature", "key_signature")


class MidiFileError(Exception):
    def __init__(self, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.details = details


def _pick(tracks: list[dict[str, Any]], track: Any) -> list[dict[str, Any]]:
    """None: every track with notes or controllers; a number: the n-th of those (1-based); a name: exact, or the
    one track whose name contains it."""
    usable = [t for t in tracks if t["notes"] or t["events"]]
    if not usable:
        raise MidiFileError("the file holds no notes or controller events")
    if track is None:
        return usable
    names = [t["name"] or f"(track {i + 1})" for i, t in enumerate(usable)]
    if isinstance(track, int) or str(track).strip().isdigit():
        n = int(track)
        if not 1 <= n <= len(usable):
            raise MidiFileError(f"midi_track is 1..{len(usable)}", names)
        return [usable[n - 1]]
    want = str(track).casefold()
    hits = [t for t in usable if t["name"].casefold() == want] or [t for t in usable if want in t["name"].casefold()]
    if len(hits) != 1:
        raise MidiFileError(f"no single track named {track!r} in the file" if not hits else
                            f"several tracks match {track!r}", names)
    return hits


def load(path: str | Path, track: Any = None, bars: Any = None) -> dict[str, Any]:
    """Notes [pitch, start_q, length_q, velocity] and events [(q, message)] relative to the start of `bars`
    ([first, last] bars of the file, both included; default: from the file start), the range length in quarters
    (None without bars) and what was taken."""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise MidiFileError(f"no such MIDI file: {p}")
    try:
        mf = read_midi_file(p.read_bytes())
    except Exception as e:  # noqa: BLE001 - mido raises several kinds for broken files
        raise MidiFileError(f"cannot read {p.name}: {e}") from None
    chosen = _pick(mf["tracks"], track)
    tempo = mf["tempo"]
    lo, hi = 0, None
    if bars is not None:
        first, last = (int(bars), int(bars)) if isinstance(bars, (int, float, str)) else (int(bars[0]), int(bars[-1]))
        if first < 1 or last < first:
            raise MidiFileError("midi_bars is [first, last] with 1 <= first <= last")
        lo, hi = tempo.bar_start(first), tempo.bar_start(last + 1)
    notes = []
    for t in chosen:
        for n in t["notes"]:
            if n["start"] < lo or (hi is not None and n["start"] >= hi):
                continue
            end = n["end"] if hi is None else min(n["end"], hi)
            notes.append([n["key"], round((n["start"] - lo) / PPQ, 6), round(max(1.0, end - n["start"]) / PPQ, 6), n["vel"]])
    events: list[tuple[float, Any]] = []
    for t in chosen:
        before: dict[tuple[Any, ...], Any] = {}
        for tick, msg in t["events"]:
            m = msg.copy(channel=0) if hasattr(msg, "channel") else msg
            if tick < lo:
                if m.type in CARRY:
                    before[(m.type, getattr(m, "control", None))] = m
                continue
            if hi is not None and tick >= hi:
                continue
            events.append((round((tick - lo) / PPQ, 6), m))
        events += [(0.0, m) for m in before.values()]
    events.sort(key=lambda e: e[0])
    if not notes and not events:
        raise MidiFileError("nothing in that range of the file", {"tracks": [t["name"] for t in chosen]})
    first_bpm = tempo.bpm_at(lo)
    entry = tempo._bar_entry(lo)
    sig = f"{entry[2]}/{entry[3]}"
    return {"notes": sorted(notes, key=lambda n: (n[1], n[0])), "events": events,
            "length_q": None if hi is None else (hi - lo) / PPQ,
            "taken": {"file": str(p), "tracks": [t["name"] for t in chosen], "notes": len(notes),
                      "controller_events": len(events), "file_tempo_bpm": round(first_bpm, 2),
                      **({"bars": [int(b) for b in ([bars] if isinstance(bars, (int, float, str)) else [bars[0], bars[-1]])]}
                         if bars is not None else {}), "signature": sig}}


# -------------------------------------------------------------------- export --

def crop(mid: Any, keep: set[int], lo: int, hi: int | None) -> Any:
    """A copy of a mido file with only the tracks in `keep` (indices), the events from tick lo to hi moved to 0;
    notes started inside end at hi at the latest, controller / tempo / signature states before lo carried to 0."""
    import mido

    out = mido.MidiFile(type=1 if len(keep) > 1 else mid.type, ticks_per_beat=mid.ticks_per_beat)
    for i, tr in enumerate(mid.tracks):
        if i not in keep:
            continue
        absolute = []
        now = 0
        for msg in tr:
            now += msg.time
            absolute.append((now, msg))
        rows: list[tuple[int, int, Any]] = []  # (tick, order, message): offs before ons at the same tick
        carried: dict[tuple[Any, ...], Any] = {}
        sounding: dict[tuple[int, int], int] = {}
        for tick, msg in absolute:
            if msg.type == "end_of_track":
                continue
            if msg.is_meta and msg.type in ("track_name", "instrument_name", "sequence_number", "device_name"):
                rows.append((0, 0, msg))
                continue
            on = msg.type == "note_on" and msg.velocity > 0
            off = msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0)
            key = (getattr(msg, "channel", 0), getattr(msg, "note", 0))
            if on:
                if tick >= lo and (hi is None or tick < hi):
                    sounding[key] = sounding.get(key, 0) + 1
                    rows.append((tick - lo, 2, msg))
                continue
            if off:
                if sounding.get(key):
                    sounding[key] -= 1
                    end = tick if hi is None else min(tick, hi)
                    rows.append((end - lo, 1, msg))
                continue
            if tick < lo:
                if msg.type in CARRY or msg.type in CARRY_META:
                    carried[(msg.type, getattr(msg, "channel", None), getattr(msg, "control", None))] = msg
                continue
            if hi is not None and tick >= hi:
                continue
            rows.append((tick - lo, 3, msg))
        for (ch, note), n in sounding.items():  # no note-off (or after the file's end): close at the range end
            end = (hi - lo) if hi is not None else (absolute[-1][0] - lo if absolute else 0)
            rows += [(end, 1, mido.Message("note_off", channel=ch, note=note, velocity=0))] * n
        rows += [(0, 0, m) for m in carried.values()]
        rows.sort(key=lambda r: (r[0], r[1]))
        track = mido.MidiTrack()
        last = 0
        for tick, _, msg in rows:
            track.append(msg.copy(time=max(0, tick - last)))
            last = max(last, tick)
        track.append(mido.MetaMessage("end_of_track", time=0))
        out.tracks.append(track)
    return out


class MidiFileOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.arrangement import ArrangementOps
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.arr = ArrangementOps(pm)
        self.Error = ProjectError

    def export(self, path: str, tracks: Any = None, start: Any = None, end: Any = None,
               overwrite: bool = False) -> dict[str, Any]:
        import mido

        dest = Path(str(path)).expanduser()
        if dest.suffix.lower() not in (".mid", ".midi"):
            dest = dest.with_suffix(".mid")
        if dest.exists() and not overwrite:
            raise self.Error(f"{dest} exists; pass overwrite=true to replace it")
        if end is not None and start is None:
            raise self.Error("end needs start")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        tmp = self.arr._temp(".mid")
        try:
            answered = self.arr._save_as(ops, "File/Export MIDI File", tmp, "exporting the MIDI file", self.arr._valid_midi,
                                         message_ok=True)
            if answered is None:
                raise self.Error("Cubase has no MIDI to export: the project has no MIDI or instrument data")
            raw = tmp.read_bytes()
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        mid = mido.MidiFile(file=__import__("io").BytesIO(raw))
        parsed = read_midi_file(raw)
        tempo = parsed["tempo"]
        scale = mid.ticks_per_beat / PPQ
        lo = round(tempo.bar_start(int(start)) * scale) if start is not None else 0
        hi = round(tempo.bar_start(int(end) + 1) * scale) if end is not None else None
        names = []
        for tr in mid.tracks:
            names.append(next((m.name for m in tr if m.type == "track_name"), ""))
        has_notes = [any(m.type == "note_on" for m in tr) for tr in mid.tracks]
        has_channel = [any(not m.is_meta and m.type != "sysex" for m in tr) for tr in mid.tracks]
        if tracks in (None, "all"):
            wanted = {i for i, c in enumerate(has_channel) if c}
        else:
            want = [tracks] if isinstance(tracks, str) else list(tracks)
            wanted = set()
            for w in want:
                hits = [i for i, n in enumerate(names) if has_channel[i] and n.casefold() == str(w).casefold()] or \
                       [i for i, n in enumerate(names) if has_channel[i] and str(w).casefold() in n.casefold()]
                if not hits:
                    raise self.Error(f"no MIDI track {w!r} in Cubase's export", [n for n, c in zip(names, has_channel) if c])
                wanted.update(hits)
        conductor = {i for i, tr in enumerate(mid.tracks) if not has_channel[i] and
                     any(m.type in CARRY_META or m.type in ("marker", "cue_marker") for m in tr)}
        out = crop(mid, conductor | wanted, lo, hi)
        dest.parent.mkdir(parents=True, exist_ok=True)
        out.save(str(dest))
        # read back: every kept note is in the written file, where it was planned
        written = read_midi_file(dest.read_bytes())
        lo480, hi480 = lo / scale, (None if hi is None else hi / scale)
        rows = []
        ok = True
        for i in sorted(wanted):
            src = next((t for t in parsed["tracks"] if t["name"] == names[i]), None)
            planned = sorted(round(n["start"] - lo480) for n in (src["notes"] if src else [])
                             if n["start"] >= lo480 and (hi480 is None or n["start"] < hi480))
            got_t = next((t for t in written["tracks"] if t["name"] == names[i]), None)
            got = sorted(round(n["start"]) for n in (got_t["notes"] if got_t else []))
            same = planned == got
            ok = ok and same
            rows.append({"track": names[i], "notes": len(got), "controller_events": len(got_t["events"]) if got_t else 0,
                         **({} if same else {"planned_notes": len(planned)})})
        tempos = written["tempo"].tempos
        return {"ok": ok, "verified": ok, "file": str(dest), "tracks": rows,
                "range": {"from_bar": int(start) if start is not None else 1, **({"to_bar": int(end)} if end is not None else {})},
                "tempo": {"bpm_at_start": round(written["tempo"].bpm_at(0), 2), "tempo_events": len(tempos)},
                "how": "Cubase's MIDI export, cut to these tracks and bars with mido, read back note by note",
                "took_s": round(time.monotonic() - t0, 1)}
