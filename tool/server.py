#!/usr/bin/env python3
"""latex-preview: an Overleaf-style side preview for any LaTeX project.

  serve   compile the document, recompile whenever a source file changes, and
          serve a viewer where the reader can highlight text or draw a box over
          anything (words, equations, plots) and attach a comment.
          Several documents can be served at once (--main a.tex b.tex); the
          viewer then shows one tab per document, each rebuilt live.
  inbox   print the comments waiting for Claude, with the source line each maps to.
  done    mark a comment done, with an optional reply shown in the viewer.
  status  print the last compile result.

All project state lives in <root>/.latex-preview/ (build files, comments.json,
crops/, events.log). The .tex files stay the only source of truth.
Standard library only. Needs latexmk and synctex (both ship with TeX Live).
"""
import argparse
import base64
import datetime
import glob
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_EXT = {".tex", ".bib", ".sty", ".cls", ".bst", ".bbx", ".cbx", ".tikz", ".pgf",
           ".png", ".jpg", ".jpeg", ".pdf", ".eps", ".svg", ".csv", ".dat"}
SKIP_DIRS = {".latex-preview", ".git", "node_modules", "__pycache__", "build", "out", "_minted"}


def tex_env():
    extra = ["/Library/TeX/texbin", "/opt/homebrew/bin", "/usr/local/bin"]
    extra += sorted(glob.glob("/usr/local/texlive/*/bin/*"), reverse=True)
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(extra) + os.pathsep + env.get("PATH", "")
    return env


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_VENDOR = None


def vendor_dir():
    """Where a local copy of PDF.js lives: vendor/ beside this file (PDF.js 3.11), else the old copy TeX Live
    ships (figput package), which the viewer uses only when it cannot reach the CDN."""
    global _VENDOR
    if _VENDOR is None:
        cands = [os.path.join(TOOL_DIR, "vendor")]
        cands += sorted(glob.glob("/usr/local/texlive/*/texmf-dist/doc/latex/figput/javascript"), reverse=True)
        cands += sorted(glob.glob("/opt/texlive/*/texmf-dist/doc/latex/figput/javascript"), reverse=True)
        cands += ["/usr/share/texlive/texmf-dist/doc/latex/figput/javascript",
                  "/usr/share/texmf/doc/latex/figput/javascript"]
        _VENDOR = next((d for d in cands if os.path.exists(os.path.join(d, "pdf.js"))
                        and os.path.exists(os.path.join(d, "pdf.worker.min.js"))), "")
    return _VENDOR


