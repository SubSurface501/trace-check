# Trace check: podcast

*A real report: the first live run of this skill in Claude Code (Dec 14, 2026), unedited except for the user's name in paths. The folder is the demo pipeline from `tests/fixtures.py` (`make_podcast`), with planted faults; the answers came from a 6-minute interview. `sample_report_podcast.md` is an earlier hand-written mock-up.*

2026-12-14 · scope: whole folder (`C:\Users\you\trace_demo\podcast`) · triage 19 files in 0.6 s · investigated 3 of 3 anomalies (triage's 10 cards folded into 7) · interview I01–I08

**Verdict:** 7 defects. All of them reach or block the final cut, `output/mix.wav`. The mix on disk is a 3.6 s leftover, not this episode. No questions are left open.

## Findings

```
FINDING 1 of 7 · DEFECT · The final cut on disk is not this episode
1. What's wrong: output/mix.wav is 3.6 s long. The clips it should join add up to 17.2 s. The mix step crashed partway, so whoever plays mix.wav hears a short leftover, not the episode. chapters.json is cut off, and a half-written mix.wav.part was left behind.
2. How I know (rule vs reality): Rule: mix.py line 1, "joins clips into output/mix.wav, writes output/chapters.json and output/show_notes.md"; you confirmed mix.wav must be caught before team or client (interview I01). Reality: render.log line 5, "OSError: [Errno 28] No space left on device", right after "mix: joining 7 clips", and no success line after it. mix.wav is 3.60 s against 17.2 s of cue clips. mix.wav.part is 6 bytes ("RIFF\0\0"). chapters.json stops partway through line 16 and does not parse. Its L03 chapter starts at 4.0 s, after the end of the 3.6 s mix.
3. How this connects: clips/ → mix.py → output/mix.wav + chapters.json + show_notes.md → your team → the client.
4. Check it yourself: Open output/mix.wav and look at its length (3.6 s). Then open logs/render.log at line 5.
```

```
FINDING 2 of 7 · DEFECT · Line L05 dropped and line L07 never voiced
1. What's wrong: Two host lines are missing from the episode. L05 vanished between the script and the cue sheet. L07 is on the cue sheet but was never rendered, so the mix has nothing to play there.
2. How I know (rule vs reality): Rule: make_cues.py line 3 writes one cue per row of script.csv, with no filter. You confirmed L05 was not cut on purpose (interview I08). Reality: script.csv has 8 lines and cues.json has 7, with no L05. cues.json lines 23–24 point to clips/L07.wav, which isn't on disk, while clips/L05.wav exists. tts.log says "rendering 8 lines" but "wrote 7 clips". cues.json is indented over 30 lines, but make_cues.py line 3 writes it with no indent, so the current make_cues.py didn't write this cues.json. Something else (another run or a hand edit) wrote it, and tts ran on a different cue list from this one.
3. How this connects: script.csv → make_cues.py → cues.json → tts.py → clips/ → mix.py → output/mix.wav.
4. Check it yourself: script.csv line 6 (L05) and line 8 (L07); search cues.json for "L05" (no match); look in clips/ for L07.wav (missing).
```

```
FINDING 3 of 7 · DEFECT · Line L06 is digital silence
1. What's wrong: Where the host should say line L06, listeners get 2 s of nothing.
2. How I know (rule vs reality): Rule: tts.py line 1, "renders clips/<id>.wav for each cue", and script.csv line 7 gives L06 a spoken line ("Line L06 of the episode"). Reality: clips/L06.wav is 2.00 s and every sample is 0 (peak 0, not just quiet). It's listed in cues.json lines 18–21, so it goes into the mix. (You said "probably broken" in interview I04, so that rule is still open. This card rests on the code and the script, not on that answer.)
3. How this connects: script.csv line 7 → cues.json → tts.py → clips/L06.wav → output/mix.wav.
4. Check it yourself: Play clips/L06.wav from 0:00.
```

```
FINDING 4 of 7 · DEFECT · Every clip voiced with the default voice, unapproved
1. What's wrong: The episode is not in the narrator voice. The TTS step couldn't find 'narrator_v2', used the default voice for every clip and still reported "Done."
2. How I know (rule vs reality): Rule: interview I03, "a substitution that reaches the audience without someone approving it for release is a fault, even if every step reports success". Interview I07: the voice choice is yours. Reality: logs/tts.log line 2, "voice 'narrator_v2' not found, falling back to default voice"; line 4, "Done.". There is no approval record anywhere in the folder.
3. How this connects: tts.py → clips/*.wav (all of them) → mix.py → output/mix.wav.
4. Check it yourself: Open logs/tts.log at line 2, then play any clip, e.g. clips/L01.wav.
```

```
FINDING 5 of 7 · DEFECT · 4-second gap inside line L04
1. What's wrong: Listeners hear 4 s of dead air in the middle of a host line.
2. How I know (rule vs reality): Rule: interview I05, "Inside one spoken line's clip, silence longer than 1.0 s (below -45 dB) is a fault, unless script.csv marks a pause at that point." Reality: clips/L04.wav is silent from 0:01.0 to 0:05.0 (4.0 s), and script.csv line 5 marks no pause (script.csv has no pause markers anywhere).
3. How this connects: cues.json → tts.py → clips/L04.wav → output/mix.wav.
4. Check it yourself: Play clips/L04.wav at 0:01.
```

```
FINDING 6 of 7 · DEFECT · 2-second dead air before line L03
1. What's wrong: In the mix there is a 2 s gap between L02 and L03.
2. How I know (rule vs reality): Rule: interview I06, "Silence longer than 1.0 s (below -45 dB) at the start of a line's clip is a fault, unless script.csv marks a pause before that line." Reality: clips/L03.wav is silent for its first 2.0 s, and script.csv line 4 marks no pause.
3. How this connects: cues.json → tts.py → clips/L03.wav → output/mix.wav.
4. Check it yourself: Play clips/L03.wav from 0:00.
```

```
FINDING 7 of 7 · DEFECT · Show notes still say {{guest_name}}
1. What's wrong: Readers of the show notes see "This week our guest is {{guest_name}}." instead of the guest's name.
2. How I know (rule vs reality): Rule: interview I03 (an unapproved template placeholder reaching the audience is a fault); interview I07 (show notes need your approval before release). Reality: output/show_notes.md line 3, "This week our guest is {{guest_name}}." It's the only placeholder in the folder (one search).
3. How this connects: mix.py → output/show_notes.md → your approval → release. mix.py crashed (Finding 1), so this file may also be from an earlier run.
4. Check it yourself: Open output/show_notes.md at line 3.
```

## Questions for you

None open. The interview and the closing questions settled them (I01–I08).

## What ran

- C1 referenced files on disk: 1 defect (L07 clip missing → Finding 2)
- C2 empty or half-written files: 2 defects (chapters.json cut off, mix.wav.part → Finding 1)
- C3 audio silence: 3 defects (L06, L04, L03 → Findings 3, 5, 6)
- C4 steps that never finished: 2 defects (render.log crash → Finding 1; tts fallback → Finding 4)
- C5 rows dropped between tables: 1 defect (L05 → Finding 2)
- C6 placeholders in outputs: 1 defect (→ Finding 7)
- Investigation: all 3 "Investigate next" items (L06, chapters.json/mix crash, cue sheet), plus mix.wav length measured against its clips (pass/fail: fail). Triage noise dropped: none. Planned exceptions: none (I08 confirmed L05 was not a cut).
- Not measured: the voice itself (no speaker check, only the log line); the content of the clips (only levels, not words); clip order in the mix (the mix is a leftover, so there's nothing to compare). tts.py and mix.py are one-line stubs, so their real behaviour was read only from their comments and logs.
- Could not run: nothing. ffmpeg/ffprobe were present, but Python's wave module was enough.

## What I assumed

1. script.csv is the source of truth for which lines are in the episode, in order (from: make_cues.py line 3; your I08 answer). Still right? yes / no
2. mix.wav should be about the sum of the cued clips' lengths, with no music, intro or gaps added (from: mix.py line 1 "joins clips"). Still right? yes / no
3. "Below -45 dB" is the right line between silence and sound for your clips (from: Trace default, used in I05/I06). Still right? yes / no

Each "no" means a document is stale or I guessed wrong. Answers can be saved to `TRACE_RULES.md` in your folder so the next check starts from them.
