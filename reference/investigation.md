# The bounded investigation

Triage finds anomalies with fixed rules. The investigation settles the top 1–3: is it a real fault, what rule does it break, and where can the person see it? It is the step that catches what file checks alone can't; in Trace's own tests, watching which steps ran caught 0 of 4 real faults, while reading the code and docs for the rules and then measuring the outputs found most of them.

## Order

Take triage's "Investigate next" list in order. One anomaly at a time; write its card before moving on.

## For each anomaly

**1. Writer and readers (1–3 searches).** Grep the code for the file name, then its stem (`cues.json`, then `cues`). The writer is the script that opens it for writing; readers open it for reading. With `--focus`, start from the focus brief's "Code that mentions it" list.

**2. The rule (1–4 reads).** Where the folder itself says what this output should be:
- the writer's docstring, comments, constants and argument help;
- README, specs, style guides, runbooks, checklists, plans in the folder;
- the owner's `TRACE_RULES.md` (their earlier answers: these win);
- the shape of the upstream file (one output row per input row, same ids, same order).

Record the source as `file:line`. If code and a document disagree, that's a finding in itself (a QUESTION: "the plan says X, the code does Y; which is right?").

**3. Reality (1–3 measurements, read only).** Open the exact line or cell; count rows; parse; for media, `ffprobe -v error -show_entries format=duration -of csv=p=0 "<file>"`, or `ffmpeg -hide_banner -nostats -i "<file>" -af silencedetect=n=-45dB:d=1 -f null -` (writes nothing). Quote the number you saw.

**4. Classify.**
- **DEFECT**: written rule + measured break + checkable in under a minute.
- **QUESTION**: no written rule, or taste (hard cut or fade, pacing, wording, colour, level "about right"), or the docs disagree.
- **False alarm**: the rule doesn't apply (a planned pause written in the script, a filter the code applies on purpose, a test fixture). Drop the card; mention it in one line under "What ran".

**5. Same fault elsewhere (1 search).** One missing clip often means a batch. One grep, then put the count in the card.

## Budget

Per anomaly: at most 8 reads or searches and 3 measurement commands. A scoped single-output investigation gets twice that for its one output. When the budget runs out, write the card with what you have and say what's still open. Don't read whole large files; search them.

## Scoped single-output investigation (`--focus`)

The person points at one output ("the final mix sounds wrong", "this report has the wrong totals"). Before measuring, infer its rules, like an investigator with no answer key:

| # | Rule for this output | Source | Confidence |
|---|---|---|---|
| R1 | One entry per row of script.csv, same ids, same order | make_cues.py:3 | high |
| R2 | Each clip starts within 0.2 s of sound | none written (Trace default) | low |

3–8 rules is enough. High confidence needs a written source. Then measure each rule, write a card for each break, and put the low-confidence rules into "What I assumed".

## What not to do

- Don't run the pipeline's scripts, even "just to see". Don't install packages into their environment.
- Don't edit anything in the folder, including to "add a test".
- Don't open `.env`, keys, tokens or credential files.
- Don't promote a question to a defect because it seems likely. Ask.
