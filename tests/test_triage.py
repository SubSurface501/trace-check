"""Tests for skill/trace-check/scripts/triage.py.

Run from the Trace folder:  python -m unittest discover -s tests/skill -t .
Audio tests use ffmpeg when it is on PATH and the pure-Python WAV scan when it isn't.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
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




class CorpusGapTests(unittest.TestCase):
    """Gaps the planted-fault corpus found (tests/corpus in the Trace repo), one test each."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="trace_gap_"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def w(self, rel, text):
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_bracket_placeholders_are_caught_and_production_tags_are_not(self):
        self.w("output/notes.md", "Our guest is [GUEST NAME].\n")
        self.w("output/report.md", "As shown [citation needed].\n")
        self.w("output/script.md", "[MUSIC] [BACK] [HOLD 4.0] Then she spoke.\n")
        files = {f["files"][0] for f in by(run(self.dir, "--no-audio"), "C6", "defect")}
        self.assertEqual(files, {"output/notes.md", "output/report.md"})

    def test_same_file_name_in_two_stage_folders_is_a_hand_off(self):
        ids = [f"O{i:03d}" for i in range(1, 21)]
        self.w("raw/orders.csv", "order_id,amount\n" + "".join(f"{i},1\n" for i in ids))
        self.w("clean/orders.csv", "order_id,amount\n" + "".join(f"{i},1\n" for i in ids if i not in ("O004", "O009")))
        f = by(run(self.dir, "--no-audio"), "C5", "defect")
        self.assertEqual(len(f), 1, json.dumps(f))
        self.assertIn("O004", f[0]["how"])

    def test_rows_left_out_with_a_reason_or_a_flag_are_not_dropped(self):
        ids = [f"p{i:02d}@example.com" for i in range(1, 21)]
        self.w("leads.csv", "email,is_test\n" + "".join(f"{e},{1 if e == ids[2] else 0}\n" for e in ids))
        self.w("excluded.csv", f"email,reason\n{ids[5]},unsubscribed\n")
        self.w("enriched.csv", "email,size\n" + "".join(f"{e},10\n" for e in ids if e not in (ids[2], ids[5])))
        self.assertFalse(by(run(self.dir, "--no-audio"), "C5", "defect"))
        self.w("enriched.csv", "email,size\n" + "".join(f"{e},10\n" for e in ids if e not in (ids[2], ids[5], ids[7])))
        f = by(run(self.dir, "--no-audio"), "C5", "defect")
        self.assertEqual(len(f), 1, json.dumps(f))
        self.assertIn(ids[7], f[0]["how"])
        self.assertNotIn(ids[5], f[0]["how"])

    def test_same_id_twice_in_an_output_is_a_question(self):
        dom = "@example.com"      # kept apart so the public build's address scan doesn't flag test data
        self.w("output/summary.csv", "email,status\n" + "".join(f"p{i}{dom},sent\n" for i in range(1, 8)) + f"p1{dom},sent\n")
        f = by(run(self.dir, "--no-audio"), "C5", "question")
        self.assertEqual(len(f), 1, json.dumps(f))
        self.assertIn("p1" + dom, f[0]["wrong"])


