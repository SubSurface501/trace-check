"""Synthetic folder pipelines for the trace-check skill tests.

make_podcast(dir, faults=True): a small media pipeline (script -> cues -> clips -> mix)
make_leads(dir, faults=True):   a non-media ops pipeline (leads -> enriched -> emails)

With faults=False each folder is a clean control: triage must report no defects.
The planted faults and the check that should catch each are in PLANTED.
"""
from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path

RATE = 16000

PLANTED = {
    "podcast": {
        "C1": "cues.json names clips/L07.wav, which was never rendered",
        "C2a": "output/mix.wav.part left behind",
        "C2b": "output/chapters.json cut off mid-write",
        "C3a": "clips/L03.wav opens with 2 s of silence",
        "C3b": "clips/L04.wav has a 4 s gap in the middle",
        "C3c": "clips/L06.wav is silent end to end",
        "C4a": "logs/render.log ends on a Traceback",
        "C4b": "logs/tts.log falls back to a default voice",
        "C5": "cues.json dropped script row L05",
        "C6": "output/show_notes.md still has {{guest_name}}",
    },
    "leads": {
        "C5": "enriched.jsonl dropped 2 of 20 leads",
        "C6": "output/emails/lead_03.md still has [INSERT company]",
        "C2": "output/summary.csv has headers and no rows",
    },
}


