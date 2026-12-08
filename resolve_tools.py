"""Guarded tools for the source-resolution step (resolve_sources.py).

Everything the LLM can do to the files goes through the Toolbox below. The model never gets a shell, never writes a file
itself and cannot name a path: it names a file in the company folder, a candidate it fetched, or a URL. Each tool checks
its arguments, records the call, and returns a small JSON-able dict (or {"error": ...}).

Hard guards (enforced here, not by the prompt):
  - only the document kinds AR, CGS, NOM, REM; never an ASA report (VIR / AGM) of any year
  - years only inside the report's range (plus one year after the meeting year for searching announcements)
  - only https PDFs; at most MAX_PDF_MB; a URL already tried for the same kind and year is refused
  - a candidate the checker calls WRONG cannot be saved; a SUSPECT one needs a written reason
  - a file that is replaced or rejected is moved to <folder>\\_rejected\\ with a note, never deleted
  - file names are bare names matching <CODE>_<year>_<KIND>[_suffix].pdf inside the company folder
"""
import hashlib, io, json, os, re, shutil
from datetime import datetime
from pathlib import Path

KINDS = ("AR", "CGS", "NOM", "REM")
MAX_PDF_MB = 150
FILE_RX = re.compile(r"^([A-Z0-9]+)_(\d{4})_(AR|CGS|NOM|REM)(?:_[A-Za-z0-9\-]+)?\.pdf$")
BLOCKED_HOSTS = ("australianshareholders.com.au",)


def norm_text(s: str) -> str:
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-").replace(" ", " ")
    s = re.sub(r"-\s*\n\s*", "", s)             # hyphenated line breaks
    return re.sub(r"\s+", " ", s).strip().lower()


