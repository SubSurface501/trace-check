# The finding card

The free skill and the Trace gate use the same card, so a person learns one format.

```
FINDING <i> of <n> · <STATUS> · <short title>
1. What's wrong: ...
2. How I know (rule vs reality): ...
3. How this connects: ...
4. Check it yourself: ...
```

STATUS is one of DEFECT, QUESTION, COULD NOT RUN, NOT MEASURED. (Passing checks get one line under "What ran", not a card.)

## The four parts

1. **What's wrong**: the consequence in the real world, in plain words, for someone who didn't build the pipeline. "Line 9c will play 4 seconds of silence where the archive quote should be." Not "cut_b.wav missing". For NOT MEASURED or COULD NOT RUN, say that first: "Not measured: there is no music in this mix."
2. **How I know (rule vs reality)**: the rule, with where it is written (file and line, or "Trace default" for a triage threshold), then what was observed. Both halves, every time. If you can't name a written source, the card is a QUESTION.
3. **How this connects**: one sentence of local pipeline map, upstream → this → downstream. "script.csv → make_cues.py → cues.json → tts.py → clips/ → mix.py → output/mix.wav." Only the stretch that matters.
4. **Check it yourself**: one exact place the person can open in under a minute: a file and line, a spreadsheet cell, a timestamp to play, a folder to look in. Not "review the logs".

## Good and bad

Bad:
```
FINDING 1 of 1 · DEFECT · Data integrity issue
1. What's wrong: There may be inconsistencies between files.
2. How I know: Analysis of the pipeline.
3. How this connects: Multiple steps involved.
4. Check it yourself: Review the outputs.
```

Good:
```
FINDING 1 of 3 · DEFECT · Script line L05 never reached the cue sheet
1. What's wrong: Line L05 ("Line L05 of the episode") won't be voiced or shown: it vanished between the script and the cue sheet, and every later step was built without it.
2. How I know (rule vs reality): make_cues.py line 3 writes one cue per row of script.csv, so cues.json should have 8 entries. It has 7; id L05 is missing.
3. How this connects: script.csv → make_cues.py → cues.json → tts.py → clips/ → output/mix.wav.
4. Check it yourself: script.csv line 6 has L05; search cues.json for "L05" (no match).
```

## Wording rules

- Plain words, short sentences. Name the file, the line, the number.
- No "may", "might", "potentially" in field 2: it is either measured or it isn't.
- Never write "pass" for something you didn't measure.
- Repairs aren't part of the card. If you add a hint, it names an allowed action ("re-run tts.py for L07"), never "lower the threshold" or "skip the check".
