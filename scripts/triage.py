#!/usr/bin/env python3
"""Trace triage: the zero-token first pass of the free Trace skill.

Scans a folder-based pipeline (any folder of inputs, scripts and outputs) for
silent integration faults that only show when outputs meet:

  C1  files referenced by data or docs that aren't on disk
  C2  empty, half-written or unreadable outputs
  C3  silence problems in audio (silent file, leading silence, long gaps)
  C4  steps that never finished (crashed logs, start with no end, fallbacks)
  C5  rows dropped between two tables that share an id column
  C6  placeholders or unfilled template tokens left in outputs
  C7  n8n workflows: wiring to nodes that aren't there, fields prepared and never saved
  C8  claimed vs recorded: marked sent or published with no record, or recorded but not marked

Every check reports one of five statuses: pass, defect, empty (nothing to
measure), could_not_run (a tool or file was missing, so no verdict), question
(no written rule; a person decides). Nothing is ever "pass" because a check
didn't run.

Read only. It writes nothing inside the folder it scans: the report goes to
~/trace_reports/<folder>-<time>/ unless --out says otherwise. Standard
library only; ffmpeg/ffprobe are used for audio when they are on PATH.

Usage:
  python triage.py <folder> [--focus <file>] [--changed] [--since-hours N]
                            [--out <dir>] [--json] [--no-audio]
"""
from __future__ import annotations

import argparse
import array
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from dataclasses import dataclass, field, asdict
from pathlib import Path

VERSION = "0.1.6"
PASS, DEFECT, EMPTY, CNR, QUESTION = "pass", "defect", "empty", "could_not_run", "question"
LABEL = {PASS: "PASS", DEFECT: "DEFECT", EMPTY: "NOT MEASURED", CNR: "COULD NOT RUN", QUESTION: "QUESTION"}

# Defaults. A user
# overrides them with --rules <json> and each one that fires is listed under
# "What I assumed" so the user can say yes or no.
DEFAULTS = {
    "lead_silence_s": 1.0,      # leading silence longer than this is a fault
    "gap_s": 3.0,               # internal silence this long or longer is a fault
    "silence_db": -45.0,        # what counts as silence
    "trail_silence_s": 3.0,     # trailing silence this long is a question
    "drop_max_share": 0.30,     # dropped ids above this share look like a filter by design
    "overlap_min": 0.60,        # two tables count as one stream above this id overlap
    "audio_max_files": 40,      # newest audio files measured; the rest are listed as not measured
    "fallback_wav_max_s": 900,  # pure-Python silence scan limit when ffmpeg is missing
}

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
             ".idea", ".vscode", ".mypy_cache", ".pytest_cache", ".tox", "site-packages",
             "_to_delete", ".trash", "versions", ".trace_check", "trace_reports", ".claude",
             "history", "backup", "backups", "old", "_old", "deprecated", "obsolete"}
AUDIO = {".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac", ".opus", ".aif", ".aiff"}
VIDEO = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
IMAGE = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".tif", ".tiff", ".bmp"}
DATA = {".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml", ".xml", ".srt", ".vtt", ".edl",
        ".m3u", ".m3u8", ".ffconcat", ".toml"}
DOCS = {".md", ".txt", ".html", ".htm", ".rst"}
CODE = {".py", ".js", ".ts", ".mjs", ".cjs", ".sh", ".bat", ".ps1", ".cmd", ".r", ".rb", ".go"}
OFFICE = {".pdf", ".docx", ".xlsx", ".pptx"}
REF_EXT = AUDIO | VIDEO | IMAGE | DATA | DOCS | OFFICE
TEMP_SUFFIX = {".tmp", ".part", ".partial", ".crdownload", ".download", ".temp"}
EMPTY_OK = {"__init__.py", ".gitkeep", ".keep", "current", ".nojekyll", "py.typed", ".gitignore"}
OUTPUT_DIR_NAMES = {"output", "outputs", "out", "build", "dist", "render", "renders", "export",
                    "exports", "final", "deliver", "deliverables", "publish", "published", "results", "draft", "drafts"}
KEY_NAMES = {"id", "#", "no", "line", "line_id", "lineid", "line #", "key", "slug", "row_id",
             "cue", "cue_id", "shot", "shot_id", "scene", "scene_id", "item_id", "uid", "uuid",
             "sku", "record_id", "email", "segment", "segment_id", "slot", "slot_id", "clip_id", "chunk_id"}
TEXT_MAX = 3_000_000     # bytes read from one text file
LOG_MAX = 50_000_000     # logs up to this size are read whole; past it, only the tail
LOG_TAIL = 8_000_000
TABLE_MAX = 5_000_000
MAX_FILES = 30_000


# ---------------------------------------------------------------- results

@dataclass
class Finding:
    check: str
    status: str
    title: str
    wrong: str = ""          # 1. what's wrong (consequence, plain words)
    how: str = ""            # 2. how I know: rule vs reality
    connects: str = ""       # 3. how this connects (local pipeline map)
    verify: str = ""         # 4. check it yourself (file, line, time, cell)
    severity: int = 0        # higher = investigate first
    files: list = field(default_factory=list)   # files the investigator should open
    investigate: str = ""    # what the bounded investigation should settle
    assumption: str = ""     # the rule this finding rests on, phrased for "What I assumed"

    def card(self, i: int, n: int) -> str:
        head = f"FINDING {i} of {n} · {LABEL[self.status]} · {self.check} {self.title}"
        if self.status in (PASS,):
            return head
        lines = [head,
                 f"1. What's wrong: {self.wrong}",
                 f"2. How I know (rule vs reality): {self.how}",
                 f"3. How this connects: {self.connects}",
                 f"4. Check it yourself: {self.verify}"]
        return "\n".join(lines)


def rank(f: Finding) -> int:
    base = {DEFECT: 300, CNR: 150, QUESTION: 100, EMPTY: 10, PASS: 0}[f.status]
    return base + f.severity


# ---------------------------------------------------------------- inventory

