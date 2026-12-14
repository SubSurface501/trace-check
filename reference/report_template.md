# Trace check: <folder or output name>

<date> · scope: <whole folder | changed files | one output: path> · triage <n> files in <s> s · investigated <k> of <m> anomalies

**Verdict:** <one line: "2 defects that will reach the final output, 1 question for you" or "No defects found in what was measured; 2 checks could not run (see below)">

## Findings

```
FINDING 1 of N · DEFECT · <title>
1. What's wrong: ...
2. How I know (rule vs reality): ...
3. How this connects: ...
4. Check it yourself: ...
```

(one card per defect, then one per could-not-run that blocks a verdict)

## Questions for you

1. <taste or intent question> (yes = ..., no = ...)
2. ...

## What ran

- C1 referenced files on disk: <status and count>
- C2 empty or half-written files: ...
- C3 audio silence: ...
- C4 steps that never finished: ...
- C5 rows dropped between tables: ...
- C6 placeholders in outputs: ...
- Investigation: <which anomalies were investigated; false alarms dropped, one line each; what wasn't looked at>

## What I assumed

1. <inferred rule> (from: <source or "Trace default">). Still right? yes / no
2. ...
3. ...

Each "no" means a document is stale or I guessed wrong. Answers can be saved to `TRACE_RULES.md` in your folder so the next check starts from them.
