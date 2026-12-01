"""
Windows-side helpers for what the MIDI Remote API cannot do: launching Cubase
with a project file, and answering Cubase's dialogs through window messages
(standard Win32 controls only; nothing is clicked by screen position).

Observed on Cubase 14/15 (Chinese UI):
- folder / file pickers are standard #32770 dialogs (Edit + Button controls);
- Steinberg message boxes (sample rate, Discard/Keep ...) carry real Win32
  Button children with their captions;
- the Add Track dialog is fully custom-drawn: Enter confirms its defaults;
- track renaming opens a transient in-place Edit inside the project window.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import time
import winreg
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import win32api
import win32con
import win32gui
import win32process

user32 = ctypes.windll.user32

MAIN_WINDOW_MARKERS = (" - ",)  # "Cubase Pro 工程 - X", "MixConsole - X"
PROJECT_WINDOW_WORDS = ("工程 - ", "Project - ")
MIXCONSOLE_PREFIX = "MixConsole"


@dataclass
class Dialog:
    hwnd: int
    title: str
    cls: str
    buttons: dict[str, int] = field(default_factory=dict)  # caption -> hwnd
    edits: list[int] = field(default_factory=list)

    @property
    def standard(self) -> bool:
        return self.cls == "#32770"

    def describe(self) -> dict:
        return {"hwnd": self.hwnd, "title": self.title, "standard": self.standard, "buttons": list(self.buttons)}


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _image_name(pid: int) -> str:
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        return os.path.basename(buf.value) if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else ""
    finally:
        _kernel32.CloseHandle(handle)


def cubase_pids() -> set[int]:
    """Running Cubase processes (~20 ms; `tasklist` took ~1 s, which every dialog poll paid)."""
    pids = set()
    for pid in win32process.EnumProcesses():
        name = _image_name(pid).lower()
        if name.startswith("cubase") and name.endswith(".exe"):
            pids.add(pid)
    return pids


def cubase_executable() -> str:
    """Cubase executable registered for .cpr files (falls back to the running process)."""
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, ".cpr") as k:
            prog = winreg.QueryValue(k, None)
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog}\shell\open\command") as k:
            cmd = winreg.QueryValue(k, None)
        exe = cmd.split('"')[1] if cmd.startswith('"') else cmd.split()[0]
        if Path(exe).is_file():
            return exe
    except OSError:
        pass
    for candidate in (r"C:\Program Files\Steinberg\Cubase 15\Cubase15.exe", r"C:\Program Files\Steinberg\Cubase 14\Cubase14.exe"):
        if Path(candidate).is_file():
            return candidate
    raise FileNotFoundError("Cubase executable not found (no .cpr association)")


def _get_text(hwnd: int) -> str:
    n = user32.SendMessageW(hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.SendMessageW(hwnd, win32con.WM_GETTEXT, n + 1, buf)
    return buf.value


def top_windows() -> list[tuple[int, str, str]]:
    pids = cubase_pids()
    found: list[tuple[int, str, str]] = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] in pids:
            title = win32gui.GetWindowText(h)
            if title:
                found.append((h, title, win32gui.GetClassName(h)))
        return True

    win32gui.EnumWindows(cb, None)
    return found


def project_windows() -> list[str]:
    """Names of the projects whose main window is open."""
    names = []
    for _, title, _ in top_windows():
        for word in PROJECT_WINDOW_WORDS:
            if word in title:
                names.append(title.split(word, 1)[1].strip())
    return names


def front_project_window() -> bool:
    """Key commands go to Cubase's front window: when another main window (MixConsole, an editor) lies above the
    one project window, bring the project window to the front. Dialogs on top are left alone. True when changed."""
    wins = top_windows()
    projects = [h for h, t, _ in wins if any(w in t for w in PROJECT_WINDOW_WORDS)]
    if len(projects) != 1 or not wins or wins[0][0] == projects[0]:
        return False
    if not any(m in wins[0][1] for m in MAIN_WINDOW_MARKERS):
        return False  # a dialog or palette is on top: it is answered elsewhere
    target = projects[0]
    try:
        win32gui.SetForegroundWindow(target)
    except win32gui.error:
        fg = user32.GetForegroundWindow()
        ours = win32api.GetCurrentThreadId()
        theirs = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
        if theirs and theirs != ours:
            user32.AttachThreadInput(ours, theirs, True)
        try:
            win32gui.SetForegroundWindow(target)
        except win32gui.error:
            return False
        finally:
            if theirs and theirs != ours:
                user32.AttachThreadInput(ours, theirs, False)
    wait_for(lambda: top_windows()[:1] and top_windows()[0][0] == target, 1.0, 0.05)
    return True


def _children(hwnd: int) -> list[int]:
    kids: list[int] = []

    def cb(c, _):
        kids.append(c)
        return True

    try:
        win32gui.EnumChildWindows(hwnd, cb, None)
    except win32gui.error:
        pass
    return kids


def dialogs() -> list[Dialog]:
    """Cubase windows that are neither project windows nor the MixConsole."""
    out = []
    for h, title, cls in top_windows():
        if any(w in title for w in PROJECT_WINDOW_WORDS) or title.startswith(MIXCONSOLE_PREFIX):
            continue
        if title in ("Cubase Pro Hub", "Cubase Hub") or win32gui.GetWindowRect(h)[2] - win32gui.GetWindowRect(h)[0] < 60:
            continue
        d = Dialog(hwnd=h, title=title, cls=cls)
        for c in _children(h):
            if not win32gui.IsWindowVisible(c):
                continue
            ccls = win32gui.GetClassName(c)
            if ccls == "Button":
                caption = win32gui.GetWindowText(c).replace("&", "")
                if caption:
                    d.buttons[caption] = c
            elif ccls == "Edit":
                d.edits.append(c)
        out.append(d)
    return out


def wait_for(predicate: Callable[[], object], timeout: float, poll: float = 0.2) -> object:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(poll)


def click(button_hwnd: int) -> None:
    user32.SendMessageW(button_hwnd, win32con.BM_CLICK, 0, 0)


def post_click(button_hwnd: int) -> None:
    """Click without waiting: for buttons whose handler opens the next modal dialog (SendMessage would block)."""
    user32.PostMessageW(button_hwnd, win32con.BM_CLICK, 0, 0)


def child_edit(hwnd: int, ctrl_id: int | None = None) -> int | None:
    """A visible Edit below hwnd (with that control ID if given; 1148 = file name box of the Windows file picker)."""
    for c in _children(hwnd):
        if win32gui.GetClassName(c) == "Edit" and win32gui.IsWindowVisible(c) and (ctrl_id is None or win32gui.GetDlgCtrlID(c) == ctrl_id):
            return c
    return None


def press(hwnd: int, vk: int) -> None:
    user32.PostMessageW(hwnd, win32con.WM_KEYDOWN, vk, 0x00000001)
    user32.PostMessageW(hwnd, win32con.WM_KEYUP, vk, 0xC0000001)


def set_text(edit_hwnd: int, text: str) -> str:
    user32.SendMessageW(edit_hwnd, win32con.WM_SETTEXT, 0, ctypes.c_wchar_p(text))
    return _get_text(edit_hwnd)


def find_button(d: Dialog, *captions: str) -> int | None:
    for want in captions:
        for caption, hwnd in d.buttons.items():
            if caption.strip().casefold() == want.casefold():
                return hwnd
    return None


# --------------------------------------------------------------- pickers --

SELECT_FOLDER = ("选择文件夹", "Select Folder")
SAMPLE_RATE_ADJUST = ("调整工程设置", "Adjust Project Settings")
SAMPLE_RATE_KEEP = ("允许不同采样率", "Allow Different Sample Rate")


def answer_folder_picker(d: Dialog, folder: str) -> bool:
    edit = next((e for e in d.edits if win32gui.GetDlgCtrlID(e) == 1152), d.edits[0] if d.edits else None)
    button = find_button(d, *SELECT_FOLDER)
    if edit is None or button is None:
        return False
    set_text(edit, folder)
    click(button)
    return True


def in_place_edit(project_hwnd: int | None = None) -> int | None:
    """The transient Edit Cubase shows while renaming (inside a project window)."""
    for h, title, _ in top_windows():
        if project_hwnd is not None and h != project_hwnd:
            continue
        if not any(w in title for w in PROJECT_WINDOW_WORDS):
            continue
        for c in _children(h):
            if win32gui.GetClassName(c) == "Edit" and win32gui.IsWindowVisible(c):
                return c
    return None


def file_released(path: str | Path) -> bool:
    """True when no other process has the file open (an exclusive open succeeds): Cubase has finished writing it."""
    import pywintypes
    import win32file

    try:
        handle = win32file.CreateFile(str(path), win32file.GENERIC_READ, 0, None, win32file.OPEN_EXISTING, 0, None)
    except pywintypes.error:
        return False
    handle.Close()
    return True


def close_window(hwnd: int) -> None:
    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)


def launch_with(path: str) -> None:
    subprocess.Popen([cubase_executable(), os.path.abspath(path)], close_fds=True)
