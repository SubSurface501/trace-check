# Trace check: podcast (sample report)

Synthetic example. The folder is the test fixture built by `tests/skill/fixtures.py` (`make_podcast`, with faults), plus one producer note added to its README to test how a planned pause is handled. No real project's files.

Dec 14, 2026 · scope: whole folder · triage 19 files in 0.7 s · investigated 3 of 10 anomalies

**Verdict:** the final mix is built from a run that crashed partway: 3 defects will reach the episode, and 1 question for you.

## Findings

```
FINDING 1 of 4 · DEFECT · The mix step crashed, so the chapters file is cut in half
1. What's wrong: The episode's chapter list stops partway through an entry. Any player or site that reads it will fail or show no chapters, and mix.wav may be from an earlier run.
2. How I know (rule vs reality): mix.py:1 says it writes output/chapters.json. logs/render.log:5 ends on "OSError: [Errno 28] No space left on device" while writing chapters. chapters.json doesn't parse (unterminated string), and output/mix.wav.part (6 bytes) is a write that never finished.
3. How this connects: cues.json → mix.py → output/mix.wav, output/chapters.json → publishing.
4. Check it yourself: open logs/render.log (last line), then output/chapters.json (it ends mid-entry).
```

```
FINDING 2 of 4 · DEFECT · Script line L05 never reached the cue sheet
1. What's wrong: Line L05 won't be voiced: it disappeared between the script and the cue sheet, and every later step was built without it.
2. How I know (rule vs reality): make_cues.py:3 writes one cue per row of script.csv, so cues.json should have 8 entries. It has 7, and L05 is the one missing.
3. How this connects: script.csv → make_cues.py → cues.json → tts.py → clips/ → mix.py.
4. Check it yourself: script.csv line 6 has L05; search cues.json for "L05" (no match).
```

```
FINDING 3 of 4 · DEFECT · Two voice clips are missing or silent, and the voice was swapped
1. What's wrong: Listeners hear nothing for line L06 and the mix skips L07. Every line was also read in the default voice, not the one asked for.
2. How I know (rule vs reality): tts.py:1 renders clips/<id>.wav for each cue. cues.json lists clips/L07.wav (line 24), and it isn't on disk. clips/L06.wav is 2.0 s of silence (ffmpeg silencedetect: silence 0 to 2.0 s, the whole file). logs/tts.log:2: "voice 'narrator_v2' not found, falling back to default voice", then "wrote 7 clips" and "Done.": the step reported success.
3. How this connects: cues.json → tts.py → clips/ → mix.py → output/mix.wav.
4. Check it yourself: play clips/L06.wav; look for clips/L07.wav; open logs/tts.log line 2.
```

```
FINDING 4 of 4 · DEFECT · Unfilled guest name in the show notes
1. What's wrong: The published notes will literally say "{{guest_name}}".
2. How I know (rule vs reality): a finished output holds no template tokens (Trace default). output/show_notes.md line 3 has {{guest_name}}.
3. How this connects: mix.py → output/show_notes.md → publishing.
4. Check it yourself: open output/show_notes.md, line 3.
```

## Questions for you

1. clips/L03.wav opens with 2.0 s of silence. Nothing in the folder says whether that's planned. Planned? (yes = I'll leave it; no = it's dead air before line L03, a defect)

## What ran

- C1 referenced files on disk: 1 defect (clips/L07.wav; in finding 3)
- C2 empty or half-written files: 2 defects (mix.wav.part, chapters.json; both in finding 1)
- C3 audio silence: 3 found. L06 silent (in finding 3). L03 leading silence (question 1). L04's 4 s gap was a **false alarm**: README.md:5 says L04 has a planned 4-second pause for a sound effect.
- C4 steps that never finished: 2 defects (render.log crash in finding 1; tts.log fallback in finding 3)
- C5 rows dropped between tables: 1 defect (L05; finding 2)
- C6 placeholders in outputs: 1 defect (finding 4)
- Investigation: 3 anomalies investigated (silent clip, broken JSON, missing clip). Following them grouped 10 triage results into 4 findings with 2 root causes (the mix crash, the TTS fallback). Not looked at: whether mix.wav itself is from this run or an older one.

## What I assumed

1. A clip should start with under 1.0 s of silence (from: Trace default). Still right? yes / no
2. cues.json should hold every row of script.csv, with nothing filtered on purpose (from: make_cues.py:3). yes / no
3. A voice fallback in logs/tts.log is a fault, not an accepted substitute (inferred: no document says). yes / no
