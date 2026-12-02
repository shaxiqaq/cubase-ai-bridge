---
name: cubase-music
description: Making or changing music in Cubase through the cubase_* MCP tools (cubase-ai-bridge) - writing a song or a section, arranging, choosing sounds, mixing, automating, rendering or editing audio, mastering. Use before the first cubase_* call of such a task.
---

# Making music in Cubase with the cubase_* tools

You drive Cubase only through the `cubase_*` tools. Each one says what it does, what it costs and its zone; this
skill is the order to use them in and what the descriptions do not say. Every write tool reads its work back: a
step is done when its result says `verified: true` (or `ok: true` for tools without a check). When it says
false, read `read_back` / `differences`, fix the cause, and only then write again.

## Ground rules

- One project open (`cubase_list_projects`). Key commands go to the front project window; the bridge brings it to
  the front when a MixConsole or editor lies above it, and answers Cubase's dialogs itself.
- Positions: bars count from 1; exact positions are Cubase's `'bar. beat. 16th. tick'` (480 ticks per quarter);
  notes use C3 = 60.
- Zone red / `[DESTRUCTIVE]` / `confirm` tools run only when the user asked for that change. Before a run of edits
  on a project the user cares about, `cubase_checkpoint action='save'` - one restore brings all of it back.
- Timing: exports cost seconds (`cubase_read_arrangement` ~10 s, longer with much audio), automation plays in real
  time, routing and preset loading reopen the project. Read once, plan, then write in batches.

## Steps

1. **Frame.** `cubase_read_arrangement` (tracks, parts, tempo, signatures, markers) unless the project is empty;
   `cubase_analyze_harmony` for the key and chords already there. Set tempo and time signatures first with
   `cubase_set_tempo_map`: later bar positions count with them, and audio already on linear-time tracks keeps its
   seconds when the tempo changes. Name sections with `cubase_edit_arrangement action='add_marker'`. Done: the
   tempo map reads back as planned.
2. **Harmony.** Write the progression to the chord track (`cubase_write_chords`) when tracks should follow it or
   the user wants to see it; the chords you voice yourself go through `cubase_write_midi chords=...`. Done: chords
   read back (slash basses come back plain - say so if it matters).
3. **Parts.** One `cubase_write_midi` per track (chords / bass / drums / notes, `controllers` and `sustain` for
   expression and pedal); `new_track` + `instrument` creates the track. It adds a part and never replaces: change
   existing notes with `cubase_edit_midi` (replace a range, quantize with swing or `groove_from`, `scale` +
   `harmonize`, `arpeggiate`, `strum`, `velocity_ramp`, pedal an existing part with `sustain`). Drums from the
   user's samples: `cubase_drum_loop`. A melody or chords in audio: `cubase_audio_to_midi`. Done: each part verified.
4. **Sounds.** `cubase_list_sounds` for kit / style / program parameters, `cubase_list_presets` +
   `cubase_load_preset` for .vstpreset files, otherwise `cubase_get_plugin_params` / `cubase_set_plugin_param`.
   Sample players that miss their content (Addictive Drums 2, Kontakt, Play, Battery) can stop Cubase with a
   dialog while loading: load them only when the user asks. Done: the slot shows the intended plug-in and setting.
5. **Structure.** Bars: `cubase_edit_arrangement` (checks every note, audio event and marker). Single parts:
   `cubase_edit_event` (mute for drops, duplicate a loop, move). Done: verified.
6. **Mix.** `cubase_project_check` first. Levels, pan, filters, EQ, input gain, sends with the channel tools; new
   FX / group with `cubase_create_bus`, routing to existing ones with `cubase_set_routing`. Pumping:
   `cubase_write_automation duck={trigger: kick track}` (a plug-in side-chain needs its switch clicked once in the
   plug-in window). `cubase_mix_check` (with a reference WAV if there is one) for balance and masking. Done: the
   check's findings are addressed or reported.
7. **Automation.** Once the arrangement stands: `cubase_write_automation` (several lanes of a track in one pass),
   `cubase_clear_automation` to start a track over. Done: every lane verified.
8. **Audio.** `cubase_render` freezes a part or track to audio (the source gets muted); `cubase_edit_audio` fades,
   splits, deletes, or processes an event (pitch, tape speed, stretch, fit to bars / tempo, tape stop, filters,
   bit-crush, chops). Done: verified.
9. **Deliver.** `cubase_master_loudness` (target LUFS, true-peak ceiling) or `cubase_export_mixdown analyze=true`;
   `cubase_export_stems` when stems are wanted; save with `cubase_save_project` when the user wants it kept.

## What the descriptions do not say

- Tracks set to follow the chord track play (and read back) mapped notes: `cubase_read_arrangement` shows what
  plays, not what was written.
- Render settings (dry / channel settings / complete path) are Cubase's Render Setup; the bridge cannot change them.
- `cubase_set_routing`, `cubase_load_preset` and `cubase_checkpoint` save the project; the backup path in the
  result is the way back.
- A preset loads only into the plug-in it was saved from, and only when its state has the same size; otherwise
  tell the user to load it in Cubase's preset browser.
- Automation ranges cannot be deleted, only overwritten (a flat line) or cleared per track.
- Sample picks (`cubase_drum_loop`) go by file name: name the files used and offer to swap them.
