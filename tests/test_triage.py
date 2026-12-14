"""Tests for skill/trace-check/scripts/triage.py.

Run from the Trace folder:  python -m unittest discover -s tests/skill -t .
Audio tests use ffmpeg when it is on PATH and the pure-Python WAV scan when it isn't.
"""
from __future__ import annotations

import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
import fixtures  # noqa: E402

# works in the Trace repo (tests/skill/) and in the public skill repo (tests/ next to scripts/)
TRIAGE = next(p for p in (ROOT / "skill" / "trace-check" / "scripts" / "triage.py", HERE.parent / "scripts" / "triage.py") if p.exists())
spec = importlib.util.spec_from_file_location("triage", TRIAGE)
triage = importlib.util.module_from_spec(spec)
sys.modules["triage"] = triage
spec.loader.exec_module(triage)


def run(folder: Path, *extra) -> dict:
    out = Path(tempfile.mkdtemp(prefix="trace_out_"))
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = triage.main([str(folder), "--out", str(out), *extra])
    assert rc == 0, buf.getvalue()
    data = json.loads((out / "triage.json").read_text(encoding="utf-8"))
    data["_md"] = (out / "triage.md").read_text(encoding="utf-8")
    shutil.rmtree(out, ignore_errors=True)
    return data


def by(data, check, status=None):
    return [f for f in data["findings"] if f["check"] == check and (status is None or f["status"] == status)]


class Podcast(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="trace_fix_"))
        cls.bad = run(fixtures.make_podcast(cls.tmp / "bad", faults=True))
        cls.good = run(fixtures.make_podcast(cls.tmp / "good", faults=False))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_clean_control_has_no_defects(self):
        d = [f for f in self.good["findings"] if f["status"] == "defect"]
        self.assertEqual(d, [], json.dumps(d, indent=1))

    def test_missing_clip(self):
        f = by(self.bad, "C1", "defect")
        self.assertTrue(any("L07.wav" in x["how"] for x in f))

    def test_part_and_truncated_json(self):
        titles = " | ".join(x["title"] for x in by(self.bad, "C2", "defect"))
        self.assertIn("half-written", titles)
        self.assertIn("JSON that doesn't parse", titles)

    def test_audio(self):
        f = by(self.bad, "C3", "defect")
        msg = json.dumps(f)
        self.assertTrue(any(x["title"] == "silence at the start" and "L03.wav" in x["wrong"] for x in f), msg)
        self.assertTrue(any(x["title"] == "silence inside the audio" and "L04.wav" in x["wrong"] for x in f), msg)
        self.assertTrue(any(x["title"] == "silent audio file" and "L06.wav" in x["wrong"] for x in f), msg)

    def test_logs(self):
        titles = [x["title"] for x in by(self.bad, "C4", "defect")]
        self.assertIn("a step ended on an error", titles)
        self.assertIn("a step took a fallback", titles)

    def test_dropped_row(self):
        f = by(self.bad, "C5", "defect")
        self.assertTrue(f and "L05" in f[0]["how"], json.dumps(by(self.bad, "C5")))

    def test_dropped_row_when_downstream_is_older(self):
        import os, time
        d = fixtures.make_podcast(self.tmp / "stale", faults=True)
        t = time.time()
        os.utime(d / "cues.json", (t - 100, t - 100))       # script edited after cues were built
        f = by(run(d), "C5", "defect")
        self.assertTrue(f and "L05" in f[0]["how"] and "stale" in f[0]["connects"], json.dumps(f))

    def test_placeholder(self):
        f = by(self.bad, "C6", "defect")
        self.assertTrue(f and "guest_name" in f[0]["wrong"])

    def test_card_has_four_parts_and_top3(self):
        md = self.bad["_md"]
        for part in ("1. What's wrong:", "2. How I know (rule vs reality):", "3. How this connects:", "4. Check it yourself:"):
            self.assertIn(part, md)
        self.assertIn("## Investigate next (top 3)", md)
        self.assertIn("What I assumed", md)

    def test_focus_scopes_to_one_output(self):
        d = run(self.tmp / "bad", "--focus", "cues.json")
        self.assertEqual(d["scope"], "focus")
        brief = d["focus_brief"]
        self.assertTrue(any("make_cues.py" in x for x in brief["code_mentions"]), brief)
        self.assertTrue(by(d, "C5", "defect"))           # cues.json vs script.csv
        self.assertFalse(by(d, "C6", "defect"))          # show_notes is outside the focus

    def test_writes_nothing_inside_folder(self):
        before = sorted(p.name for p in (self.tmp / "bad").rglob("*"))
        run(self.tmp / "bad")
        after = sorted(p.name for p in (self.tmp / "bad").rglob("*"))
        self.assertEqual(before, after)

    def test_refuses_report_inside_folder(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = triage.main([str(self.tmp / "bad"), "--out", str(self.tmp / "bad" / "report")])
        self.assertEqual(rc, 2)


class Leads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="trace_fix_"))
        cls.bad = run(fixtures.make_leads(cls.tmp / "bad", faults=True))
        cls.good = run(fixtures.make_leads(cls.tmp / "good", faults=False))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_clean_control(self):
        self.assertEqual([f for f in self.good["findings"] if f["status"] == "defect"], [])

    def test_dropped_leads(self):
        f = by(self.bad, "C5", "defect")
        self.assertTrue(f and "missing 2 of the 20" in f[0]["wrong"], json.dumps(f))

    def test_insert_token(self):
        self.assertTrue(by(self.bad, "C6", "defect"))

    def test_header_only_output(self):
        self.assertTrue(any("headers and no rows" in x["title"] for x in by(self.bad, "C2", "defect")))

    def test_no_audio_is_not_measured_not_pass(self):
        c3 = by(self.bad, "C3")
        self.assertEqual([x["status"] for x in c3], ["empty"])