def tone(path: Path, parts: list[tuple[str, float]]):
    """parts: [("tone"|"silence", seconds), ...] -> 16-bit mono WAV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    n0 = 0
    for kind, secs in parts:
        n = int(secs * RATE)
        for i in range(n):
            v = 0 if kind == "silence" else int(9000 * math.sin(2 * math.pi * 220 * (n0 + i) / RATE))
            frames += struct.pack("<h", v)
        n0 += n
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(bytes(frames))


def make_podcast(d: Path, faults: bool = True) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    ids = [f"L{i:02d}" for i in range(1, 9)]
    lines = ["id,speaker,text"] + [f"{i},host,Line {i} of the episode" for i in ids]
    (d / "script.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / "README.md").write_text("# Podcast pipeline\n\nscript.csv -> make_cues.py -> cues.json -> tts.py -> clips/ -> mix.py -> output/mix.wav\n", encoding="utf-8")
    (d / "make_cues.py").write_text("import csv, json\nrows = list(csv.DictReader(open('script.csv')))\njson.dump([{'id': r['id'], 'clip': f\"clips/{r['id']}.wav\"} for r in rows], open('cues.json', 'w'))\n", encoding="utf-8")
    (d / "tts.py").write_text("# renders clips/<id>.wav for each cue\n", encoding="utf-8")
    (d / "mix.py").write_text("# joins clips into output/mix.wav, writes output/chapters.json and output/show_notes.md\n", encoding="utf-8")
    cue_ids = [i for i in ids if not (faults and i == "L05")]
    (d / "cues.json").write_text(json.dumps([{"id": i, "clip": f"clips/{i}.wav"} for i in cue_ids], indent=1), encoding="utf-8")
    for i in ids:
        if faults and i == "L07":
            continue                      # C1: never rendered
        if faults and i == "L03":
            parts = [("silence", 2.0), ("tone", 1.5)]
        elif faults and i == "L04":
            parts = [("tone", 1.0), ("silence", 4.0), ("tone", 1.0)]
        elif faults and i == "L06":
            parts = [("silence", 2.0)]
        else:
            parts = [("silence", 0.2), ("tone", 1.5), ("silence", 0.2)]
        tone(d / "clips" / f"{i}.wav", parts)
    out = d / "output"
    out.mkdir(exist_ok=True)
    tone(out / "mix.wav", [("silence", 0.3), ("tone", 3.0), ("silence", 0.3)])
    chapters = json.dumps({"chapters": [{"id": i, "start": n * 2.0} for n, i in enumerate(cue_ids)]}, indent=1)
    if faults:
        (out / "mix.wav.part").write_bytes(b"RIFF\x00\x00")
        chapters = chapters[: len(chapters) // 2]
    (out / "chapters.json").write_text(chapters, encoding="utf-8")
    notes = "# Episode 12\n\nThis week our guest is {{guest_name}}.\n" if faults else "# Episode 12\n\nThis week our guest is Sam Rivera.\n"
    (out / "show_notes.md").write_text(notes, encoding="utf-8")
    logs = d / "logs"
    logs.mkdir(exist_ok=True)
    render = "mix: joining 7 clips\nmix: wrote output/mix.wav\nDone.\n"
    tts = "tts: rendering 8 lines\ntts: wrote 8 clips\nDone.\n"
    if faults:
        render = ("mix: joining 7 clips\nTraceback (most recent call last):\n  File \"mix.py\", line 40, in <module>\n"
                  "    write_chapters(out)\nOSError: [Errno 28] No space left on device\n")
        tts = "tts: rendering 8 lines\ntts: voice 'narrator_v2' not found, falling back to default voice\ntts: wrote 7 clips\nDone.\n"
    (logs / "render.log").write_text(render, encoding="utf-8")
    (logs / "tts.log").write_text(tts, encoding="utf-8")
    return d


def make_leads(d: Path, faults: bool = True) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    leads = [(f"person{i}@example.com", f"Company {i}") for i in range(1, 21)]
    (d / "leads.csv").write_text("email,company\n" + "\n".join(f"{e},{c}" for e, c in leads) + "\n", encoding="utf-8")
    keep = [x for n, x in enumerate(leads) if not (faults and n in (6, 13))]
    (d / "enriched.jsonl").write_text("\n".join(json.dumps({"email": e, "company": c, "size": 10}) for e, c in keep) + "\n", encoding="utf-8")
    em = d / "output" / "emails"
    em.mkdir(parents=True, exist_ok=True)
    for n, (e, c) in enumerate(keep[:5], 1):
        body = f"Hi,\n\nI noticed {c} is hiring.\n"
        if faults and n == 3:
            body = "Hi,\n\nI noticed [INSERT company] is hiring.\n"
        (em / f"lead_{n:02d}.md").write_text(body, encoding="utf-8")
    summary = "email,status\n" if faults else "email,status\n" + "\n".join(f"{e},sent" for e, _ in keep[:5]) + "\n"
    (d / "output" / "summary.csv").write_text(summary, encoding="utf-8")
    return d


def make_sends(d: Path, faults: bool = True) -> Path:
    """C8 fixture: a status table marked 'posted', and the posting log that records the step.

    Faults: B03 marked posted with no log line; B05 logged as failed but marked posted;
    B07 logged as posted but still 'scheduled' (would post twice). A summary repeats the B03 claim.
    """
    root = d / "posts"
    for sub in ("plan", "publish", "summary"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    rows, log = [], []
    for n in range(1, 9):
        pid = f"B{n:02d}"
        st = "posted" if n <= 6 else "scheduled"
        rows.append(f"{pid},2027-02-0{n},title {n},{st}")
        if n <= 6:
            log.append({"post_id": pid, "result": "ok", "posted_at": f"2027-02-0{n}T10:00"})
    if faults:
        log = [x for x in log if x["post_id"] != "B03"]
        for x in log:
            if x["post_id"] == "B05":
                x["result"] = "rejected"
        log.append({"post_id": "B07", "result": "ok", "posted_at": "2027-02-07T10:00"})
    (root / "plan" / "schedule.csv").write_text("post_id,date,title,status\n" + "\n".join(rows) + "\n", encoding="utf-8")
    (root / "publish" / "post_history.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log), encoding="utf-8")
    (root / "summary" / "week.md").write_text(
        "# Week\nPosted this week: B01, B02, B03, B04, B05, B06.\n" if faults else "# Week\nPosted this week: 6.\n", encoding="utf-8")
    return root


def make_status_no_log(d: Path) -> Path:
    """C8 control: items marked sent, but no log of the send anywhere: not measured, never a defect."""
    root = d / "nolog"
    root.mkdir(parents=True, exist_ok=True)
    (root / "contacts.csv").write_text("id,email,status\n" + "".join(
        f"{i},a{i}@example.test,{'sent' if i < 4 else 'queued'}\n" for i in range(1, 7)), encoding="utf-8")
    return root


def make_episode_plan(d: Path) -> Path:
    """C1 status rows: a file named on an 'idea' row isn't expected yet; one on a 'recorded' row is."""
    root = d / "episodes"
    (root / "audio").mkdir(parents=True, exist_ok=True)
    (root / "audio" / "ep01.mp3.txt").write_text("stand-in\n", encoding="utf-8")
    (root / "audio" / "ep02.mp3.txt").write_text("stand-in\n", encoding="utf-8")
    (root / "plan.csv").write_text(
        "episode,status,file\n"
        "1,published,audio/ep01.mp3.txt\n"
        "2,recorded,audio/ep02.mp3.txt\n"
        "3,recorded,audio/ep03.mp3.txt\n"
        "4,idea,audio/ep04.mp3.txt\n"
        "5,backlog,audio/ep05.mp3.txt\n", encoding="utf-8")
    return root
