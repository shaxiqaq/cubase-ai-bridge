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
   `cubase_analyze_harmony` for the key and chords already there. A reference track to follow:
   `cubase_analyze_song chords=true` (its form, section lengths, energy and progressions) - plan from it. A
   recorded guitar / piano whose chords the MIDI should follow: `cubase_chords_from_audio` (onto the chord track). An empty
   project: `cubase_setup_song` lays tempo, tracks, named sections and a reverb bus in one call. Set tempo and time signatures first with
   `cubase_set_tempo_map`: later bar positions count with them, and audio already on linear-time tracks keeps its
   seconds when the tempo changes. Name sections with `cubase_edit_arrangement action='add_marker'`. Done: the
   tempo map reads back as planned.
2. **Harmony.** Write the progression to the chord track (`cubase_write_chords`) when tracks should follow it or
   the user wants to see it; the chords you voice yourself go through `cubase_write_midi chords=...`. Done: chords
   read back (slash basses come back plain - say so if it matters).
3. **Parts.** One `cubase_write_midi` per track (chords / bass / drums / notes, `controllers` and `sustain` for
   expression and pedal); `new_track` + `instrument` creates the track. It adds a part and never replaces: change
   existing notes with `cubase_edit_midi` (replace a range, quantize with swing or `groove_from` (a MIDI track, or an audio loop's hits), `scale` +
   `harmonize`, `arpeggiate`, `strum`, `velocity_ramp`, pedal an existing part with `sustain`, `fit_chords` for
   notes that clash with the harmony). A bass on the kick: `cubase_write_midi bass_follow=<drums>`. A .mid file (or some
   of its bars) at any bar: `cubase_write_midi midi_file=...`. Drums from the user's samples: `cubase_drum_loop`;
   a sound like one they already have: `cubase_find_samples like=<file>`. Notes out of an instrument's range:
   `cubase_edit_midi fold_range='cello'`. Parts written: `cubase_check_harmony` before moving on (clashes on strong
   beats, a bass outside the chord, out-of-key notes).
   A melody, chords or a drum groove in audio: `cubase_audio_to_midi` (`mode='drums'` for loops); a loop's tempo
   and key first: `cubase_analyze_audio`. Done: each part verified.
4. **Sounds.** `cubase_list_sounds` for kit / style / program parameters, `cubase_list_presets` +
   `cubase_load_preset` for .vstpreset files, otherwise `cubase_get_plugin_params` / `cubase_set_plugin_param`.
   Sample players that miss their content (Addictive Drums 2, Kontakt, Play, Battery) can stop Cubase with a
   dialog while loading: load them only when the user asks. Done: the slot shows the intended plug-in and setting.
5. **Structure.** A whole song from sections already written: `cubase_song_form` (`drop` thins an entry - an
   intro without drums). Bars: `cubase_edit_arrangement`. Single parts: `cubase_edit_event` (mute, duplicate a loop,
   move). Seams: `cubase_drum_fill` and `cubase_transition_fx` (risers into, impacts on the section starts); a
   thinner or fuller part: `cubase_edit_midi thin` / `double`; a block-chord part in root position:
   `revoice='smooth'` (or `drop2`); MIDI played in or converted from audio: `cleanup=true` first. A lazy, human
   drum feel: the snare laid back (`nudge_ms=15..30` with pitch_low = pitch_high = 38) and `ghosts=true`. Then `cubase_energy_map` (and
   `cubase_compare_song` against the reference): every section should move against the one before - fix the
   ones flagged. A lift for the last chorus: `cubase_modulate from_bar=.. semitones=2`. Done: verified, and
   the flags addressed or explained.
6. **Mix.** Stems that came in as 'Audio 01', 'Audio 02' ...: `cubase_name_tracks` (names by content). `cubase_project_check` first, then `cubase_gain_stage` (input gain into the plug-ins). Levels as a
   plan in LUFS: `cubase_balance`. Pan, filters, EQ, sends with the channel tools; a chain that works on one track
   onto others: `cubase_fx_chain`; a first stereo picture: `cubase_spread_pan`; front-to-back depth with one
   reverb: `cubase_reverb_depth`; the tonal balance of a reference: `cubase_match_eq`. New FX / group with
   `cubase_create_bus`, routing to existing ones with `cubase_set_routing`; delays and pre-delays in time:
   `cubase_sync_delay note='1/8.'`. A vocal that jumps in level:
   `cubase_ride_volume`. Pumping:
   `cubase_write_automation duck={trigger: kick track}`; a pad that should step back while the vocal sings:
   `duck={trigger: vocal, mode: 'follow', from: 0, to: -4}` on its volume (a plug-in side-chain needs its switch clicked once in the
   plug-in window). `cubase_mix_check` (with a reference WAV if there is one) for balance and masking; masking it
   finds: `cubase_unmask` (EQ cuts on the track that yields, `pan=true` to spread pairs); before delivering:
   `cubase_mono_check stems=true` (phones, mono speakers). A harsh ring in a vocal or
   guitar: `cubase_tame_resonances`. Rumble and mud under the kick and bass: `cubase_clean_lows` (a low cut under
   each track's lowest note). Before judging an insert by switching it: `cubase_gain_match` (louder sounds better). Dynamics: `cubase_compress target_gr_db=.. style=..` (measured, not guessed).
   Several mics on one source (kick in / out, DI + amp): `cubase_align_phase` before any EQ. A weak recorded kick
   or snare: `cubase_drum_replace` (reinforce, or replace by lowering the original). Done: the check's findings are addressed or reported.
7. **Automation.** Once the arrangement stands: `cubase_write_automation` (several lanes of a track in one pass),
   `cubase_clear_automation` to start a track over. Done: every lane verified.
8. **Audio.** `cubase_render` freezes a part or track to audio (the source gets muted); `cubase_edit_audio` fades,
   splits, deletes, or processes an event (pitch, tape speed, stretch, fit to bars / tempo, tape stop, filters,
   bit-crush, chops; `quantize` a loose loop, `to_key` a loop into the song's key, `tune` one voice). A recording
   to clean: `declick`, `denoise`, `gate` (in that order); a vocal: `deplosive`, `deess`, `breaths`. Several takes of one part:
   `cubase_comp_takes` (best take per phrase onto a comp track). A vocal to thicken: `harmony` (a third up / down in the
   key) and `double`, each onto a new track. Tone: `width`, `mono_bass`, `transient`, `saturate`, `reverse_reverb`
   (a swell into a phrase), `pitch {semitones, formant: true}` for voices, `formant` alone for a voice's size. How tight a take sits (grid, kick, swing): `cubase_timing_check`, then the fix it names. A recording played without a click:
   `cubase_follow_tempo` first, then the MIDI around it lines up. A sample tuned off 440: `concert_pitch`. Breakcore / jungle: the break fitted to the tempo (`fit_bpm`), then
   `break_edit {intensity, seed}` (or `chop` by hand: `13*4` rolls, `5^-12` pitched slices). A
   recording with mains hum: `dehum`. Lo-fi tape feel: `wobble`; rhythmic chops of a pad: `pattern_gate`; a part
   that should move in the stereo field with the song: `autopan`.
   Done: verified.
9. **Deliver.** Everything at once: `cubase_deliver` (master, mix, stems, MIDI, summary). Single pieces:
   `cubase_master_loudness`, `cubase_export_mixdown analyze=true`, `cubase_export_stems`, `cubase_export_midi`; loops
   for a sample pack or another producer: `cubase_export_loop` (which bars: `cubase_find_loop`). Before it leaves: `cubase_master_qc` (format,
   true peak, clicks, dropouts, mono, what each platform turns it down by) - fails fixed. A hand-over to someone
   else (or to the next session): `cubase_project_report mix=true`. Phrases or hits for a sampler:
   `cubase_export_chops`. Save
   with `cubase_save_project` when the user wants it kept.

## What the descriptions do not say

- Several independent calls in a row (channel settings, parts): one `cubase_batch` instead of many round trips.

- Tracks set to follow the chord track play (and read back) mapped notes: `cubase_read_arrangement` shows what
  plays, not what was written.
- Render settings (dry / channel settings / complete path) are Cubase's Render Setup; the bridge cannot change them.
- `cubase_set_routing`, `cubase_load_preset` and `cubase_checkpoint` save the project; the backup path in the
  result is the way back.
- A preset loads only into the plug-in it was saved from, and only when its state has the same size; otherwise
  tell the user to load it in Cubase's preset browser.
- Automation ranges cannot be deleted, only overwritten (a flat line) or cleared per track.
- Sample picks (`cubase_drum_loop`) go by file name: name the files used and offer to swap them.
- Copy, paste and mute through the bridge's tools, not `cubase_run_command`: Cubase pastes a multi-track copy
  starting on the selected track (and adds tracks where they do not fit), and `Edit/Unmute All` clears track mutes,
  not muted events.
- Tempo from audio can come out at half or double: the result lists both - pick the one the music means.