class Folder:
    def __init__(self, root: Path, opts):
        self.root = root.resolve()
        self.opts = opts
        self.files: list[Path] = []
        self.stats: dict[Path, tuple[int, float]] = {}
        self.paths: set[str] = set()            # normalised paths of every file, for in-memory lookups
        self.dirs: set[str] = set()
        self.by_name: dict[str, list[Path]] = {}
        self.truncated = False
        self.scope: set[Path] | None = None   # None = whole folder
        self._text: dict[Path, str | None] = {}
        self.skipped_dirs = 0                  # folders not walked (SKIP_DIRS and hidden ones)
        self.refs: dict[Path, list[tuple[int, str]]] = {}      # file -> [(line, ref)]
        self.referrers: dict[str, list[tuple[Path, int]]] = {}  # basename -> [(file, line)]
        self.n8n: dict[Path, list[dict]] = {}                   # n8n workflow file -> its workflows
        self._walk()

    def _walk(self):
        for dp, dns, fns in os.walk(self.root):
            keep = [d for d in dns if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            self.skipped_dirs += len(dns) - len(keep)
            dns[:] = keep
            self.dirs.add(self.key(Path(dp)))
            for fn in fns:
                p = Path(dp) / fn
                try:
                    st = p.stat()
                except OSError:
                    continue
                self.files.append(p)
                self.stats[p] = (st.st_size, st.st_mtime)
                self.paths.add(self.key(p))
                self.by_name.setdefault(fn.lower(), []).append(p)
                if len(self.files) >= MAX_FILES:
                    self.truncated = True
                    return

    @staticmethod
    def key(p) -> str:
        return os.path.normcase(os.path.normpath(str(p)))

    def exists(self, p: Path) -> bool:
        k = self.key(p)
        if k in self.paths or k in self.dirs:
            return True
        try:
            rel = Path(k).relative_to(self.key(self.root))
        except ValueError:
            return Path(p).exists()          # outside the folder: ask the disk
        if self.truncated or any(part.lower() in SKIP_DIRS or part.startswith(".") for part in rel.parts[:-1]):
            return Path(p).exists()          # in a folder triage doesn't walk, or past the file limit: ask the disk
        return False                         # inside the walked folder and not in the inventory

    def size(self, p: Path) -> int:
        return self.stats.get(p, (0, 0))[0]

    def mtime(self, p: Path) -> float:
        return self.stats.get(p, (0, 0.0))[1]

    def rel(self, p: Path) -> str:
        try:
            return str(Path(p).resolve().relative_to(self.root)).replace("\\", "/")
        except ValueError:
            return str(p)

    def in_scope(self, p: Path) -> bool:
        return self.scope is None or p.resolve() in self.scope

    def text(self, p: Path) -> str | None:
        if p not in self._text:
            try:
                if not p.is_file():
                    raise OSError("not a regular file")
                with open(p, "rb") as fh:
                    raw = fh.read(TEXT_MAX)
                self._text[p] = decode_text(raw)
            except OSError:
                self._text[p] = None
        return self._text[p]

    def log_lines(self, p: Path) -> tuple[list[str], int] | None:
        """All lines of a log, or for a log over LOG_MAX its last LOG_TAIL bytes, with the
        number of lines before them (so line numbers stay true). None if it isn't text."""
        try:
            if not p.is_file():
                return None
            size = p.stat().st_size
            with open(p, "rb") as fh:
                head = fh.read(4096)
                enc = text_encoding(head)
                if enc is None:
                    return None
                if size <= LOG_MAX:
                    fh.seek(0)
                    return decode_text(fh.read(), enc).splitlines(), 0
                start = size - LOG_TAIL
                if enc.startswith(("utf-16", "utf-32")):
                    start -= start % (4 if enc.startswith("utf-32") else 2)
                fh.seek(0)
                nl = "\n".encode(enc.replace("-sig", ""))
                before, left = 0, start
                while left > 0:
                    chunk = fh.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    before += chunk.count(nl)
                    left -= len(chunk)
                fh.seek(start)
                lines = decode_text(fh.read(), enc).splitlines()
                return lines[1:], before + 1          # the first line is cut partway
        except (OSError, LookupError):
            return None

    def ext(self, p: Path) -> str:
        return p.suffix.lower()

    def in_output_dir(self, p: Path) -> bool:
        parts = [x.lower() for x in Path(self.rel(p)).parts[:-1]]
        return any(x in OUTPUT_DIR_NAMES or x.endswith("_output") or x.endswith("_out") for x in parts)


BOMS = [(b"\xff\xfe\x00\x00", "utf-32-le"), (b"\x00\x00\xfe\xff", "utf-32-be"), (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"), (b"\xef\xbb\xbf", "utf-8-sig")]


def text_encoding(head: bytes) -> str | None:
    """The encoding of a text file from its first bytes: UTF-16 or UTF-32 when a byte-order mark
    or the pattern of zero bytes says so (Windows PowerShell's `>` and Excel's "Unicode text"
    write UTF-16), otherwise UTF-8. None for binary."""
    for bom, enc in BOMS:
        if head.startswith(bom):
            return enc
    sample = head[:4096]
    if b"\x00" not in sample:
        return "utf-8-sig"
    if len(sample) >= 8:
        odd, even = sample[1::2], sample[0::2]
        if odd.count(0) > 0.4 * len(odd) and even.count(0) < 0.05 * len(even):
            return "utf-16-le"
        if even.count(0) > 0.4 * len(even) and odd.count(0) < 0.05 * len(odd):
            return "utf-16-be"
    return None


def decode_text(raw: bytes, enc: str | None = None) -> str | None:
    enc = enc or text_encoding(raw[:4096])
    if enc is None:
        return None
    if enc.startswith(("utf-16", "utf-32")):
        raw = raw[:len(raw) - len(raw) % (4 if enc.startswith("utf-32") else 2)]
    return raw.decode(enc, errors="replace").lstrip("\ufeff")


# ---------------------------------------------------------------- references

QUOTED = re.compile(r"""["'`]([^"'`\n]{1,300})["'`]""")
MDLINK = re.compile(r"\]\(([^)\s]{1,300})\)")
BARE = re.compile(r"(?<![\w/\\.:-])((?:[A-Za-z]:[\\/])?[\w\-.\\/]*[\w\-]\.(?:%s))(?![\w])" %
                  "|".join(sorted((e[1:] for e in REF_EXT), key=len, reverse=True)), re.I)
BAD_REF = re.compile(r"[{}*?$%<>|]|://|^mailto:|^#|^data:")


def extract_refs(text: str) -> list[tuple[int, str]]:
    out = []
    in_fence = False
    for i, line in enumerate(text.splitlines(), 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        cands = set()
        for m in QUOTED.finditer(line):
            cands.add(m.group(1).strip())
        for m in MDLINK.finditer(line):
            cands.add(m.group(1).split("#")[0].strip())
        for m in BARE.finditer(line):
            cands.add(m.group(1).strip())
        for c in cands:
            if not c or BAD_REF.search(c):
                continue
            if " " in c and "/" not in c and "\\" not in c:
                continue                     # a phrase that ends in a file name, not a path
            if Path(c.replace("\\", "/")).suffix.lower() not in REF_EXT:
                continue
            if len(Path(c.replace("\\", "/")).name) < 5:    # ".md", "a.b" and similar
                continue
            out.append((i, c))
    return out


# ---------------------------------------------------------------- n8n workflows

N8N_CODE_KEYS = {"jscode", "pythoncode", "functioncode", "code", "functionitemcode"}
N8N_PASS_THROUGH = ("code", "function", "functionitem", "set", "if", "filter", "switch", "merge", "noop",
                    "splitinbatches", "itemlists", "sort", "limit", "removeduplicates", "renamekeys", "datetime")
N8N_SKIP = ("stickynote",)
JSON_FIELD = re.compile(r"""(?:\$json|\.json)(?:\.([A-Za-z_]\w*)|\[\s*['"]([^'"]+)['"]\s*\])""")
N8N_EXPR = re.compile(r"\{\{.*?\}\}", re.S)
N8N_NOT_FIELDS = {"json", "binary", "pairedItem", "case", "default", "error", "item", "items"}


def _is_n8n_node(n) -> bool:
    t = n.get("type") if isinstance(n, dict) else None
    return isinstance(t, str) and ("n8n-nodes-" in t or t.startswith("@n8n/"))


def _n8n_short(n: dict) -> str:
    return n.get("type", "").rsplit(".", 1)[-1].lower()


def n8n_workflows_in(text: str) -> list[dict]:
    """n8n workflows in a JSON file: a workflow export, a list of them, or a template wrapper around one."""
    if '"nodes"' not in text or '"connections"' not in text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    out = []

    def walk(x, depth):
        if depth > 4:
            return
        if isinstance(x, list):
            for y in x[:200]:
                walk(y, depth + 1)
        elif isinstance(x, dict):
            nodes = x.get("nodes")
            if isinstance(nodes, list) and isinstance(x.get("connections"), dict) and nodes and all(_is_n8n_node(n) for n in nodes):
                out.append(x)
                return
            for v in x.values():
                if isinstance(v, (dict, list)):
                    walk(v, depth + 1)
    walk(data, 0)
    return out


def _line_of(text: str, needle: str, start: int = 1) -> int:
    for i, line in enumerate(text.splitlines(), 1):
        if i >= start and needle in line:
            return i
    return 1


def n8n_refs(text: str, wfs: list[dict]) -> list[tuple[int, str]]:
    """File names in node parameters, leaving out code fields and n8n expressions."""
    strings: list[str] = []

    def walk(x, key=""):
        if isinstance(x, dict):
            for k, v in x.items():
                if str(k).lower() in N8N_CODE_KEYS:
                    continue
                walk(v, str(k))
        elif isinstance(x, list):
            for v in x:
                walk(v, key)
        elif isinstance(x, str) and not x.lstrip().startswith("="):
            strings.append(N8N_EXPR.sub(" ", x))    # {{ ... }} is an expression, not a file name
    for wf in wfs:
        for n in wf["nodes"]:
            if _n8n_short(n) not in N8N_SKIP:
                walk(n.get("parameters", {}))
    out, seen = [], set()
    for st in strings:
        for _, r in extract_refs(st):
            if r not in seen:
                seen.add(r)
                out.append((_line_of(text, r), r))
    return out


def _n8n_mapping(n: dict) -> dict | None:
    cols = (n.get("parameters") or {}).get("columns")
    if isinstance(cols, dict) and isinstance(cols.get("value"), dict):
        return cols
    return None


JSON_PATH = re.compile(r"(?:\$json|\.json)((?:\.[A-Za-z_]\w*)+)")


def _json_fields(x) -> set[str]:
    """Every field name an expression reads, nested ones included ($json.metrics.clicks reads metrics and clicks)."""
    t = json.dumps(x)
    out = set()
    for m in JSON_FIELD.finditer(t):
        out.add(m.group(1) or m.group(2))
    for m in JSON_PATH.finditer(t):
        out |= set(m.group(1).strip(".").split("."))
    return out


def _made_fields(n: dict) -> set[str]:
    """Fields a Code or Set node writes by name."""
    p = n.get("parameters") or {}
    kind = _n8n_short(n)
    out = set()
    if kind == "set":
        for a in ((p.get("assignments") or {}).get("assignments") or []):
            if isinstance(a, dict) and a.get("name"):
                out.add(str(a["name"]))
        for group in (p.get("values") or {}).values() if isinstance(p.get("values"), dict) else []:
            for a in group if isinstance(group, list) else []:
                if isinstance(a, dict) and a.get("name"):
                    out.add(str(a["name"]))
    elif kind in ("code", "function", "functionitem"):
        code = next((str(v) for k, v in p.items() if k.lower() in N8N_CODE_KEYS and isinstance(v, str)), "")
        for m in re.finditer(r"^\s*([A-Za-z_]\w*)\s*:(?!:)", code, re.M):
            out.add(m.group(1))
        for m in re.finditer(r"\.json\.([A-Za-z_]\w*)\s*=(?!=)", code):
            out.add(m.group(1))
        for m in re.finditer(r"""\.json\[\s*['"]([^'"]+)['"]\s*\]\s*=(?!=)""", code):
            out.add(m.group(1))
    return out - N8N_NOT_FIELDS


def c7_n8n(f: Folder) -> list[Finding]:
    """n8n workflows: wiring that names nodes that aren't there, and fields that are prepared and never saved."""
    out: list[Finding] = []
    n_nodes = 0
    for src, wfs in f.n8n.items():
        if not f.in_scope(src):
            continue
        text = f.text(src) or ""
        rel = f.rel(src)
        for wf in wfs:
            wname = wf.get("name") or rel
            nodes = [n for n in wf["nodes"] if _n8n_short(n) not in N8N_SKIP]
            n_nodes += len(nodes)
            by_name = {n.get("name"): n for n in nodes}
            conns = wf.get("connections") or {}
            edges = []                                   # (from, to)
            ghosts = []                                  # names wired that aren't nodes
            for a, outs in conns.items():
                if a not in by_name:
                    ghosts.append(a)
                for branch in (outs or {}).values():
                    for lane in branch or []:
                        for c in lane or []:
                            b = c.get("node") if isinstance(c, dict) else None
                            if b is None:
                                continue
                            if b not in by_name:
                                ghosts.append(b)
                            edges.append((a, b))
            if ghosts:
                live = [n for n in nodes if not n.get("disabled")]
                has_out = {a for a, b in edges if a in by_name and b in by_name}
                has_in = {b for a, b in edges if a in by_name and b in by_name}
                cut = [n["name"] for n in live if "trigger" in _n8n_short(n) and n["name"] not in has_out]
                orphan = [n["name"] for n in live if "trigger" not in _n8n_short(n) and n["name"] not in has_in
                          and _n8n_short(n) != "start"]
                g = sorted(set(ghosts))
                out.append(Finding("C7", DEFECT, "workflow wired to a node that isn't there",
                    wrong=(f"In {wname}, the connections name {', '.join(repr(x) for x in g[:3])}, but no node has that name"
                           + (f", so {', '.join(repr(x) for x in cut[:2])} starts nothing" if cut else "")
                           + (f" and {', '.join(repr(x) for x in orphan[:2])} never receives anything" if orphan else "")
                           + ". Usually a node was renamed or replaced after the wires were drawn."),
                    how=(f"Rule: every connection in an n8n workflow names a node in the same workflow. "
                         f"Reality: {len(g)} name{'s' if len(g) != 1 else ''} in connections match{'' if len(g) != 1 else 'es'} no node; "
                         f"the nodes are {', '.join(repr(x) for x in list(by_name)[:6])}."),
                    connects=f"{rel} → connections → {g[0]!r}.",
                    verify=f"Open {rel} at line {_line_of(text, json.dumps(g[0]) + ':')} (or import it into n8n and look for nodes with no wire).",
                    severity=75, files=[rel],
                    investigate="Import the workflow and check whether the trigger reaches the next step; find which node was renamed.",
                    assumption=f"The workflow {wname} is meant to run from its trigger to its last step in one go."))
            # fields prepared upstream of a node that saves rows, and never saved
            back: dict[str, list[str]] = {}
            for a, b in edges:
                back.setdefault(b, []).append(a)
            for sink in nodes:
                cols = _n8n_mapping(sink)
                if not cols:
                    continue
                sname = sink.get("name")
                used = _json_fields(cols.get("value"))
                prepared: dict[str, str] = {}
                stack, seen = list(back.get(sname, [])), set()
                while stack:
                    nm = stack.pop()
                    if nm in seen or nm not in by_name:
                        continue
                    seen.add(nm)
                    up = by_name[nm]
                    if _n8n_short(up) not in N8N_PASS_THROUGH:
                        continue                         # an API or HTTP node replaces the items: stop here
                    for fld in _made_fields(up):
                        prepared.setdefault(fld, nm)
                    stack += back.get(nm, [])
                if cols.get("mappingMode") not in (None, "defineBelow"):
                    prepared = {}                        # auto-map writes every incoming field
                read_elsewhere = set()                   # a field another node reads (an email, an IF, a branch) is in use
                for nm2, n2 in by_name.items():
                    if nm2 != sname and nm2 not in prepared.values():
                        read_elsewhere |= _json_fields(n2.get("parameters"))
                dropped = sorted(k for k in prepared if k not in used and k not in read_elsewhere)
                if dropped:
                    makers = sorted({prepared[k] for k in dropped})
                    out.append(Finding("C7", QUESTION, "field prepared, then never saved",
                        wrong=(f"{', '.join(repr(k) for k in dropped[:4])} {'is' if len(dropped) == 1 else 'are'} set or cleaned in "
                               f"{', '.join(repr(m) for m in makers[:2])}, but {sname!r} doesn't write "
                               f"{'it' if len(dropped) == 1 else 'them'} anywhere. If you expect "
                               f"{'it' if len(dropped) == 1 else 'them'} in the saved rows, every run loses {'it' if len(dropped) == 1 else 'them'} without an error."),
                        how=(f"No written rule says {'it' if len(dropped) == 1 else 'they'} must be saved. Reality: {sname!r} maps "
                             f"{', '.join(sorted(cols['value'])[:6]) or 'no fields'}; the dropped field{'s' if len(dropped) != 1 else ''} appear{'s' if len(dropped) == 1 else ''} only upstream."),
                        connects=f"{' → '.join(makers[:1])} → {sname} (in {rel}).",
                        verify=f"Open {rel} at line {_line_of(text, json.dumps(sname))} and compare its column mapping with {makers[0]!r}.",
                        severity=45, files=[rel],
                        investigate="Ask whether these fields should reach the saved rows, or were prepared for a step that was removed.",
                        assumption=f"Fields that {makers[0]} prepares are meant to be saved by {sname}."))
                op = str((sink.get("parameters") or {}).get("operation") or "").lower()
                if cols.get("mappingMode") == "defineBelow" and op in ("append", "create", "appendorupdate", "insert", "upsert"):
                    schema = [c for c in (cols.get("schema") or []) if isinstance(c, dict) and not c.get("removed")]
                    blank = [c.get("id") for c in schema if c.get("id") and c.get("id") not in cols["value"]]
                    if blank:
                        out.append(Finding("C7", QUESTION, "column the workflow never fills",
                            wrong=(f"{sname!r} knows the column{'s' if len(blank) != 1 else ''} {', '.join(repr(b) for b in blank[:4])} "
                                   f"but maps nothing to {'it' if len(blank) == 1 else 'them'}, so every row it writes leaves "
                                   f"{'it' if len(blank) == 1 else 'them'} blank."),
                            how=(f"No written rule says {'it' if len(blank) == 1 else 'they'} must be filled. Reality: the column list has "
                                 f"{len(schema)} columns; the mapping fills {len(cols['value'])}."),
                            connects=f"{sname} → its target table (in {rel}).",
                            verify=f"Open {rel} at line {_line_of(text, json.dumps(blank[0]))}.",
                            severity=40, files=[rel],
                            investigate="Ask whether the blank columns are meant to be filled later or by hand.",
                            assumption=f"Every column {sname} knows about should get a value."))
                p = sink.get("parameters") or {}
                starts = {_n8n_short(n) for n in nodes if "trigger" in _n8n_short(n) or _n8n_short(n) in ("start", "cron", "interval")}
                rerun = bool(starts) and starts <= {"manualtrigger", "scheduletrigger", "start", "cron", "interval"}
                if rerun and p.get("operation") == "append" and not cols.get("matchingColumns"):
                    out.append(Finding("C7", QUESTION, "re-runs add the same rows again",
                        wrong=(f"{sname!r} appends with no column to match on, and the workflow is started by hand or on a timer, "
                               "so running it twice on the same source writes every row twice, with no error."),
                        how="No written rule says a run happens only once per input. Reality: operation is append and matchingColumns is empty.",
                        connects=f"{sname} → its target table (in {rel}).",
                        verify=f"Open {rel} at line {_line_of(text, chr(34) + 'append' + chr(34))}.",
                        severity=20, files=[rel],
                        investigate="Ask how often it runs on the same input, and whether duplicates are cleaned elsewhere.",
                        assumption=f"Each input should appear once in what {sname} writes."))
    if not f.n8n:
        return []
    if not out:
        return [Finding("C7", PASS, f"n8n wiring and hand-offs ({n_nodes} nodes checked)")]
    return out


# ---------------------------------------------------------------- C8 claimed vs recorded

DONE_WORDS = {"sent", "published", "posted", "delivered", "emailed", "uploaded", "shipped", "notified",
              "live", "texted", "messaged", "submitted", "paid", "invoiced", "mailed"}
FAIL_WORDS = {"bounced", "bounce", "failed", "failure", "rejected", "spam", "undelivered", "undeliverable",
              "blocked", "dropped", "error", "deferred", "insufficient_funds", "no_credit", "complaint"}
STATUS_COLS = {"status", "state", "stage", "result", "outcome", "event", "delivery", "delivery_status"}
RECORD_NAME = re.compile(r"(^|[^a-z])(log|logs|sent|sends|publish\w*|post(ed|s)?|deliver\w*|history|receipts?|"
                         r"bounces?|events?|webhooks?|outbox_log|ledger|audit)([^a-z]|$)", re.I)
RECORD_COL = re.compile(r"^(sent|posted|published|delivered|uploaded)(_?(at|on|time|date))?$|timestamp|message_?id|"
                        r"post_?url|^url$|receipt", re.I)


def _id_col(headers: list[str]) -> int | None:
    norm = [h.strip().lower() for h in headers]
    for i, h in enumerate(norm):
        if h in KEY_NAMES or h.endswith("_id") or h.endswith(" id"):
            return i
    return None


def _status_col(headers: list[str]) -> int | None:
    for i, h in enumerate(headers):
        h = h.strip().lower()
        if h in STATUS_COLS or h.endswith("_status"):
            return i
    return None


def _all_tables(f: Folder) -> list[tuple[Path, str, list[str], list[tuple[int, list[str]]]]]:
    """Every small table, header + (line, row). Unlike load_tables, one row is enough: a log can be short."""
    out = []
    for p in f.files:
        e = f.ext(p)
        if e not in (".csv", ".tsv", ".jsonl", ".json", ".md"):
            continue
        try:
            if f.size(p) > TABLE_MAX or f.size(p) == 0:
                continue
        except OSError:
            continue
        t = f.text(p)
        if not t:
            continue
        try:
            if e in (".csv", ".tsv"):
                rows = list(csv.reader(io.StringIO(t), delimiter="\t" if e == ".tsv" else _sniff(t)))
                if len(rows) >= 2:
                    out.append((p, f.rel(p), rows[0], [(i + 2, r) for i, r in enumerate(rows[1:]) if any(c.strip() for c in r)]))
            elif e == ".md":
                for n, (head, rows) in enumerate(md_tables(t)):
                    if rows:
                        out.append((p, f"{f.rel(p)} (table {n + 1})", head, rows))
            else:
                objs = []
                if e == ".jsonl":
                    for i, line in enumerate(t.splitlines(), 1):
                        try:
                            o = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(o, dict):
                            objs.append((i, o))
                else:
                    o = json.loads(t)
                    if isinstance(o, list):
                        objs = [(0, x) for x in o if isinstance(x, dict)]
                if objs:
                    keys = list(dict.fromkeys(k for _, x in objs for k in x.keys()))
                    out.append((p, f.rel(p), keys, [(i, [str(x.get(k, "")) for k in keys]) for i, x in objs]))
        except (csv.Error, json.JSONDecodeError, UnicodeError, IndexError, RecursionError):
            continue
        if len(out) > 600:
            break
    return out


def _word(v: str) -> str:
    return re.sub(r"[^a-z_]", "", v.strip().lower().replace(" ", "_"))


def _c8_tables(f: Folder):
    """Status tables (rows marked sent, published...) and record tables (logs of that step). Cached on the folder."""
    if getattr(f, "_c8", None) is not None:
        return f._c8
    status_t, record_t = [], []
    for p, label, head, rows in _all_tables(f):
        k = _id_col(head)
        if k is None:
            continue
        s = _status_col(head)
        ids = {r[k].strip() for _, r in rows if k < len(r) and r[k].strip()}
        if not ids:
            continue
        name_rec = bool(RECORD_NAME.search(p.stem) or RECORD_NAME.search(p.parent.name))
        col_rec = any(RECORD_COL.search(h.strip()) for h in head)
        if s is not None and len(rows) >= 2 and not name_rec:
            done = {r[k].strip(): (ln, _word(r[s])) for ln, r in rows
                    if k < len(r) and s < len(r) and _word(r[s]) in DONE_WORDS}
            stat = {r[k].strip(): (ln, _word(r[s])) for ln, r in rows if k < len(r) and s < len(r)}
            if done and len({w for _, w in stat.values()}) >= 2:      # a workflow status with more than one stage
                status_t.append((p, label, head[k].strip(), done, stat))
                continue
        if name_rec or col_rec:
            last: dict[str, str] = {}
            for _, r in rows:
                if k < len(r) and r[k].strip():
                    last[r[k].strip()] = _word(r[s]) if s is not None and s < len(r) else ""
            record_t.append((p, label, last))
    f._c8 = (status_t, record_t)
    return f._c8


def _c8_pair_paths(f: Folder) -> set:
    """(status file, record file) pairs that C8 owns; C5 leaves them alone, since a log holds only what was done."""
    status_t, record_t = _c8_tables(f)
    out = set()
    for sp, _, _, done, _ in status_t:
        for rp, _, last in record_t:
            if rp != sp and any(i in last for i in done):
                out.add((sp, rp))
    return out


def c8_claimed_vs_recorded(f: Folder) -> list[Finding]:
    """A status says an item was sent, published or delivered; the folder's own record of that step disagrees.

    Three ways (silent-failure map CAND-06 'sent but not marked' and CAND-10 'delivered on paper, never received'):
      claimed, no record   a row is marked done, but the log that records the step has no line for its id
      recorded, not marked the log has the id, but its row isn't marked done, so the next pass may do it again
      recorded as failed   the log says it bounced, failed or was rejected, but the row says done
    A record file is only used when it shares at least one id with the done rows, so it records the same step.
    """
    status_t, record_t = _c8_tables(f)
    if not status_t:
        return [Finding("C8", EMPTY, "claimed vs recorded",
                        wrong="Not measured: no table here marks items as sent, published or delivered.")]
    if not record_t:
        return [Finding("C8", EMPTY, "claimed vs recorded",
                        wrong="Not measured: items are marked sent or published, but no log of that step is in the folder "
                            "(a send log, a posting log, delivery or bounce reports).")]
    out, pairs = [], 0
    texts = [p for p in f.files if f.ext(p) in (".md", ".txt") and f.in_scope(p)]
    for sp, slabel, key, done, stat in status_t:
        best = None
        for rp, rlabel, last in record_t:
            if rp == sp:
                continue
            ok = [i for i in done if i in last and last[i] not in FAIL_WORDS]
            if ok and (best is None or len(ok) > best[3]):
                best = (rp, rlabel, last, len(ok))
        if best is None:
            continue
        rp, rlabel, last, _ = best
        if not (f.in_scope(sp) or f.in_scope(rp)):
            continue
        pairs += 1
        rname = rlabel.split(" (")[0]
        sname = slabel.split(" (")[0]
        word = max({w for _, w in done.values()}, key=lambda w: sum(1 for _, x in done.values() if x == w))
        missing = [i for i in done if i not in last]
        failed = [i for i in done if i in last and last[i] in FAIL_WORDS]
        unmarked = [i for i in last if i in stat and stat[i][1] not in DONE_WORDS and last[i] not in FAIL_WORDS]
        if missing:
            ex = ", ".join(missing[:6]) + (f" and {len(missing) - 6} more" if len(missing) > 6 else "")
            said = []
            for tp in texts:
                if tp in (sp, rp):
                    continue
                t = f.text(tp) or ""
                for ln, line in enumerate(t.splitlines(), 1):
                    low = line.lower()
                    if any(w in low for w in DONE_WORDS) and any(re.search(rf"(?<![\w-]){re.escape(i)}(?![\w-])", line) for i in missing):
                        said.append(f"{f.rel(tp)} line {ln}")
                        break
            also = f" {'; '.join(said[:3])} also report{'s' if len(said) == 1 else ''} {'it' if len(missing) == 1 else 'them'} as done." if said else ""
            out.append(Finding("C8", DEFECT,
                f"{len(missing)} item{'s' if len(missing) != 1 else ''} marked {word} with no record of it",
                wrong=f"{sname} says {ex} {'was' if len(missing) == 1 else 'were'} {word}, but {rname}, the log of that step, has no line for "
                      f"{'it' if len(missing) == 1 else 'them'}. Everything downstream, reports included, counts {'it' if len(missing) == 1 else 'them'} as done.{also}",
                how=f"Rule: an item marked '{word}' has a line in the log that records it ({rname} holds {len(done) - len(missing)} of the "
                    f"{len(done)} marked {word}). Reality: no line for {ex}.",
                connects=f"{sname} (status column) ↔ {rname} (shares the '{key}' column).",
                verify=f"Open {sname} at line {done[missing[0]][0]} ({key} {missing[0]}, '{word}'), then search {rname} for {missing[0]}.",
                severity=75 + min(len(missing), 15), files=[sname, rname] + [s.split(' line ')[0] for s in said[:2]],
                investigate=f"Find what sets '{word}' and what writes {rname}: did the step skip, fail after the status changed, or log elsewhere?",
                assumption=f"Every item marked '{word}' in {sname} should have a line in {rname}."))
        if failed:
            ex = ", ".join(f"{i} ({last[i]})" for i in failed[:6]) + (f" and {len(failed) - 6} more" if len(failed) > 6 else "")
            out.append(Finding("C8", DEFECT,
                f"{len(failed)} item{'s' if len(failed) != 1 else ''} marked {word} that the record says failed",
                wrong=f"{sname} marks {len(failed)} item{'s' if len(failed) != 1 else ''} {word}, but {rname} records a failure for "
                      f"{'it' if len(failed) == 1 else 'them'}: the step reported OK and nobody received {'it' if len(failed) == 1 else 'them'}.",
                how=f"Rule: '{word}' means it arrived. Reality: {rname} says {ex}.",
                connects=f"{sname} ↔ {rname} (shares the '{key}' column).",
                verify=f"Search {rname} for {failed[0]}.", severity=80, files=[sname, rname],
                investigate="Find whether anything reads the failure back into the status, and how many other items share the cause.",
                assumption=f"An item {rname} records as failed shouldn't be marked '{word}'."))
        if unmarked:
            ex = ", ".join(f"{i} ({stat[i][1] or 'blank'})" for i in unmarked[:6]) + (f" and {len(unmarked) - 6} more" if len(unmarked) > 6 else "")
            out.append(Finding("C8", DEFECT,
                f"{len(unmarked)} item{'s' if len(unmarked) != 1 else ''} done but not marked",
                wrong=f"{rname} records {len(unmarked)} item{'s' if len(unmarked) != 1 else ''} as done, but {sname} doesn't mark "
                      f"{'it' if len(unmarked) == 1 else 'them'} {word}. The next pass may do {'it' if len(unmarked) == 1 else 'them'} again (a second send or post).",
                how=f"Rule: once {rname} has a line for an item, its row says '{word}'. Reality: {ex}.",
                connects=f"{rname} → {sname} (the status update after the step).",
                verify=f"Search {rname} for {unmarked[0]}, then open {sname} at line {stat[unmarked[0]][0]}.",
                severity=70, files=[rname, sname],
                investigate="Find the write that should update the status after the step, and whether it failed or was skipped.",
                assumption=f"An item {rname} has done should be marked '{word}' in {sname}."))
    if out:
        return out
    if pairs:
        return [Finding("C8", PASS, f"claimed vs recorded ({pairs} status table{'s' if pairs != 1 else ''} checked against {'its' if pairs == 1 else 'their'} log)")]
    return [Finding("C8", EMPTY, "claimed vs recorded",
                    wrong="Not measured: no log here shares ids with the items marked sent, published or delivered.")]


def index_refs(f: Folder):
    for p in f.files:
        e = f.ext(p)
        if (e not in DATA and e not in DOCS) or e in (".jsonl", ".srt", ".vtt") or LOG_NAMES.search(p.name.lower()):
            continue                         # logs record history; they aren't a contract for what exists now
        if f.size(p) > TEXT_MAX:
            continue
        t = f.text(p)
        if not t:
            continue
        wfs = n8n_workflows_in(t) if e == ".json" else []
        if wfs:
            f.n8n[p] = wfs
            refs = n8n_refs(t, wfs)          # code inside nodes isn't a list of files: "item.json" is a variable
        else:
            refs = extract_refs(t)
        if refs:
            f.refs[p] = refs
            for line, r in refs:
                f.referrers.setdefault(Path(r.replace("\\", "/")).name.lower(), []).append((p, line))


def resolve(f: Folder, src: Path, ref: str) -> tuple[str, Path | None]:
    """'ok', 'elsewhere' (only found by name), 'foreign' (absolute path on another
    machine or OS, can't verify), or 'missing'."""
    r = ref.replace("\\", "/")
    is_win_abs = bool(re.match(r"^[A-Za-z]:/", r))
    if is_win_abs and os.name != "nt":
        return "foreign", None
    pr = Path(r)
    if pr.is_absolute() or is_win_abs:
        if f.exists(pr):
            return "ok", pr
        if r.startswith("/") and not is_win_abs and f.exists(f.root / r.lstrip("/")):
            return "ok", f.root / r.lstrip("/")      # "/sub/file" written relative to the project root
        try:
            pr.resolve().relative_to(f.root)
            inside = True
        except ValueError:
            inside = False
        if not inside:
            return ("elsewhere", None) if pr.name.lower() in f.by_name else ("missing_abs", None)
    else:
        d = src.parent
        while True:
            if f.exists(d / pr):
                return "ok", d / pr
            if d == f.root or f.root not in d.parents:
                break
            d = d.parent
        if f.exists(f.root / pr):
            return "ok", f.root / pr
    if pr.name.lower() in f.by_name:
        return "elsewhere", f.by_name[pr.name.lower()][0]
    return "missing", None


def c1_missing_refs(f: Folder) -> list[Finding]:
    return _merge_same_missing(_c1_each(f))


def _merge_same_missing(found: list[Finding]) -> list[Finding]:
    """Copies of one ledger in work/ and output/ that miss the same files are one finding."""
    out, seen = [], {}
    for x in found:
        k = (x.status, x.how.split("Reality:", 1)[-1]) if x.status in (DEFECT, QUESTION) and x.check == "C1" else None
        if k and k in seen:
            first = seen[k]
            first.files.append(x.files[0])
            others = first.files[1:]
            base = first.connects.split(" Copies naming the same missing files:")[0]
            first.connects = base + " Copies naming the same missing files: " + ", ".join(others[:4]) + (" and more." if len(others) > 4 else ".")
            continue
        if k:
            seen[k] = x
        out.append(x)
    return out


EARLY_WORDS = {"planned", "plan", "idea", "ideas", "backlog", "todo", "to_do", "pending", "not_started", "proposed",
               "tbd", "upcoming", "someday", "later", "wishlist", "not_yet"}


def _early_lines(f: Folder, src: Path) -> dict[int, str]:
    """Lines of a CSV/TSV whose status column says the row isn't started yet ('planned', 'idea'...).

    A file named on such a row isn't expected to exist yet, so C1 doesn't call it missing."""
    if f.ext(src) not in (".csv", ".tsv"):
        return {}
    t = f.text(src)
    if not t:
        return {}
    try:
        rows = list(csv.reader(io.StringIO(t), delimiter="\t" if f.ext(src) == ".tsv" else _sniff(t)))
    except csv.Error:
        return {}
    if len(rows) < 2 or any("\n" in c for r in rows for c in r):
        return {}                     # multi-line cells: line numbers wouldn't match
    s = _status_col(rows[0])
    if s is None:
        return {}
    return {i + 2: _word(r[s]) for i, r in enumerate(rows[1:]) if s < len(r) and _word(r[s]) in EARLY_WORDS}


def _c1_each(f: Folder) -> list[Finding]:
    out = []
    n_refs = 0
    for src, refs in f.refs.items():
        if not f.in_scope(src) and not any(f.in_scope(x) for x in _ref_targets(f, src, refs)):
            continue
        missing, abs_missing = [], []
        for line, ref in refs:
            n_refs += 1
            st, _ = resolve(f, src, ref)
            if st == "missing":
                missing.append((line, ref))
            elif st == "missing_abs":
                abs_missing.append((line, ref))
        early = _early_lines(f, src)
        not_yet = [(l, r) for l, r in missing + abs_missing if l in early]
        missing = [(l, r) for l, r in missing if l not in early]
        abs_missing = [(l, r) for l, r in abs_missing if l not in early]
        miss = missing + abs_missing
        if not miss:
            continue
        if len(refs) >= 10 and len(miss) > 0.5 * len(refs):
            out.append(Finding("C1", QUESTION, "file describes another folder",
                wrong=f"{f.rel(src)} names {len(refs)} files and {len(miss)} of them aren't here. It was probably copied from another machine "
                      "or folder, or it describes a layout that has since moved. Steps that read it will miss most of what it names.",
                how=f"No written rule says where these files should be. Reality: {len(refs) - len(miss)} of {len(refs)} found; first missing: line {miss[0][0]}: {miss[0][1]}.",
                connects=f"{f.rel(src)} → {len(refs)} named files.",
                verify=f"Open {f.rel(src)} at line {miss[0][0]}.", severity=15, files=[f.rel(src)],
                assumption=f"{f.rel(src)} describes this folder, not a copy of another one."))
            continue
        structured = f.ext(src) in DATA
        status = DEFECT if structured else QUESTION   # documents name files loosely; data files are contracts
        media = [m for m in miss if Path(m[1].replace("\\", "/")).suffix.lower() in AUDIO | VIDEO | IMAGE]
        ex = "; ".join(f"line {l}: {r}" for l, r in miss[:4]) + (f"; and {len(miss) - 4} more" if len(miss) > 4 else "")
        users = sorted({f.rel(p) for p, _ in f.referrers.get(src.name.lower(), [])})[:3]
        out.append(Finding(
            "C1", status, f"{len(miss)} referenced file{'s' if len(miss) != 1 else ''} not on disk",
            wrong=(f"{f.rel(src)} points to {len(miss)} file{'s' if len(miss) != 1 else ''} that "
                   f"{'are' if len(miss) != 1 else 'is'} nowhere in the folder"
                   + (f" ({len(media)} of them media), so whatever reads it will play, show or join nothing there." if media else
                      ", so whatever reads it gets nothing there.")
                   + (" Some are absolute paths that don't exist on this machine." if abs_missing else "")),
            how=(f"Rule: a file named in {'a data file' if structured else 'a document'} should exist. "
                 f"Reality: not found next to it, at the folder root, or anywhere by name. {ex}."
                 + (f" Not counted: {len(not_yet)} more on rows marked '{early[not_yet[0][0]]}', whose files aren't expected yet." if not_yet else "")),
            connects=(f"{f.rel(src)} → {Path(miss[0][1].replace(chr(92), '/')).name}"
                      + (f"; {f.rel(src)} is itself named in {', '.join(users)}." if users else ".")),
            verify=f"Open {f.rel(src)} at line {miss[0][0]} and look for {Path(miss[0][1].replace(chr(92), '/')).name} in the folder.",
            severity=(60 if media else 40) + min(len(miss), 20) + (10 if structured else 0),
            files=[f.rel(src)],
            investigate=("Find which step writes the missing file(s) (search code for the name) and whether it ran, "
                         "failed, or wrote under another name or folder."),
            assumption=f"Every file named in {f.rel(src)} should exist in the folder." ))
    if not out:
        if n_refs == 0:
            return [Finding("C1", EMPTY, "referenced files", wrong="Not measured: no data file or document here names another file.")]
        return [Finding("C1", PASS, f"referenced files ({n_refs} checked)")]
    return out


def _ref_targets(f: Folder, src: Path, refs):
    for _, r in refs:
        st, p = resolve(f, src, r)
        if p is not None:
            yield p.resolve()


# ---------------------------------------------------------------- empty / half-written

def c2_empty_partial(f: Folder) -> list[Finding]:
    out = []
    checked = 0
    too_big: list[Path] = []
    for p in f.files:
        if not f.in_scope(p):
            continue
        e = f.ext(p)
        name = p.name.lower()
        try:
            size = f.size(p)
        except OSError:
            continue
        if e in TEMP_SUFFIX or name.endswith("~"):
            out.append(_c2(f, p, "half-written file left behind",
                           f"{p.name} is a leftover temp file: a write stopped halfway, so the real output may be missing or stale.",
                           f"Rule: a finished step leaves no {e or '~'} files. Reality: {f.rel(p)} ({size} bytes).", 70,
                           assumption=f"A leftover {e or '~'} file means a write didn't finish."))
            continue
        if e not in DATA | DOCS | AUDIO | VIDEO | IMAGE | OFFICE:
            continue
        checked += 1
        if size == 0 and name not in EMPTY_OK:
            out.append(_c2(f, p, "empty file", f"{p.name} is 0 bytes; any step that reads it gets nothing.",
                           f"Rule: an output holds content. Reality: {f.rel(p)} is 0 bytes.", 75))
            continue
        if e in AUDIO | VIDEO | IMAGE and 0 < size < 200 and e != ".svg":
            out.append(_c2(f, p, "media file too small to be real",
                           f"{p.name} is {size} bytes, too small to hold real {('audio' if e in AUDIO else 'video' if e in VIDEO else 'image')}: likely a stub or a failed render.",
                           f"Rule: a media output holds more than a header. Reality: {size} bytes.", 70))
            continue
        if e == ".wav" and size >= 200:
            try:
                with wave.open(str(p), "rb") as w:
                    if w.getnframes() == 0:
                        out.append(_c2(f, p, "audio with no samples",
                                       f"{p.name} has a header but no audio.",
                                       "Rule: an audio output holds samples. Reality: 0 frames in the WAV header.", 75))
            except (wave.Error, EOFError):
                pass   # non-PCM WAV; C3 decodes it with ffmpeg
            except OSError:
                pass
        if size > TABLE_MAX:
            if e in (".json", ".jsonl", ".csv", ".tsv"):
                too_big.append(p)
            continue
        if e == ".json":
            t = f.text(p)
            if t is None:
                continue
            try:
                json.loads(t)
            except json.JSONDecodeError as ex:
                trunc = ex.pos >= len(t.rstrip()) - 1
                out.append(_c2(f, p, "JSON that doesn't parse",
                               f"{p.name} isn't valid JSON{' (it stops partway, like a write that was cut off)' if trunc else ''}; the next step will crash or skip it.",
                               f"Rule: a .json file parses. Reality: {ex.msg} (line {ex.lineno}, column {ex.colno}).", 72,
                               verify=f"Open {f.rel(p)} at line {ex.lineno}."))
        elif e == ".jsonl":
            t = f.text(p) or ""
            for i, line in enumerate(t.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    json.loads(line)
                except json.JSONDecodeError as ex:
                    out.append(_c2(f, p, "JSON Lines file with a broken line",
                                   f"Line {i} of {p.name} isn't valid JSON; readers will crash or drop it.",
                                   f"Rule: every line of a .jsonl file parses. Reality: line {i}: {ex.msg}.", 55,
                                   verify=f"Open {f.rel(p)} at line {i}."))
                    break
        elif e in (".csv", ".tsv"):
            t = f.text(p)
            if t is None:
                continue
            try:
                rows = list(csv.reader(io.StringIO(t), delimiter="\t" if e == ".tsv" else _sniff(t)))
            except csv.Error as ex:
                out.append(_c2(f, p, "table that doesn't parse", f"{p.name} can't be read as a table.",
                               f"Rule: a .csv parses. Reality: {ex}.", 60))
                continue
            rows = [r for r in rows if any(c.strip() for c in r)]
            if len(rows) == 1:
                out.append(_c2(f, p, "table with headers and no rows",
                               f"{p.name} has column names but no data, so every step after it works on nothing.",
                               f"Rule: an output table holds rows. Reality: header only ({len(rows[0])} columns).",
                               45 if f.in_output_dir(p) else 25, status=DEFECT if f.in_output_dir(p) else QUESTION))
            elif len(rows) > 1:
                width = len(rows[0])
                bad = [(i + 1, len(r)) for i, r in enumerate(rows[1:], 1) if len(r) != width]
                if bad and len(bad) <= max(3, len(rows) // 2):
                    ln, n = bad[0]
                    out.append(_c2(f, p, "rows with the wrong number of columns",
                                   f"{len(bad)} row{'s' if len(bad) != 1 else ''} in {p.name} {'have' if len(bad) != 1 else 'has'} a different number of cells from the header, so values land in the wrong column or the row is cut short.",
                                   f"Rule: every row has the header's {width} columns. Reality: row {ln} has {n}.", 50,
                                   verify=f"Open {f.rel(p)} at line {ln}."))
    out += _stale_in_batch(f)
    out += _cut_off_docs(f)
    if too_big:
        out.append(Finding("C2", EMPTY, f"{len(too_big)} large data file{'s' if len(too_big) != 1 else ''} not parsed",
            wrong=f"Not measured: {', '.join(f.rel(x) for x in too_big[:3])}{' and more' if len(too_big) > 3 else ''} "
                  f"{'are' if len(too_big) != 1 else 'is'} over {TABLE_MAX // 1_000_000} MB, so whether {'they parse' if len(too_big) != 1 else 'it parses'} wasn't checked "
                  "(empty and temp-file checks did run).",
            files=[f.rel(x) for x in too_big[:5]]))
    if not [x for x in out if x.status != EMPTY]:
        if checked == 0:
            return out + [Finding("C2", EMPTY, "empty or half-written files", wrong="Not measured: no data, document or media files found.")]
        return out + [Finding("C2", PASS, f"empty or half-written files ({checked} checked)")]
    return out


END_OK = set(".!?:;)]}\"'”’»*_`>|-–—…") | set("0123456789")


def _cut_off_docs(f: Folder) -> list[Finding]:
    """A finished document that stops mid-sentence, mid-link or before its closing tag: a write cut short."""
    out = []
    for p in f.files:
        e = f.ext(p)
        if not (f.in_scope(p) and f.in_output_dir(p) and e in (".md", ".txt", ".rst", ".html", ".htm")):
            continue
        try:
            if f.size(p) > TEXT_MAX or f.size(p) == 0:
                continue
        except OSError:
            continue
        t = f.text(p)
        if not t or not t.strip():
            continue
        lines = [x.rstrip() for x in t.splitlines() if x.strip()]
        last = lines[-1]
        why = ""
        if e in (".html", ".htm"):
            low = t.lower()
            if "<html" in low[:2000] and "</html>" not in low[-4000:]:
                why = "it opens <html> and never closes it"
        else:
            words = last.split()
            table_or_code = last.lstrip().startswith(("|", "```", "    ", "\t"))
            if table_or_code:
                pass                       # a table row or code ends how it likes; truncated cells aren't a cut-off file
            elif last.count("[") > last.count("]") or last.count("(") > last.count(")"):
                why = f"its last line opens a link or bracket and never closes it: \"{last[-80:]}\""
            elif (len(words) >= 6 and last[-1] not in END_OK and not last.lstrip().startswith(("#", "|", "-", "*", ">", "```"))
                  and not re.search(r"(?:https?://|www\.|@|[/\\])\S*$", last)            # ends on a link, an address or a path
                  and not re.match(r"\s*\d+[.)]\s", last)):
                why = f"its last line stops mid-sentence: \"…{last[-80:]}\""
        if why:
            out.append(_c2(f, p, "document that stops partway",
                           f"{p.name} looks cut off: {why}. A reader gets a truncated document, and the steps that wrote it may have crashed.",
                           f"No written rule. Reality: {why}.", 35, status=QUESTION,
                           verify=f"Open {f.rel(p)} and read the end.",
                           assumption="A finished document ends on a full sentence, a closed link and a closing tag."))
    return out


STALE_GAP_S = 6 * 3600       # an output this much older than the rest of its batch looks left over


def _stale_in_batch(f: Folder) -> list[Finding]:
    """An output written much earlier than the rest of its batch (same folder, same kind of file):
    likely left over from an earlier run that this run no longer makes."""
    groups: dict[tuple[str, str], list[Path]] = {}
    for p in f.files:
        e = f.ext(p)
        if f.in_scope(p) and f.in_output_dir(p) and e in DATA | DOCS:
            groups.setdefault((str(p.parent), e), []).append(p)
    out = []
    for (_, e), ps in groups.items():
        if len(ps) < 4:
            continue
        times = sorted(f.mtime(x) for x in ps)
        newest_run = times[len(times) // 2]                  # the median: when most of this batch was written
        old = [x for x in ps if f.mtime(x) < newest_run - STALE_GAP_S]
        if not old or len(old) > max(1, len(ps) // 5):     # many old files is an incremental build, not a leftover
            continue
        for x in sorted(old, key=f.mtime)[:3]:
            hrs = (newest_run - f.mtime(x)) / 3600
            age = f"{hrs / 24:.0f} days" if hrs >= 48 else f"{hrs:.0f} hours"
            out.append(_c2(f, x, "file older than the rest of its batch",
                           f"{x.name} was written {age} before the other {len(ps) - 1} {e} files next to it. "
                           "It may be left over from an earlier run that this run no longer makes, and it would still be sent or published.",
                           "No written rule. Reality: the rest of the batch was written together; this one wasn't.", 30,
                           status=QUESTION,
                           assumption=f"Files in {Path(f.rel(x)).parent} are rewritten together on every run."))
    return out


def _sniff(t: str) -> str:
    head = t[:2000]
    return ";" if head.count(";") > head.count(",") and "\n" in head else ","


def _c2(f, p, title, wrong, how, sev, verify="", status=DEFECT, assumption="") -> Finding:
    users = sorted({f.rel(x) for x, _ in f.referrers.get(p.name.lower(), [])})[:3]
    return Finding("C2", status, title, wrong=wrong, how=how,
                   connects=(f"{p.name} is named in {', '.join(users)}." if users else
                             f"Nothing in the folder names {p.name}; the step that writes it is the place to look."),
                   verify=verify or f"Look at {f.rel(p)} in your file browser (size and date).",
                   severity=sev, files=[f.rel(p)],
                   investigate="Find the step that writes this file and why it stopped or wrote nothing.",
                   assumption=assumption or f"{p.name} is a finished output that a later step needs, not a placeholder.")


# ---------------------------------------------------------------- audio

def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def ff_duration(p: Path) -> float | None:
    r = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(p)], capture_output=True, timeout=60)
    try:
        return float(r.stdout.decode().strip())
    except ValueError:
        return None


def ff_silences(p: Path, db: float, min_s: float) -> tuple[list[tuple[float, float]], float | None]:
    dur = ff_duration(p)
    r = subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-nostats", "-i", str(p), "-map", "0:a:0",
                        "-af", f"silencedetect=n={db}dB:d={min_s}", "-f", "null", "-"],
                       capture_output=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg could not decode it")
    err = r.stderr.decode(errors="replace")
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", err)]
    out = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else (dur or s)
        out.append((max(0.0, s), e))
    return out, dur


def py_silences(p: Path, db: float, min_s: float, max_s: float) -> tuple[list[tuple[float, float]], float]:
    """Silence scan for 16-bit PCM WAV with no ffmpeg. 50 ms windows."""
    with wave.open(str(p), "rb") as w:
        if w.getsampwidth() != 2:
            raise RuntimeError(f"{w.getsampwidth() * 8}-bit WAV needs ffmpeg")
        ch, rate, n = w.getnchannels(), w.getframerate(), w.getnframes()
        dur = n / float(rate)
        if dur > max_s:
            raise RuntimeError(f"{dur / 60:.0f} min is too long to scan without ffmpeg")
        a = array.array("h")
        a.frombytes(w.readframes(n))
    if sys.byteorder == "big":
        a.byteswap()
    win = max(1, int(rate * 0.05)) * ch
    thresh = (10 ** (db / 20.0) * 32768.0) ** 2
    step = 4 * ch
    out, start = [], None
    nwin = (len(a) + win - 1) // win
    for k in range(nwin):
        seg = a[k * win:(k + 1) * win:step]
        ms = sum(v * v for v in seg) / max(1, len(seg))
        t = k * 0.05
        if ms <= thresh:
            if start is None:
                start = t
        elif start is not None:
            if t - start >= min_s:
                out.append((start, t))
            start = None
    if start is not None and dur - start >= min_s:
        out.append((start, dur))
    return out, dur


def mmss(s: float) -> str:
    return f"{int(s // 60)}:{s % 60:04.1f}"


def c3_audio(f: Folder, opts, T) -> list[Finding]:
    files = [p for p in f.files if f.ext(p) in AUDIO and f.in_scope(p)]
    if opts.no_audio:
        return [Finding("C3", EMPTY, "audio silence", wrong="Not measured: audio checks were turned off (--no-audio).")]
    if not files:
        return [Finding("C3", EMPTY, "audio silence", wrong="Not measured: there is no audio in this folder.")]
    files.sort(key=lambda p: f.mtime(p), reverse=True)
    skipped = files[T["audio_max_files"]:]
    files = files[:T["audio_max_files"]]
    ff = have_ffmpeg()
    out, measured, cnr = [], 0, []
    for p in files:
        try:
            if f.size(p) < 200:
                continue    # C2 reports it
        except OSError:
            continue
        try:
            if ff:
                sil, dur = ff_silences(p, T["silence_db"], 0.05)
            elif f.ext(p) == ".wav":
                sil, dur = py_silences(p, T["silence_db"], 0.05, T["fallback_wav_max_s"])
            else:
                cnr.append((p, "ffmpeg is not installed"))
                continue
        except (RuntimeError, wave.Error, EOFError, subprocess.TimeoutExpired, OSError) as ex:
            if ff and f.ext(p) in AUDIO:
                out.append(Finding("C3", DEFECT, "audio that won't decode",
                    wrong=f"{p.name} can't be decoded, so it will play as nothing or break the step that mixes it.",
                    how=f"Rule: an audio output decodes. Reality: {ex}.",
                    connects=_users(f, p), verify=f"Try to play {f.rel(p)}.", severity=70, files=[f.rel(p)],
                    investigate="Find the step that wrote it and whether it was cut off.",
                    assumption=f"{p.name} is meant to be playable audio."))
            else:
                cnr.append((p, str(ex)))
            continue
        measured += 1
        if not dur:
            continue
        users = _users(f, p)
        full = [(s, e) for s, e in sil if s <= 0.01 and e >= dur - 0.06]
        if full:
            out.append(Finding("C3", DEFECT, "silent audio file",
                wrong=f"{p.name} is silent from start to end ({dur:.1f} s): anything that uses it plays nothing.",
                how=f"Rule: an audio output has sound. Reality: below {T['silence_db']:.0f} dB for its whole length.",
                connects=users, verify=f"Play {f.rel(p)}.", severity=85, files=[f.rel(p)],
                investigate="Find the step that renders this file and what input it got (empty text, missing source, muted track).",
                assumption=f"Audio files below {T['silence_db']:.0f} dB for their whole length are faults."))
            continue
        lead = sil[0][1] if sil and sil[0][0] <= 0.01 else 0.0
        if lead > T["lead_silence_s"]:
            out.append(Finding("C3", DEFECT, "silence at the start",
                wrong=f"{p.name} opens with {lead:.1f} s of silence before any sound; joined into a sequence, that is dead air.",
                how=f"Rule: under {T['lead_silence_s']} s of leading silence (Trace default). Reality: {lead:.1f} s below {T['silence_db']:.0f} dB.",
                connects=users, verify=f"Play {f.rel(p)} from 0:00.", severity=55, files=[f.rel(p)],
                investigate="Find which input or step added the lead-in (often a padded clip or a wrong start offset).",
                assumption=f"Leading silence over {T['lead_silence_s']} s in an audio output is a fault, not a planned pause."))
        gaps = [(s, e) for s, e in sil if s > 0.01 and e < dur - 0.06 and e - s >= T["gap_s"]]
        if gaps:
            s, e = gaps[0]
            more = f" and {len(gaps) - 1} more" if len(gaps) > 1 else ""
            out.append(Finding("C3", DEFECT, "silence inside the audio",
                wrong=f"{p.name} goes silent for {e - s:.1f} s at {mmss(s)}{more}: listeners hear dead air unless that pause is planned.",
                how=f"Rule: no silence of {T['gap_s']} s or more below {T['silence_db']:.0f} dB (Trace default). Reality: {mmss(s)} to {mmss(e)}{more}.",
                connects=users, verify=f"Play {f.rel(p)} at {mmss(s)}.", severity=50 + min(len(gaps), 10), files=[f.rel(p)],
                investigate="Line the gap up with the input that should fill it (a cue sheet, timing file or script row at that time).",
                assumption=f"A silence of {T['gap_s']} s or more inside an audio output is a fault unless a document plans it."))
        trail = [(s, e) for s, e in sil if e >= dur - 0.06 and s > 0.01]
        if trail and trail[-1][1] - trail[-1][0] >= T["trail_silence_s"]:
            s, e = trail[-1]
            out.append(Finding("C3", QUESTION, "long silence at the end",
                wrong=f"{p.name} ends with {e - s:.1f} s of silence. That may be padding on purpose, or the content ran short.",
                how=f"No written rule. Reality: silence from {mmss(s)} to the end ({mmss(e)}).",
                connects=users, verify=f"Play the last seconds of {f.rel(p)}.", severity=10, files=[f.rel(p)],
                assumption=f"Trailing silence of {T['trail_silence_s']} s or more is padding, not a short render."))
    if cnr:
        p, why = cnr[0]
        out.append(Finding("C3", CNR, f"{len(cnr)} audio file{'s' if len(cnr) != 1 else ''} not measured",
            wrong=f"Not checked: {len(cnr)} audio file{'s' if len(cnr) != 1 else ''} couldn't be measured ({why} for {p.name}).",
            how="The silence rules need decoded audio, so these files have no verdict.",
            connects="Audio outputs → whatever joins or mixes them.",
            verify="Install ffmpeg (https://ffmpeg.org/download.html), make sure `ffmpeg -version` works, and run again.",
            severity=20, files=[f.rel(x) for x, _ in cnr[:5]]))
    if skipped:
        out.append(Finding("C3", EMPTY, f"{len(skipped)} older audio files not measured",
            wrong=f"Not measured: only the {len(files)} newest audio files were scanned to keep triage fast. Use --focus on one to measure it.",
            files=[f.rel(x) for x in skipped[:5]]))
    if not any(x.status in (DEFECT, QUESTION) for x in out):
        out.append(Finding("C3", PASS, f"audio silence ({measured} file{'s' if measured != 1 else ''} measured)"))
    return out


def _users(f: Folder, p: Path) -> str:
    users = sorted({f.rel(x) for x, _ in f.referrers.get(p.name.lower(), [])})[:3]
    if users:
        return f"{p.name} is used by {', '.join(users)}."
    return f"Nothing in the folder names {p.name}; check which step writes it and what joins it."


# ---------------------------------------------------------------- steps that never finished

ERR_PAT = re.compile(r"Traceback \(most recent call last\)|^\s*(?:\w+\.)*\w*(?:Error|Exception)\b[:\s]|"
                     r"\bFATAL\b|\bKilled\b|Segmentation fault|\bpanic:|\bAborted\b|"
                     r"exit(?:ed)?(?: with)? (?:code|status) [1-9]\d*|non-zero exit|returned non-zero|"
                     r"\bERROR\b|CUDA out of memory|MemoryError|Out of memory|rate limit(?:ed)?|429 Too Many", re.I | re.M)
FALLBACK_PAT = re.compile(r"\bfall(?:ing)? ?back\b|\bfallback\b|using (?:a )?placeholder|\bplaceholder used\b|"
                          r"skipp(?:ed|ing) (?:missing|empty|line|row|file|clip)|\bstub(?:bed)?\b|"
                          r"defaulting to|not found, using|substitut(?:ed|ing)", re.I)
LOG_NAMES = re.compile(r"(\.log|\.err|\.out|\.stderr|\.stdout)$|^(nohup\.out|stderr.*|stdout.*|.*_log\.txt|log\.txt)$", re.I)
SUCCESS_PAT = re.compile(r"\b(done|finished|completed|success(?:fully)?|wrote \d+|all good|ok)\b[.!]?\s*$", re.I)
BAD_STATUS = {"failed", "fail", "error", "fallback", "refused", "stopped", "killed", "aborted", "timeout", "partial"}


def c4_unfinished(f: Folder) -> list[Finding]:
    out, seen_logs, seen_events, unread = [], 0, 0, []
    for p in f.files:
        if not f.in_scope(p):
            continue
        name = p.name.lower()
        e = f.ext(p)
        if e == ".jsonl" or (e == ".json" and ("trace" in name or "event" in name or "run" in name)):
            evs = _events(f, p)
            if evs:
                seen_events += 1
                out += _event_findings(f, p, evs)
            continue
        if not LOG_NAMES.search(name):
            continue
        got = f.log_lines(p)
        if got is None:
            unread.append(p)
            continue
        lines, before = got
        seen_logs += 1
        tail = lines[-40:]
        base = before + len(lines) - len(tail)
        last_err = None
        for i, line in enumerate(tail):
            if ERR_PAT.search(line):
                last_err = (base + i + 1, line.strip())
        ends_ok = bool(tail) and SUCCESS_PAT.search(tail[-1].strip() or (tail[-2] if len(tail) > 1 else ""))
        if last_err and not ends_ok:
            ln, txt = last_err
            out.append(Finding("C4", DEFECT, "a step ended on an error",
                wrong=f"The run that wrote {p.name} ended on an error, so its outputs may be missing, partial or stale while everything downstream carries on.",
                how=f"Rule: a step's log ends cleanly. Reality: line {ln}: \"{txt[:160]}\" near the end, with no success line after it.",
                connects=f"{p.name} → the outputs of the step that wrote it (same folder or named in the log).",
                verify=f"Open {f.rel(p)} at line {ln}.", severity=65, files=[f.rel(p)],
                investigate="Read the error, find which step and which output it hit, and whether that output was rebuilt later.",
                assumption="A log that ends on an error means its step didn't finish."))
        fb = [(before + i + 1, l.strip()) for i, l in enumerate(lines) if FALLBACK_PAT.search(l)]
        if fb:
            ln, txt = fb[0]
            out.append(Finding("C4", DEFECT if len(fb) <= 50 else QUESTION, "a step took a fallback",
                wrong=f"{p.name} says a step fell back or skipped something {len(fb)} time{'s' if len(fb) != 1 else ''}. "
                      "The step still reports success, but its output isn't what was asked for.",
                how=f"Rule: a fallback is a silent substitution, not a success. Reality: line {ln}: \"{txt[:160]}\".",
                connects=f"{p.name} → the outputs of the step that wrote it.",
                verify=f"Open {f.rel(p)} at line {ln} (search for 'fallback' or 'skip').", severity=58, files=[f.rel(p)],
                investigate="Find what was substituted or skipped and which output carries the substitute.",
                assumption="A fallback or skip written in a log is a fault unless a document says it's expected."))
    if unread:
        out.append(Finding("C4", CNR, f"{len(unread)} log{'s' if len(unread) != 1 else ''} not read",
            wrong=f"Not checked: {', '.join(f.rel(x) for x in unread[:3])}{' and more' if len(unread) > 3 else ''} "
                  "couldn't be read as text, so whether those steps finished has no verdict.",
            how="The log check needs readable text. These files look binary or couldn't be opened.",
            connects="Logs → the steps that wrote them.",
            verify=f"Open {f.rel(unread[0])} in a text editor.", severity=20, files=[f.rel(x) for x in unread[:5]]))
    if not out:
        if not seen_logs and not seen_events:
            return [Finding("C4", EMPTY, "steps that never finished",
                            wrong="Not measured: no run logs or event logs here, so there's no record of which steps finished.")]
        return [Finding("C4", PASS, f"steps finished ({seen_logs} logs, {seen_events} event files)")]
    return out


def _events(f: Folder, p: Path) -> list[dict]:
    t = f.text(p)
    if not t:
        return []
    evs = []
    if f.ext(p) == ".jsonl":
        for line in t.splitlines()[:200_000]:
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(o, dict):
                evs.append(o)
    else:
        try:
            o = json.loads(t)
        except json.JSONDecodeError:
            return []
        if isinstance(o, dict):
            o = next((v for v in o.values() if isinstance(v, list)), [])
        if isinstance(o, list):
            evs = [x for x in o if isinstance(x, dict)]
    keyed = [x for x in evs if any(k in x for k in ("event_id", "run_id", "step_id", "task_id"))
             and any(k in x for k in ("start", "started", "started_at", "start_time", "status", "end", "ended_at"))]
    return keyed


def _event_findings(f: Folder, p: Path, evs: list[dict]) -> list[Finding]:
    raw = _event_findings_each(f, p, evs)
    if len(raw) <= 2:
        return raw
    groups: dict[str, list[Finding]] = {}
    for x in raw:
        groups.setdefault(x.title.split("' ", 1)[-1], []).append(x)
    out = []
    for why, xs in groups.items():
        nodes = sorted({x.title.split("'")[1] for x in xs})
        first = xs[0]
        out.append(Finding("C4", DEFECT, f"{len(xs)} step runs {why}",
            wrong=f"{len(xs)} runs logged in {p.name} {why} (steps: {', '.join(nodes[:6])}{' and more' if len(nodes) > 6 else ''}). "
                  "Their outputs may be stale or substitutes even though later steps went on.",
            how=first.how, connects=f"{', '.join(nodes[:4])} → everything that reads their outputs.",
            verify=first.verify, severity=first.severity + min(len(xs), 10), files=[f.rel(p)],
            investigate=f"Check whether the outputs of {', '.join(nodes[:3])} were rebuilt after these runs.",
            assumption=first.assumption))
    return out


def _event_findings_each(f: Folder, p: Path, evs: list[dict]) -> list[Finding]:
    by: dict[str, dict] = {}
    for e in evs:
        eid = str(e.get("event_id") or e.get("run_id") or e.get("step_id") or e.get("task_id"))
        by.setdefault(eid, {}).update({k: v for k, v in e.items() if v not in (None, "")})
    out = []
    for eid, e in by.items():
        node = e.get("node_id") or e.get("step") or e.get("node") or e.get("name") or e.get("tool") or eid
        started = any(k in e for k in ("start", "started", "started_at", "start_time"))
        ended = any(k in e for k in ("end", "ended", "ended_at", "end_time", "finished_at", "duration"))
        status = str(e.get("status", "")).lower()
        if started and not ended and status not in ("ok", "done", "success", "completed", "pass"):
            out.append(Finding("C4", DEFECT, f"step '{node}' never finished",
                wrong=f"The '{node}' step started but has no end: it was stopped or crashed, so its outputs can't be trusted.",
                how=f"Rule: every started step has an end. Reality: {eid} in {p.name} has a start and no end.",
                connects=f"{node} → everything that reads its outputs.",
                verify=f"Search {f.rel(p)} for {eid}.", severity=68, files=[f.rel(p)],
                investigate=f"Find what '{node}' writes and whether those files are from this run or an older one.",
                assumption="Every step logged with a start should log an end."))
        elif status in BAD_STATUS or e.get("fallbacks") or e.get("fallback") or e.get("kind") == "fallback":
            why = status if status in BAD_STATUS else "fallback taken"
            detail = str(e.get("reason") or e.get("fallback") or e.get("fallbacks") or e.get("error") or e.get("summary") or "")[:160]
            out.append(Finding("C4", DEFECT, f"step '{node}' {why}",
                wrong=f"The '{node}' step reported '{why}', so its output isn't the real thing even if later steps ran.",
                how=f"Rule: a step that feeds others ends ok. Reality: status '{why}'{(': ' + detail) if detail else ''}.",
                connects=f"{node} → everything that reads its outputs.",
                verify=f"Search {f.rel(p)} for {eid}.", severity=62, files=[f.rel(p)],
                investigate=f"Find which outputs '{node}' wrote and whether a later step used them.",
                assumption=f"A '{why}' status means the step's output can't be used."))
    return out


# ---------------------------------------------------------------- dropped rows

@dataclass
class Table:
    path: Path
    label: str
    key: str
    ids: list
    lines: dict    # id -> line number (1-based) where we could tell


def md_tables(text: str):
    cur, start = None, 0
    for i, line in enumerate(text.splitlines() + [""], 1):
        s = line.strip()
        if s.startswith("|") and s.endswith("|") and len(s) > 1:
            cells = [c.strip() for c in s.strip("|").split("|")]
            if cur is None:
                cur, start = (cells, []), i
            elif all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            else:
                cur[1].append((i, cells))
        else:
            if cur:
                yield cur[0], cur[1]
            cur = None


def _pick_key(headers: list[str], rows: list[list[str]]) -> int | None:
    norm = [h.strip().lower() for h in headers]
    for i, h in enumerate(norm):
        if h in KEY_NAMES or (h.endswith("_id") and i == 0):
            vals = [r[i].strip() for r in rows if i < len(r) and r[i].strip()]
            if len(vals) >= 3 and len(set(vals)) >= 0.9 * len(vals):
                return i
    return None


def load_tables(f: Folder) -> list[Table]:
    out = []
    for p in f.files:
        e = f.ext(p)
        if e not in (".csv", ".tsv", ".json", ".jsonl", ".md"):
            continue
        try:
            if f.size(p) > TABLE_MAX or f.size(p) == 0:
                continue
        except OSError:
            continue
        t = f.text(p)
        if not t:
            continue
        try:
            if e in (".csv", ".tsv"):
                rows = list(csv.reader(io.StringIO(t), delimiter="\t" if e == ".tsv" else _sniff(t)))
                if len(rows) < 4:
                    continue
                k = _pick_key(rows[0], rows[1:])
                if k is not None:
                    ids = [r[k].strip() for r in rows[1:] if k < len(r) and r[k].strip()]
                    lines = {r[k].strip(): i + 2 for i, r in enumerate(rows[1:]) if k < len(r)}
                    out.append(Table(p, f.rel(p), rows[0][k].strip().lower(), ids, lines))
            elif e == ".md":
                for n, (head, rows) in enumerate(md_tables(t)):
                    cells = [c for _, c in rows]
                    k = _pick_key(head, cells)
                    if k is not None and len(cells) >= 3:
                        ids = [c[k].strip() for c in cells if k < len(c) and c[k].strip()]
                        lines = {c[k].strip(): ln for ln, c in rows if k < len(c)}
                        out.append(Table(p, f"{f.rel(p)} (table {n + 1})", head[k].strip().lower(), ids, lines))
            else:
                objs = []
                if e == ".jsonl":
                    for line in t.splitlines():
                        try:
                            o = json.loads(line)
                            if isinstance(o, dict):
                                objs.append(o)
                        except json.JSONDecodeError:
                            pass
                    cands = [("", objs)]
                else:
                    o = json.loads(t)
                    cands = []
                    if isinstance(o, list):
                        cands.append(("", o))
                    elif isinstance(o, dict):
                        for kk, v in o.items():
                            if isinstance(v, list) and v and isinstance(v[0], dict):
                                cands.append((kk, v))
                for where, lst in cands:
                    lst = [x for x in lst if isinstance(x, dict)]
                    if len(lst) < 3:
                        continue
                    keys = list(lst[0].keys())
                    rows = [[str(x.get(kk, "")) for kk in keys] for x in lst]
                    k = _pick_key(keys, rows)
                    if k is not None:
                        ids = [r[k].strip() for r in rows if r[k].strip()]
                        out.append(Table(p, f.rel(p) + (f" ({where})" if where else ""), keys[k].strip().lower(), ids, {}))
        except (csv.Error, json.JSONDecodeError, UnicodeError, IndexError):
            continue
        if len(out) > 400:
            break
    return out


VERSION_BITS = re.compile(r"(?:[_\-. ]?(?:v\d+[a-z]?|draft\d*[a-z]?|final|copy|old|new|backup|bak|filled|\d{4}-?\d{2}-?\d{2}|dec\d+|take\d+))+", re.I)


def same_doc_family(a: Path, b: Path) -> bool:
    """trace_scoping_draft2.md vs trace_scoping.md, script_v12.md vs script_v13.md: versions, not stages."""
    if a.name.lower() == b.name.lower():
        # raw/orders.csv -> clean/orders.csv is a hand-off between stages; v041/x.md vs v042/x.md or draft/x.md is a version
        return a.parent == b.parent or any(VERSION_BITS.fullmatch(d.name) for d in (a.parent, b.parent))
    na, nb = VERSION_BITS.sub("", a.stem.lower()), VERSION_BITS.sub("", b.stem.lower())
    return na == nb and na != ""


TOTAL_COL = re.compile(r"(?:total|sum|grand_total|amount_total|total_amount|revenue|value)(?:_\w+)?", re.I)
COUNT_COL = re.compile(r"(?:n|count|rows|records|orders|leads|items|lines|messages|sends|\w+_count|num_\w+|n_\w+)", re.I)


def _num(v: str) -> float | None:
    try:
        x = float(str(v).strip().replace(",", ""))
    except ValueError:
        return None
    return None if x != x else x          # NaN is not a number to add up


def _csv_rows(f: Folder, p: Path) -> list[list[str]] | None:
    try:
        if f.size(p) > TABLE_MAX:
            return None
    except OSError:
        return None
    t = f.text(p)
    if not t:
        return None
    try:
        rows = list(csv.reader(io.StringIO(t), delimiter="\t" if f.ext(p) == ".tsv" else _sniff(t)))
    except csv.Error:
        return None
    return [r for r in rows if any(c.strip() for c in r)]


def _totals_that_dont_add_up(f: Folder) -> list[Finding]:
    """A summary row that says 'N rows, total T' when the table with N rows adds up to something else."""
    tables = {p: r for p in f.files if f.ext(p) in (".csv", ".tsv") for r in [_csv_rows(f, p)] if r and len(r) >= 2}
    out = []
    for p, rows in tables.items():
        if not (f.in_scope(p) and f.in_output_dir(p)) or len(rows) > 6:
            continue
        head = [h.strip().lower() for h in rows[0]]
        tc = [i for i, h in enumerate(head) if TOTAL_COL.fullmatch(h)]
        cc = [i for i, h in enumerate(head) if COUNT_COL.fullmatch(h)]
        if not tc or not cc:
            continue
        for row in rows[1:]:
            n = _num(row[cc[0]]) if cc[0] < len(row) else None
            total = _num(row[tc[0]]) if tc[0] < len(row) else None
            if n is None or total is None or n != int(n) or n < 3:
                continue
            sources = [(q, r) for q, r in tables.items() if q != p and len(r) - 1 == int(n)]
            if not sources:
                continue
            sums = []
            for q, r in sources:
                for j in range(len(r[0])):
                    vals = [_num(x[j]) for x in r[1:] if j < len(x)]
                    nums = [v for v in vals if v is not None]
                    if len(nums) >= 0.8 * len(vals) and len(nums) >= 2:
                        sums.append((q, r[0][j].strip(), sum(nums)))
            if not sums or any(abs(sm - total) <= max(0.011, abs(total) * 0.001) for _, _, sm in sums):
                continue
            q, col, sm = min(sums, key=lambda x: abs(x[2] - total))
            out.append(Finding("C5", QUESTION, "total that doesn't add up",
                wrong=f"{p.name} says {int(n)} {head[cc[0]]} with {head[tc[0]]} {total:g}, but {q.name} has {int(n)} rows "
                      f"and its closest column, '{col}', adds up to {sm:.2f}. One of them is wrong, or they're from different runs.",
                how=f"No written rule. Reality: {head[tc[0]]} {total:g} in {f.rel(p)}; sum of '{col}' in {f.rel(q)} is {sm:.2f}.",
                connects=f"{f.rel(q)} → {f.rel(p)} (same number of rows).",
                verify=f"Add up the '{col}' column in {f.rel(q)} and compare it with {f.rel(p)}.", severity=45,
                files=[f.rel(p), f.rel(q)],
                investigate="Find the step that writes the total, and whether it read this table or an older copy.",
                assumption=f"The {head[tc[0]]} in {p.name} is the sum of a column in the table with the same number of rows."))
            break
    return out


def _repeated_ids(f: Folder) -> list[Finding]:
    """The same id twice in an output table: a duplicate send, a row written twice by a retry."""
    out = []
    for p in f.files:
        if not f.in_scope(p) or not f.in_output_dir(p) or f.ext(p) not in (".csv", ".tsv"):
            continue
        try:
            if f.size(p) > TABLE_MAX:
                continue
        except OSError:
            continue
        t = f.text(p)
        if not t:
            continue
        try:
            rows = list(csv.reader(io.StringIO(t), delimiter="\t" if f.ext(p) == ".tsv" else _sniff(t)))
        except csv.Error:
            continue
        if len(rows) < 4:
            continue
        head = [h.strip().lower() for h in rows[0]]
        k = next((i for i, h in enumerate(head) if h in KEY_NAMES or (h.endswith("_id") and i == 0)), None)
        if k is None:
            continue
        seen: dict[str, int] = {}
        dup: list[tuple[str, int, int]] = []
        for n, r in enumerate(rows[1:], 2):
            v = r[k].strip() if k < len(r) else ""
            if not v:
                continue
            if v in seen:
                dup.append((v, seen[v], n))
            else:
                seen[v] = n
        if dup and len(dup) <= 0.2 * len(seen):
            v, a, b = dup[0]
            out.append(Finding("C5", QUESTION, f"{len(dup)} {head[k]} value{'s' if len(dup) != 1 else ''} listed twice in an output",
                wrong=f"{p.name} lists {head[k]} {v} twice (lines {a} and {b}). If each row is a send, a charge or a delivery, it happened twice.",
                how=f"No written rule. Reality: {len(dup)} repeated {head[k]} value{'s' if len(dup) != 1 else ''} among {len(seen)}.",
                connects=_users(f, p), verify=f"Open {f.rel(p)} at lines {a} and {b}.", severity=40, files=[f.rel(p)],
                investigate="Find whether the step that writes this file was retried or rerun without checking what it had already done.",
                assumption=f"Each {head[k]} appears once in {p.name}."))
    return out


FLAG_COL = re.compile(r"is_(?:test|excluded|deleted|duplicate|spam|internal)|test|exclude[d]?|skip(?:ped)?|deleted|drop(?:ped)?|is_dupe")
REASON_COLS = {"reason", "why", "excluded_reason", "exclusion_reason", "skip_reason", "drop_reason", "reject_reason",
               "filter_reason", "removed_reason", "excluded_because"}


def explained_ids(f: Folder) -> dict[str, str]:
    """Values listed in a table that has a reason column (excluded.csv, rejects.jsonl...): rows left out on purpose."""
    out: dict[str, str] = {}
    for p in f.files:
        e = f.ext(p)
        if e not in (".csv", ".tsv", ".jsonl"):
            continue
        try:
            if f.size(p) > TABLE_MAX or f.size(p) == 0:
                continue
        except OSError:
            continue
        t = f.text(p)
        if not t:
            continue
        try:
            if e == ".jsonl":
                rows = [o for o in (json.loads(l) for l in t.splitlines() if l.strip().startswith("{")) if isinstance(o, dict)]
            else:
                rows = list(csv.DictReader(io.StringIO(t), delimiter="\t" if e == ".tsv" else _sniff(t)))
        except (csv.Error, json.JSONDecodeError, UnicodeError):
            continue
        if rows and e != ".jsonl":
            # a flag column that marks rows to leave out (is_test, exclude, skip, deleted): a filter by design
            head = list(rows[0].keys())
            flags = [h for h in head if h and FLAG_COL.fullmatch(h.strip().lower())]
            k = _pick_key(head, [[str(r.get(h) or "") for h in head] for r in rows]) if flags else None
            if k is not None:
                for r in rows:
                    on = [h for h in flags if str(r.get(h) or "").strip().lower() in ("1", "true", "yes", "y", "x")]
                    if on and r.get(head[k]):
                        out.setdefault(str(r[head[k]]).strip(), f"{f.rel(p)}: {on[0]} is set")
        for r in rows:
            why = next((str(v) for k, v in r.items() if k and str(k).strip().lower() in REASON_COLS and v not in (None, "")), None)
            if why:
                for k, v in r.items():
                    if k and str(k).strip().lower() not in REASON_COLS and v not in (None, ""):
                        out.setdefault(str(v).strip(), f"{f.rel(p)}: {why}")
    return out


def c5_dropped_rows(f: Folder, T) -> list[Finding]:
    tables = [t for t in load_tables(f) if not all(re.fullmatch(r"\(?\d{1,5}[.)]?", x) for x in t.ids)]   # row numbers aren't identities
    if len(tables) < 2:
        return (_repeated_ids(f) + _totals_that_dont_add_up(f)) or [Finding("C5", EMPTY, "dropped rows",
                        wrong="Not measured: fewer than two tables here share an id column, so there's no hand-off to compare.")]
    out, pairs = [], 0
    why = explained_ids(f)
    c8_pairs = _c8_pair_paths(f)
    by_key: dict[str, list[Table]] = {}
    for t in tables:
        by_key.setdefault(t.key, []).append(t)
    for key, group in by_key.items():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                if a.path == b.path or same_doc_family(a.path, b.path):
                    continue
                if (a.path, b.path) in c8_pairs or (b.path, a.path) in c8_pairs:
                    continue
                if not (f.in_scope(a.path) or f.in_scope(b.path)):
                    continue
                sa, sb = set(a.ids), set(b.ids)
                inter = sa & sb
                if not inter or len(inter) / min(len(sa), len(sb)) < T["overlap_min"]:
                    continue
                pairs += 1
                if sa == sb:
                    continue
                ma, mb = f.mtime(a.path), f.mtime(b.path)
                if sb < sa:                        # b holds a subset of a's ids: b is downstream
                    up, down = a, b
                elif sa < sb:
                    up, down = b, a
                else:                              # both have ids the other lacks: the newer one is downstream
                    up, down = (a, b) if ma <= mb else (b, a)
                stale = f.mtime(down.path) < f.mtime(up.path) - 1
                su, sd = set(up.ids), set(down.ids)
                dropped = [x for x in up.ids if x not in sd and x not in why]
                extra = [x for x in down.ids if x not in su]
                notes_on_subset = len(extra) > T["drop_max_share"] * len(sd)   # "upstream" covers only part of it: a review or plan, not its source
                if dropped and not notes_on_subset and len(dropped) <= T["drop_max_share"] * len(su):
                    ex = ", ".join(dropped[:6]) + (f" and {len(dropped) - 6} more" if len(dropped) > 6 else "")
                    ln = up.lines.get(dropped[0])
                    out.append(Finding("C5", DEFECT, f"{len(dropped)} row{'s' if len(dropped) != 1 else ''} dropped between two files",
                        wrong=f"{down.label} is missing {len(dropped)} of the {len(su)} {key} values in {up.label}, so those items silently vanish from everything built on it.",
                        how=f"Rule: a downstream file keeps every {key} from its upstream file. Reality: {len(sd & su)} of {len(su)} carried over; missing {ex}.",
                        connects=(f"{up.label} → {down.label} (they share the '{key}' column)"
                                  + (f"; {down.label.split(' (')[0]} is older than {up.label.split(' (')[0]}, so it may simply be stale." if stale else ".")),
                        verify=f"Search {down.label.split(' (')[0]} for {key} {dropped[0]}" + (f"; it is at line {ln} of {up.label.split(' (')[0]}." if ln else "."),
                        severity=60 + min(len(dropped), 15), files=[up.label.split(" (")[0], down.label.split(" (")[0]],
                        investigate=f"Find the step that turns {up.label.split(' (')[0]} into {down.label.split(' (')[0]} and why it dropped these {key} values (filter, crash mid-loop, stale input).",
                        assumption=f"{down.label} should carry every {key} in {up.label}, with no filter by design."))
                if extra and len(extra) <= T["drop_max_share"] * len(sd):
                    ex = ", ".join(extra[:6]) + (f" and {len(extra) - 6} more" if len(extra) > 6 else "")
                    out.append(Finding("C5", QUESTION, f"{len(extra)} row{'s' if len(extra) != 1 else ''} with no source",
                        wrong=f"{down.label} has {len(extra)} {key} value{'s' if len(extra) != 1 else ''} that {up.label} doesn't: either added on purpose, or left over from an older run.",
                        how=f"No written rule. Reality: {ex} are only in the newer file.",
                        connects=f"{up.label} → {down.label}.",
                        verify=f"Search {up.label.split(' (')[0]} for {key} {extra[0]}.", severity=20,
                        files=[up.label.split(" (")[0], down.label.split(" (")[0]],
                        assumption=f"Rows in {down.label} that aren't in {up.label} are stale leftovers, not additions."))
    best: dict[str, Finding] = {}            # one upstream per downstream: the closest match
    rest = []
    for x in out:
        if x.status != DEFECT:
            rest.append(x)
            continue
        k = x.files[1]
        if k not in best or x.severity < best[k].severity:
            best[k] = x
    out = list(best.values()) + rest + _repeated_ids(f) + _totals_that_dont_add_up(f)
    if not out:
        if pairs == 0:
            return [Finding("C5", EMPTY, "dropped rows",
                            wrong=f"Not measured: {len(tables)} tables found, but no two share enough ids to be one stream.")]
        return [Finding("C5", PASS, f"dropped rows ({pairs} table pair{'s' if pairs != 1 else ''} compared)")]
    return out


# ---------------------------------------------------------------- placeholders

PH_DEFECT = re.compile(r"\{\{\s*[\w.\-]+\s*\}\}|(?-i:\bPLACEHOLDER\b)|\[placeholder[^\]]{0,40}\]|lorem ipsum|\[(?:MISSING|INSERT|TBD|TODO)[^\]]{0,40}\]|"
                       r"\[citation needed\]|(?-i:\[YOUR [A-Z][A-Z ]{1,30}\])|"
                       r"(?-i:\[(?:[A-Z]+ ){0,3}(?:NAME|GUEST|DATE|COMPANY|CLIENT|LINK|URL|EMAIL|TITLE|AMOUNT|PRICE|NUMBER|ADDRESS)(?: [A-Z]+){0,3}\])|"
                       r"<(?:missing|placeholder|insert[^>]{0,30})>|\bundefined\b|\bNaN\b", re.I)
PH_QUESTION = re.compile(r"\bTODO\b|\bTBD\b|\bFIXME\b|\bXXX\b|\bplaceholder\b")


def c6_placeholders(f: Folder) -> list[Finding]:
    out, checked = [], 0
    for p in f.files:
        if not f.in_scope(p) or not f.in_output_dir(p):
            continue
        e = f.ext(p)
        if e not in DATA | DOCS:
            continue
        try:
            if f.size(p) > TEXT_MAX:
                continue
        except OSError:
            continue
        t = f.text(p)
        if t is None:
            continue
        checked += 1
        hits, qs = [], []
        for i, line in enumerate(t.splitlines(), 1):
            m = PH_DEFECT.search(line)
            if m and e in DATA and m.group(0).lower() in ("nan", "undefined"):
                qs.append((i, m.group(0)))          # an empty value in a data file is ordinary; in a document it's a hole
            elif m and not (e == ".html" and "{{" in m.group(0) and "<script" in t[:200000].lower()):
                hits.append((i, m.group(0)))
            elif PH_QUESTION.search(line):
                qs.append((i, PH_QUESTION.search(line).group(0)))
        if hits:
            i, tok = hits[0]
            out.append(Finding("C6", DEFECT, "placeholder left in an output",
                wrong=f"{p.name} still contains '{tok}' {len(hits)} time{'s' if len(hits) != 1 else ''}: a reader or client will see a template hole, not content.",
                how=f"Rule: a finished output has no unfilled tokens or placeholders. Reality: line {i}: '{tok}'.",
                connects=_users(f, p), verify=f"Open {f.rel(p)} at line {i}.", severity=52, files=[f.rel(p)],
                investigate="Find the step that fills this template and which value it didn't get.",
                assumption=f"Tokens like '{tok}' in an output folder are unfilled placeholders."))
        elif qs:
            i, tok = qs[0]
            out.append(Finding("C6", QUESTION, "to-do note in an output",
                wrong=f"{p.name} has {len(qs)} '{tok}' note{'s' if len(qs) != 1 else ''}. Fine in a draft; a problem if this file ships.",
                how=f"No written rule. Reality: line {i}.", connects=_users(f, p),
                verify=f"Open {f.rel(p)} at line {i}.", severity=12, files=[f.rel(p)],
                assumption=f"Files under {Path(f.rel(p)).parent} are finished outputs, not drafts."))
    if not out:
        if checked == 0:
            return [Finding("C6", EMPTY, "placeholders in outputs",
                            wrong="Not measured: no folder here is named like an output folder (output, out, render, export, final...).")]
        return [Finding("C6", PASS, f"placeholders in outputs ({checked} files checked)")]
    return out


# ---------------------------------------------------------------- scope: changed / focus

def changed_scope(f: Folder, since_hours: float | None, use_git: bool) -> set[Path]:
    """Files git reports as changed or new (--changed) and files modified in the last N hours.
    Raises RuntimeError when --changed was asked for and git can't answer, so the scan never
    quietly covers nothing."""
    picked: set[Path] = set()
    if use_git:
        try:
            r = subprocess.run(["git", "-C", str(f.root), "status", "--porcelain", "-z", "--untracked-files=all"],
                               capture_output=True, timeout=30)
            top = subprocess.run(["git", "-C", str(f.root), "rev-parse", "--show-toplevel"],
                                 capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as ex:
            raise RuntimeError(f"git didn't run ({ex}). Use --since-hours instead.")
        if r.returncode != 0 or top.returncode != 0:
            raise RuntimeError("this folder isn't in a git repository, so --changed has nothing to go on. "
                               "Use --since-hours N instead.")
        root = Path(top.stdout.decode("utf-8", errors="replace").strip())
        items = r.stdout.decode("utf-8", errors="replace").split("\0")
        i = 0
        while i < len(items):
            entry = items[i]
            i += 1
            if len(entry) < 4:
                continue
            picked.add((root / entry[3:]).resolve())
            if entry[0] in "RC":          # a rename or copy: the next item is the old path
                i += 1
    if since_hours:
        cut = time.time() - since_hours * 3600
        for p in f.files:
            try:
                if f.mtime(p) >= cut:
                    picked.add(p.resolve())
            except OSError:
                pass
    return picked


def focus_scope(f: Folder, target: Path) -> tuple[set[Path], dict]:
    """The output, what it names, what names it, and same-stem siblings."""
    t = target.resolve()
    scope = {t}
    brief = {"target": f.rel(t), "names_it": [], "it_names": [], "siblings": [], "code_mentions": [], "doc_mentions": []}
    for src, line in f.referrers.get(t.name.lower(), []):
        scope.add(src.resolve())
        brief["names_it"].append(f"{f.rel(src)}:{line}")
    for line, r in f.refs.get(t, []) + f.refs.get(target, []):
        st, p = resolve(f, t, r)
        if p is not None:
            scope.add(p.resolve())
        brief["it_names"].append(f"line {line}: {r} ({'found' if st == 'ok' else st})")
    stem = t.stem.lower()
    for p in f.files:
        if p.resolve() != t and p.stem.lower().startswith(stem) and len(stem) >= 3:
            scope.add(p.resolve())
            brief["siblings"].append(f.rel(p))
    # who mentions it in code or docs: likely writers, readers and the rules for it
    pat = re.compile(re.escape(t.name) + "|" + re.escape(t.stem) + r"\b", re.I) if len(t.stem) >= 4 else re.compile(re.escape(t.name), re.I)
    for p in f.files:
        e = f.ext(p)
        if e not in CODE and e not in DOCS:
            continue
        txt = f.text(p)
        if not txt or not pat.search(txt):
            continue
        hits = [i for i, l in enumerate(txt.splitlines(), 1) if pat.search(l)][:5]
        (brief["code_mentions"] if e in CODE else brief["doc_mentions"]).append(f"{f.rel(p)}: lines {', '.join(map(str, hits))}")
    for k in ("names_it", "it_names", "siblings", "code_mentions", "doc_mentions"):
        brief[k] = brief[k][:15]
    return scope, brief


# ---------------------------------------------------------------- report

def default_out(root: Path) -> Path:
    base = Path(os.environ.get("TRACE_REPORTS") or (Path.home() / "trace_reports"))
    return base / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', root.name)[:40]}-{time.strftime('%Y%m%d-%H%M%S')}"


def build_md(f: Folder, findings: list[Finding], secs: float, opts, brief: dict | None) -> str:
    real = [x for x in findings if x.status in (DEFECT, QUESTION, CNR)]
    real.sort(key=rank, reverse=True)
    top, seen = [], set()
    for x in real:                      # one per check first, so the investigation covers different seams
        if x.status != QUESTION and x.check not in seen and len(top) < 3:
            top.append(x); seen.add(x.check)
    for x in real:
        if len(top) >= 3:
            break
        if x not in top and x.status != QUESTION:
            top.append(x)
    top = top or real[:3]
    counts = {s: sum(1 for x in findings if x.status == s) for s in (DEFECT, QUESTION, CNR, EMPTY, PASS)}
    L = [f"# Trace triage: {f.root.name}",
         "",
         f"Folder: `{f.root}`  ",
         f"Scanned {len(f.files)} files{' (stopped at the limit)' if f.truncated else ''} in {secs:.1f} s, zero tokens"
         + (f", skipping {f.skipped_dirs} folder{'s' if f.skipped_dirs != 1 else ''} for version control, old copies and hidden files" if f.skipped_dirs else "")
         + ". "
         f"Scope: {'focus on ' + brief['target'] if brief else ('changed files only' if f.scope is not None else 'whole folder')}.  ",
         f"Result: flagged {counts[DEFECT]} likely defect{'s' if counts[DEFECT] != 1 else ''} and {counts[QUESTION]} question{'s' if counts[QUESTION] != 1 else ''} to investigate; "
         f"{counts[CNR]} could not run, {counts[EMPTY]} not measured, {counts[PASS]} passed. "
         "A flag is a lead, not a verdict: the investigation confirms or drops each one.",
         ""]
    if top:
        L += ["## Investigate next (top " + str(len(top)) + ")", ""]
        for i, x in enumerate(top, 1):
            L.append(f"{i}. **{x.check} {x.title}**: {x.investigate or x.wrong} Files: {', '.join('`' + y + '`' for y in x.files[:3])}")
        L.append("")
    if real:
        L += ["## Findings", ""]
        shown = real[:12]
        for i, x in enumerate(shown, 1):
            L += ["```", x.card(i, len(real)), "```", ""]
        if len(real) > len(shown):
            L += [f"{len(real) - len(shown)} more findings are in triage.json. A whole-folder scan of a busy folder is noisy: "
                  "re-run with --focus <output> or on the pipeline's own subfolder.", ""]
    L += ["## What ran", ""]
    names = {"C1": "referenced files on disk", "C2": "empty or half-written files", "C3": "audio silence",
             "C4": "steps that never finished", "C5": "rows dropped between tables", "C6": "placeholders in outputs",
             "C7": "n8n wiring and hand-offs", "C8": "claimed vs recorded"}
    for c, nm in names.items():
        xs = [x for x in findings if x.check == c]
        if not xs:
            continue
        sts = [x.status for x in xs]
        if DEFECT in sts or QUESTION in sts or CNR in sts:
            bits = [f"{sts.count(s)} {LABEL[s].lower()}" for s in (DEFECT, QUESTION, CNR) if s in sts]
            L.append(f"- {c} · {nm}: " + ", ".join(bits))
        else:
            x = xs[0]
            L.append(f"- {c} · {LABEL[x.status]} · {x.title}" + (f": {x.wrong}" if x.status == EMPTY and x.wrong else ""))
    L.append("")
    assumed = []
    for x in real:
        if x.assumption and x.assumption not in assumed:
            assumed.append(x.assumption)
    if assumed:
        L += ["## Rules triage assumed (candidates for \"What I assumed\")", ""]
        for i, a in enumerate(assumed[:6], 1):
            L.append(f"{i}. {a} yes / no")
        L.append("")
    if brief:
        L += ["## Focus brief (for the investigation)", ""]
        for k, title in (("names_it", "Files that name it"), ("it_names", "Files it names"), ("siblings", "Same-name siblings"),
                         ("code_mentions", "Code that mentions it (likely writers and readers)"),
                         ("doc_mentions", "Documents that mention it (likely rules)")):
            L.append(f"- {title}: " + ("; ".join(brief[k]) if brief[k] else "none found"))
        L.append("")
    return "\n".join(L)


def merge_copies(findings: list[Finding]) -> list[Finding]:
    """The same fault found in two copies of a file (work/ and output/, say) is one finding, with the copy listed."""
    out, seen = [], {}
    for x in findings:
        if x.status not in (DEFECT, QUESTION) or not x.files:
            out.append(x)
            continue
        k = (x.check, x.status, x.title, x.how.replace(x.files[0], ""), Path(x.files[0]).name)
        if k in seen:
            first = seen[k]
            extra = [y for y in x.files if y not in first.files]
            if extra:
                first.files += extra[:1]
                base = first.verify.split(" Same fault in the copy:")[0].split(" Same fault in the copies:")[0]
                copies = [y for y in first.files if Path(y).name == Path(first.files[0]).name and y != first.files[0]]
                if copies:
                    first.verify = base + (" Same fault in the copy: " if len(copies) == 1 else " Same fault in the copies: ") + ", ".join(copies[:4]) + "."
            continue
        seen[k] = x
        out.append(x)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Trace triage: zero-token seam checks on a folder-based pipeline.")
    ap.add_argument("folder")
    ap.add_argument("--focus", help="one output file to investigate (scopes every check to it and its neighbours)")
    ap.add_argument("--changed", action="store_true", help="only files git reports as changed or new")
    ap.add_argument("--since-hours", type=float, help="only files modified in the last N hours")
    ap.add_argument("--out", help="report folder (default ~/trace_reports/<folder>-<time>)")
    ap.add_argument("--rules", help="JSON file of threshold overrides (keys as in DEFAULTS)")
    ap.add_argument("--no-audio", action="store_true")
    ap.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    opts = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    root = Path(opts.folder).expanduser()
    if not root.is_dir():
        print(f"Not a folder: {root}", file=sys.stderr)
        return 2
    T = dict(DEFAULTS)
    if opts.rules:
        T.update(json.loads(Path(opts.rules).read_text(encoding="utf-8")))
    t0 = time.time()
    f = Folder(root, opts)
    index_refs(f)
    brief = None
    if opts.focus:
        target = Path(opts.focus)
        if not target.is_absolute():
            target = (f.root / target) if (f.root / target).exists() else Path.cwd() / target
        if not target.exists():
            print(f"Focus file not found: {opts.focus}", file=sys.stderr)
            return 2
        f.scope, brief = focus_scope(f, target)
    elif opts.changed or opts.since_hours:
        try:
            f.scope = changed_scope(f, opts.since_hours, opts.changed)
        except RuntimeError as ex:
            print(f"--changed: {ex}", file=sys.stderr)
            return 2

    findings: list[Finding] = []
    for fn in (lambda: c1_missing_refs(f), lambda: c2_empty_partial(f), lambda: c3_audio(f, opts, T),
               lambda: c4_unfinished(f), lambda: c5_dropped_rows(f, T), lambda: c6_placeholders(f),
               lambda: c7_n8n(f), lambda: c8_claimed_vs_recorded(f)):
        try:
            findings += fn()
        except Exception as ex:    # a broken check reports could_not_run, never pass
            name = getattr(fn, "__name__", "check")
            findings.append(Finding("C?", CNR, "a check crashed", wrong=f"Not checked: {type(ex).__name__}: {ex}.",
                                    how="Triage bug, not a pipeline fault.", connects="", verify="Run again with the same folder and send the output to Trace.", severity=5))
    findings = merge_copies(findings)
    secs = time.time() - t0

    out_dir = Path(opts.out).expanduser() if opts.out else default_out(f.root)
    try:
        out_dir.resolve().relative_to(f.root)
        print("Refusing to write the report inside the scanned folder; pass --out somewhere else.", file=sys.stderr)
        return 2
    except ValueError:
        pass
    out_dir.mkdir(parents=True, exist_ok=True)
    md = build_md(f, findings, secs, opts, brief)
    payload = {"trace_triage": VERSION, "folder": str(f.root), "seconds": round(secs, 2), "files": len(f.files),
               "scope": "focus" if brief else ("changed" if f.scope is not None else "all"), "thresholds": T,
               "focus_brief": brief, "findings": [asdict(x) | {"rank": rank(x)} for x in sorted(findings, key=rank, reverse=True)]}
    (out_dir / "triage.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "triage.md").write_text(md, encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False) if opts.json else md)
    print(f"\nReport folder: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
