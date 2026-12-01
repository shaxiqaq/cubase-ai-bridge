"""
Importing audio / MIDI files and exporting the mixdown (Windows).

The MIDI Remote API sees neither events nor files, so these run Cubase's own
commands and answer its windows through window messages (no screen clicks):

- File/Import Audio File: Windows file picker (file name box = control 1148) -> the file lands on the
  selected track at the project cursor. Whether it did is read back with Transport/Locate Next Event on that
  track: the next event boundary after the cursor changes when a new event starts there.
- File/Import MIDI File: Cubase first asks whether to create a new project ('否' = import into this one),
  then the picker. The file's tracks become new tracks at the file's own timing (bar 1 = file start); a
  channel created this way gets no initial title event, so its name is taken from the mixer tree.
- File/Export Audio Mixdown opens a custom-drawn window whose file name box is a real Edit until it is
  committed with Enter. Audio Export/Perform Audio Export then exports with the window's settings over the
  cycle locators (default folder <project>/Mixdown). An existing file brings up 'Create unique file name /
  Overwrite / Cancel'.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

AUDIO_SUFFIXES = (".wav", ".aif", ".aiff", ".mp3", ".flac", ".ogg", ".m4a", ".w64", ".rf64")
MIDI_SUFFIXES = (".mid", ".midi", ".smf")
FILE_NAME_BOX = 1148
OK = ("确定", "OK")
NO = ("否", "No")
CREATE = ("创建", "Create")
IMPORT_OPTIONS = ("导入选项", "Import Options")
REUSE = ("重新使用", "Reuse")  # the file is in the pool already: use that clip instead of a new copy
EXPORT_WINDOW = ("导出音频缩混", "Export Audio Mixdown")
ABORT = ("中断", "Abort")
PROGRESS_BUTTONS = {"中断", "abort", "取消", "cancel"}
OVERWRITE = ("覆盖", "Overwrite")
UNIQUE = ("创建唯一文件名称", "Create Unique File Name")
BAR_FORMATS = ("小节+节拍", "bars+beats")


class MediaOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.project import ProjectError

        self.pm = pm
        self.desk = pm.desk
        self.Error = ProjectError

    # ------------------------------------------------------------ helpers --

    def _position_text(self, ops: Any, position: Any) -> str:
        """A bar number becomes 'N. 1. 1.  0' when Cubase shows bars+beats; other values go through as typed."""
        if isinstance(position, int) or (isinstance(position, str) and position.strip().isdigit()):
            tr = ops.transport()
            if (tr.get("position_format") or "").casefold() not in BAR_FORMATS:
                raise self.Error(f"a bar number needs Cubase's time display in bars+beats (now {tr.get('position_format')!r}); "
                                 f"give the position as shown by cubase_get_transport, e.g. {tr.get('position')!r}")
            return f"{int(position)}. 1. 1.  0"
        return str(position)

    def _locate(self, ops: Any, pos: str) -> str:
        ops.set_transport(position=pos)
        return ops.transport()["position"]

    def _next_boundary(self, ops: Any, pos: str) -> str:
        """Where Transport/Locate Next Event goes from pos on the selected track(s); the cursor is put back."""
        self._locate(ops, pos)
        ops.run_command("Transport/Locate Next Event")
        time.sleep(0.4)
        found = ops.transport()["position"]
        self._locate(ops, pos)
        return found

    def _mixer(self, ops: Any) -> list[dict[str, Any]]:
        if ops.direct is None:
            return []
        root = int(ops.direct.call("getBaseObjectID"))
        return ops.direct.tree(root, depth=1)[1:]

    def _new_dialog(self, known: set[int], timeout: float, want: Any = None) -> Any:
        def find() -> Any:
            for d in self.desk.dialogs():
                if d.hwnd not in known and (want is None or want(d)):
                    return d
            return None

        return self.desk.wait_for(find, timeout)

    def _pick_file(self, picker: Any, path: Path) -> None:
        edit = self.desk.child_edit(picker.hwnd, FILE_NAME_BOX) or self.desk.child_edit(picker.hwnd)
        if edit is None:
            raise self.Error("the file picker has no file name box", picker.describe())
        self.desk.set_text(edit, str(path))
        self.desk.press(edit, 0x0D)  # posted Enter = Open (a sent click would block while Cubase imports)

    def _settle_dialogs(self, known: set[int], answers: list[str], why: str, quiet: float = 1.2, timeout: float = 30.0) -> None:
        """Answer the import options dialog; stop at anything else; return once no new dialog shows for `quiet` s."""
        deadline = time.monotonic() + timeout
        calm_since = time.monotonic()
        while time.monotonic() < deadline:
            fresh = [d for d in self.desk.dialogs() if d.hwnd not in known]
            if not fresh:
                if time.monotonic() - calm_since >= quiet:
                    return
                time.sleep(0.2)
                continue
            d = fresh[0]
            ok = self.desk.find_button(d, *OK)
            if d.title in IMPORT_OPTIONS and ok:
                self.desk.post_click(ok)
                answers.append(f"{d.title}: {OK[0]}")
                known.add(d.hwnd)
            elif self.desk.find_button(d, *REUSE):
                self.desk.post_click(self.desk.find_button(d, *REUSE))
                answers.append(f"file already in the pool: {REUSE[0]}")
                known.add(d.hwnd)
            elif d.buttons and not all(b.strip().casefold() in PROGRESS_BUTTONS for b in d.buttons):
                raise self.pm._pending(d, why)
            # windows without buttons or with only Abort / Cancel ('正在复制文件...') are progress windows: wait
            time.sleep(0.3)
            calm_since = time.monotonic()
        raise self.Error(f"{why}: Cubase is still busy after {timeout:.0f} s")

    def _fill_titles(self, ops: Any, channels: list[dict[str, Any]]) -> None:
        """Channels created by a MIDI import get no title event: take their names from the mixer tree."""
        wanted = {c["id"]: c["title"] for c in channels}
        misses = 0
        for i in range(ops.nch):
            if ops.st.title("ch", i):
                continue
            try:
                rid = int(ops.c.request("rid", ref=f"ch:{i}")["rid"])
            except Exception:  # noqa: BLE001 - empty bank slots answer with an error
                rid = -1
            if rid in wanted:
                ops.st.titles[("ch", i)] = wanted.pop(rid)
                misses = 0
            else:
                misses += 1
            if not wanted or misses >= 3:
                return

    # ------------------------------------------------------------- import --

    def import_audio(self, path: str, channel: Any = None, position: Any = None) -> dict[str, Any]:
        src = Path(path).expanduser()
        if not src.is_file():
            raise self.Error(f"no such file: {src}")
        if src.suffix.casefold() not in AUDIO_SUFFIXES:
            raise self.Error(f"not an audio file Cubase imports: {src.name}", {"suffixes": AUDIO_SUFFIXES})
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if channel is not None:
            ref = ops.resolve(channel)
            if not ops.select(ref)["ok"]:
                raise self.Error(f"could not select {ref.name!r}")
        track = ops.st.title("sel", 0) or None
        pos = self._locate(ops, self._position_text(ops, position)) if position is not None else ops.transport()["position"]
        before = self._next_boundary(ops, pos)
        known_channels = {c["id"] for c in self._mixer(ops)}
        known = {d.hwnd for d in self.desk.dialogs()}
        ops.run_command("File/Import Audio File", confirm=True)
        picker = self._new_dialog(known, 6.0, lambda d: d.standard)
        if picker is None:
            d = self.pm._dialog()
            raise self.pm._pending(d, "importing audio") if d else self.Error("Cubase did not open the import file picker")
        self._pick_file(picker, src)
        known.add(picker.hwnd)
        answers: list[str] = []
        self._settle_dialogs(known, answers, f"importing {src.name}")
        new_channels = [c for c in self._mixer(ops) if c["id"] not in known_channels]
        if new_channels:
            self._fill_titles(ops, new_channels)
        after = self._next_boundary(ops, pos)
        placed = after != before
        result: dict[str, Any] = {
            "ok": placed or bool(new_channels), "file": str(src), "track": track, "position": pos,
            "event_end": after if placed else None, "new_tracks": [c["title"] for c in new_channels],
        }
        if answers:
            result["dialogs_answered"] = answers
        if not placed and new_channels:
            result["note"] = "Cubase put the file on a new track (the selected track could not take it)"
        if not result["ok"]:
            result["error"] = (f"no new event starts at {pos} on {track!r} (next event boundary still {before}); "
                               "Cubase may have refused the file")
        return result

    def import_midi(self, path: str, name: str | None = None) -> dict[str, Any]:
        src = Path(path).expanduser()
        if not src.is_file():
            raise self.Error(f"no such file: {src}")
        if src.suffix.casefold() not in MIDI_SUFFIXES:
            raise self.Error(f"not a MIDI file: {src.name}")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        known_channels = {c["id"] for c in self._mixer(ops)}
        known = {d.hwnd for d in self.desk.dialogs()}
        ops.run_command("File/Import MIDI File", confirm=True)
        answers: list[str] = []
        first = self._new_dialog(known, 6.0)
        if first is not None and not first.standard:
            no = self.desk.find_button(first, *NO)
            if no is None or self.desk.find_button(first, *CREATE) is None:
                raise self.pm._pending(first, "importing a MIDI file")
            self.desk.post_click(no)  # 'create a new project?' -> no: import into this one
            answers.append(f"create new project?: {NO[0]}")
            known.add(first.hwnd)
            first = self._new_dialog(known, 6.0, lambda d: d.standard)
        if first is None:
            raise self.Error("Cubase did not open the MIDI file picker")
        self._pick_file(first, src)
        known.add(first.hwnd)
        self._settle_dialogs(known, answers, f"importing {src.name}")
        new_channels = [c for c in self._mixer(ops) if c["id"] not in known_channels] if ops.direct else []
        if name and len(new_channels) == 1:
            from cubase_ai_bridge.mixing import ChannelStrip

            if ChannelStrip(ops.direct).rename_obj(new_channels[0]["id"], name):
                new_channels[0]["title"] = name
                ops.c.wait_for(lambda: any(ops.st.title("ch", i) == name for i in range(ops.nch)), 2.0)
        if new_channels:
            self._fill_titles(ops, new_channels)
        result: dict[str, Any] = {"ok": bool(new_channels) or ops.direct is None, "file": str(src),
                                  "new_tracks": [c["title"] for c in new_channels], "dialogs_answered": answers,
                                  "timing": "the file's own timing: its start is the project start (bar 1)"}
        if name and len(new_channels) > 1:
            result["note"] = f"the file made {len(new_channels)} tracks, so none was renamed"
        if ops.direct is None:
            result["note"] = "Cubase 14: new tracks are not listed (no mixer tree)"
        elif not new_channels:
            result["error"] = "no new track appeared; Cubase may have refused the file"
        return result

    # ------------------------------------------------------------- export --

    def _project_folders(self, project: str) -> list[Path]:
        from cubase_ai_bridge.project import PROJECTS_ROOT

        opened = getattr(self.pm.c, "project_path", None)  # set when the bridge opened / created it
        if opened and Path(opened).stem == project:
            return [Path(opened).parent]
        found = []
        root = Path(os.environ.get("CUBASE_AI_PROJECTS", str(PROJECTS_ROOT)))
        for dirpath, dirnames, files in os.walk(root):
            if len(Path(dirpath).relative_to(root).parts) >= 3:
                dirnames[:] = []
            if f"{project}.cpr" in files:
                found.append(Path(dirpath))
        return found

    @staticmethod
    def _audio_files(folders: list[Path]) -> dict[Path, tuple[float, int]]:
        out = {}
        for folder in folders:
            for dirpath, _, files in os.walk(folder):
                for f in files:
                    p = Path(dirpath) / f
                    if p.suffix.casefold() in AUDIO_SUFFIXES:
                        try:
                            st = p.stat()
                            out[p] = (st.st_mtime, st.st_size)
                        except OSError:
                            pass
        return out

    def _fresh_audio(self, folders: list[Path], before: dict[Path, tuple[float, int]]) -> list[Path]:
        """Audio files that are new or rewritten since `before`, oldest first."""
        now = self._audio_files(folders)
        return sorted((p for p, sig in now.items() if before.get(p) != sig), key=lambda p: now[p][0])

    def _export_window(self) -> int | None:
        return next((h for h, t, _ in self.desk.top_windows() if t in EXPORT_WINDOW), None)

    def export_mixdown(self, name: str | None = None, start: Any = None, end: Any = None, folder: str | None = None,
                       overwrite: bool = False, timeout: float = 600.0) -> dict[str, Any]:
        self.pm.guard_single_project()
        ops = self.pm._ops()
        if (start is None) != (end is None):
            raise self.Error("give both start and end (or neither: the cycle locators as they are)")
        if start is not None:
            ops.set_transport(cycle_left=self._position_text(ops, start), cycle_right=self._position_text(ops, end))
        tr = ops.transport()
        project = next(iter(self.desk.project_windows()), "")
        known = {d.hwnd for d in self.desk.dialogs()}
        win = self._export_window()
        if win is None:
            ops.run_command("File/Export Audio Mixdown", confirm=True)
            win = self.desk.wait_for(self._export_window, 6.0)
            if win is None:
                raise self.Error("Cubase did not open the Export Audio Mixdown window")
        known.add(win)
        if name:
            edit = self.desk.wait_for(lambda: self.desk.child_edit(win), 4.0)  # drawn a moment after the window
            if edit is None:
                raise self.Error("the export window shows no file name box; close it and try again")
            self.desk.set_text(edit, name)
            self.desk.press(edit, 0x0D)  # Enter commits the name (the Edit then goes away)
            time.sleep(0.4)
        folders = self._project_folders(project) if project else []
        t0 = self._audio_files(folders)
        ops.run_command("Audio Export/Perform Audio Export")
        answered = None
        files: list[Path] = []
        last_size, idle_since, steady_since = -1, time.monotonic(), time.monotonic()
        started = time.monotonic()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.3)
            fresh = [d for d in self.desk.dialogs() if d.hwnd not in known]
            question = next((d for d in fresh if d.buttons and not self.desk.find_button(d, *ABORT)), None)
            if question is not None:
                button = self.desk.find_button(question, *(OVERWRITE if overwrite else UNIQUE))
                if button is None or answered:
                    raise self.pm._pending(question, "exporting the mixdown")
                self.desk.post_click(button)
                answered = "overwrite" if overwrite else "unique_name"
                known.add(question.hwnd)
                continue
            if any(self.desk.find_button(d, *ABORT) for d in fresh):
                idle_since = time.monotonic()
                continue  # progress window: still rendering
            files = self._fresh_audio(folders, t0)
            if files:
                size = files[-1].stat().st_size
                if size != last_size:
                    last_size, steady_since = size, time.monotonic()
                elif time.monotonic() - steady_since >= 1.0 and self.desk.file_released(files[-1]):
                    break  # no longer growing and Cubase has closed it (a real-time export writes in bursts)
            elif self._export_window() is None and time.monotonic() - idle_since > 5.0:
                break  # nothing rendering, nothing written: reported below
        else:
            raise self.Error(f"the export did not finish within {timeout:.0f} s")
        files = files or self._fresh_audio(folders, t0)
        if not files:
            return {"ok": False, "project": project, "range": [tr["cycle_left"], tr["cycle_right"]],
                    "error": "Cubase finished, but no new audio file is in the project folder; the export window's "
                             "path may point elsewhere (check it once in Cubase)", "searched": [str(f) for f in folders]}
        out = files[-1]
        if folder:
            dest_dir = Path(folder).expanduser()
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / out.name
            if dest.exists() and not overwrite:
                stem, n = dest.stem, 2
                while dest.exists():
                    dest, n = dest_dir / f"{stem}_{n}{dest.suffix}", n + 1
            out = Path(shutil.move(str(out), str(dest)))
        result = {"ok": True, "file": str(out), "bytes": out.stat().st_size, "project": project,
                  "range": [tr["cycle_left"], tr["cycle_right"]], "took_s": round(time.monotonic() - started, 1)}
        if answered:
            result["existing_file"] = answered
        return result