class ReviewMediumTests(unittest.TestCase):
    """Medium review items 10 and 18."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="trace_med_"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_nan_in_a_data_output_is_a_question_and_in_a_document_a_defect(self):
        (self.dir / "output").mkdir()
        (self.dir / "output" / "scores.csv").write_text("id,score\na,0.4\nb,NaN\nc,0.9\n", encoding="utf-8")
        (self.dir / "output" / "letter.md").write_text("Dear customer, your score is NaN.\n", encoding="utf-8")
        d = run(self.dir, "--no-audio")
        self.assertEqual([f["files"][0] for f in by(d, "C6", "defect")], ["output/letter.md"])
        self.assertEqual([f["files"][0] for f in by(d, "C6", "question")], ["output/scores.csv"])
        self.assertIn("A flag is a lead, not a verdict", d["_md"])

    def test_a_json_too_big_to_parse_is_not_measured_not_passed(self):
        (self.dir / "big.json").write_text("[" + ",".join(["1"] * 10) + "]", encoding="utf-8")
        (self.dir / "ok.json").write_text("[]", encoding="utf-8")
        old = triage.TABLE_MAX
        triage.TABLE_MAX = 10
        try:
            d = run(self.dir, "--no-audio")
        finally:
            triage.TABLE_MAX = old
        nm = by(d, "C2", "empty")
        self.assertTrue(any("big.json" in f["wrong"] and "wasn't checked" in f["wrong"] for f in nm), json.dumps(by(d, "C2")))


class NewCheckTests(unittest.TestCase):
    """Stale leftovers, cut-off documents and totals that don't add up: one test each, with a decoy."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="trace_new_"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def w(self, rel, text, days_old=0):
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        if days_old:
            t = p.stat().st_mtime - days_old * 86400
            os.utime(p, (t, t))

    def test_one_file_much_older_than_its_batch_is_a_question(self):
        for i in range(1, 7):
            self.w(f"output/emails/m{i}.md", f"Hi {i},\n\nThanks.\n")
        self.w("output/emails/m9.md", "Hi 9,\n\nThanks.\n", days_old=7)
        f = [x for x in by(run(self.dir, "--no-audio"), "C2", "question") if "older" in x["title"]]
        self.assertEqual([x["files"][0] for x in f], ["output/emails/m9.md"])

    def test_an_incremental_build_is_not_a_leftover(self):
        for i in range(1, 7):
            self.w(f"output/daily/d{i}.csv", "orders,total\n1,2\n", days_old=(7 - i) if i <= 3 else 0)
        self.assertFalse([x for x in by(run(self.dir, "--no-audio"), "C2") if "older" in x["title"]])

    def test_document_that_stops_mid_sentence_or_mid_link(self):
        self.w("output/a.md", "# Report\n\nThe second trial failed because the sensor was not\n")
        self.w("output/b.md", "# Report\n\n![Pass rate](../figures/fi\n")
        self.w("output/c.html", "<html><body><p>Results</p>\n")
        self.w("output/ok1.md", "# Report\n\n- a bullet with no full stop\nAll the data is at https://example.org/data\n")
        self.w("output/ok2.md", "| a | b |\n|---|---|\n| 1 | Show what is live (d |\n")
        f = {x["files"][0] for x in by(run(self.dir, "--no-audio"), "C2", "question") if "stops partway" in x["title"]}
        self.assertEqual(f, {"output/a.md", "output/b.md", "output/c.html"})

    def test_total_that_does_not_add_up(self):
        self.w("clean/orders.csv", "order_id,amount\n" + "".join(f"O{i},{i}.50\n" for i in range(1, 6)))
        self.w("output/totals.csv", "orders,total\n5,17.50\n")
        self.assertFalse([x for x in by(run(self.dir, "--no-audio"), "C5") if "add up" in x["title"]])
        self.w("output/totals.csv", "orders,total\n5,99.00\n")
        f = [x for x in by(run(self.dir, "--no-audio"), "C5", "question") if "add up" in x["title"]]
        self.assertEqual(len(f), 1, json.dumps(f))
        self.assertIn("17.50", f[0]["how"])


