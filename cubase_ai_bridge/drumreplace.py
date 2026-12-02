"""
Drum replacement / reinforcement (cubase_drum_replace): the hits of a recorded drum track - kick / snare / hat by
where the energy rises, as cubase_audio_to_midi finds them - played again with one-shots onto a new audio track per
drum, to blend under the recording or to replace it.

- Samples: a file per drum in `kit`, or from the sample index: by default the one-shot that sounds most like the
  recording's own loudest hit of that drum (cut out, 300 ms) among the files named after the drum; match='name'
  takes the drum loop's best named hit instead.
- Each hit's gain follows its strength (velocity / 127, squared: a soft ghost note stays soft).
- Alignment: drum_hits times are good to a few ms - enough to sound late or to cancel the low end when blended. Each
  hit is moved by the lag (within +-6 ms) at which the sample's attack correlates best with the recording there, in
  the drum's own band (kick < 150 Hz, snare 150 Hz - 4 kHz, hat > 5 kHz).
"""

from __future__ import annotations

import math
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cubase_ai_bridge.project import ProjectOps

ROLES = ("kick", "snare", "hat")
BANDS = {"kick": (None, 150.0), "snare": (150.0, 4000.0), "hat": (5000.0, None)}
ALIGN_MS = 6.0
CUT_S = 0.3


def _libs() -> tuple[Any, Any]:
    from cubase_ai_bridge.analysis import _libs as libs

    np, signal, _ = libs()
    return np, signal


def band(x: Any, rate: int, role: str) -> Any:
    _, signal = _libs()
    lo, hi = BANDS[role]
    if lo and hi:
        sos = signal.butter(4, [lo, hi], btype="bandpass", fs=rate, output="sos")
    elif hi:
        sos = signal.butter(4, hi, btype="lowpass", fs=rate, output="sos")
    else:
        sos = signal.butter(4, lo, btype="highpass", fs=rate, output="sos")
    mono = x.mean(axis=1) if x.ndim == 2 else x
    return signal.sosfiltfilt(sos, mono)


def align_lag(rec_band: Any, sample_band: Any, rate: int, at: float, max_ms: float = ALIGN_MS) -> float:
    """Seconds to move a hit at `at` so the sample's first 40 ms correlate best with the recording (positive: later)."""
    np, _ = _libs()
    m = int(max_ms / 1000 * rate)
    n = int(0.040 * rate)
    s = sample_band[:n]
    if len(s) < n // 2 or float(np.dot(s, s)) <= 0:
        return 0.0
    i0 = int(round(at * rate))
    best, best_lag = -math.inf, 0
    for lag in range(-m, m + 1):
        a = i0 + lag
        if a < 0 or a + len(s) > len(rec_band):
            continue
        c = float(np.dot(rec_band[a:a + len(s)], s))
        if c > best:
            best, best_lag = c, lag
    return best_lag / rate


def gains(hits: list[dict[str, Any]]) -> list[float]:
    return [round((h["velocity"] / 127.0) ** 2, 3) for h in hits]


