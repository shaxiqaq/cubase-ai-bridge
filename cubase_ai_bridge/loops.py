"""
Seamless loops (cubase_export_loop): start..end exported with `tail_bars` more, the tail - reverb and delays ringing
past the end - added back onto the start (the loop's own first millisecond faded in), so the file plays round
without a click or a gap and with the end's ringing carried over its start, as it would when the bars repeat. A tail
that gets louder (the song goes on after the loop) is reported. The WAV gets a 'smpl' chunk with the loop points (samplers loop it as it is) and the file name the tempo and
the length in bars. The seam is measured: the sample jump at the wrap against the file's median sample-to-sample
step, and the level of the last and first 50 ms.
"""

from __future__ import annotations

import math
import re
import struct
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.mixcheck import MixCheckOps



def _np() -> Any:
    from cubase_ai_bridge.analysis import _libs

    return _libs()[0]


def fold_tail(x: Any, loop_len: int, rate: int, fade_in: bool = True) -> Any:
    """x (the loop and its tail) -> loop_len samples: the loop's own start faded in over 1 ms (what came before it
    in the song is not in the file), then the tail added onto the start - the end runs on into the tail as in the
    song, so the wrap is continuous. fade_in=False keeps the start as it is: bars cut from the middle of a groove
    already begin with the ringing of the bars before, which are like the loop's own end."""
    np = _np()
    body = x[:loop_len].copy()
    if fade_in:
        f = max(1, int(0.001 * rate))
        body[:f] *= np.linspace(0.0, 1.0, f)[:, None]
    tail = x[loop_len:]
    if len(tail):
        k = min(len(tail), loop_len)
        body[:k] += tail[:k]
    return body


def tail_has_new_sound(x: Any, loop_len: int, rate: int) -> bool:
    """True when the tail gets louder after its first 50 ms: the song goes on after the loop (new notes, not ringing)."""
    np = _np()
    tail = x[loop_len:]
    w = int(0.05 * rate)
    if len(tail) < 4 * w:
        return False
    m = np.abs(tail).max(axis=1) if tail.ndim == 2 else np.abs(tail)
    n = len(m) // w
    lv = np.sqrt((m[: n * w].reshape(n, w) ** 2).mean(axis=1))
    return bool(lv[2:].max() > 1.5 * max(lv[0], 1e-9))


def seam(x: Any, rate: int) -> dict[str, Any]:
    """How the wrap point compares: the jump from the last sample to the first against the median step and against
    the loop's own attacks (the 99.5th percentile step: a loop starting on a kick jumps like its other kicks), and
    the levels around it."""
    np = _np()
    mono = x.mean(axis=1)
    steps = np.abs(np.diff(mono))
    med = float(np.median(steps)) or 1e-9
    attack = float(np.percentile(steps, 99.5)) or 1e-9
    jump = abs(float(mono[0] - mono[-1]))
    n = int(0.05 * rate)

    def lvl(z: Any) -> float:
        return round(20 * math.log10(float(np.sqrt(np.mean(z ** 2))) + 1e-12), 1)

    return {"jump_vs_median_step": round(jump / med, 1), "jump_vs_attacks": round(jump / attack, 2),
            "last_50ms_db": lvl(mono[-n:]), "first_50ms_db": lvl(mono[:n])}


def write_loop_wav(path: Path, x: Any, rate: int) -> None:
    """24-bit PCM WAV with a 'smpl' chunk: one forward loop over the whole file."""
    np = _np()
    data = np.clip(x, -1.0, 1.0)
    ints = np.round(data * (2 ** 23 - 1)).astype(np.int32)
    raw = ints.astype("<i4").tobytes()
    b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 4)[:, :3].tobytes()  # little-endian: drop the top byte
    ch = x.shape[1]
    fmt = struct.pack("<HHIIHH", 1, ch, rate, rate * ch * 3, ch * 3, 24)
    period = int(round(1e9 / rate))
    smpl = struct.pack("<9I", 0, 0, period, 60, 0, 0, 0, 1, 0) + struct.pack("<6I", 0, 0, 0, len(x) - 1, 0, 0)
    chunks = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(b)) + b
    if len(b) % 2:
        chunks += b"\x00"
    chunks += b"smpl" + struct.pack("<I", len(smpl)) + smpl
    path.write_bytes(b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks)


