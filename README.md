# trace-check: the free Trace skill for Claude Code

Finds silent faults in folder-based AI pipelines: the kind where every step said "done" and the final output is still wrong.

> **Early release (0.1, December 2026).** It works end to end on a demo pipeline and has been run on one real production folder. Expect rough edges. If a finding is wrong or a question is confusing, open an issue on GitHub or email me (address under Contact, below). Every report helps.

1. **Triage** (zero tokens, seconds): a Python script checks seven seams: files that are named but missing, empty or half-written outputs, silence in audio, steps that never finished or fell back, rows dropped between two tables, placeholders left in outputs, and items marked sent or published that the folder's own log doesn't back up (or logged as done but never marked, so a second run would repeat them). If the folder holds an exported n8n workflow (.json), an eighth check reads it: wires that point to a node that isn't there, fields a step prepares that the saving step never writes, columns that every new row leaves blank, and appends that re-runs would duplicate. That check reads the workflow file only; faults that show only when it runs (a run that succeeds with nothing in it) need its execution history.
2. **A short interview** (about 5 minutes, first check only): which output matters most, the last time it broke, and whether the oddities triage found are planned or broken. Your answers become the rules it checks against, so it doesn't guess. Type `skip` to go straight to the check, or start with `/trace-check quick <folder>`.
3. **Investigation** (bounded tokens): Claude takes the top 1–3 anomalies, finds the rule each one breaks in your answers, code and docs, and measures it.
4. **0–3 closing questions** about anything still unclear at the end.

Every finding comes as a 4-part card (what's wrong, rule vs reality, how it connects, check it yourself) and the report ends with "What I assumed", so you can correct any guess in one word.

See a real report from a live run: [examples/sample_report_podcast_live.md](examples/sample_report_podcast_live.md).

It reads your folder and writes nothing in it, except `TRACE_RULES.md` if you say yes at the end. The report goes to `~/trace_reports/`; it quotes file paths and lines from your folder, so delete old ones when you're done with them.

**What leaves your machine.** The triage script makes no network calls. The interview and the investigation are a normal Claude Code session: the files Claude opens and the lines it quotes are sent to Anthropic like anything else you work on with Claude Code.

## Install

With git, one command puts it in your personal skills folder:

- Windows (PowerShell): `git clone https://github.com/SubSurface501/trace-check "$env:USERPROFILE\.claude\skills\trace-check"`
- macOS or Linux: `git clone https://github.com/SubSurface501/trace-check ~/.claude/skills/trace-check`

Without git, download the repository as a zip (Code, then Download ZIP), unzip it, rename the folder to `trace-check` and put it in your personal skills folder:

- Windows: `C:\Users\<you>\.claude\skills\trace-check\`
- macOS or Linux: `~/.claude/skills/trace-check/`

Or into one project only: `<project>/.claude/skills/trace-check/`.

Needs Python 3.9 or later. ffmpeg is optional: with it, every audio format is checked; without it, only 16-bit WAV files are, and the report says which files couldn't be measured.

## Use

In Claude Code:

- `/trace-check C:\path\to\pipeline` checks a whole pipeline folder (short interview first).
- `/trace-check quick C:\path\to\pipeline` checks without the interview.
- `/trace-check C:\path\to\pipeline\output\final_mix.wav` investigates one output.
- `/trace-check interview C:\path\to\pipeline` after a check: about 20 minutes of questions about the rules you never wrote down. Your answers go to `interview.yaml` and, if you say yes, to `TRACE_RULES.md`, so every later check uses them.
- Or just ask: "check my pipeline folder for silent faults".

The triage script also runs on its own:

```
python scripts/triage.py <folder> [--focus <file>] [--changed] [--since-hours N] [--out <dir>] [--no-audio] [--json]
```

## What it won't do

- Edit, move or delete anything in your folder, or run your pipeline's scripts.
- Open `.env` files or credentials.
- Call a taste choice (a hard cut, the pacing, the wording) a defect. Those come back as questions.

## Contact

Contact: jacob.ecommerce+trace@gmail.com

Write for questions, a finding that looks wrong, or help applying Trace to your own pipeline.