class MessyMachineTests(unittest.TestCase):
    """Folders as they look on other people's machines: skipped folders, big and UTF-16 logs, git quirks."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="trace_messy_"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_files_in_skipped_and_hidden_folders_are_not_missing(self):
        (self.dir / "old").mkdir()
        (self.dir / ".cache").mkdir()
        (self.dir / "old" / "clip1.wav").write_bytes(b"RIFF" + b"\0" * 400)
        (self.dir / ".cache" / "emb.json").write_text("{}", encoding="utf-8")
        (self.dir / "cues.json").write_text(json.dumps({"clips": ["old/clip1.wav", ".cache/emb.json", "clips/gone.wav"]}),
                                            encoding="utf-8")
        f = by(run(self.dir), "C1", "defect")
        self.assertEqual(len(f), 1, json.dumps(f))
        self.assertIn("gone.wav", f[0]["how"])
        self.assertNotIn("clip1.wav", f[0]["how"])
        self.assertNotIn("emb.json", f[0]["how"])

    def test_files_past_the_file_limit_are_not_missing(self):
        (self.dir / "data").mkdir()
        names = [f"data/part_{i}.json" for i in range(6)]
        for n in names:
            (self.dir / n).write_text("{}", encoding="utf-8")
        (self.dir / "cues.json").write_text(json.dumps(names), encoding="utf-8")
        old = triage.MAX_FILES
        triage.MAX_FILES = 2          # cues.json (root files come first) and one part; the other five go unwalked
        try:
            d = run(self.dir)
        finally:
            triage.MAX_FILES = old
        self.assertFalse(by(d, "C1", "defect"), json.dumps(by(d, "C1")))

    def test_error_at_the_end_of_a_big_log(self):
        with open(self.dir / "big.log", "w", encoding="utf-8") as fh:
            fh.write("step ok\n" * 500_000)
            fh.write("Traceback (most recent call last):\nRuntimeError: died\n")
        f = by(run(self.dir), "C4", "defect")
        self.assertTrue(any(x["title"] == "a step ended on an error" for x in f), json.dumps(f))
        self.assertIn("line 500002", f[0]["how"])

    def test_error_at_the_end_of_a_log_past_the_whole_read_limit(self):
        old = (triage.LOG_MAX, triage.LOG_TAIL)
        triage.LOG_MAX, triage.LOG_TAIL = 100_000, 20_000
        try:
            with open(self.dir / "huge.log", "w", encoding="utf-8") as fh:
                fh.write("step ok\n" * 30_000)
                fh.write("Traceback (most recent call last):\nRuntimeError: died\n")
            f = by(run(self.dir), "C4", "defect")
        finally:
            triage.LOG_MAX, triage.LOG_TAIL = old
        self.assertTrue(f, "an error at the end of a log over the size limit must still be found")
        self.assertIn("line 30002", f[0]["how"])

    def test_utf16_log_from_powershell(self):
        (self.dir / "run.log").write_text("starting\nTraceback (most recent call last):\nValueError: boom\n", encoding="utf-16")
        f = by(run(self.dir), "C4", "defect")
        self.assertTrue(f and "ValueError" in f[0]["how"], json.dumps(f))

    def test_utf16_log_without_bom(self):
        (self.dir / "run.log").write_bytes("starting\nERROR: boom\n".encode("utf-16-le"))
        self.assertTrue(by(run(self.dir), "C4", "defect"))

    def test_unreadable_log_is_could_not_run_not_pass(self):
        (self.dir / "run.log").write_bytes(bytes(range(256)) * 20)
        d = run(self.dir)
        self.assertFalse(by(d, "C4", "pass"))
        self.assertTrue(by(d, "C4", "could_not_run"))

    def test_changed_outside_git_says_so(self):
        out = Path(tempfile.mkdtemp(prefix="trace_out_"))
        err = io.StringIO()
        from contextlib import redirect_stderr
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = triage.main([str(self.dir), "--changed", "--out", str(out)])
        shutil.rmtree(out, ignore_errors=True)
        self.assertEqual(rc, 2)
        self.assertIn("git", err.getvalue())

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_changed_includes_non_ascii_and_spaced_names(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.dir)], check=True)
        (self.dir / "output").mkdir()
        (self.dir / "output" / "café notes.md").write_text("[TODO] {{guest_name}}\n", encoding="utf-8")
        d = run(self.dir, "--changed")
        self.assertEqual(d["scope"], "changed")
        self.assertTrue([x for x in by(d, "C6", "defect") if "café notes.md" in x["wrong"]], json.dumps(by(d, "C6")))


def _n8n_wf(nodes, connections, name="wf"):
    return {"name": name, "nodes": nodes, "connections": connections}


def _node(name, typ, **params):
    return {"name": name, "type": "n8n-nodes-base." + typ, "typeVersion": 1, "position": [0, 0], "parameters": params}


def _wire(*names):
    return {a: {"main": [[{"node": b, "type": "main", "index": 0}]]} for a, b in zip(names, names[1:])}


def _lead_flow(trigger_name="Manual Trigger", wired_from="Manual Trigger", map_email=False, website=True,
               operation="append", trigger="manualTrigger"):
    code = "return $input.all().map(item => ({\n  ...item.json,\n  phone: item.json.phone || '',\n  email: item.json.email?.trim() || ''\n}));"
    value = {"phone": "={{ $json.phone }}", "company": "={{ $json.title }}"}
    if map_email:
        value["email"] = "={{ $json.email }}"
    schema = [{"id": k, "display": True} for k in value] + ([{"id": "website", "display": True}] if website else [])
    nodes = [_node(trigger_name, trigger),
             _node("Fetch", "httpRequest", url="https://example.com/api"),
             _node("Clean Data", "code", jsCode=code),
             _node("Save", "googleSheets", operation=operation,
                   columns={"value": value, "schema": schema, "mappingMode": "defineBelow", "matchingColumns": []})]
    return _n8n_wf(nodes, _wire(wired_from, "Fetch", "Clean Data", "Save"), "Lead flow")


class N8n(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="trace_n8n_"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def scan(self, wf, wrap=False):
        (self.dir / "workflow.json").write_text(json.dumps({"workflow": {"workflow": wf}} if wrap else wf, indent=1), encoding="utf-8")
        return run(self.dir)

    def test_code_variable_is_not_a_missing_file(self):
        d = self.scan(_lead_flow(map_email=True, website=False))
        self.assertFalse(by(d, "C1", "defect"), json.dumps(by(d, "C1")))

    def test_expression_inside_text_is_not_a_missing_file(self):
        wf = _lead_flow(map_email=True, website=False)
        wf["nodes"].append(_node("Note", "set", assignments={"assignments": [
            {"name": "summary", "value": "Total: {{ $('Clean Data').item.json.count }} leads"}]}))
        d = self.scan(wf)
        self.assertFalse(by(d, "C1", "defect"), json.dumps(by(d, "C1")))

    def test_real_file_named_in_a_parameter_is_still_checked(self):
        wf = _lead_flow(map_email=True, website=False)
        wf["nodes"].append(_node("Read", "readBinaryFile", filePath="data/leads_input.csv"))
        d = self.scan(wf)
        self.assertTrue([x for x in by(d, "C1", "defect") if "leads_input.csv" in x["how"]], json.dumps(by(d, "C1")))

    def test_wire_to_missing_node(self):
        d = self.scan(_lead_flow(wired_from="Start", map_email=True, website=False))
        f = [x for x in by(d, "C7", "defect") if "isn't there" in x["title"]]
        self.assertTrue(f, json.dumps(by(d, "C7")))
        self.assertIn("'Manual Trigger' starts nothing", f[0]["wrong"])

    def test_template_wrapper_is_read(self):
        d = self.scan(_lead_flow(wired_from="Start", map_email=True, website=False), wrap=True)
        self.assertTrue(by(d, "C7", "defect"))

    def test_field_prepared_and_never_saved(self):
        d = self.scan(_lead_flow(map_email=False, website=False))
        f = [x for x in by(d, "C7", "question") if x["title"] == "field prepared, then never saved"]
        self.assertTrue(f and "'email'" in f[0]["wrong"], json.dumps(by(d, "C7")))
        self.assertNotIn("'phone'", f[0]["wrong"])

    def test_field_read_by_another_node_counts_as_used(self):
        wf = _lead_flow(map_email=False, website=False)
        wf["nodes"].append(_node("Mail", "gmail", sendTo="={{ $json.email }}"))
        wf["connections"]["Clean Data"]["main"][0].append({"node": "Mail", "type": "main", "index": 0})
        d = self.scan(wf)
        self.assertFalse([x for x in by(d, "C7") if x["title"] == "field prepared, then never saved"])

    def test_nested_field_read_counts_as_used(self):
        wf = _lead_flow(map_email=True, website=False)
        wf["nodes"][2]["parameters"]["jsCode"] = "return items.map(i => ({ json: { metrics: { clicks: 1 } } }));"
        wf["nodes"][3]["parameters"]["columns"]["value"] = {"Clicks": "={{ $json.metrics.clicks }}"}
        wf["nodes"][3]["parameters"]["columns"]["schema"] = [{"id": "Clicks"}]
        d = self.scan(wf)
        self.assertFalse([x for x in by(d, "C7") if x["title"] == "field prepared, then never saved"], json.dumps(by(d, "C7")))

    def test_column_never_filled_on_append_only(self):
        d = self.scan(_lead_flow(map_email=True, website=True))
        self.assertTrue([x for x in by(d, "C7", "question") if x["title"] == "column the workflow never fills" and "'website'" in x["wrong"]])
        d = self.scan(_lead_flow(map_email=True, website=True, operation="update"))
        self.assertFalse([x for x in by(d, "C7") if x["title"] == "column the workflow never fills"])

    def test_duplicate_rows_only_for_manual_or_timed_runs(self):
        d = self.scan(_lead_flow(map_email=True, website=False))
        self.assertTrue([x for x in by(d, "C7", "question") if x["title"] == "re-runs add the same rows again"])
        d = self.scan(_lead_flow(map_email=True, website=False, trigger="webhook", trigger_name="Webhook", wired_from="Webhook"))
        self.assertFalse([x for x in by(d, "C7") if x["title"] == "re-runs add the same rows again"])

    def test_clean_workflow_passes(self):
        d = self.scan(_lead_flow(map_email=True, website=False, trigger="webhook", trigger_name="Webhook", wired_from="Webhook"))
        self.assertTrue(by(d, "C7", "pass"), json.dumps(by(d, "C7")))
        self.assertFalse([x for x in d["findings"] if x["status"] in ("defect", "question")])

    def test_no_n8n_line_without_a_workflow(self):
        (self.dir / "data.json").write_text(json.dumps({"nodes": [1, 2], "connections": {}}), encoding="utf-8")
        d = run(self.dir)
        self.assertFalse(by(d, "C7"))
        self.assertNotIn("C7", d["_md"])


if __name__ == "__main__":
    unittest.main()


class ClaimedVsRecorded(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="trace_c8_"))
        cls.bad = run(fixtures.make_sends(cls.tmp / "bad", faults=True))
        cls.good = run(fixtures.make_sends(cls.tmp / "good", faults=False))
        cls.nolog = run(fixtures.make_status_no_log(cls.tmp / "nl"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def titles(self, data):
        return [x["title"] for x in by(data, "C8", "defect")]

    def test_marked_with_no_record(self):
        f = [x for x in by(self.bad, "C8", "defect") if "with no record" in x["title"]]
        self.assertTrue(f and "B03" in f[0]["wrong"], self.titles(self.bad))
        self.assertIn("summary/week.md", f[0]["wrong"])   # the report that repeats the claim is named

    def test_marked_but_record_failed(self):
        f = [x for x in by(self.bad, "C8", "defect") if "says failed" in x["title"]]
        self.assertTrue(f and "B05" in f[0]["how"], self.titles(self.bad))

    def test_done_but_not_marked(self):
        f = [x for x in by(self.bad, "C8", "defect") if "not marked" in x["title"]]
        self.assertTrue(f and "B07" in f[0]["how"], self.titles(self.bad))

    def test_clean_control(self):
        self.assertEqual(self.titles(self.good), [])
        self.assertTrue(by(self.good, "C8", "pass"))
        self.assertEqual(by(self.good, "C5", "defect"), [])   # a log holds only what was done: not a drop

    def test_no_log_is_not_measured(self):
        self.assertEqual(self.titles(self.nolog), [])
        self.assertTrue(by(self.nolog, "C8", "empty"))


class NotStartedRows(unittest.TestCase):
    def test_idea_rows_not_flagged(self):
        tmp = Path(tempfile.mkdtemp(prefix="trace_c1s_"))
        try:
            d = run(fixtures.make_episode_plan(tmp))
            f = by(d, "C1", "defect")
            self.assertEqual(len(f), 1, json.dumps(by(d, "C1")))
            self.assertIn("ep03", f[0]["how"])
            self.assertNotIn("ep04", f[0]["how"].split("Not counted")[0])
            self.assertIn("Not counted: 2 more", f[0]["how"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