def read_loop_points(path: Path) -> tuple[int, int] | None:
    raw = path.read_bytes()
    i = raw.find(b"smpl")
    if i < 0:
        return None
    body = raw[i + 8:]
    # 36 bytes of header (9 x u32), then each loop: cue id, type, start, end, fraction, play count
    start, end = struct.unpack("<II", body[36 + 8:36 + 16])
    return start, end


class LoopOps:
    def __init__(self, mc: "MixCheckOps") -> None:
        self.mc = mc
        self.pm = mc.pm
        self.Error = mc.Error

    def run(self, start: int, end: int, tail_bars: int = 1, name: str | None = None, folder: str | None = None,
            track: str | None = None, fade_in: bool = True) -> dict[str, Any]:
        from cubase_ai_bridge.analysis import read_wav

        if int(end) <= int(start):
            raise self.Error("end is the bar after the loop's last bar (start=5, end=9: four bars)")
        if not 0 <= int(tail_bars) <= 4:
            raise self.Error("tail_bars is 0..4")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        from cubase_ai_bridge.arrangement import ArrangementOps

        tm, _ = ArrangementOps(self.pm).tempo_map(ops)
        a, b, c = tm.bar_start(int(start)), tm.bar_start(int(end)), tm.bar_start(int(end) + int(tail_bars))
        loop_s = tm.ticks_to_seconds(b) - tm.ticks_to_seconds(a)
        bars = int(end) - int(start)
        bpm = round(tm.bpm_at(a), 2)
        out_dir = Path(folder).expanduser() if folder else Path(self.pm.project_folder()) / "Loops"
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(self.pm.project_folder()) / ".ai_mixchecks" / "audio"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        if track:
            got: dict[str, Any] = {}
            self.mc.solo_exports(ops, [ops.resolve(track).name], int(start), int(end) + int(tail_bars), tmp_dir,
                                 f"loop_{stamp}", lambda n, f: got.update(file=f) or {})
            raw_file = got["file"]
        else:
            exp = self.mc.media.export_mixdown(name=f"loop_{stamp}", start=int(start), end=int(end) + int(tail_bars),
                                               folder=str(tmp_dir), overwrite=True)
            if not exp.get("ok"):
                raise self.Error("the export failed", exp)
            raw_file = exp["file"]
        try:
            x, rate, _ = read_wav(raw_file)
        finally:
            try:
                Path(raw_file).unlink()
            except OSError:
                pass
        n = int(round(loop_s * rate))
        if len(x) < n:
            raise self.Error("the export is shorter than the loop")
        warn = tail_has_new_sound(x, n, rate) if tail_bars else False
        y = fold_tail(x, n, rate, fade_in)
        label = re.sub(r"[^\w\-]+", "_", name or f"{self.pm.desk.project_windows()[0]}_bars{start}-{int(end) - 1}")
        path = out_dir / f"{label}_{bpm:g}bpm_{bars}bars.wav"
        write_loop_wav(path, y, rate)
        pts = read_loop_points(path)
        s = seam(y, rate)
        before = seam(x[:n], rate)
        extra = {"warning": "the song goes on after the loop: its next bar was folded onto the start - use tail_bars=0, "
                            "or export a loop that ends the song (or mute what follows)"} if warn else {}
        return {"ok": True, **extra, "file": str(path), "bars": bars, "bpm": bpm, "seconds": round(n / rate, 3),
                "tail_bars": int(tail_bars), "loop_points": pts, "seam": s, "seam_without_folding": before,
                "verified": bool(pts == (0, n - 1) and (s["jump_vs_median_step"] < 20 or s["jump_vs_attacks"] <= 1.0)),
                "took_s": round(time.monotonic() - t0, 1)}