class Doc:
    """One LaTeX document: its main file, its build folder, and its compile state."""

    def __init__(self, ws, main, engine=None):
        self.ws = ws
        self.main = main
        if not os.path.isfile(self.main):
            sys.exit("main file not found: " + self.main)
        self.id = os.path.relpath(self.main, ws.root)      # stable name, used in the API and in comments
        self.title = os.path.basename(self.main)
        self.main_dir = os.path.dirname(self.main)
        self.job = os.path.splitext(os.path.basename(self.main))[0]
        self.build_dir = None                               # set by the workspace
        self.engine = engine or self.detect_engine()
        self.deps = []                                      # ids of documents this one reads labels from
        self.state = {"version": 0, "status": "starting", "errors": [], "pages": None,
                      "compiled_at": None, "seconds": None, "main": self.id, "engine": self.engine}

    # ---------- compile ----------
    def detect_engine(self):
        try:
            head = open(self.main, encoding="utf-8", errors="ignore").read(20000)
        except OSError:
            return "pdflatex"
        if re.search(r"\\usepackage(\[[^\]]*\])?\{(fontspec|unicode-math|xeCJK|polyglossia)\}", head):
            return "lualatex" if "luacode" in head or "luatexja" in head else "xelatex"
        return "pdflatex"

    def external_documents(self):
        """Folders and job names this document names in \\externaldocument{...} (xr package)."""
        try:
            text = open(self.main, encoding="utf-8", errors="ignore").read(400000)
        except OSError:
            return []
        text = "\n".join(re.sub(r"(?<!\\)%.*", "", ln) for ln in text.split("\n"))
        out = []
        for name in re.findall(r"\\externaldocument(?:\[[^\]]*\])*\{([^}]+)\}", text):
            name = re.sub(r"\.(tex|aux)$", "", name.strip())
            out.append((os.path.normpath(os.path.join(self.main_dir, os.path.dirname(name))), os.path.basename(name)))
        return out

    @property
    def pdf(self):
        return os.path.join(self.build_dir, self.job + ".pdf")

    def snapshot(self, cache=None):
        if cache is not None and self.main_dir in cache:
            return cache[self.main_dir]
        snap = {}
        for base, dirs, files in os.walk(self.main_dir):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            if base.count(os.sep) - self.main_dir.count(os.sep) > 4:
                dirs[:] = []
            for f in files:
                if os.path.splitext(f)[1].lower() in SRC_EXT:
                    p = os.path.join(base, f)
                    if p in self.ws.copied_pdfs:
                        continue  # a copied output, not a source
                    try:
                        snap[p] = os.stat(p).st_mtime_ns
                    except OSError:
                        pass
        if cache is not None:
            cache[self.main_dir] = snap
        return snap

    def compile(self):
        with self.ws.compile_lock:       # one LaTeX run at a time: documents may share a build folder
            self._compile()

    def _compile(self):
        ws = self.ws
        with ws.lock:
            self.state["status"] = "compiling"
            ws.write_state()
        flag = {"pdflatex": "-pdf", "xelatex": "-xelatex", "lualatex": "-lualatex"}[self.engine]
        outdir = os.path.relpath(self.build_dir, self.main_dir)  # relative: no spaces from parent folders
        cmd = ["latexmk", flag, "-synctex=1", "-interaction=nonstopmode", "-halt-on-error",
               "-file-line-error", "-outdir=" + outdir, os.path.basename(self.main)]
        if os.path.exists(self.pdf) and not os.path.exists(os.path.join(self.build_dir, self.job + ".synctex.gz")):
            cmd.insert(1, "-g")       # a PDF built elsewhere without SyncTeX: rebuild once so comments map to source lines
        t0 = time.time()
        before = os.stat(self.pdf).st_mtime_ns if os.path.exists(self.pdf) else None
        try:
            r = subprocess.run(cmd, cwd=self.main_dir, env=tex_env(), capture_output=True, text=True,
                               errors="replace", timeout=300)
            rc, out = r.returncode, r.stdout + "\n" + r.stderr
        except FileNotFoundError:
            rc, out = 127, "latexmk not found. Install TeX Live or MacTeX."
        except subprocess.TimeoutExpired:
            rc, out = 124, "Compile timed out after 300 seconds."
        errors, pages = [], None
        log = os.path.join(self.build_dir, self.job + ".log")
        logtext = open(log, encoding="utf-8", errors="replace").read() if os.path.exists(log) else ""
        m = re.search(r"Output written on .*?\((\d+) pages?", logtext.replace("\n", ""))
        if m:
            pages = int(m.group(1))
        if rc != 0:
            lines = logtext.split("\n")
            for i, ln in enumerate(lines):
                fm = re.match(r"^(\.?/?[^:\n]+\.\w+):(\d+): (.*)", ln)
                if fm:
                    errors.append({"file": fm.group(1), "line": int(fm.group(2)), "message": fm.group(3).strip()})
                elif ln.startswith("! "):
                    ctx = " ".join(x.strip() for x in lines[i:i + 3])
                    errors.append({"file": None, "line": None, "message": ctx[:300]})
            if not errors:
                tail = [x for x in out.strip().split("\n") if x.strip()][-3:]
                errors.append({"file": None, "line": None, "message": " ".join(tail)[:400]})
        after = os.stat(self.pdf).st_mtime_ns if os.path.exists(self.pdf) else None
        with ws.lock:
            if rc == 0 and after is not None:
                if after != before or self.state["version"] == 0:
                    self.state["version"] += 1
                self.state.update(status="ok", errors=[], pages=pages, compiled_at=now(),
                                  seconds=round(time.time() - t0, 1))
                if ws.copy_pdf:
                    try:
                        shutil.copy(self.pdf, os.path.join(self.main_dir, self.job + ".pdf"))
                    except OSError:
                        pass
            else:
                if after is not None and self.state["version"] == 0:
                    self.state["version"] = 1  # show the last good PDF if there is one
                self.state.update(status="error", errors=errors[:8], compiled_at=now(),
                                  seconds=round(time.time() - t0, 1))
            ws.write_state()

    def synctex(self, page, x_pt, y_pt):
        """Map a point on a PDF page (points from the top-left corner) to a source file and line."""
        try:
            r = subprocess.run(["synctex", "edit", "-o", "%d:%.2f:%.2f:%s" % (page, x_pt, y_pt, self.job + ".pdf")],
                               cwd=self.build_dir, env=tex_env(), capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return None
        fm, lm = re.search(r"^Input:(.*)$", r.stdout, flags=re.M), re.search(r"^Line:(\d+)$", r.stdout, flags=re.M)
        if not (fm and lm):
            return None
        path = os.path.normpath(os.path.join(self.build_dir, fm.group(1).strip()))
        if not os.path.exists(path):
            path = os.path.normpath(os.path.join(self.main_dir, fm.group(1).strip()))
        line = int(lm.group(1))
        src = None
        try:
            src = open(path, encoding="utf-8", errors="replace").read().split("\n")[line - 1].strip()[:240]
        except (OSError, IndexError):
            pass
        return {"file": os.path.relpath(path, self.ws.root), "line": line, "text": src}


class Workspace:
    """All documents served from one project folder, with one shared list of comments."""

    def __init__(self, root, mains, engine=None, copy_pdf=True):
        self.root = os.path.abspath(root)
        self.state_dir = os.path.join(self.root, ".latex-preview")
        self.crop_dir = os.path.join(self.state_dir, "crops")
        self.comments_file = os.path.join(self.state_dir, "comments.json")
        self.events_file = os.path.join(self.state_dir, "events.log")
        self.inbox_file = os.path.join(self.state_dir, "inbox.md")
        self.state_file = os.path.join(self.state_dir, "state.json")
        self.copy_pdf = copy_pdf
        self.lock = threading.RLock()
        self.compile_lock = threading.Lock()
        self.docs, self.copied_pdfs = [], set()
        jobs = {}
        for m in mains:
            m = m if os.path.isabs(m) else os.path.join(self.root, m)
            d = Doc(self, os.path.normpath(m), engine)
            if any(x.id == d.id for x in self.docs):
                continue
            # Documents share one build folder, so one can read another's .aux (xr package).
            # Two files with the same name in different folders get separate build folders.
            if d.job in jobs:
                d.build_dir = os.path.join(self.state_dir, "build-" + re.sub(r"[^A-Za-z0-9]+", "_", d.id))
            else:
                d.build_dir = os.path.join(self.state_dir, "build")
                jobs[d.job] = d
            self.docs.append(d)
            self.copied_pdfs.add(os.path.join(d.main_dir, d.job + ".pdf"))
        if not self.docs:
            sys.exit("no main file given")
        titles = [d.title for d in self.docs]
        for d in self.docs:
            if titles.count(d.title) > 1:
                d.title = d.id
            for folder, job in d.external_documents():
                for x in self.docs:
                    if x is not d and x.job == job and x.main_dir == folder:
                        d.deps.append(x.id)
        for d in self.docs:
            os.makedirs(d.build_dir, exist_ok=True)
        os.makedirs(self.crop_dir, exist_ok=True)
        open(self.events_file, "a").close()
        # Build order: a document that others read labels from is compiled first.
        self.order, left = [], list(self.docs)
        while left:
            ready = [d for d in left if all(i in [o.id for o in self.order] for i in d.deps)] or left[:1]
            self.order.append(ready[0])
            left.remove(ready[0])

    def doc(self, doc_id):
        if not doc_id:
            return self.docs[0]
        return next((d for d in self.docs if d.id == doc_id), None)

    def write_state(self):
        state = dict(self.docs[0].state)          # top level = first document (the layout older versions wrote)
        state["docs"] = [dict(d.state) for d in self.docs]
        tmp = self.state_file + ".tmp"
        json.dump(state, open(tmp, "w"), indent=1)
        os.replace(tmp, self.state_file)

    def read_state(self):
        """Fill in the compile state a running server last wrote (used by status, inbox, done)."""
        try:
            st = json.load(open(self.state_file))
        except (OSError, ValueError):
            return
        rows = st.get("docs") or [st]
        for d in self.docs:
            row = next((r for r in rows if r.get("main") == d.id), None)
            if row is None and len(rows) == 1 and len(self.docs) == 1:
                row = rows[0]
            if row:
                d.state.update({k: v for k, v in row.items() if k != "docs"})

    def watch(self):
        last = {}
        cache = {}
        for d in self.order:
            last[d.id] = d.snapshot(cache)
        for d in self.order:
            d.compile()
        while True:
            time.sleep(0.6)
            cache = {}
            changed = [d.id for d in self.order if d.snapshot(cache) != last[d.id]]
            if not changed:
                continue
            time.sleep(0.25)  # let a multi-file save settle
            cache = {}
            for d in self.order:
                last[d.id] = d.snapshot(cache)
            rebuilt = set()
            for d in self.order:
                if d.id in changed or any(i in rebuilt for i in d.deps):
                    v0 = d.state["version"]
                    d.compile()
                    if d.state["version"] != v0:
                        rebuilt.add(d.id)

    # ---------- comments ----------
    def load(self):
        if not os.path.exists(self.comments_file):
            return {"next": 1, "comments": []}
        try:
            return json.load(open(self.comments_file))
        except (OSError, ValueError):
            return {"next": 1, "comments": []}

    def save(self, data):
        tmp = self.comments_file + ".tmp"
        json.dump(data, open(tmp, "w"), indent=1, ensure_ascii=False)
        os.replace(tmp, self.comments_file)

    def comments_version(self):
        try:
            return os.stat(self.comments_file).st_mtime_ns
        except OSError:
            return 0

    def add_comment(self, body):
        d = self.doc(body.get("doc") or "") or self.docs[0]
        with self.lock:
            data = self.load()
            cid = data["next"]
            data["next"] = cid + 1
            rects = body.get("rects") or []
            page = int(body.get("page", 1))
            source = None
            if rects and body.get("page_w") and body.get("page_h"):
                r0 = rects[0]
                x = (r0["x"] + min(r0["w"], 0.02)) * float(body["page_w"])
                y = (r0["y"] + r0["h"] / 2.0) * float(body["page_h"])
                source = d.synctex(page, x, y)
            crop = None
            if body.get("crop", "").startswith("data:image/png;base64,"):
                crop = os.path.join(self.crop_dir, "%d.png" % cid)
                open(crop, "wb").write(base64.b64decode(body["crop"].split(",", 1)[1]))
                crop = os.path.relpath(crop, self.root)
            c = {"id": cid, "status": "open", "kind": body.get("kind", "text"), "doc": d.id, "page": page,
                 "rects": rects, "text": (body.get("text") or "").strip()[:2000],
                 "note": (body.get("note") or "").strip(), "source": source, "crop": crop, "created": now(),
                 "version": d.state["version"], "reply": None}
            data["comments"].append(c)
            self.save(data)
            return c

    def update_comment(self, cid, patch):
        with self.lock:
            data = self.load()
            for c in data["comments"]:
                if c["id"] == cid:
                    for k in ("note", "status", "reply"):
                        if k in patch:
                            c[k] = patch[k]
                    self.save(data)
                    return c
        return None

    def delete_comment(self, cid):
        with self.lock:
            data = self.load()
            keep = [c for c in data["comments"] if c["id"] != cid]
            if len(keep) != len(data["comments"]):
                data["comments"] = keep
                self.save(data)
                crop = os.path.join(self.crop_dir, "%d.png" % cid)
                if os.path.exists(crop):
                    os.remove(crop)
                return True
        return False

    def send(self):
        with self.lock:
            data = self.load()
            ids = []
            for c in data["comments"]:
                if c["status"] == "open":
                    c["status"] = "sent"
                    c["sent_at"] = now()
                    ids.append(c["id"])
            if ids:
                self.save(data)
            self.write_inbox(data)
            if ids:
                with open(self.events_file, "a") as f:
                    f.write("SENT %s %d comment%s: #%s\n" % (now(), len(ids), "" if len(ids) == 1 else "s",
                                                             ", #".join(str(i) for i in ids)))
            return ids

    def write_inbox(self, data=None):
        data = data or self.load()
        open(self.inbox_file, "w", encoding="utf-8").write(format_inbox(self, data))


def format_inbox(ws, data, include_open=False):
    want = ("sent", "open") if include_open else ("sent",)
    rows = [c for c in data["comments"] if c["status"] in want]
    many = len(ws.docs) > 1
    out = ["# Comments waiting for Claude (%d)" % len(rows), ""]
    for d in ws.docs:
        out.append("Document: %s   Compile: %s, %s pages" % (d.id, d.state.get("status"), d.state.get("pages")))
    out.append("")
    for c in rows:
        src = c.get("source") or {}
        where = ("%s  page %d" % (c.get("doc") or ws.docs[0].id, c["page"])) if many else "page %d" % c["page"]
        out.append("## #%d  [%s]  %s  (%s)" % (c["id"], c["status"], where, c["kind"]))
        out.append("Comment: " + (c["note"] or "(no text)"))
        if c.get("text"):
            out.append("Highlighted: " + c["text"].replace("\n", " ")[:600])
        if src:
            out.append("Source: %s:%s   %s" % (src.get("file"), src.get("line"), src.get("text") or ""))
        if c.get("crop"):
            out.append("Image of the highlighted area: " + os.path.join(ws.root, c["crop"]))
        out.append("")
    if not rows:
        out.append("Nothing waiting.")
    return "\n".join(out) + "\n"


class Handler(http.server.BaseHTTPRequestHandler):
    ws = None
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 30_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _where(self):
        u = urllib.parse.urlsplit(self.path)
        return u.path, (urllib.parse.parse_qs(u.query).get("doc") or [""])[0]

    def do_GET(self):
        ws = self.ws
        path, doc_id = self._where()
        if path in ("/", "/index.html"):
            return self._send(200, open(os.path.join(TOOL_DIR, "viewer.html"), "rb").read(), "text/html; charset=utf-8")
        if path == "/pdf":
            d = ws.doc(doc_id)
            if d is None or not os.path.exists(d.pdf):
                return self._send(404, {"error": "no pdf yet"})
            return self._send(200, open(d.pdf, "rb").read(), "application/pdf")
        if path == "/api/state":
            d = ws.doc(doc_id) or ws.docs[0]      # an unknown name falls back to the first document
            with ws.lock:
                s = dict(d.state)
                s["docs"] = [{"id": x.id, "title": x.title, "status": x.state["status"],
                              "version": x.state["version"], "pages": x.state["pages"]} for x in ws.docs]
            s["comments_version"] = ws.comments_version()
            try:   # a Claude session that is listening touches this file every few seconds
                s["listening"] = time.time() - os.stat(os.path.join(ws.state_dir, "listening")).st_mtime < 20
            except OSError:
                s["listening"] = False
            s["doc"] = d.id
            s["title"] = d.title
            s["root"] = os.path.basename(ws.root)
            return self._send(200, s)
        if path == "/api/comments":
            return self._send(200, ws.load()["comments"])
        if path in ("/vendor/pdf.js", "/vendor/pdf.worker.min.js"):
            f = os.path.join(vendor_dir(), os.path.basename(path)) if vendor_dir() else ""
            if f and os.path.exists(f):
                return self._send(200, open(f, "rb").read(), "application/javascript")
            return self._send(404, {"error": "no local pdf.js"})
        m = re.match(r"^/crop/(\d+)\.png$", path)
        if m:
            f = os.path.join(ws.crop_dir, m.group(1) + ".png")
            if os.path.exists(f):
                return self._send(200, open(f, "rb").read(), "image/png")
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        ws = self.ws
        path, doc_id = self._where()
        if path == "/api/comments":
            body = self._body()
            body.setdefault("doc", doc_id)
            return self._send(200, ws.add_comment(body))
        m = re.match(r"^/api/comments/(\d+)$", path)
        if m:
            c = ws.update_comment(int(m.group(1)), self._body())
            return self._send(200 if c else 404, c or {"error": "no such comment"})
        if path == "/api/send":
            return self._send(200, {"sent": ws.send()})
        if path == "/api/recompile":
            d = ws.doc(doc_id) or ws.docs[0]
            threading.Thread(target=d.compile, daemon=True).start()
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        m = re.match(r"^/api/comments/(\d+)$", self._where()[0])
        if m and self.ws.delete_comment(int(m.group(1))):
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


def find_main(root):
    cands = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if f.endswith(".tex"):
                p = os.path.join(base, f)
                try:
                    if "\\documentclass" in open(p, encoding="utf-8", errors="ignore").read(6000):
                        cands.append(p)
                except OSError:
                    pass
    return cands


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "inbox", "done", "status"):
        s = sub.add_parser(name)
        s.add_argument("--root", default=os.getcwd(), help="project folder (state goes in <root>/.latex-preview)")
        s.add_argument("--main", nargs="+", help="main .tex file(s), absolute or relative to --root; "
                                                 "several files give one tab each in the viewer")
        if name == "serve":
            s.add_argument("--port", type=int, default=8931)
            s.add_argument("--engine", choices=["pdflatex", "xelatex", "lualatex"])
            s.add_argument("--no-copy", action="store_true", help="do not copy the PDF next to the .tex file")
        if name == "inbox":
            s.add_argument("--all", action="store_true", help="also list comments not yet sent")
        if name == "done":
            s.add_argument("id", type=int)
            s.add_argument("--reply", default=None, help="one line shown to the reader under the comment")
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    mains = a.main
    if not mains:
        state = os.path.join(root, ".latex-preview", "state.json")
        if os.path.exists(state):
            try:
                st = json.load(open(state))
            except (OSError, ValueError):
                st = {}
            mains = [d.get("main") for d in st.get("docs") or [] if d.get("main")] or \
                    ([st["main"]] if st.get("main") else None)
        if not mains:
            cands = find_main(root)
            if len(cands) != 1:
                sys.exit("pass --main; candidates: " + ", ".join(os.path.relpath(c, root) for c in cands))
            mains = cands
    ws = Workspace(root, mains, getattr(a, "engine", None), not getattr(a, "no_copy", False))
    if a.cmd == "serve":
        Handler.ws = ws
        threading.Thread(target=ws.watch, daemon=True).start()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
        srv.daemon_threads = True
        print("latex-preview: %s  ->  http://localhost:%d" % (", ".join(d.id for d in ws.docs), a.port), flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    ws.read_state()
    if a.cmd == "status":
        for d in ws.docs:
            s = d.state
            print("%s: %s, %s pages, compiled %s (%ss)" % (s.get("main"), s.get("status"), s.get("pages"),
                                                          s.get("compiled_at"), s.get("seconds")))
            for e in s.get("errors") or []:
                print("  error %s:%s  %s" % (e.get("file"), e.get("line"), e.get("message")))
    elif a.cmd == "inbox":
        print(format_inbox(ws, ws.load(), include_open=a.all), end="")
    elif a.cmd == "done":
        patch = {"status": "done"}
        if a.reply is not None:
            patch["reply"] = a.reply
        c = ws.update_comment(a.id, patch)
        ws.write_inbox()
        print("marked #%d done" % a.id if c else "no comment #%d" % a.id)


if __name__ == "__main__":
    main()