class Toolbox:
    def __init__(self, folder, code, rep, client, ctx, CS, pypdf, first_year, meeting_year, web_enabled=True, tried=None):
        self.folder = Path(folder)
        self.code = code.upper()
        self.rep = rep or {}
        self.client = client
        self.ctx = ctx or {}
        self.CS, self.pypdf = CS, pypdf
        self.first_year, self.meeting_year = int(first_year), int(meeting_year)
        self.web_enabled = web_enabled
        self.stage = self.folder / "_resolve" / "candidates"
        self.rejected = self.folder / "_rejected"
        self.tried = set(tried or [])             # (url, kind, year) already tried for this company
        self.candidates = {}
        self.calls = []              # every tool call: {"tool","args","ok"}
        self.changes = []            # every file change: {"action","file",...}
        self._pages = {}
        self._n = 0

    # ------------------------------------------------------------------ plumbing
    def _rec(self, tool, args, ok=True):
        self.calls.append({"tool": tool, "args": args, "ok": ok})

    def _err(self, tool, args, msg):
        self._rec(tool, args, False)
        return {"error": msg}

    def reset_session(self):
        self.calls, self.changes = [], []
        self.candidates = {}

    def called(self, tool, **match):
        for c in self.calls:
            if c["tool"] == tool and c["ok"] and all(c["args"].get(k) == v for k, v in match.items()):
                return True
        return False

    def calls_of(self, tool):
        return [c for c in self.calls if c["tool"] == tool and c["ok"]]

    def canonical(self, kind, year):
        return f"{self.code}_{int(year)}_{kind}.pdf"

    def _resolve(self, ref):
        """'file name in the company folder', 'cand:<id>' or 'rejected:<name>' -> Path or None."""
        ref = (ref or "").strip()
        if ref.startswith("cand:"):
            c = self.candidates.get(ref[5:])
            return Path(c["path"]) if c else None
        if ref.startswith("rejected:"):
            p = self.rejected / os.path.basename(ref[9:])
            return p if p.exists() else None
        if ref != os.path.basename(ref) or not FILE_RX.match(ref) or not ref.startswith(self.code + "_"):
            return None
        p = self.folder / ref
        return p if p.exists() else None

    def page_texts(self, path):
        path = Path(path)
        key = (str(path), path.stat().st_mtime_ns)
        if key not in self._pages:
            out = []
            try:
                rd = self.pypdf.PdfReader(str(path))
                for pg in rd.pages:
                    try:
                        out.append(pg.extract_text() or "")
                    except Exception:
                        out.append("")
            except Exception:
                out = []
            self._pages[key] = out
        return self._pages[key]

    def check(self, path, kind, year):
        """The deterministic checker, exactly as the Source Finder calls it."""
        if self.CS is None:
            return {"verdict": "not_checked", "reasons": ["the identity checker could not be loaded"], "warnings": [], "info": []}
        try:
            r = self.CS.check_file(str(path), kind, self.code, int(year), self.ctx.get("company_name"), None, False, self.pypdf, self.ctx)
            return r or {"verdict": "not_checked", "reasons": ["no result"], "warnings": [], "info": []}
        except Exception as e:
            return {"verdict": "suspect", "reasons": [f"internal error while checking: {e}"], "warnings": [], "info": []}

    @staticmethod
    def sha(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        return h.hexdigest()

    def _year_ok(self, y, extra_after=0):
        try:
            y = int(y)
        except Exception:
            return False
        return self.first_year - 1 <= y <= self.meeting_year + extra_after

    def _short(self, r):
        ex = (r or {}).get("extras") or {}
        keep = ("entity_found", "abn_match", "period_end_found", "period_ok", "doctype_guess", "contents_page_pdf",
                "remuneration_report_page_printed", "remuneration_report_located_by", "remuneration_report_pdf_page_found",
                "meeting_date")
        return {"verdict": (r or {}).get("verdict"), "reasons": ((r or {}).get("reasons") or [])[:5],
                "warnings": ((r or {}).get("warnings") or [])[:4], "checker_facts": {k: r.get(k, ex.get(k)) for k in keep if (k in r or k in ex)}}

    # ------------------------------------------------------------------ search / fetch
    def asx_list(self, year, contains="", limit=80):
        args = {"year": year, "contains": contains}
        if not self._year_ok(year, extra_after=1):
            return self._err("asx_list", args, f"year must be {self.first_year - 1} to {self.meeting_year + 1}")
        try:
            rows = self.client.search_announcements(self.code, int(year)) or []
        except Exception as e:
            return self._err("asx_list", args, f"ASX search failed: {e}")
        pat = None
        if contains:
            try:
                pat = re.compile(contains, re.I)
            except re.error:
                pat = re.compile(re.escape(contains), re.I)
        out = []
        for a in rows:
            h = a.get("headline", "")
            if pat and not pat.search(h):
                continue
            url = a.get("url") or a.get("documentUrl") or ""
            if url and not url.startswith("http"):
                url = "https://www.asx.com.au" + url
            out.append({"headline": h[:140], "size_kb": int((a.get("reported_size_bytes") or 0) / 1000), "url": url,
                        "already_tried": any(t[0] == url for t in self.tried)})
        self._rec("asx_list", args)
        lim = max(1, min(int(limit or 80), 150))
        return {"year": int(year), "total_announcements": len(rows), "matching": len(out), "shown": min(len(out), lim),
                "announcements": out[:lim],
                "note": "empty list with total 0 can mean ASX could not be reached; try again once" if not rows else ""}

    def fetch_candidate(self, url, kind, year):
        args = {"url": url, "kind": kind, "year": year}
        kind = (kind or "").upper()
        if kind not in KINDS:
            return self._err("fetch_candidate", args, f"kind must be one of {', '.join(KINDS)}")
        if not self._year_ok(year):
            return self._err("fetch_candidate", args, f"year must be {self.first_year - 1} to {self.meeting_year}")
        if not isinstance(url, str) or not url.lower().startswith("https://"):
            return self._err("fetch_candidate", args, "only https URLs are allowed")
        host = re.sub(r"^https://([^/:]+).*$", r"\1", url.lower())
        if any(host == b or host.endswith("." + b) for b in BLOCKED_HOSTS):
            return self._err("fetch_candidate", args, "ASA website documents are out of scope for this step")
        if (url, kind, int(year)) in self.tried:
            return self._err("fetch_candidate", args, f"this URL was already tried as {kind} {int(year)} (see candidates_tried); choose a different document")
        self.tried.add((url, kind, int(year)))
        try:
            data = self.client.fetch_pdf_bytes(url)
        except Exception as e:
            return self._err("fetch_candidate", args, f"download failed: {e}")
        if not data:
            return self._err("fetch_candidate", args, "download failed or returned nothing")
        if not data[:1024].lstrip().startswith(b"%PDF"):
            return self._err("fetch_candidate", args, "the download is not a PDF")
        if len(data) > MAX_PDF_MB * 1_000_000:
            return self._err("fetch_candidate", args, f"file larger than {MAX_PDF_MB} MB")
        self._n += 1
        cid = f"c{self._n}"
        self.stage.mkdir(parents=True, exist_ok=True)
        path = self.stage / f"{cid}_{self.code}_{int(year)}_{kind}.pdf"
        path.write_bytes(data)
        try:
            pages = len(self.pypdf.PdfReader(str(path)).pages)
        except Exception:
            pages = 0
        r = self.check(path, kind, year)
        txt = self.page_texts(path)
        self.candidates[cid] = {"path": str(path), "url": url, "kind": kind, "year": int(year), "pages": pages,
                                "size": len(data), "verdict": r.get("verdict"), "result": r}
        self._rec("fetch_candidate", args)
        return {"candidate_id": cid, "ref": f"cand:{cid}", "pages": pages, "size_mb": round(len(data) / 1e6, 1), **self._short(r),
                "first_page_text": (txt[0] if txt else "")[:400]}

    # ------------------------------------------------------------------ file actions
    def _quarantine_path(self, p, why):
        self.rejected.mkdir(parents=True, exist_ok=True)
        dst = self.rejected / f"{p.stem}.{datetime.now().strftime('%Y%m%d-%H%M%S')}{p.suffix}"
        shutil.move(str(p), str(dst))
        dst.with_suffix(".txt").write_text(f"moved from {p.name} on {datetime.now().isoformat(timespec='seconds')}\nreason: {why}\n", encoding="utf-8")
        return dst

    def quarantine_file(self, file, reason):
        args = {"file": file, "reason": reason}
        p = self._resolve(file)
        if p is None or p.parent != self.folder:
            return self._err("quarantine_file", args, "no such file in the company folder")
        if not reason or len(reason.strip()) < 10:
            return self._err("quarantine_file", args, "give a reason (10+ characters)")
        dst = self._quarantine_path(p, reason.strip())
        self.changes.append({"action": "quarantined", "file": p.name, "moved_to": dst.name, "reason": reason.strip()})
        self._rec("quarantine_file", args)
        return {"quarantined": p.name, "moved_to": f"_rejected/{dst.name}"}

    def save_candidate(self, candidate_id, reason=""):
        args = {"candidate_id": candidate_id, "reason": reason}
        c = self.candidates.get((candidate_id or "").replace("cand:", ""))
        if not c:
            return self._err("save_candidate", args, "unknown candidate_id (fetch it first)")
        if c["verdict"] == "wrong":
            return self._err("save_candidate", args, "the checker calls this document WRONG; it cannot be saved. Reject it and look for another.")
        if c["verdict"] != "confirmed" and len((reason or "").strip()) < 20:
            return self._err("save_candidate", args, "the checker did not confirm this document; give a written reason (20+ characters) for saving it, and be ready to back it with evidence quotes")
        name = self.canonical(c["kind"], c["year"])
        dst = self.folder / name
        superseded = None
        if dst.exists():
            if self.sha(dst) == self.sha(c["path"]):
                self._rec("save_candidate", args)
                return {"saved": name, "note": "identical file already in place", "verdict": c["verdict"]}
            superseded = self._quarantine_path(dst, f"superseded by candidate {candidate_id}")
            self.changes.append({"action": "quarantined", "file": name, "moved_to": superseded.name, "reason": f"superseded by candidate {candidate_id}"})
        shutil.copy2(c["path"], dst)
        self.changes.append({"action": "saved", "file": name, "kind": c["kind"], "year": c["year"], "url": c["url"],
                             "checker_verdict": c["verdict"], "reason": (reason or "").strip(), "sha256": self.sha(dst)})
        self._rec("save_candidate", args)
        return {"saved": name, "verdict": c["verdict"], "superseded_file_moved_to": (f"_rejected/{superseded.name}" if superseded else None)}

    def promote_fallback(self, file, reason):
        """Rename a fallback annual-report file (<CODE>_<year>_AR_<case>.pdf) to the canonical name."""
        args = {"file": file, "reason": reason}
        p = self._resolve(file)
        m = FILE_RX.match(file or "")
        if p is None or p.parent != self.folder or not m or m.group(3) != "AR" or file == self.canonical("AR", m.group(2)):
            return self._err("promote_fallback", args, "file must be a fallback annual report such as <CODE>_<year>_AR_<case>.pdf in the company folder")
        if len((reason or "").strip()) < 20:
            return self._err("promote_fallback", args, "give a written reason (20+ characters)")
        year = int(m.group(2))
        r = self.check(p, "AR", year)
        if r.get("verdict") == "wrong":
            return self._err("promote_fallback", args, "the checker calls this document WRONG; it cannot be promoted")
        dst = self.folder / self.canonical("AR", year)
        if dst.exists():
            q = self._quarantine_path(dst, f"replaced by accepted fallback {p.name}")
            self.changes.append({"action": "quarantined", "file": dst.name, "moved_to": q.name, "reason": f"replaced by accepted fallback {p.name}"})
        shutil.move(str(p), str(dst))
        self.changes.append({"action": "promoted", "file": dst.name, "from": p.name, "kind": "AR", "year": year,
                             "checker_verdict": r.get("verdict"), "reason": reason.strip(), "sha256": self.sha(dst)})
        self._rec("promote_fallback", args)
        return {"renamed": f"{p.name} -> {dst.name}", **self._short(r)}

    # ------------------------------------------------------------------ reading
    def pdf_info(self, file):
        args = {"file": file}
        p = self._resolve(file)
        if p is None:
            return self._err("pdf_info", args, "no such file (use a name in the company folder, 'cand:<id>' or 'rejected:<name>')")
        txt = self.page_texts(p)
        chars = sum(len(t.strip()) for t in txt)
        self._rec("pdf_info", args)
        return {"file": file, "pages": len(txt), "extractable_chars": chars,
                "looks_scanned": bool(txt) and chars / max(1, len(txt)) < 150, "page1": (txt[0] if txt else "")[:600].strip()}

    def pdf_read_pages(self, file, start, end=None, max_chars=6000):
        args = {"file": file, "start": start, "end": end}
        p = self._resolve(file)
        if p is None:
            return self._err("pdf_read_pages", args, "no such file")
        txt = self.page_texts(p)
        try:
            s = int(start)
            e = int(end or s)
        except Exception:
            return self._err("pdf_read_pages", args, "start and end must be page numbers")
        if s < 1 or s > len(txt) or e < s:
            return self._err("pdf_read_pages", args, f"pages are 1 to {len(txt)}")
        e = min(e, s + 3, len(txt))                  # at most 4 pages a call
        budget = max(500, min(int(max_chars or 6000), 9000))
        out, used = [], 0
        for i in range(s, e + 1):
            t = txt[i - 1].strip()
            take = t[: max(0, budget - used)]
            out.append({"page": i, "text": take, "truncated": len(take) < len(t)})
            used += len(take)
        self._rec("pdf_read_pages", args)
        return {"file": file, "total_pages": len(txt), "pages": out}

    def pdf_find(self, file, pattern, max_hits=15):
        args = {"file": file, "pattern": pattern}
        p = self._resolve(file)
        if p is None:
            return self._err("pdf_find", args, "no such file")
        try:
            rx = re.compile(pattern, re.I)
        except re.error as e:
            return self._err("pdf_find", args, f"bad regular expression: {e}")
        txt = self.page_texts(p)
        hits = []
        for i, t in enumerate(txt, 1):
            for m in rx.finditer(t):
                a, b = max(0, m.start() - 70), min(len(t), m.end() + 90)
                hits.append({"page": i, "snippet": re.sub(r"\s+", " ", t[a:b]).strip()})
                break                               # one hit per page keeps the list short
            if len(hits) >= max(1, min(int(max_hits or 15), 40)):
                break
        self._rec("pdf_find", args)
        return {"file": file, "total_pages": len(txt), "hit_pages": len(hits), "hits": hits}

    def recheck(self, file):
        args = {"file": file}
        p = self._resolve(file)
        if p is None:
            return self._err("recheck", args, "no such file")
        m = re.match(r"^(?:c\d+_)?[A-Z0-9]+_(\d{4})_(AR|CGS|NOM|REM)", p.name)
        if not m:
            return self._err("recheck", args, "cannot tell the kind and year from the name")
        r = self.check(p, m.group(2), int(m.group(1)))
        self._rec("recheck", args)
        return {"file": file, **self._short(r)}

    # ------------------------------------------------------------------ evidence
    def verify_quote(self, file, page, quote):
        """Is this quote really on that page (or elsewhere in the file)? Used by the harness, not offered to the model."""
        out = {"file": file, "page": page, "quote": (quote or "")[:300], "verified": False, "found_on_page": None}
        p = self._resolve(file)
        q = norm_text(quote)
        if p is None or len(q) < 12:
            out["why"] = "no such file" if p is None else "quote shorter than 12 characters"
            return out
        txt = [norm_text(t) for t in self.page_texts(p)]
        try:
            pg = int(page)
        except Exception:
            pg = None
        if pg and 1 <= pg <= len(txt) and q in txt[pg - 1]:
            out.update(verified=True, found_on_page=pg)
            return out
        for i, t in enumerate(txt, 1):
            if q in t:
                out.update(verified=True, found_on_page=i, why="quote exists but on a different page than stated")
                return out
        out["why"] = "quote not found in the file's text"
        return out


TOOL_SPECS = [
    ("asx_list", "List ASX announcements for the company in one calendar year (headline, size, URL). Use 'contains' (a regular expression, case-insensitive) to narrow the list, e.g. 'annual report|remuneration|notice of'. Years: the report's range plus one year after the meeting year.",
     {"type": "object", "properties": {"year": {"type": "integer"}, "contains": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["year"]}),
    ("fetch_candidate", "Download one PDF (https only) into a staging area and run the deterministic identity checker on it as the given kind and financial year. Returns a candidate_id, the verdict (confirmed/suspect/wrong) and the checker's reasons. Nothing is saved yet.",
     {"type": "object", "properties": {"url": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS)}, "year": {"type": "integer"}}, "required": ["url", "kind", "year"]}),
    ("save_candidate", "Save a fetched candidate under its standard name (<CODE>_<year>_<KIND>.pdf). Refused when the checker says WRONG. When the checker did not confirm it, a written reason of 20+ characters is required. A different file already in place is moved to _rejected, not deleted.",
     {"type": "object", "properties": {"candidate_id": {"type": "string"}, "reason": {"type": "string"}}, "required": ["candidate_id"]}),
    ("promote_fallback", "Accept a fallback annual report (a file named <CODE>_<year>_AR_<case>.pdf) by renaming it to <CODE>_<year>_AR.pdf. Needs a written reason of 20+ characters. Refused when the checker says WRONG.",
     {"type": "object", "properties": {"file": {"type": "string"}, "reason": {"type": "string"}}, "required": ["file", "reason"]}),
    ("quarantine_file", "Move a file in the company folder to _rejected (never deleted) because it is the wrong document. Needs a reason.",
     {"type": "object", "properties": {"file": {"type": "string"}, "reason": {"type": "string"}}, "required": ["file", "reason"]}),
    ("pdf_info", "Page count, whether the PDF has extractable text, and the start of page 1. 'file' is a name in the company folder, 'cand:<id>' for a fetched candidate, or 'rejected:<name>'.",
     {"type": "object", "properties": {"file": {"type": "string"}}, "required": ["file"]}),
    ("pdf_read_pages", "Read the text of PDF pages start..end (1-based PDF page numbers, at most 4 pages and about 6000 characters a call).",
     {"type": "object", "properties": {"file": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}, "max_chars": {"type": "integer"}}, "required": ["file", "start"]}),
    ("pdf_find", "Search the whole PDF for a regular expression (case-insensitive). Returns the pages where it occurs, with a short snippet of each.",
     {"type": "object", "properties": {"file": {"type": "string"}, "pattern": {"type": "string"}, "max_hits": {"type": "integer"}}, "required": ["file", "pattern"]}),
    ("recheck", "Run the deterministic identity checker again on a file in the company folder (or a candidate) and return its verdict and reasons.",
     {"type": "object", "properties": {"file": {"type": "string"}}, "required": ["file"]}),
]