class NoiseCuts(unittest.TestCase):
    """Patterns from the first run on a real pipeline (Dec 14): review notes, loose mentions in docs, copied ledgers."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="trace_fix_"))
        d = cls.tmp / "p"
        (d / "output").mkdir(parents=True)
        (d / "work").mkdir()
        ids = [f"L{i:02d}" for i in range(1, 41)]
        (d / "output" / "fill.csv").write_text("line,text\n" + "\n".join(f"{i},x" for i in ids[:38]) + "\n", encoding="utf-8")
        # review notes that mention 10 lines, 2 of them not in fill.csv: notes on a subset, not its source
        rows = "\n".join(f"| {i} | ok |" for i in ids[30:40])
        (d / "output" / "review_1.md").write_text("| line | note |\n|---|---|\n" + rows + "\n", encoding="utf-8")
        # a document that mentions a file loosely
        (d / "output" / "render_notes.md").write_text("We used to write out.mp4 here.\n", encoding="utf-8")
        # the same ledger in work/ and output/, both naming a missing file
        for sub in ("work", "output"):
            (d / sub / "ledger.csv").write_text("id,file\nA1,gone_track.mp3\n", encoding="utf-8")
        # the same silent-start bed in work/ and output/; a data cell that is literally named "placeholder"
        for sub in ("work", "output"):
            fixtures.tone(d / sub / "beds" / "seg02.wav", [("silence", 2.5), ("tone", 1.0)])
        (d / "output" / "slots.csv").write_text("id,kind\nS1,image\nS2,placeholder\nS3,image\n", encoding="utf-8")
        cls.d = run(d)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_same_fault_in_copies_is_one_finding(self):
        f = [x for x in by(self.d, "C3", "defect") if x["title"] == "silence at the start"]
        self.assertEqual(len(f), 1, json.dumps(f))
        self.assertIn("Same fault in the copy", f[0]["verify"])

    def test_lowercase_placeholder_label_is_a_question(self):
        self.assertEqual([x for x in by(self.d, "C6", "defect") if "slots.csv" in x["files"][0]], [])

    def test_review_notes_are_not_an_upstream(self):
        self.assertEqual(by(self.d, "C5", "defect"), [])

    def test_document_mention_is_a_question(self):
        q = [x for x in by(self.d, "C1") if "render_notes.md" in x["files"][0]]
        self.assertTrue(q and q[0]["status"] == "question", json.dumps(by(self.d, "C1")))

    def test_copied_ledgers_merge(self):
        f = [x for x in by(self.d, "C1", "defect") if "ledger.csv" in x["files"][0]]
        self.assertEqual(len(f), 1, json.dumps(f))
        self.assertEqual(len(f[0]["files"]), 2)


class NoFfmpeg(unittest.TestCase):
    def test_pure_python_wav_scan(self):
        tmp = Path(tempfile.mkdtemp(prefix="trace_fix_"))
        try:
            fixtures.make_podcast(tmp / "bad", faults=True)
            orig = triage.have_ffmpeg
            triage.have_ffmpeg = lambda: False
            try:
                d = run(tmp / "bad")
            finally:
                triage.have_ffmpeg = orig
            titles = {x["title"] for x in by(d, "C3", "defect")}
            self.assertTrue({"silence at the start", "silence inside the audio", "silent audio file"} <= titles, titles)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