class DrumReplaceOps:
    def __init__(self, pm: "ProjectOps") -> None:
        from cubase_ai_bridge.beats import FollowOps

        self.pm = pm
        self.follow = FollowOps(pm)
        self.edits = self.follow.edits
        self.Error = self.edits.Error

    def _sample(self, role: str, given: str | None, x: Any, rate: int, hits: list[dict[str, Any]],
                match: str) -> dict[str, Any]:
        from scipy.io import wavfile

        from cubase_ai_bridge import samples
        from cubase_ai_bridge.drumloop import ALIASES, pick_sample

        if given:
            p = Path(str(given)).expanduser()
            if not p.is_file():
                raise self.Error(f"kit {role}: no such file {p}")
            return {"file": str(p), "how": "given"}
        aliases = ALIASES.get(role, (role,))
        if match == "similar" and hits:
            loudest = max(hits, key=lambda h: h["velocity"])
            a = max(0, int(loudest["t"] * rate))
            cut = x[a:a + int(CUT_S * rate)]
            tmp = Path(tempfile.gettempdir()) / "cubase_ai_bridge" / f"hit_{role}_{int(time.time() * 1000)}.wav"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            wavfile.write(str(tmp), rate, cut.astype("float32"))
            try:
                best = None
                for word in aliases[:2]:
                    rows = samples.find(like=str(tmp), words=word, kind="one-shot", limit=5).get("results", [])
                    rows = [r for r in rows if re.search(rf"(?i)(^|[^a-z]){re.escape(word)}", Path(r["file"]).stem + " " + Path(r["file"]).parent.name)]
                    if rows and (best is None or rows[0]["distance_db"] < best["distance_db"]):
                        best = rows[0]
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            if best is not None:
                return {"file": best["file"], "how": f"closest to the recording's own {role} ({best['distance_db']} dB apart)"}
        rows: dict[str, dict[str, Any]] = {}
        for a in aliases:
            for r in samples.find(kind="one-shot", words=a, limit=400).get("results", []):
                rows[r["file"]] = r
        pick = pick_sample(list(rows.values()), [set(aliases)], role)
        if pick is None:
            raise self.Error(f"no one-shot for {role} in the sample index: give kit={{'{role}': <file>}}, or run "
                             "cubase_index_samples on your sample folders")
        return {"file": pick, "how": "the best one-shot named after it"}

    def run(self, track: str, drums: list[str] | None = None, kit: dict[str, str] | None = None, at: Any = None,
            match: str = "similar", align: bool = True, dry_run: bool = False) -> dict[str, Any]:
        np, _ = _libs()
        from cubase_ai_bridge.audioedit import write_wav
        from cubase_ai_bridge.drumloop import render
        from cubase_ai_bridge.musical import drum_hits
        from cubase_ai_bridge.samples import read_audio

        drums = list(drums or ["kick", "snare"])
        bad = [d for d in drums if d not in ROLES]
        if bad or not drums:
            raise self.Error(f"drums are some of {', '.join(ROLES)}")
        if match not in ("similar", "name"):
            raise self.Error("match is 'similar' (closest to the recording's own hit) or 'name'")
        self.pm.guard_single_project()
        ops = self.pm._ops()
        t0 = time.monotonic()
        ch, _ = self.edits._channel(ops, track)
        if ch["type"] != "audio":
            raise self.Error(f"{ch['name']!r} is a {ch['type']} track: drum replacement reads recorded audio")
        exp = self.edits.arr._exports(ops, keep_files=True)
        try:
            tempo = exp["tempo"]
            clips = self.edits._clips(exp["dp"]).get(ch["name"], [])
            if not clips:
                raise self.Error(f"{ch['name']!r} has no audio event")
            ev = clips[0] if at is None else self.edits._event(exp, ch["name"], self.edits._position(tempo, at))
            x, rate = self.follow._audio(exp, ev)
        finally:
            for f in exp["files"]:
                try:
                    Path(f).unlink()
                except OSError:
                    pass
        hits = drum_hits(x, rate)
        result: dict[str, Any] = {"track": ch["name"], "event": [tempo.position(ev["start"]), tempo.position(ev["end"])],
                                  "drums": {}}
        plans = {}
        for role in drums:
            mine = [h for h in hits if h["drum"] == role]
            if not mine:
                result["drums"][role] = {"hits": 0, "note": f"no {role} found on this track"}
                continue
            chosen = self._sample(role, (kit or {}).get(role), x, rate, mine, match)
            sx, srate = read_audio(chosen["file"])
            if srate != rate:
                from cubase_ai_bridge.audioedit import resample

                sx = resample(sx, rate / srate)
            lags = []
            if align:
                rec_b, smp_b = band(x, rate, role), band(sx, rate, role)
                lags = [align_lag(rec_b, smp_b, rate, h["t"]) for h in mine]
            g = gains(mine)
            times = [h["t"] + (lags[i] if lags else 0.0) for i, h in enumerate(mine)]
            plans[role] = (chosen, sx, times, g)
            row: dict[str, Any] = {"hits": len(mine), "sample": chosen["file"], "chosen": chosen["how"],
                                   "gain_range": [min(g), max(g)]}
            if lags:
                row["alignment_ms"] = {"mean_abs": round(1000 * float(np.mean(np.abs(lags))), 2),
                                       "max_abs": round(1000 * float(np.max(np.abs(lags))), 2)}
            result["drums"][role] = row
        if not plans:
            raise self.Error("none of those drums were found on the track", result)
        if dry_run:
            return {**result, "ok": True, "dry_run": "analysed and chosen; nothing was changed",
                    "took_s": round(time.monotonic() - t0, 1)}
        folder = self.pm.project_folder() / "Audio"
        folder.mkdir(parents=True, exist_ok=True)
        names = {m["name"] for m in self.edits.compose._mixer(ops)}
        ok = True
        for role, (chosen, sx, times, g) in plans.items():
            y = render({role: (sx, rate)}, [(role, t, gg) for t, gg in zip(times, g)], rate, len(x) / rate)
            stem = re.sub(r"[^\w\-]+", "_", ch["name"])[:30] or "drums"
            path = folder / f"{stem}_{role}_samples_{int(time.time()) % 10**6}.wav"
            write_wav(path, y, rate)
            name = next(n for n in (f"{ch['name']} {role.capitalize()}" + (f" {k}" if k > 1 else "") for k in range(1, 50))
                        if n not in names)
            names.add(name)
            self.pm.add_track("audio", name)
            self.edits.media.import_audio(str(path), channel=name, position=tempo.position(ev["start"]))
            placed = self.edits._placed(self.pm._ops(), name, path.name, ev["start"])
            result["drums"][role].update(track=name, file=str(path), placed=placed is not None)
            ok &= placed is not None
        result.update(ok=True, verified=bool(ok), took_s=round(time.monotonic() - t0, 1),
                      note="the new tracks play with the recording: lower the original to replace, keep it to reinforce")
        return result
