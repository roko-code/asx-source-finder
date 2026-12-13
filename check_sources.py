#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sources.py - decide, from a PDF's own content and local checks only
(no network, no LLM), whether a downloaded file is the document it is meant to
be for an ASX company's FY pack.  Implements check_sources_SPEC.md (v1) plus the
coordinator additions (encrypted PDFs, 'For personal use only' watermark, ASX
cover-letter wrappers).

    python check_sources.py --file PATH --code TCL --kind AR|NOM|CGS|APPENDIX_4G --year 2026
           [--company-name "Transurban"] [--fy-end-month 6] [--fast] [--json]
    python check_sources.py --folder inputs\\TCL --code TCL --year 2026 [...]

ABN identity evidence (additive, conservative): --abn 11digits, --abn-alt "d;d;...", --registry company_registry.csv
(default reference/company_registry_seed.csv next to this script; "--registry none" switches it off).  The registry row
for --code supplies --company-name, --abn and --abn-alt unless given on the command line.

Exit codes: 0 all confirmed, 1 any suspect, 4 any wrong, 2 missing dependency /
usage error, 3 held-out guard (VIR / AGM material with year >= --year).

Python 3.9+, stdlib plus pypdf.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import sys
import time
import unicodedata

EXIT_OK, EXIT_SUSPECT, EXIT_USAGE, EXIT_GUARD, EXIT_WRONG = 0, 1, 2, 3, 4

KINDS = ("AR", "NOM", "CGS", "APPENDIX_4G", "REM")
HELD_OUT_KINDS = ("VIR", "AGM")
KIND_ALIASES = {"4G": "APPENDIX_4G", "APPENDIX4G": "APPENDIX_4G", "REMUNERATION": "REM", "REMREPORT": "REM"}

SCAN_BUDGET_SECONDS = 45.0  # cap for the optional full-text section-start scan

# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------

_WATERMARK_RE = re.compile(r"for\s+personal\s+use\s+only", re.I)


_SEG_WORDS = re.compile(r"(annual|report|remuneration|corporate|governance|statement|directors|financial|notice|meeting|general|"
                        r"extraordinary|appendix|half|year|results|limited|holdings|group|contents|shareholder|information|review)", re.I)


def _despace_line(line):
    """Undo letter-spacing ('G U Z M A N  Y  G O M E Z') on one line."""
    st = line.strip()
    if len(st) < 7:
        return line
    toks = st.split()
    singles = sum(1 for t in toks if len(t) == 1)
    if len(toks) < 5 or singles < 0.7 * len(toks):
        return line
    groups = re.split(r" {2,}|\t+", st)
    if len(groups) > 1:
        out = []
        for g in groups:
            gt = g.split(" ")
            out.append("".join(gt) if all(len(t) == 1 for t in gt) else g)
        return " ".join(out)
    joined = "".join(toks)
    return flat(_SEG_WORDS.sub(r" \1 ", joined)) if re.search(r"[A-Za-z]", joined) else joined


def _join_glyph_lines(lines):
    """Join runs of single-letter lines (glyph-by-glyph placed text); blank lines inside a run are word gaps."""
    out = []
    i = 0
    while i < len(lines):
        if len(lines[i].strip()) == 1 and lines[i].strip().isalpha():
            j = i
            buf = []
            while j < len(lines) and (len(lines[j].strip()) == 0 or (len(lines[j].strip()) == 1 and lines[j].strip().isalpha())):
                buf.append(lines[j].strip())
                j += 1
            letters = [b for b in buf if b]
            if len(letters) >= 4:
                words, cur = [], ""
                for b in buf:
                    if b == "":
                        if cur:
                            words.append(cur)
                            cur = ""
                    else:
                        cur += b
                if cur:
                    words.append(cur)
                # row boundaries are lost between glyph runs: split on known report words
                joined = flat(" ".join(_SEG_WORDS.sub(r" \1 ", w) if len(w) > 8 else w for w in words))
                out.append(joined)
                i = j
                continue
        out.append(lines[i])
        i += 1
    return out


def norm_text(s):
    """Normalise extracted text but keep line structure."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    s = s.replace("\x00", "").replace("­", "").replace(" ", " ")
    s = re.sub("[‘’ʼ`´]", "'", s)
    s = re.sub("[“”]", '"', s)
    s = re.sub("[‐-―−]", "-", s)
    s = _WATERMARK_RE.sub(" ", s)
    s = "\n".join(_despace_line(ln) for ln in _join_glyph_lines(s.split("\n")))
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def flat(s):
    return re.sub(r"\s+", " ", s or "").strip()


def squeeze(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def squeeze_noyear(s):
    """squeeze() with a year label removed from a title: 'Notice of FY2026 Annual General Meeting' -> noticeofannualgeneralmeeting"""
    return re.sub(r"(?:fy)?20\d\d|fy\d\d(?=annual|agm|general|meeting)", "", squeeze(s))


def rx(pattern, flags=re.I):
    return re.compile(pattern, flags)


# ---------------------------------------------------------------------------
# dates
# ---------------------------------------------------------------------------

MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
MONTH_RE = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
            r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
WEEKDAY_RE = (r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
              r"mon|tues?|wed|weds|thurs?|thu|fri|sat|sun)")
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_DATE_DMY = rx(r"(?:(?P<wd>\b" + WEEKDAY_RE + r")\.?,?\s+(?:the\s+)?)?"
               r"\b(?P<d>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m>" + MONTH_RE + r")\b\.?,?\s*(?P<y>(?:19|20)\d\d)\b")
_DATE_MDY = rx(r"(?:(?P<wd>\b" + WEEKDAY_RE + r")\.?,?\s+)?"
               r"\b(?P<m>" + MONTH_RE + r")\b\.?\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<y>(?:19|20)\d\d)\b")
_WD_AFTER = rx(r"^\s*[\(,\-]?\s*(?P<wd>" + WEEKDAY_RE + r")\b\)?")


def weekday_index(word):
    w = word.lower()[:3]
    return {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}.get(w)


def find_dates(text):
    """Return list of dicts {start,end,date,raw,wd,wd_pos}. Date may be None when invalid."""
    out = []
    taken = []
    for rg in (_DATE_DMY, _DATE_MDY):
        for m in rg.finditer(text):
            s, e = m.start(), m.end()
            if any(not (e <= a or s >= b) for a, b in taken):
                continue
            taken.append((s, e))
            try:
                dt = _dt.date(int(m.group("y")), MONTHS[m.group("m").lower()[:3]], int(m.group("d")))
            except ValueError:
                dt = None
            wd = m.group("wd")
            wd_where = "before" if wd else None
            if not wd:
                ma = _WD_AFTER.match(text[e:e + 25])
                if ma:
                    wd = ma.group("wd")
                    wd_where = "after"
            # the raw printed text of the date part only
            raw = flat(text[s:e])
            out.append({"start": s, "end": e, "date": dt, "raw": raw, "wd": wd, "wd_where": wd_where})
    out.sort(key=lambda d: d["start"])
    return out


def last_day_of_month(d):
    nxt = (d.replace(day=28) + _dt.timedelta(days=4)).replace(day=1)
    return (nxt - _dt.timedelta(days=1)).day


_TIME_RE = rx(r"\b(?P<h>\d{1,2})(?:[.:](?P<mi>\d{2}))?\s*(?P<ap>a\.?m\.?|p\.?m\.?)(?![a-z])"
              r"(?:\s*\(?(?P<tz>[A-Z]{3,5}|[A-Za-z]+\s+time)\)?)?", 0)
_TIME_RE_CI = rx(r"\b(?P<h>\d{1,2})(?:[.:](?P<mi>\d{2}))?\s*(?P<ap>a\.?m\.?|p\.?m\.?)(?![a-z])"
                 r"(?:\s*\(?(?P<tz>[A-Z]{3,5}|[A-Za-z]+\s+time)\)?)?")
_TIME24_RE = rx(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b")


def find_time(text, allow24=False):
    for m in _TIME_RE_CI.finditer(text):
        h = int(m.group("h"))
        if 1 <= h <= 12:
            raw = flat(m.group(0)).rstrip(".,;")
            tz = m.group("tz")
            # tz group is case-insensitive here; keep only if it looks like a zone
            if tz and not (tz.isupper() or tz.lower().endswith(" time")):
                raw = flat(text[m.start():m.end() - len(tz)]).rstrip(" (")
            return raw
    if allow24:
        m = _TIME24_RE.search(text)
        if m:
            return m.group(0)
    return None


# ---------------------------------------------------------------------------
# PDF access
# ---------------------------------------------------------------------------

class Doc:
    """Lazy page-text access to a PDF via pypdf."""

    def __init__(self, path, pypdf):
        self.path = path
        self.pypdf = pypdf
        self.reader = None
        self.pages = None
        self.encrypted = False
        self.decrypt_ok = None
        self.error = None
        self._cache = {}
        self._raw = {}
        self.page_errors = 0

    def open(self):
        try:
            self.reader = self.pypdf.PdfReader(self.path, strict=False)
        except Exception as e:  # noqa: BLE001
            self.error = "cannot open: %s" % _short(e)
            return
        try:
            self.encrypted = bool(self.reader.is_encrypted)
        except Exception:  # noqa: BLE001
            self.encrypted = False
        if self.encrypted:
            try:
                res = self.reader.decrypt("")
                # pypdf PasswordType: NOT_DECRYPTED = 0, USER_PASSWORD = 1, OWNER_PASSWORD = 2
                self.decrypt_ok = bool(int(res)) if res is not None else False
            except Exception as e:  # noqa: BLE001
                self.decrypt_ok = False
                self.error = "decrypt failed: %s" % _short(e)
        try:
            if self.encrypted and not self.decrypt_ok:
                self.pages = None
            else:
                self.pages = len(self.reader.pages)
        except Exception as e:  # noqa: BLE001
            self.pages = None
            self.error = self.error or ("cannot read page tree: %s" % _short(e))

    def layout_text(self, i):
        """Layout-mode text of page i (columns kept on one line); '' when unsupported/failed."""
        key = ("L", i)
        if key in self._cache:
            return self._cache[key]
        t = ""
        if self.pages and 0 <= i < self.pages and not (self.encrypted and not self.decrypt_ok):
            try:
                t = self.reader.pages[i].extract_text(extraction_mode="layout") or ""
            except Exception:  # noqa: BLE001
                t = ""
        t = norm_text(t)
        self._cache[key] = t
        return t

    def text(self, i):
        """Normalised text of page i (0-based); '' on failure."""
        if i in self._cache:
            return self._cache[i]
        t = ""
        if self.pages and 0 <= i < self.pages and not (self.encrypted and not self.decrypt_ok):
            try:
                t = self.reader.pages[i].extract_text() or ""
            except Exception:  # noqa: BLE001
                self.page_errors += 1
                t = ""
        t = norm_text(t)
        self._cache[i] = t
        return t


def _short(e):
    s = "%s: %s" % (type(e).__name__, e)
    return flat(s)[:160]


# ---------------------------------------------------------------------------
# entity matching
# ---------------------------------------------------------------------------

_LEGAL_SUFFIX = rx(r"\b(?:limited|ltd\.?|pty\.?|plc|inc\.?|corporation|corp\.?|n\.?l\.?|co\.?)\s*$")
_GROUP_SUFFIX = rx(r"\b(?:group|holdings?|trust)\s*$")


def name_variants(company_name):
    if not company_name:
        return []
    if " | " in company_name:      # 1.2.7: "CURRENT NAME | FORMER NAME": documents lodged before a rename carry the former name
        out = []
        for part in company_name.split(" | "):
            for v in name_variants(part):
                if v not in out:
                    out.append(v)
        return out
    n = norm_text(company_name)
    n = n.replace("&", " and ")
    n = flat(re.sub(r"[^\w\s']", " ", n, flags=re.U))
    variants = [n]
    core = n
    core = re.sub(r"^the\s+", "", core, flags=re.I)
    for _ in range(3):
        c2 = _LEGAL_SUFFIX.sub("", core).strip()
        if c2 == core:
            break
        core = c2
    if core and core not in variants:
        variants.append(core)
    c3 = _GROUP_SUFFIX.sub("", core).strip()
    if c3 and c3 not in variants and len(c3) >= 4:
        variants.append(c3)
    # "Auckland International Airport Limited" calls itself "Auckland Airport": also accept the name without "International"
    # (only when two or more words remain, so a bare "International" or "X International" is never reduced to one word)
    c4 = flat(re.sub(r"\binternational\b", " ", core, flags=re.I))
    if c4 and c4 != core and len(c4.split()) >= 2 and len(c4) >= 4 and c4 not in variants:
        variants.append(c4)
    return [v for v in variants if len(v) >= 4]


def _name_regex(v):
    parts = [(r"(?:and|&)" if w.lower() == "and" else re.escape(w)) for w in v.split()]
    return rx(r"(?<![A-Za-z0-9])" + r"[\s\-]+".join(parts) + r"(?![A-Za-z0-9])")


_ASX_CODES_RE = rx(r"\bASX\s*(?:code|codes|ticker|tickers)?\s*[:\-]\s*\(?\s*"
                   r"((?:[A-Z][A-Z0-9]{2,3})(?:\s*(?:,|/|&|and)\s*[A-Z][A-Z0-9]{2,3})*)", 0)
_ASX_CODES_RE2 = rx(r"\((?:ASX|Australian Securities Exchange)\s*[:\-]?\s*([A-Z][A-Z0-9]{2,3}(?:\s*(?:,|/|&|and)\s*[A-Z][A-Z0-9]{2,3})*)\)", 0)
_ASX_AFTER_RE = re.compile(r"\s*[\(\[,\-|]*\s*(?:ASX|Australian Securities Exchange)\s*(?:code|ticker|codes)?\s*[:\-]?\s*"
                           r"([A-Z][A-Z0-9]{1,4}(?:\s*(?:,|/|&|and)\s*[A-Z][A-Z0-9]{1,4})*)")
_NAME_LINE_RE = re.compile(
    r"((?:The\s+)?[A-Z][\w&'.\-]*(?:\s+(?:[A-Z&][\w&'.\-]*|of|and|for|the|y|de|la|van|von|du)){0,6}\s+"
    r"(?i:Limited|Ltd\.?|Fund|Trust|plc|Holdings|Corporation|Investments|Partners|Management|Capital|Group|Pty Ltd|Pty Limited))\b")
_DECLARED_ENTITY_RE = rx(r"name\s+of\s+(?:entity|company|registrant|listed\s+entity)\s*:?\s*\n?\s*([^\n]{3,100})")

# suffixes that may follow the target name and still denote the same entity; "Pty", "Trust", "Fund", "Finance",
# "Infrastructure", "Capital" etc. are deliberately NOT here: they make a longer (different) entity name.
_LEGAL_SET = {"limited", "ltd", "group", "holdings", "holding", "plc", "nl", "corporation", "corp", "inc", "co"}
_STOP_SET = {"annual", "report", "corporate", "notice", "appendix", "financial", "full", "half", "year", "results",
             "statement", "directors", "director's", "directors'", "remuneration", "interim", "sustainability", "integrated",
             "investor", "preliminary", "concise", "presentation", "governance", "asx", "abn", "acn", "fy", "the",
             "and", "of", "for", "to", "is", "are", "was", "will", "has", "have", "today", "announces", "announcement",
             "release", "ending", "ended", "key", "name", "principles", "recommendations", "agm", "general",
             "extraordinary", "scheme", "meeting", "market", "update", "quarterly", "quarter", "dividend", "chair",
             "chairman", "ceo", "managing", "operating", "review", "highlights", "contents", "our", "this", "page"}
_CONT_NOUN_RE = re.compile(r"^(?:trust|fund|funds|private|asia|asian|international|global|investments?|infrastructure|property|"
                           r"credit|income|resources|energy|pacific|ventures?|capital|finance|financial\s+services)\b", re.I)
_LABEL_PREFIX_RE = rx(r"^\s*(?:name\s+of\s+(?:the\s+)?(?:listed\s+)?(?:entity|company|registrant)|company|entity|from|issuer|"
                      r"registrant|lodged\s+by|re|subject|to|entity\s+name)\s*[:\-]\s*")
_LEADING_VERBS_RE = re.compile(r"^(?:(?:Includes?|Including|Managed\s+by|Issued\s+by|Presented\s+by|Prepared\s+by|Responsible\s+Entity|"
                               r"Responsible\s+Entity\s+for|Trustee\s+for|Related|Subsidiary|Our|Each|Both|The|Total|This)\s+)+")
_GENERIC_NAMES = {"group", "company", "trust", "fund", "entity", "board", "limited", "holdings", "partners", "management",
                  "capital", "investments", "corporation", "asx", "asx limited", "company asx limited", "the group",
                  "total group", "the company", "the trust", "the fund", "consolidated group", "total", "parent entity",
                  "australian securities exchange", "australian securities exchange limited"}


def pre_is_clean(pre):
    """True if the text before a name/code on its line looks like a heading, not a prose sentence."""
    pre = _LABEL_PREFIX_RE.sub("", pre)
    for tok in re.findall(r"[A-Za-z']+", pre):
        if tok[0].islower() and len(tok) >= 3 and tok.lower() not in ("and", "the", "for", "ltd", "pty", "plc"):
            return False
    return True


def _legal_stripped(s):
    s = re.sub(r"\b(?:limited|ltd|plc|nl|inc|group|holdings|corporation|corp|the)\b\.?", " ", s, flags=re.I)
    return squeeze(s)


def _is_id_label(w):
    """'A.B.N', 'A.C.N.', 'ABN30000051696' after a name: an identifier label, not a longer entity name."""
    wl = w.lower().replace(".", "")
    return wl in ("abn", "acn", "arbn") or bool(re.match(r"(?:abn|acn|arbn)\d", wl))


_PERIOD_TOKEN = re.compile(r"^(?:fy|h[12]|[12]h)?'?\d{2,4}$", re.I)


def _is_period_token(w):
    """'FY2023', 'FY23', '2023', 'H1': a period label after the name ('LYCOPODIUM LIMITED FY2023 FINANCIAL REPORT'), not a longer entity name."""
    return bool(_PERIOD_TOKEN.match(w.strip(".,:;'")))


def classify_hit(line, start, end, next_line, code):
    """Classify what follows a target-name hit. Returns (status, info)."""
    post = line[end:]
    pos = 0
    consumed = []
    while True:
        m = re.match(r"\s+([A-Za-z.()]+)", post[pos:])
        if m and m.group(1).lower().strip(".()") in _LEGAL_SET:
            consumed.append(m.group(1))
            pos += m.end()
            continue
        break
    rest = post[pos:]
    mc = _ASX_AFTER_RE.match(rest)
    if mc:
        codes = [c.strip().upper() for c in re.split(r"\s*(?:,|/|&|and)\s*", mc.group(1)) if c.strip()]
        if code.upper() in codes:
            return "target_code", codes
        return "other_code", codes
    m = re.match(r"\s+([A-Za-z][\w&'.\-]*)", rest)
    if not m:
        if not rest.strip(" \t,.:;-|)") and next_line and _CONT_NOUN_RE.match(next_line.strip()):
            return "longer", " ".join(next_line.split()[:4])
        return "ok", None
    w = m.group(1)
    if w[0].islower() or w.lower().strip(".'") in _STOP_SET or w.lower() in _LEGAL_SET or _is_id_label(w) or _is_period_token(w):
        return "ok", None
    words = [w]
    p = m.end()
    while len(words) < 4:
        m2 = re.match(r"\s+([A-Z][\w&'.\-]*)", rest[p:])
        if (not m2 or m2.group(1).lower().strip(".'") in _STOP_SET or m2.group(1).lower() in _LEGAL_SET
                or _is_id_label(m2.group(1)) or _is_period_token(m2.group(1))):
            break
        words.append(m2.group(1))
        p += m2.end()
    return "longer", " ".join(words)


def header_lines(text, n=25):
    return [flat(x) for x in text.split("\n") if flat(x)][:n]


_ROLE_LINE_RX = re.compile(r"\b(?:peers?|comparables?|comparable\s+compan\w+|competitors?|holders?|acquir\w+|offer(?:or)?\s+from|bidders?|"
                           r"compared\s+(?:to|with)|versus|vs\.?|benchmark\w*|index\s+constituents?)\b", re.I)
_CODE_LABEL_RX = re.compile(r"(?:\bASX\s*(?:code|ticker|codes)?\s*[:\-]\s*\(?|\(\s*ASX\s*[:\-]\s*|\b(?:ticker|stock\s+code|security\s+code)\s*[:\-]\s*)"
                            r"((?-i:[A-Z][A-Z0-9]{1,4}(?:\s*(?:,|/|&|\|)\s*(?:ASX\s*[:\-]?\s*)?[A-Z][A-Z0-9]{1,4})*))(?![A-Za-z0-9])", re.I)
_ISSUER_LABEL_RX = re.compile(r"^\s*(?:company|issuer|entity|registrant|name\s+of\s+entity|subject)\s*[:\-]", re.I)


def trim_role_lines(lines):
    """Drop everything from a role word (peers, acquires, holder ...) onwards; a line left empty is dropped."""
    out = []
    for ln in lines:
        m = _ROLE_LINE_RX.search(ln)
        if not m:
            out.append(ln)
        elif ln[:m.start()].strip(" ,;:-("):
            out.append(ln[:m.start()])
    return out


def strip_role_lines(lines):
    return trim_role_lines(lines)


def all_labelled_codes(page_texts):
    """Distinct labelled ASX codes (any line) on the given pages, in order; plus issuer-labelled codes."""
    codes, issuer_codes = [], []
    for t in page_texts:
        for ln in [flat(x) for x in t.split("\n") if flat(x)]:
            found = []
            for m in _CODE_LABEL_RX.finditer(ln):
                for c in re.split(r"\s*(?:,|/|&|\|)\s*(?:ASX\s*[:\-]?\s*)?", m.group(1).strip()):
                    c = c.strip().upper()
                    if c and c not in ("ASX", "ABN", "ACN", "AND"):
                        found.append(c)
            for c in found:
                if c not in codes:
                    codes.append(c)
            if found and _ISSUER_LABEL_RX.match(ln):
                issuer_codes += [c for c in found if c not in issuer_codes]
    return codes, issuer_codes


def letter_codes(page_texts, nlines=14):
    """Ordered distinct ASX codes stated in the first lines of each page (labelled forms only), ignoring peer/role lines."""
    codes = []
    for t in page_texts:
        for ln in strip_role_lines(header_lines(t, nlines)):
            for m in _CODE_LABEL_RX.finditer(ln):
                for c in re.split(r"\s*(?:,|/|&)\s*", m.group(1).strip()):
                    c = c.upper()
                    if c and c not in ("ASX", "ABN", "ACN") and c not in codes:
                        codes.append(c)
    return codes


def code_word_in(lines, code):
    r_ = re.compile(r"(?<![A-Za-z0-9])" + re.escape(code.upper()) + r"(?![A-Za-z0-9])(?!-[A-Za-z])")
    for ln in lines:
        if r_.search(ln):
            return ln
    return None


def defined_term_after(post, code_u):
    """True if the name is immediately followed by a bracketed / quoted short form: ("GYG"), (the "Company"), (the Group),
    (ASX: CODE), optionally after legal suffixes and an ABN/ACN (bare or in brackets)."""
    pos = 0
    for _ in range(6):
        m = re.match(r"\s*,?\s*(?:limited|ltd|group|holdings|corporation|plc|inc|nl)\b\.?", post[pos:], re.I)
        if not m:
            break
        pos += m.end()
    m = re.match(r"\s*(?:and|&)\s+(?:its|the)\s+(?:controlled\s+entities|subsidiaries|consolidated\s+entities|related\s+bodies\s+corporate)", post[pos:], re.I)
    if m:
        pos += m.end()
    for _ in range(3):
        m = re.match(r"\s*,?\s*\(?\s*(?:ABN|ACN|ARBN)\s*[\d ]{9,15}\)?", post[pos:], re.I)
        if not m:
            break
        pos += m.end()
    for _ in range(2):
        m = re.match(r"\s*,?\s*[\(\[]\s*([^\)\]]{1,45})[\)\]]", post[pos:])
        if not m:
            return False
        content = m.group(1)
        if re.fullmatch(r"\s*(?:ABN|ACN|ARBN)\s*[\d ]+\s*", content, re.I):
            pos += m.end()
            continue
        return bool(re.search("[\"\u201c\u201d'\u2018\u2019]", content)
                    or re.match(r"\s*(?:the\s+)?(?:company|group|trust|fund|entity|consolidated\s+entity|parent\s+entity)\b", content, re.I)
                    or re.search(r"\bASX\s*[:\-]\s*" + re.escape(code_u) + r"(?![A-Za-z0-9])", content)
                    or re.fullmatch(r"\s*" + re.escape(code_u) + r"\s*", content))
    return False


def name_hits_in_pages(pages, company_name, code):
    """Find the full company name on pages [(page_number, text)], any form. Returns (best_hit, longer_hit, other_code_hit).
    best_hit = (page, matched, context_ok)."""
    variants = sorted(name_variants(company_name), key=len, reverse=True)
    best = longer = other = None
    code_u = code.upper()
    for pg, text in pages:
        lines = strip_role_lines([flat(x) for x in text.split("\n") if flat(x)])
        for li, line in enumerate(lines):
            ln2 = line.replace("&", " & ")
            nxt = lines[li + 1] if li + 1 < len(lines) else ""
            for v in variants:
                for m in _name_regex(v).finditer(ln2):
                    st, info = classify_hit(ln2, m.start(), m.end(), nxt, code)
                    if st == "other_code":
                        other = other or (pg, flat(m.group(0)), info)
                        continue
                    if st == "longer":
                        longer = longer or (pg, flat(m.group(0)) + " " + (info or ""))
                        continue
                    txt = m.group(0)
                    ctx = st == "target_code" or defined_term_after(ln2[m.end():], code_u)
                    if best is None or (ctx and not best[2]):
                        best = (pg, flat(txt), bool(ctx))
    return best, longer, other


def entity_in_header(lines, code, company_name):
    """Look for the target in the cover header block. Returns dict(status, matched, type, longer, other_codes)."""
    out = {"status": "none", "matched": None, "type": None, "longer": None, "other_codes": []}
    variants = sorted(name_variants(company_name), key=len, reverse=True)
    regs = [(v, _name_regex(v)) for v in variants]
    longer = None
    for li, line in enumerate(lines):
        nxt = lines[li + 1] if li + 1 < len(lines) else ""
        for v, r_ in regs:
            for m in r_.finditer(line.replace("&", " & ")):
                if not pre_is_clean(line[:m.start()]):
                    continue
                st, info = classify_hit(line.replace("&", " & "), m.start(), m.end(), nxt, code)
                if st in ("ok", "target_code"):
                    out.update(status="header_ok", matched=flat(m.group(0)), type="name" if st == "ok" else "name+code")
                    return out
                if st == "other_code":
                    out.update(status="other_code", matched=flat(m.group(0)), other_codes=info, type="name")
                    return out
                if st == "longer" and longer is None:
                    longer = (flat(m.group(0)), info)
    # a name wrapped over two or three cover lines ("Commonwealth Bank" / "of Australia"): match on the joined lines,
    # accepting only a match that really crosses a line break
    if longer is None:
        for li in range(len(lines)):
            for span in (2, 3):
                if li + span > len(lines):
                    continue
                parts = lines[li:li + span]
                if any(len(x) > 60 for x in parts[:-1]) or any(re.search(r"[.:;!?]$", x.strip()) for x in parts[:-1]):
                    continue
                joined = " ".join(parts).replace("&", " & ")
                cuts, pos = [], 0
                for x in parts[:-1]:
                    pos += len(x.replace("&", " & ")) + 1
                    cuts.append(pos)
                nxt = lines[li + span] if li + span < len(lines) else ""
                for v, r_ in regs:
                    for m in r_.finditer(joined):
                        if not any(m.start() < c < m.end() for c in cuts) or not pre_is_clean(joined[:m.start()]):
                            continue
                        st, info = classify_hit(joined, m.start(), m.end(), nxt, code)
                        if st in ("ok", "target_code"):
                            out.update(status="header_ok", matched=flat(m.group(0)), type="name" if st == "ok" else "name+code")
                            return out
                        if st == "other_code":
                            out.update(status="other_code", matched=flat(m.group(0)), other_codes=info, type="name")
                            return out
                        if st == "longer" and longer is None:
                            longer = (flat(m.group(0)), info)
    # letter-spaced / unspaced cover headings: compare squeezed text, with the same continuation test
    if longer is None:
        for line in lines:
            if len(line) > 90:
                continue
            sq = squeeze(line)
            for v in variants:
                vs = squeeze(v)
                if len(vs) >= 6 and sq.startswith(vs):
                    rem = sq[len(vs):]
                    for _ in range(4):
                        for lg in ("limited", "ltd", "group", "holdings", "plc", "nl", "inc", "corporation"):
                            if rem.startswith(lg):
                                rem = rem[len(lg):]
                                break
                    stops = ("annual", "corporate", "notice", "appendix", "financial", "full", "half", "asx", "abn", "acn",
                             "andits", "and", "report", "results", "year", "fy", "20")
                    if rem == "" or rem[0].isdigit() or any(rem.startswith(x) for x in stops):
                        out.update(status="header_ok", matched=flat(line) + " (spaced text)", type="name")
                        return out
                    longer = (flat(line), rem[:20])
    if code:
        c = re.escape(code.upper())
        for line in lines:
            m = re.search(r"\bASX\s*(?:code|ticker|codes)?\s*[:\-]\s*\(?\s*(?:[A-Z0-9]{2,5}\s*[,/&]\s*)*" + c + r"(?![A-Za-z0-9])(?!-[A-Za-z])", line, re.I)
            if m and pre_is_clean(line[:m.start()]):
                out.update(status="header_ok", matched=flat(m.group(0)), type="code_asx")
                return out
    if longer:
        out.update(status="longer", matched=longer[0], longer=longer[0] + " " + longer[1])
        return out
    if code and not variants:
        # a bare upper-case token equal to the code counts only as the whole heading line, or "<CODE> Annual Report ..."
        for line in lines:
            if re.fullmatch(re.escape(code.upper()), line.strip()) or re.match(
                    re.escape(code.upper()) + r"\s+(?:annual|corporate|integrated|notice|appendix|full|half|financial)\b", line.strip(), re.I) and line.strip()[:len(code)].isupper():
                out.update(status="header_ok", matched=code.upper(), type="code_bare")
                return out
    return out


def find_entity(text3, code, company_name):
    """Body-level search over the first pages. Returns (matched_string, match_type) or (None, None)."""
    t = text3.replace("&", " & ")
    for v in name_variants(company_name):
        m = _name_regex(v).search(t)
        if m:
            return flat(m.group(0)), "name"
    for v in name_variants(company_name):
        sq = squeeze(v)
        if len(sq) >= 8 and sq in squeeze(text3):
            return v + " (spaced text)", "name"
    if code:
        c = re.escape(code.upper())
        m = re.search(r"\bASX\s*(?:code|ticker|codes)?\s*[:\-]?\s*\(?\s*(?:[A-Z0-9]{2,5}\s*[,/&]\s*)*" + c + r"(?![A-Za-z0-9])",
                      text3, re.I)
        if m:
            return flat(m.group(0)), "code_asx"
        m = re.search(r"(?<![A-Za-z0-9])" + c + r"(?![A-Za-z0-9])", text3)
        if m:
            return code.upper(), "code_bare"
    return None, None


def clean_entity_name(nm):
    nm = flat(nm)
    nm = _LEADING_VERBS_RE.sub("", nm).strip(" ,.;:-")
    return nm


_CODE_PAREN_RE = re.compile(r"\s*\(\s*([A-Z][A-Z0-9]{2,3})\s*\)")


def find_other_entities(lines, code, company_name):
    """From cover header lines. Returns (other_codes, display_list, declared_name).
    A code is attached to a name only when it directly follows that name (same line, in parentheses / 'ASX: XXX')."""
    codes_all, display = [], []
    own = {_legal_stripped(v) for v in name_variants(company_name)}
    own_regs = [_name_regex(v) for v in name_variants(company_name)]
    own_codes = (code or "").upper()
    for line in lines:
        own_spans = [(m_.start(), m_.end()) for r_ in own_regs for m_ in r_.finditer(line)]
        line_codes = []
        for rg in (_ASX_CODES_RE, _ASX_CODES_RE2):
            for m in rg.finditer(line):
                if not pre_is_clean(line[:m.start()]):
                    continue
                for c in re.split(r"\s*(?:,|/|&|and)\s*", m.group(1).strip()):
                    c = c.strip().upper()
                    if c and c != own_codes and c not in ("ASX", "ABN", "ACN", "AND") and c not in line_codes:
                        line_codes.append(c)
        attached = set()
        line_items = []
        for m in _NAME_LINE_RE.finditer(line):
            nm = clean_entity_name(m.group(1))
            end = m.end()
            if re.search(r"\b(?:annual|general|meeting|report|notice|statement|appendix|financial|results|governance)\b", nm, re.I):
                if re.search(r"\s(?:of|by|for)\s", nm):
                    nm = clean_entity_name(re.split(r"\s(?:of|by|for)\s", nm)[-1])
                else:
                    continue
                if re.search(r"\b(?:annual|general|meeting|report|notice|statement|appendix|financial|results|governance)\b", nm, re.I):
                    continue
            low = nm.lower()
            if (not nm or low in _GENERIC_NAMES or re.match(r"^(ASX|Australian Securities)\b", nm)
                    or len(nm.split()) < 2 or re.match(r"^(?:Total|Company)\b", nm)):
                continue
            if _legal_stripped(nm) in own or not _legal_stripped(nm):
                continue
            if any(m.start() < b_ and a_ < m.end() for a_, b_ in own_spans):
                continue  # overlaps the target's own name
            tail = line[end:end + 40]
            cs = []
            mc = _ASX_AFTER_RE.match(tail) or _CODE_PAREN_RE.match(tail)
            if mc:
                cs = [c.strip().upper() for c in re.split(r"\s*(?:,|/|&|and)\s*", mc.group(1)) if c.strip()]
            attached.update(cs)
            line_items.append(nm + (" (%s)" % ", ".join(cs) if cs else ""))
        for c in line_codes:
            if c not in codes_all:
                codes_all.append(c)
        for item in line_items:
            if item not in display:
                display.append(item)
        for c in line_codes:
            if c not in attached and c not in display:
                display.append(c)
    declared = None
    m = _DECLARED_ENTITY_RE.search("\n".join(lines))
    if m:
        declared = flat(m.group(1))
        if declared and not re.search(r"[A-Za-z]{3}", declared):
            declared = None
    return codes_all, display[:8], declared


# ---------------------------------------------------------------------------
# ABN identity evidence
# ---------------------------------------------------------------------------

_ABN_WEIGHTS = [10, 1, 3, 5, 7, 9, 11, 13, 15, 17, 19]   # ATO rule (same as abn_tools.py; copied, not imported)
ABN_COVER_LINES = 14        # "header block" = first 14 non-blank text lines
ABN_MAX_RECORDS = 60


def abn_digits(s):
    return re.sub(r"\D", "", s or "")


def abn_checksum_ok(abn):
    d = [int(c) for c in abn_digits(abn)]
    if len(d) != 11:
        return False
    d[0] -= 1
    return sum(x * w for x, w in zip(d, _ABN_WEIGHTS)) % 89 == 0


# label (ABN / A.B.N. / A B N / Australian Business Number) then 11 digits, grouped any way, line breaks allowed inside
_ABN_RX = re.compile(r"(?<![A-Za-z])(?:A\.?\s?B\.?\s?N|Australian\s+Business\s+Number)\.?(?![A-Za-z])"
                     r"\s*(?:no\.?|number|#)?\s*[:\-–]?\s*(\d(?:[ \t\r\n .\-]{0,3}\d){10})(?!\d)", re.I)
# addressee lines ("To: ASX Limited ABN ...") never identify the document's own company
_ABN_ADDRESSEE_RX = re.compile(r"\b(?:to|attention|attn)\s*[:\-]|company\s+announcements?|market\s+announcements?|"
                               r"australian\s+securities\s+exchange|\bASX\s+(?:limited|market)", re.I)


def abn_split_list(s):
    """'123;456' / '123, 456' -> list of digit strings; raises ValueError on a wrong length."""
    out = []
    for part in re.split(r"[;,|]", s or ""):
        if not part.strip():
            continue
        dg = abn_digits(part)
        if len(dg) != 11:
            raise ValueError("ABN %r is not 11 digits" % part.strip())
        if dg not in out:
            out.append(dg)
    return out


def build_abn_context(code, cli_name, cli_abn, cli_alt, registry_arg, script_dir):
    """Merge command line and registry. Command line wins. Returns dict (never raises on a bad default registry;
    an explicit --registry that cannot be read raises OSError)."""
    code_u = (code or "").upper()
    ctx = {"registry_file": None, "company_name": cli_name, "name_source": "cli" if cli_name else None,
           "abn": None, "alts": [], "abn_source": None, "verification": None, "map": {}, "names": {}, "warnings": [], "info": []}
    path = None
    explicit = registry_arg is not None
    if explicit:
        if registry_arg.strip().lower() not in ("", "none", "off", "-"):
            path = registry_arg
    else:
        dflt = os.path.join(script_dir, "reference", "company_registry_seed.csv")
        if os.path.isfile(dflt):
            path = dflt
    row = None
    amap = {}
    names = {}
    if path:
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                for r_ in csv.DictReader(f):
                    r_ = {(k or "").strip().lower(): (v or "").strip() for k, v in r_.items()}
                    rc = r_.get("asx_code", "").upper()
                    if not rc:
                        continue
                    for a_ in [r_.get("abn", "")] + re.split(r"[;,|]", r_.get("abn_alt", "")):
                        dg = abn_digits(a_)
                        if len(dg) == 11 and rc not in amap.setdefault(dg, []):
                            amap[dg].append(rc)
                    if rc == code_u and row is None:
                        row = r_
                    if r_.get("company_name") and rc not in names:
                        names[rc] = r_["company_name"]
            ctx["registry_file"] = path
        except (OSError, csv.Error, UnicodeError) as e:
            if explicit:
                raise OSError("cannot read registry %s: %s%s" % (path, _short(e), (
                    " (save the registry as a UTF-8 csv)" if isinstance(e, UnicodeError) else "")))
            ctx["warnings"].append("default registry unreadable (%s); ABN evidence limited to the command line" % _short(e))
            amap, row, path = {}, None, None
            ctx["registry_file"] = None
            names = {}
    r_abn = abn_digits(row.get("abn", "")) if row else ""
    r_alts = [abn_digits(x) for x in re.split(r"[;,|]", row.get("abn_alt", ""))] if row else []
    r_alts = [x for i_, x in enumerate(r_alts) if len(x) == 11 and x not in r_alts[:i_]]
    if row and r_abn and len(r_abn) != 11:
        ctx["warnings"].append("registry ABN for %s is malformed (%s); ignored" % (code_u, r_abn))
        r_abn = ""
    if row:
        ctx["verification"] = row.get("abn_verification") or None
        ctx["former_names"] = [x.strip() for x in re.split(r"[;|]", row.get("former_names", "")) if x.strip()]
        if not cli_name and row.get("company_name"):
            ctx["company_name"], ctx["name_source"] = row["company_name"], "registry"
    if cli_abn:
        ctx["abn"], ctx["abn_source"] = cli_abn, "cli"
        if r_abn and r_abn != cli_abn:
            ctx["warnings"].append("registry ABN %s for %s differs from --abn %s (command line used)" % (r_abn, code_u, cli_abn))
    elif r_abn:
        ctx["abn"], ctx["abn_source"] = r_abn, "registry"
    if cli_alt:
        ctx["alts"] = list(cli_alt)
        ctx["abn_source"] = ctx["abn_source"] or "cli"
    else:
        ctx["alts"] = [x for x in r_alts if x != ctx["abn"]]
        if ctx["alts"] and not ctx["abn_source"]:
            ctx["abn_source"] = "registry"
    # a part of the registry row that the command line replaced no longer speaks for this code
    for dg, owners in amap.items():
        keep = [o for o in owners if o != code_u]
        if code_u in owners:
            if (dg == r_abn and not cli_abn) or (dg in r_alts and not cli_alt):
                keep.append(code_u)
        if keep:
            ctx["map"][dg] = keep
    ctx["names"] = names
    if row is None and path:
        ctx["info"].append("code %s has no row in registry %s" % (code_u, os.path.basename(path)))
    return ctx


_ASX_CUE_RX = re.compile(r"\bASX\s+Limited\b|company\s+announcements?\s+office|market\s+announcements?|australian\s+securities\s+exchange", re.I)


def abn_collect(p12, cpage, cover_pages, code, company_name, ctx):
    """All checksum-valid labelled ABNs on the given pages. Returns (records, invalid_numbers, dropped_count)."""
    regs = [_name_regex(v) for v in sorted(name_variants(company_name), key=len, reverse=True)]
    code_u = (code or "").upper()
    code_bare = (re.compile(r"(?<![A-Za-z0-9])" + re.escape(code_u) + r"(?![A-Za-z0-9])(?!-[A-Za-z])") if code_u else None)
    recs, invalid = [], []
    for pi, text in enumerate(p12):
        if not text:
            continue
        lines, off = [], 0
        for raw in text.split("\n"):
            st = off
            off += len(raw) + 1
            if raw.strip():
                lines.append((st, flat(raw)))
        if not lines:
            continue
        starts = [x[0] for x in lines]
        for m in _ABN_RX.finditer(text):
            dg = abn_digits(m.group(1))
            li = max(0, bisect.bisect_right(starts, m.start()) - 1)
            le = max(li, bisect.bisect_right(starts, m.end() - 1) - 1)
            if not abn_checksum_ok(dg):
                if dg not in invalid:
                    invalid.append(dg)
                continue
            window = [x[1] for x in lines[max(0, li - 1): le + 1]]
            adjacent = False
            for w_ in window:
                w2 = w_.replace("&", " & ")
                if any(r_.search(w2) for r_ in regs):
                    adjacent = True
                elif code_u and any(code_u in [c.strip().upper() for c in re.split(r"\s*(?:,|/|&|\|)\s*(?:ASX\s*[:\-]?\s*)?", mc.group(1))]
                                    for mc in _CODE_LABEL_RX.finditer(w_)):
                    adjacent = True
                elif code_bare and code_bare.search(w_):
                    adjacent = True
                if adjacent:
                    break
            addressee = bool(_ABN_ADDRESSEE_RX.search(" ".join(window)))
            if dg == ctx.get("abn"):
                cls = "target"
            elif dg in ctx.get("alts", []):
                cls = "alt"
            else:
                owners = [c for c in ctx.get("map", {}).get(dg, []) if c != code_u]
                cls = ("other-registry:" + owners[0]) if owners else "other"
            czone = bool(pi in cover_pages and li < ABN_COVER_LINES)
            if cls == "other-registry:ASX" and not addressee and czone:
                # ASX Limited's own ABN within 4 lines after an ASX / announcements-office cue is an addressee ABN
                addressee = any(_ASX_CUE_RX.search(x[1]) for x in lines[max(0, li - 4): li + 1])
            ls_ = lines[li][0]
            prefix = flat(text[ls_:m.start()]) if m.start() >= ls_ else ""
            prevl = lines[li - 1][1] if li > 0 else ""
            recs.append({"abn": dg, "pdf_page": pi + 1, "line": li, "context": flat(text[max(0, m.start() - 30):m.start()]),
                         "line_prefix": prefix[:80], "prev_line": prevl[:80],
                         "header_block": bool(pi == cpage and li < ABN_COVER_LINES), "class": cls,
                         "flags": (["adjacent-to-target-name"] if adjacent else []),
                         "cover_zone": czone, "addressee_line": addressee})
    dropped = 0
    if len(recs) > ABN_MAX_RECORDS:
        # keep cover-zone, target/alt and other-registry records ahead of plain "other" ones
        order = sorted(range(len(recs)), key=lambda k: (0 if (recs[k]["cover_zone"] or recs[k]["class"] != "other") else 1, k))
        keep = sorted(order[:ABN_MAX_RECORDS])
        dropped = len(recs) - ABN_MAX_RECORDS
        recs = [recs[k] for k in keep]
    return recs, invalid, dropped


def _followup_blocks(p12, tx_idx):
    """(page index, number of header lines) blocks of the report that follows the cover letter."""
    blocks = {i: 14 for i in tx_idx[1:6]}      # pages 2-6 (non-blank text pages; the letter page itself excluded)
    for i in tx_idx[1:]:
        if i < 12 and AR_TITLE_RX.search(" ".join(header_lines(p12[i], 5))):
            blocks[i] = max(blocks.get(i, 0), 25)   # first report-title page: 25 lines
            break
    return blocks


def abn_followup_entities(p12, tx_idx, recs, code, company_name, ctx):
    """N1: after a cover letter, do the pages that follow name a different entity?  Blocks: first 14 lines of the next
    non-blank pages, first 25 lines of the first report-title page.  An 'other' entity = another registry ABN, another
    registry company's FULL name incl. legal suffix, or a different labelled ASX code (stem-only name matches are only
    returned in `stems`).  Returns (others, own_found, stems)."""
    code_u = (code or "").upper()
    own_regs = [_name_regex(v) for v in sorted(name_variants(company_name), key=len, reverse=True)]
    own_sq = [squeeze(v) for v in name_variants(company_name)]
    blocks = _followup_blocks(p12, tx_idx)
    others, other_codes, stems = [], set(), []
    for i, nl in sorted(blocks.items()):
        lines = header_lines(p12[i], nl)
        for r_ in recs:
            if r_["pdf_page"] == i + 1 and r_["line"] < nl and r_["class"].startswith("other-registry:") and not r_["addressee_line"]:
                x = r_["class"].split(":", 1)[1]
                if x != "ASX" and x not in other_codes:
                    other_codes.add(x)
                    others.append(x)
        for ln in lines:
            for mc in _CODE_LABEL_RX.finditer(ln):
                for c in re.split(r"\s*(?:,|/|&|\|)\s*(?:ASX\s*[:\-]?\s*)?", mc.group(1).strip()):
                    c = c.strip().upper()
                    if c and c not in ("ASX", "ABN", "ACN") and not c.startswith(code_u) and c not in other_codes:
                        other_codes.add(c)
                        others.append(c)
        txt = "\n".join(lines).replace("&", " & ")
        for rc, nm in ctx.get("names", {}).items():
            if rc == code_u or rc == "ASX" or rc in other_codes:
                continue
            vs_all = name_variants(nm)
            if not vs_all:
                continue
            if any(squeeze(vs_all[0]) in o_ or o_ in squeeze(vs_all[0]) for o_ in own_sq if o_):
                continue
            if len(vs_all[0].split()) >= 2 and _name_regex(vs_all[0]).search(txt):
                other_codes.add(rc)
                others.append("%s (%s)" % (nm.strip(" ."), rc))
            else:
                for v in vs_all[1:2]:
                    if len(v.split()) >= 2 and _name_regex(v).search(txt) and not any(squeeze(v) in o_ or o_ in squeeze(v) for o_ in own_sq if o_):
                        t_ = "%s (%s)" % (nm.strip(" ."), rc)
                        if t_ not in stems:
                            stems.append(t_)
    own = False
    for i in tx_idx[1:6]:
        lines = header_lines(p12[i], 14)
        t_ = "\n".join(lines).replace("&", " & ")
        if any(r_.search(t_) for r_ in own_regs):
            own = True
        if any(r_["pdf_page"] == i + 1 and r_["line"] < 14 and r_["class"] in ("target", "alt") for r_ in recs):
            own = True
    return others, own, stems


_LEGAL_NORM = {"ltd": "limited", "corp": "corporation", "co": "company"}
_SUBJECT_CTX_RX = re.compile(r"(?:directors?|board|trustees?)\s+of\s+$|(?:annual|financial|directors'?)?\s*report\s+(?:of|for)\s+(?:the\s+)?$|^\W*$", re.I)


def abn_followup_positive(p12, tx_idx, recs, code, company_name, aliases):
    """Rule 1 sole-evidence guard: positive target evidence in the report that follows the letter: the target's full name
    (heading / caps / spaced / defined-term / 'directors of <name>' form, passing the longer-name test), an older name
    printed beside an alt ABN on the letter, or a target/alt ABN, in a followup block.  Returns (positive, longer_text)."""
    names = [company_name] + list(aliases or [])
    blocks = _followup_blocks(p12, tx_idx)
    longer = None
    code_u = (code or "").upper()
    for i, nl in sorted(blocks.items()):
        if any(r_["pdf_page"] == i + 1 and r_["line"] < nl and r_["class"] in ("target", "alt") for r_ in recs):
            return True, None
        lines = strip_role_lines(header_lines(p12[i], nl))
        for nm in names:
            if not nm:
                continue
            H = entity_in_header(lines, code, nm)
            if H["status"] == "header_ok" and H["type"] == "name" and str(H["matched"]).endswith("(spaced text)"):
                return True, None
            own_legal = {_LEGAL_NORM.get(w, w) for w in re.findall(r"[a-z]+", nm.lower()) if w in _LEGAL_SET or w in _LEGAL_NORM}
            variants = sorted(name_variants(nm), key=len, reverse=True)
            for li, ln in enumerate(lines):
                ln2 = ln.replace("&", " & ")
                nxt = lines[li + 1] if li + 1 < len(lines) else ""
                for v in variants:
                    for m in _name_regex(v).finditer(ln2):
                        st, info = classify_hit(ln2, m.start(), m.end(), nxt, code)
                        if st == "longer" and longer is None:
                            longer = flat(m.group(0)) + " " + (info or "")
                        if st not in ("ok", "target_code"):
                            continue
                        # legal-form words after the name must be the target's own ('Echo Services Holdings Limited' is not 'Echo Services Limited')
                        extra = []
                        pos_ = m.end()
                        while True:
                            mw = re.match(r"\s+([A-Za-z.]+)", ln2[pos_:])
                            if mw and mw.group(1).lower().strip(".") in _LEGAL_SET:
                                w_ = _LEGAL_NORM.get(mw.group(1).lower().strip("."), mw.group(1).lower().strip("."))
                                if w_ not in own_legal and w_ not in [x.lower() for x in v.split()]:
                                    extra.append(mw.group(1))
                                pos_ += mw.end()
                                continue
                            break
                        if extra:
                            if longer is None:
                                longer = flat(ln2[m.start():pos_])
                            continue
                        if (st == "target_code" or pre_is_clean(ln2[:m.start()]) or defined_term_after(ln2[m.end():], code_u)
                                or _SUBJECT_CTX_RX.search(ln2[:m.start()].strip()[-40:] + " ")):
                            return True, None
    return False, longer


def abn_positive(recs):
    """Rule 1: target/alt ABN in the cover zone next to the target's name or code."""
    return [r_ for r_ in recs if r_["class"] in ("target", "alt") and r_["cover_zone"] and "adjacent-to-target-name" in r_["flags"]]


def abn_apply(V, res, recs, invalid, ctx, cover_lines, code, company_name):
    """Fill the abn_* result keys and apply rules 2, 3, 5 (rule 1 is applied where the entity is decided)."""
    expected = ctx.get("abn")
    alts = ctx.get("alts", [])
    res["abn_expected"] = expected
    res["abn_alt_expected"] = list(alts)
    res["abn_source"] = ctx.get("abn_source")
    res["abn_registry_verification"] = ctx.get("verification")
    res["abn_found"] = recs
    classes = {r_["class"] for r_ in recs}
    have = bool(expected or alts)
    res["abn_match"] = "n/a" if not have else ("target" if "target" in classes else ("alt" if "alt" in classes else "none"))
    conflict = []
    for r_ in recs:
        if r_["class"].startswith("other-registry:") and r_["cover_zone"] and not r_["addressee_line"]:
            c_ = r_["class"].split(":", 1)[1]
            if c_ not in conflict:
                conflict.append(c_)
    res["abn_conflict"] = conflict
    for w_ in ctx.get("warnings", []):
        V.warn(w_)
    for i_ in ctx.get("info", []):
        V.info(i_)
    if expected and not abn_checksum_ok(expected):
        V.warn("expected ABN %s fails the ATO checksum; it cannot match" % expected)
    for a_ in alts:
        if not abn_checksum_ok(a_):
            V.warn("expected alternative ABN %s fails the ATO checksum; it cannot match" % a_)
    for dg in invalid[:3]:
        V.info("ABN-like number %s on the first pages fails the ATO checksum; ignored" % dg)
    if not have:
        V.warn("no ABN available for ABN evidence")
        return
    res["checks_made"].append("ABN evidence (first 12 pages)")
    if not recs:
        V.info("no ABN printed (normal for some companies)")
        return
    # rule 2: another registry company's ABN
    zone = [r_ for r_ in recs if r_["class"].startswith("other-registry:") and r_["cover_zone"] and not r_["addressee_line"]]
    deep = [r_ for r_ in recs if r_["class"].startswith("other-registry:") and not (r_["cover_zone"] and not r_["addressee_line"])]
    if zone:
        owners = []
        for r_ in zone:
            c_ = r_["class"].split(":", 1)[1]
            if c_ not in owners:
                owners.append(c_)
        own_ident = bool(abn_positive(recs)) or any(r_["class"] in ("target", "alt") and r_["cover_zone"] for r_ in recs)
        if not own_ident and company_name:
            cl = [x.replace("&", " & ") for x in cover_lines]
            own_ident = any(_name_regex(v).search(x) for v in name_variants(company_name) for x in cl)
            if not own_ident:       # name wrapped over two cover lines
                own_ident = any(_name_regex(v).search(a_ + " " + b_) for v in name_variants(company_name) for a_, b_ in zip(cl, cl[1:]))
        if not own_ident and code:
            own_ident = any(code.upper() in lc for lc in
                            ([c.strip().upper() for c in re.split(r"\s*(?:,|/|&|\|)\s*(?:ASX\s*[:\-]?\s*)?", mc.group(1))]
                             for x in cover_lines for mc in _CODE_LABEL_RX.finditer(x)))
        why = "cover ABN belongs to %s" % ", ".join(owners)
        if own_ident:
            V.s(why + " (the target is also named or identified on the cover)")
        else:
            V.w(why + "; neither the target ABN nor its name appears in the header block")
    seen = set()
    for r_ in deep:
        k_ = (r_["abn"], r_["pdf_page"])
        if k_ in seen:
            continue
        seen.add(k_)
        if r_["cover_zone"]:
            V.warn("ABN %s of %s on an addressee line in the header block (not the issuer's); ignored" % (
                r_["abn"], r_["class"].split(":", 1)[1]))
        else:
            V.warn("ABN %s of %s printed on page %d (not in the cover header block; counterparty?)" % (
                r_["abn"], r_["class"].split(":", 1)[1], r_["pdf_page"]))
    # rule 3: cover ABN, valid, unknown owner, next to the target's name
    shown = set()
    for r_ in recs:
        if r_["class"] == "other" and r_["cover_zone"] and "adjacent-to-target-name" in r_["flags"] and r_["abn"] not in shown:
            shown.add(r_["abn"])
            V.warn("letterhead ABN differs from registry (renamed or older group entity?): %s" % r_["abn"])
    # info only: everything else (auditors, advisers, counterparties); never choose the most frequent as the company's
    others = {}
    for r_ in recs:
        if r_["class"] == "other" and r_["abn"] not in shown:
            others.setdefault(r_["abn"], []).append(r_["pdf_page"])
    if others:
        V.info("other ABNs printed (not treated as the company's): " + "; ".join(
            "%s on page%s %s" % (a_, "s" if len(set(p_)) > 1 else "", ",".join(str(x) for x in sorted(set(p_)))) for a_, p_ in list(others.items())[:5]))
    tgt_deep = [r_ for r_ in recs if r_["class"] in ("target", "alt") and not r_["cover_zone"]]
    if tgt_deep and not any(r_["class"] in ("target", "alt") and r_["cover_zone"] for r_ in recs):
        V.info("target ABN printed on page %d but not in the cover header block" % tgt_deep[0]["pdf_page"])
    if res["abn_match"] == "none":
        V.info("none of the printed ABNs matches the expected ABN / alternatives")


# ---------------------------------------------------------------------------
# period handling
# ---------------------------------------------------------------------------

_CTX_ENDED = rx(r"(?:years?|period|fy)\s*(?:ended|ending|end|to)\s*(?:on\s+)?(?:the\s+)?[:\-]?\s*(?:[a-z]+day,?\s+)?$")
_CTX_ENDED_WORD = rx(r"(ended|ending|end|to)\s*(?:on\s+)?(?:the\s+)?[:\-]?\s*(?:[a-z]+day,?\s+)?$")
_CTX_HALF = rx(r"(half|six\s+months|interim|quarter|three\s+months|nine\s+months)")
_MONTH_YEAR_CTX = rx(r"(?:year|period)\s+ended\s+(?:on\s+)?(?:the\s+)?(?:end\s+of\s+)?(" + MONTH_RE + r")\.?,?\s+((?:19|20)\d\d)\b")


_NOM_FWD_CTX = re.compile(r"vest|performance\s+(?:period|right|hurdle|condition|measure)|expected|three\s+years|\b(?:two|three|four|five|\d+)[\s-]+years?\b|"
                          r"measurement|restriction\s+period|test(?:ing)?\s+date|lapse|escrow|will\s+be\s+(?:granted|tested)", re.I)


def find_periods(text, nom=False, max_year=None):
    """text: flat text. returns dict(tier1=[(date,raw,kind)], tier2=[(date,raw)], half_seen=bool, hint_years=set).
    nom=True (notice of meeting): only explicit 'year/period ended <date>' phrases count; date ranges, forward dates (later than
    max_year), vesting / performance-period / 'expected' / 'N years' contexts and uncontextualised month-ends are ignored."""
    tier1, tier2 = [], []
    half_seen = False
    dates = find_dates(text)
    for k, d in enumerate(dates):
        dt = d["date"]
        if dt is None:
            continue
        before = text[max(0, d["start"] - 45):d["start"]]
        before_l = before.lower()
        if d["wd"] and d["wd_where"] == "before":
            pass
        is_half = bool(_CTX_HALF.search(before_l))
        kind = None
        mm = _CTX_ENDED.search(before_l)
        if mm:
            kind = "ending" if re.search(r"ending\s*(?:on\s+)?(?:the\s+)?[:\-]?\s*(?:[a-z]+day,?\s+)?$", before_l) else "ended"
        else:
            # range "1 July 2025 to 30 June 2026"
            if re.search(r"(?:to|-)\s*$", before_l) and k > 0:
                prev = dates[k - 1]
                if prev["date"] is not None and prev["date"].day == 1 and prev["end"] <= d["start"] and d["start"] - prev["end"] < 8:
                    kind = "ended"
        if nom and kind:
            if kind != "ended" or not _CTX_ENDED.search(before_l) or (max_year and dt.year > max_year):
                continue          # ranges ("X to Y"), 'year ending', forward dates
            if _NOM_FWD_CTX.search(before_l[:-25] if len(before_l) > 25 else "") or _NOM_FWD_CTX.search(text[d["end"]:d["end"] + 30]):
                continue
        if kind:
            if is_half:
                half_seen = True
                continue
            if max_year and dt.year > max_year:
                continue          # forward date ('capex plan to 30 June 2032'), not a period end of this report
            tier1.append((dt, d["raw"], kind))
        elif not nom:
            if dt.day == last_day_of_month(dt) and 2000 <= dt.year <= 2100 and not (max_year and dt.year > max_year):
                tier2.append((dt, d["raw"]))
    for m in _MONTH_YEAR_CTX.finditer(text):
        before = text[max(0, m.start() - 30):m.start()].lower()
        if _CTX_HALF.search(before):
            half_seen = True
            continue
        try:
            mo = MONTHS[m.group(1).lower()[:3]]
            y = int(m.group(2))
            dt = _dt.date(y, mo, last_day_of_month(_dt.date(y, mo, 1)))
        except Exception:  # noqa: BLE001
            continue
        if (max_year and dt.year > max_year) or (nom and _NOM_FWD_CTX.search(text[max(0, m.start() - 60):m.start()])):
            continue
        tier1.append((dt, flat(m.group(0)), "ended"))
    hints = set()
    for m in re.finditer(r"\b(?:fy\s?'?(\d{2}|\d{4})|(?:annual|corporate|integrated)\s+report\s+(20\d\d)|(20\d\d)\s+(?:annual|corporate|integrated)\s+report)\b", text, re.I):
        g = m.group(1) or m.group(2) or m.group(3)
        if g:
            y = int(g)
            hints.add(y + 2000 if y < 100 else y)
    return {"tier1": tier1, "tier2": tier2, "half_seen": half_seen, "hint_years": sorted(hints)}


def choose_period(p):
    t1 = [x for x in p["tier1"] if x[2] == "ended"] or [x for x in p["tier1"] if x[2] == "ending"]
    if t1:
        best = max(t1, key=lambda x: x[0])
        return best[0], best[1], "context"
    if p["tier2"]:
        best = max(p["tier2"], key=lambda x: x[0])
        return best[0], best[1], "uncontextualised"
    return None, None, None


def eval_period(pdate, year, fy_end_month):
    """Return (ok, reason, warnings). ok: True / False (wrong) / None (suspect)."""
    warns = []
    py = pdate.year
    if fy_end_month is None:
        if pdate.month == 12:
            # a December period end in the AGM year itself falls after the AGM
            if py == year - 1:
                warns.append("period year ambiguous")
                return True, None, warns
            if py == year:
                return False, ("December period end %s falls after the %d AGM; expected %d"
                               % (pdate.isoformat(), year, year - 1)), warns
            return False, "December period end %s is outside expected %d" % (pdate.isoformat(), year - 1), warns
        if py == year:
            warns.append("period year ambiguous")
            if pdate.month >= 10:
                warns.append("period ends late in the AGM year (month %d)" % pdate.month)
            return True, None, warns
        if py == year - 1:
            return None, ("period looks like prior year (period end %s, AGM year %d, --fy-end-month not given)"
                          % (pdate.isoformat(), year)), warns
        return False, "period end %s is outside expected %d/%d" % (pdate.isoformat(), year - 1, year), warns
    expected = year - 1 if (fy_end_month == 12 or pdate.month == 12) else year
    if pdate.month != fy_end_month:
        warns.append("period month (%s) differs from --fy-end-month %d" % (pdate.strftime("%B"), fy_end_month))
    if py == expected:
        return True, None, warns
    return False, "period end year %d but expected %d for AGM year %d" % (py, expected, year), warns


# ---------------------------------------------------------------------------
# document-type scoring
# ---------------------------------------------------------------------------

SECTION_PATTERNS = {
    "directors_report": r"directors?'?s?\s+report",
    "remuneration_report": r"(?:directors'?\s+)?remuneration\s+report",
    "financial_report": r"(?:annual\s+)?financial\s+(?:report|statements)",
    "corporate_governance": r"corporate\s+governance(?:\s+(?:statement|report))?",
    "auditor": r"auditor'?s?'?\s+(?:independence\s+declaration|report)|independent\s+auditor",
    "shareholder_info": r"(?:share|security|unit)holder\s+information|additional\s+(?:asx\s+)?information",
    "corporate_directory": r"corporate\s+(?:directory|information)|company\s+directory",
    "notes": r"notes\s+to\s+(?:the\s+)?(?:consolidated\s+)?financial\s+statements",
    "operating_review": r"operating\s+and\s+financial\s+review",
    "letter": r"(?:chair(?:man|woman|person)?|ceo|managing\s+director)'?s?'?\s+(?:letter|message|report|address|review)",
    "sustainability": r"sustainability\s+report",
}
SECTION_RX = {k: rx(v) for k, v in SECTION_PATTERNS.items()}

AR_TITLE_RX = rx(r"\b(?:annual\s+report|corporate\s+report|integrated\s+report|annual\s+financial\s+report|"
                 r"directors'?\s+report|remuneration\s+report|financial\s+report|annual\s+review)\b")
AR_TITLE_SQ = ("annualreport", "corporatereport", "integratedreport", "annualfinancialreport")

NOM_ANY_RX = rx(r"notice\s+of\s+(?:the\s+)?(?:(?:fy\s?)?20\d\d\s+)?(?:annual\s+general\s+meetings?|agms?|annual\s+meetings?|meetings?)\b")
NOM_AGM_RX = rx(r"notice\s+of\s+(?:the\s+)?(?:(?:fy\s?)?20\d\d\s+)?(?:annual\s+general\s+(?:and\s+special\s+)?meetings?|annual\s+and\s+special\s+meetings?|agms?|annual\s+(?:(?:share|stock)holders?\W*s?\s+)?meetings?)\b")
NOM_OTHER_RX = rx(r"notice\s+of\s+(?:an?\s+|the\s+)?(?:(?:fy\s?)?20\d\d\s+)?(?:extraordinary\s+general\s+meeting|special\s+general\s+meeting|"
                  r"general\s+meeting|scheme\s+meeting|court[\s\-]convened\s+(?:scheme\s+)?meeting|class\s+meeting|"
                  r"meeting\s+of\s+(?:shareholders|unitholders|members|security\s?holders)|egm|"
                  r"general\s+meeting\s+and\s+explanatory)")
AGM_BODY_RX = rx(r"annual\s+general\s+meeting|annual\s+general\s+and\s+special\s+meeting|annual\s+and\s+special\s+meeting|annual\s+(?:(?:share|stock)holders?\W{0,2}s?\s+)?meeting|annual\s+meeting\s+of\s+(?:share|stock)?holders|annual\s+meeting\s+of\s+members")
NOT_AGM_BODY_RX = rx(r"extraordinary\s+general\s+meeting|special\s+general\s+meeting|scheme\s+meeting|scheme\s+of\s+arrangement|"
                     r"court[\s\-]convened|class\s+meeting|asset\s+sale|sale\s+of\s+(?:the\s+)?(?:company'?s?\s+)?(?:assets|business)")
CGS_TITLE_RX = rx(r"corporate\s+governance(?:\s+statement)?")
G4_TITLE_RX = rx(r"appendix\s+4g")
G4_FORM_RX = [
    rx(r"key\s+to\s+(?:corporate\s+governance\s+)?disclosures?"),
    rx(r"we\s+have\s+(?:not\s+)?followed\s+the\s+recommendation"),
    rx(r"(?:if\s+)?(?:the\s+)?entity\s+has\s+followed\s+the\s+recommendation"),
]
HALF_TITLE_RX = rx(r"\b(?:half[\s\-]year(?:ly)?\s+(?:report|financial|results)|interim\s+(?:financial\s+)?report|appendix\s+4d|"
                   r"half[\s\-]year\s+ended)\b")
PRES_TITLE_RX = rx(r"\b(?:investor|results|full[\s\-]year\s+results|half[\s\-]year\s+results|annual\s+results|"
                   r"capital\s+markets?\s+day|corporate)\s+presentation\b")
RESULTS_TITLE_RX = rx(r"\b(?:appendix\s+4e|preliminary\s+final\s+report|full[\s\-]year\s+results|results\s+announcement|"
                      r"annual\s+results|financial\s+results|asx\s+(?:release|announcement))\b")
COVER_LETTER_RX = rx(r"\b(?:attach(?:ed|ment)?|enclos(?:ed|ure)|please\s+find|asx\s+(?:release|announcement)|"
                     r"company\s+announcements?\s+office|market\s+announcements?(?:\s+platform)?|"
                     r"lodg(?:e|es|ed|ing|ement)\s+(?:with|the\s+following)|today\s+(?:lodges|released?|announced?)|"
                     r"pursuant\s+to\s+listing\s+rule)\b")
RESULTS_HEADLINE_RX = rx(r"(?:full[\s\-]year\s+results|annual\s+results|results\s+for\s+announcement|appendix\s+4e)[^\n]{0,80}"
                         r"(?:financial\s+year\s+ended|year\s+ended|\bFY\s?\d{2})")

DOC_RX_NAMES = [
    ("Appendix 4E", r"appendix\s+4e"), ("Appendix 4G", r"appendix\s+4g"), ("Appendix 4D", r"appendix\s+4d"),
    ("Annual Report", r"annual\s+report"), ("Corporate Report", r"corporate\s+report"),
    ("Integrated Report", r"integrated\s+report"), ("Financial Report", r"financial\s+report"),
    ("Remuneration Report", r"remuneration\s+report"), ("Directors' Report", r"directors'?\s+report"),
    ("Notice of Meeting", r"notice\s+of\s+(?:annual\s+general\s+)?meeting"),
    ("Notice of AGM", r"notice\s+of\s+(?:the\s+)?(?:20\d\d\s+)?annual\s+general\s+meeting"),
    ("Corporate Governance Statement", r"corporate\s+governance\s+statement"),
    ("Results Presentation", r"(?:results|investor)\s+presentation"),
    ("Proxy Form", r"proxy\s+form"), ("Sustainability Report", r"sustainability\s+report"),
    ("Results Announcement", r"results\s+announcement"), ("Dividend", r"dividend\s+(?:notice|announcement)"),
]


def top_of(text, n):
    return flat(text)[:n]


def ar_contents_scan(doc, npages):
    """Find the contents page (within first npages) and parse its entries."""
    best = None
    for i in range(min(npages, doc.pages or 0)):
        t = doc.text(i)
        if not t:
            continue
        entries, titles_seq, nums_seq = parse_contents_entries(t)
        present = {k for k, r_ in SECTION_RX.items() if r_.search(flat(t))}
        if len(present) >= 2:
            # columns may be extracted as separate runs: try layout-mode text as well
            lt = doc.layout_text(i)
            if lt:
                e2, _, _ = parse_contents_entries(lt)
                seen = {(a_, b_) for a_, b_, _ in entries}
                entries += [e for e in e2 if (e[0], e[1]) not in seen]
        if (len(titles_seq) >= 3 and len(titles_seq) == len(nums_seq)
                and not any(n_ is not None and st == "stacked" for _, n_, st in entries)):
            entries += [(tt, nn, "paired") for tt, nn in zip(titles_seq, nums_seq)]
        found = {}
        for title, num, style in entries:
            for key, r_ in SECTION_RX.items():
                if key in found and found[key][1] is not None:
                    continue
                m = r_.search(title)
                if m and len(title) <= 70 and (len(m.group(0)) >= 0.35 * len(title)):
                    found[key] = (title, num)
        has_heading = bool(re.search(r"^\W*(?:table\s+of\s+)?contents\W*$|^\W*(?:in|inside)\s+this\s+report\W*$", t, re.I | re.M))
        score = len(found) + (1 if has_heading else 0)
        if len(found) >= 3 or (has_heading and len(found) >= 2):
            if best is None or score > best["score"]:
                best = {"page": i, "entries": entries, "found": found, "score": score, "heading": has_heading}
    return best


def parse_contents_entries(text):
    """Return (entries, titles_seq, nums_seq); entries are (title, number|None, style)."""
    entries = []
    titles_seq, nums_seq = [], []
    prev_title_only = None
    for raw in text.split("\n"):
        line = flat(raw)
        if not line:
            prev_title_only = None
            continue
        line = re.sub(r"[.\u2026\u00b7_]{2,}", " ", line)
        line = flat(line)
        if re.fullmatch(r"\d{1,3}", line):
            nums_seq.append(int(line))
            if prev_title_only:
                entries.append((prev_title_only, int(line), "stacked"))
            prev_title_only = None
            continue
        found_any = False
        for m in re.finditer(r"([A-Za-z][A-Za-z'&,\-/() ]{2,70}?)\s+(\d{1,3})(?=\s+[A-Za-z]|\s*$)", line):
            ttl = flat(m.group(1))
            if re.search(r"\b(?:ended|ending|year|june|july|december|january|march|september|october|november|august|april|february|may)$", ttl, re.I):
                continue
            entries.append((ttl, int(m.group(2)), "trailing"))
            found_any = True
        for m in re.finditer(r"(?:(?<=\s)|^)(\d{1,3})\s+(?:(?:20\d\d|FY\s?\d{2,4})\s+)?([A-Za-z][A-Za-z'&,\-/() ]{2,70}?)(?=\s+\d{1,3}\s+[A-Za-z]|\s*$)", line):
            entries.append((flat(m.group(2)), int(m.group(1)), "leading"))
            found_any = True
        if not found_any and len(line) <= 70 and re.search(r"[A-Za-z]{3}", line):
            prev_title_only = line
            if not re.fullmatch(r"(?:table\s+of\s+)?contents", line, re.I):
                titles_seq.append(line)
                entries.append((line, None, "title"))
        else:
            prev_title_only = None
    return entries, titles_seq, nums_seq


def pick_entry(entries, regex, dominant):
    cands = []
    for title, num, style in entries:
        if num is None:
            continue
        m = regex.search(title)
        if m and len(title) <= 70 and len(m.group(0)) >= 0.35 * len(title):
            cands.append((title, num, style))
    if not cands:
        return None
    for c in cands:
        if c[2] in (dominant, "stacked"):
            return c
    return cands[0]


def dominant_style(entries):
    t = sum(1 for e in entries if e[2] == "trailing")
    l_ = sum(1 for e in entries if e[2] == "leading")
    return "leading" if l_ > t else "trailing"


# ---------------------------------------------------------------------------
# NOM extraction
# ---------------------------------------------------------------------------

# 1.2.7: \b after the label so "DATED NOVEMBER 3, 2026" (the sign-off) is not read as a Date: label; "Time and date" is a label too
_LABEL_LINE_RE = rx(r"^\s*(date\s*(?:and|&)\s*time|time\s*(?:and|&)\s*date|date|time|venue|location|place|when|where|in[\s\-]person|online)\b\s*(?:of\s+(?:the\s+)?meeting)?\s*[:\-]?\s*(.*)$")


def _bad_content_start(c):
    return bool(re.match(r"^(of|for|and|is|to|will|that|the\s+meeting|by|in|this|these)\b", c, re.I)) and not re.match(r"^\d", c)


_VENUE_VERB_RX = rx(r"\b(?:is|are|was|were|will|shall|would|describ\w*|propos\w*|approv\w*|consider\w*|resolution|resolutions|"
                    r"business|narrative|explanat\w*|shareholders?|notice|vote|voting|entitled|pursuant)\b")
_VENUE_ADDR_RX = rx(r"\d|\b(?:street|st\.?|road|rd\.?|avenue|ave\.?|level|hotel|centre|center|room|hall|ballroom|theatre|theater|"
                    r"auditorium|office|boardroom|building|house|tower|square|place|parade|drive|highway|terrace|lane|club|"
                    r"virtual|online|webcast|live\s*stream|convention|exhibition|conference|resort|suite|floor|plaza|wharf|quay)\b")


def plausible_venue(v, labelled):
    if not v:
        return False
    v = flat(v)
    if len(v) < 6 or len(v) > (160 if labelled else 120):
        return False
    if _VENUE_VERB_RX.search(v):
        return False
    if not labelled and not _VENUE_ADDR_RX.search(v):
        return False
    if labelled and not _VENUE_ADDR_RX.search(v) and len(v.split()) > 12:
        return False
    return True


_MEMO_LINE_RE = rx(r"^\s*(?:to|from|facsimile|fax|pages|subject|company|attention|attn|re)\b")


def cover_note_dates(text):
    """Dates printed on a fax / memo / ASX-release cover note (lodgement dates, never the meeting date)."""
    lines = [flat(x) for x in (text or "").split("\n") if flat(x)]
    out = set()
    memo = sum(1 for ln in lines[:25] if _MEMO_LINE_RE.match(ln)) >= 2
    release = any(re.search(r"\basx\s+(?:release|announcement)|company\s+announcements?\s+office|market\s+announcements?", ln, re.I) for ln in lines[:8])
    for k, ln in enumerate(lines[:25]):
        m = re.match(r"^\s*date\s*[:\-]?\s*(.+)$", ln, re.I)
        if m and (memo or release):
            for d in find_dates(m.group(1)):
                if d["date"]:
                    out.add(d["date"])
        elif release and k < 5:
            for d in find_dates(ln):
                if d["date"] and not d["wd"] and len(ln) < 40:
                    out.add(d["date"])
    return out


_SPLIT_DAY_RX = re.compile(r"\b(\d) (\d) (?=(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b)")


def fix_split_day(s):
    """Kerned PDFs extract the day of month as two characters ("Wednesday, 2 1 October"): rejoin them ("21 October")."""
    return _SPLIT_DAY_RX.sub(r"\1\2 ", s or "")


def extract_meeting(text, exclude=None):
    """text = multi-line normalised text of first pages. Returns dict.  exclude = cover-note (lodgement) dates that are never the
    meeting date; a date on or before the latest of them is treated as a lodgement date and the search continues."""
    exclude = set(exclude or ())
    lodged = max(exclude) if exclude else None
    res = {"date": None, "date_raw": None, "wd_printed": None, "time": None, "venue": None,
           "transposed": False, "source": None, "date_invalid": False}
    lines = text.split("\n")
    segs = []  # (label, content)
    i = 0
    while i < len(lines):
        m = _LABEL_LINE_RE.match(lines[i])
        if m:
            label = re.sub(r"\s+", " ", m.group(1).lower().replace("&", "and"))
            content = m.group(2).strip()
            if content and _bad_content_start(content):
                i += 1
                continue
            j = i + 1
            extra = 0
            is_venue = label in ("venue", "location", "place", "where", "in person", "in-person")
            while j < len(lines) and extra < (5 if label in ("in person", "in-person") else 3 if is_venue else 2):
                nxt = lines[j].strip()
                if not nxt or _LABEL_LINE_RE.match(nxt):
                    break
                cur = content
                if label in ("in person", "in-person"):
                    cont = True
                elif is_venue:
                    cont = bool(cur.endswith((",", "-")) or not cur or re.match(r"^[a-z0-9]|^(?:level|suite|floor|cnr|corner)\b", nxt)
                                or re.match(r"^[A-Z][a-z]+\s+(?:VIC|NSW|QLD|WA|SA|TAS|ACT|NT)\b", nxt))
                else:
                    cont = not cur or (not find_dates(cur) and not find_time(cur, allow24=True)) or cur.endswith(",")
                if not cont:
                    break
                content += " " + nxt
                j += 1
                extra += 1
            segs.append((label, flat(content)))
            i = j
        else:
            i += 1
    chosen = None
    for label, content in segs:
        if label in ("date", "time", "date and time", "time and date", "when"):
            ds = [d for d in find_dates(content)]
            if label == "date" and ds and ds[0]["date"] in exclude:
                continue          # cover-note 'Date' line: lodgement date, not the meeting date
            tm = find_time(content, allow24=True)
            if label == "time" and ds:
                res["transposed"] = True
            if label == "date" and not ds and tm:
                res["transposed"] = True
            if ds and chosen is None:
                chosen = ("label", ds[0], content, label)
            if tm and res["time"] is None:
                res["time"] = tm
        elif label in ("venue", "location", "place", "where", "in person", "in-person") and res["venue"] is None and plausible_venue(content, True):
            res["venue"] = content[:200]
    if chosen and chosen[3] == "date":
        # 1.2.7: a bare "Date: 18 September 2026" is often the notice's own sign-off date. When the opening sentence ("... Meeting ... will be held
        # at ... on Wednesday, 21 October 2026") gives a different date with a printed weekday, that sentence is the meeting date.
        ftp = fix_split_day(flat(text))
        for mm in re.finditer(r"(?:will\s+be\s+held|is\s+to\s+be\s+held|to\s+be\s+held)", ftp, re.I):
            if not re.search(r"meeting|agm", ftp[max(0, mm.start() - 160):mm.start()], re.I):
                continue
            dsp = [d for d in find_dates(ftp[mm.start(): mm.start() + 450]) if d["date"] is not None and d["wd"]]
            if dsp:
                if dsp[0]["date"] != chosen[1]["date"] and dsp[0]["date"] > chosen[1]["date"]:
                    chosen = None
                break
    if chosen and lodged and chosen[1]["date"] is not None and chosen[1]["date"] <= lodged:
        chosen = None             # earlier than the cover-note date: a lodgement date, keep looking
        res["time"] = None
    if chosen:
        _, d, content, _lab = chosen
        res.update(date=d["date"], date_raw=d["raw"], wd_printed=d["wd"], source="labelled DATE/TIME")
        res["date_invalid"] = d["date"] is None
    else:
        # phrase search
        ft = fix_split_day(flat(text))
        cand = None
        for m in re.finditer(r"(?:will\s+be\s+held|is\s+to\s+be\s+held|to\s+be\s+held|will\s+take\s+place|is\s+convened|hereby\s+given)", ft, re.I):
            win = ft[m.start(): m.start() + 450]
            ds = [d for d in find_dates(win) if not (lodged and d["date"] is not None and d["date"] <= lodged)]
            if ds:
                cand = (ds[0], win, m.start())
                break
        if cand is None:
            ds = [d for d in find_dates(ft[:6000]) if not (lodged and d["date"] is not None and d["date"] <= lodged)]
            ds = [d for d in ds if d["wd"]] or ds
            if ds:
                cand = (ds[0], ft[ds[0]["start"] - 200 if ds[0]["start"] > 200 else 0: ds[0]["start"] + 250], 0)
        if cand:
            d, win, _ = cand
            res.update(date=d["date"], date_raw=d["raw"], wd_printed=d["wd"], source="phrase")
            res["date_invalid"] = d["date"] is None
            tm = find_time(win)
            if tm and res["time"] is None:
                res["time"] = tm
            if res["venue"] is None:
                mv = re.search(r"\bheld\s+(?:at|in)\s+(?:the\s+)?(.+?)(?:\s+on\s+|\s+at\s+\d|,\s*(?:on\s+)?" + WEEKDAY_RE + r"|\.\s|$)", win, re.I)
                if mv:
                    v = flat(mv.group(1))
                    if v and not _TIME_RE_CI.fullmatch(v) and plausible_venue(v, False):
                        res["venue"] = v[:200]
                if res["venue"] is None:
                    mv = re.search(r"\b(?:at\s+\d{1,2}(?:[.:]\d{2})?\s*[ap]\.?m\.?(?:\s*\([A-Za-z]+\))?(?:,|\s)\s*(?:at\s+)?(?:the\s+)?)([A-Z][^.]{8,160})", win)
                    if mv and plausible_venue(mv.group(1), False):
                        res["venue"] = flat(mv.group(1))[:200]
    return res


# ---------------------------------------------------------------------------
# main per-file check
# ---------------------------------------------------------------------------

def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def base_result(path):
    return {
        "file": path, "size_bytes": None, "sha256": None, "pdf_header_ok": False,
        "pages": None, "encrypted": False, "decrypt_ok": None, "text_extractable": False,
        "first_page_excerpt": "", "entity_found": None, "entity_match_type": None, "other_entities": [],
        "period_end_found": None, "period_end_date": None, "period_ok": None,
        "doctype_guess": "UNKNOWN", "doctype_scores": {}, "verdict": "suspect", "reasons": [], "warnings": [],
        "kind": None, "combined_cgs_4g": False,
        # AR extras
        "contents_page_pdf": None, "remuneration_report_page_printed": None,
        "corporate_governance_page_printed": None, "cg_statement_separate": None,
        "page_offset_pdf_minus_printed": None, "remuneration_report_pdf_page_found": None,
        "corporate_governance_pdf_page_found": None,
        "remuneration_report_implied_offset": None, "corporate_governance_implied_offset": None,
        "remuneration_report_printed_unverified": None, "corporate_governance_printed_unverified": None,
        "remuneration_report_located_by": None, "remuneration_scan_complete": None, "rem_separate_evidence": None,
        "cover_letter_attachments": [], "cover_letter_detected": False,
        # NOM extras
        "meeting_date": None, "meeting_weekday_printed": None, "meeting_weekday_computed": None,
        "meeting_time": None, "meeting_venue": None, "meeting_type": None,
        # honesty
        "checks_made": [], "checks_skipped": [],
        # ABN identity evidence
        "info": [], "company_name_used": None, "company_name_source": None,
        "abn_expected": None, "abn_alt_expected": [], "abn_source": None, "abn_registry_verification": None,
        "abn_found": [], "abn_match": "n/a", "abn_conflict": [],
    }


class Verdict:
    def __init__(self, res):
        self.res = res
        self.wrong = []
        self.suspect = []
        self.notes = []

    def w(self, reason):
        self.wrong.append(reason)

    def s(self, reason):
        self.suspect.append(reason)

    def note(self, msg):
        if msg not in self.notes:
            self.notes.append(msg)

    def info(self, msg):
        if msg not in self.res["info"]:
            self.res["info"].append(msg)

    def warn(self, msg):
        if msg not in self.res["warnings"]:
            self.res["warnings"].append(msg)

    def finish(self):
        r = self.res
        if self.wrong:
            r["verdict"] = "wrong"
        elif self.suspect:
            r["verdict"] = "suspect"
        else:
            r["verdict"] = "confirmed"
        reasons = list(self.wrong) + list(self.suspect)
        if r["verdict"] == "confirmed":
            reasons = ["all checks passed: " + ", ".join(r["checks_made"][:8])] if r["checks_made"] else ["all checks passed"]
            reasons += self.notes
        r["reasons"] = reasons


def extract_cover_letter_attachments(doc, npages=4):
    """Best effort: detect an ASX cover letter / release page and list the documents it names."""
    items = []
    pages_note = None
    letter = False
    headline = False
    for i in range(min(npages, doc.pages or 0)):
        t = doc.text(i)
        if not t:
            continue
        ft = flat(t)
        has_letter_words = bool(COVER_LETTER_RX.search(ft)) and i <= 2
        has_headline = bool(RESULTS_HEADLINE_RX.search(t)) and i <= 1
        if not (has_letter_words or has_headline):
            continue
        if has_headline:
            headline = True
        if has_letter_words:
            letter = True
        lines = t.split("\n")
        for k, ln in enumerate(lines):
            l2 = flat(ln)
            if not l2:
                continue
            hit = any(re.search(p, l2, re.I) for _, p in DOC_RX_NAMES)
            bullet = bool(re.match(r"^[\u2022\u25cf\u25aa\u2013\-*\d\.\)]+\s+\S", l2))
            attach_ctx = bool(re.search(r"attach|enclos|following\s+documents?|please\s+find", l2, re.I))
            if (hit and (bullet or attach_ctx or len(l2) <= 90)) or (attach_ctx and len(l2) <= 160):
                s_ = l2[:140]
                if s_ not in items:
                    items.append(s_)
        mp = re.search(r"\bpages?\s*[:\-]?\s*(\d{1,4})\b", ft, re.I)
        if mp and pages_note is None:
            pages_note = "Pages %s" % mp.group(1)
    if pages_note and (letter or headline):
        items.append("[" + pages_note + "]")
    return (letter or headline), items[:20], headline


def estimate_page_offset(doc, skip_pages, extra_samples):
    votes = {}
    n = doc.pages or 0
    idxs = list(range(1, min(n, 14)))
    idxs += [i for i in extra_samples if i < n and i not in idxs]
    for i in idxs:
        if i in skip_pages:
            continue
        t = doc.text(i)
        if not t:
            continue
        lines = [flat(x) for x in t.split("\n") if flat(x)]
        if not lines:
            continue
        cands = lines[:2] + lines[-2:]
        for ln in cands:
            num = None
            if re.fullmatch(r"\d{1,3}", ln):
                num = int(ln)
            elif len(ln) <= 70 and re.search(r"annual\s+report|corporate\s+report|integrated\s+report|\breport\s+20\d\d", ln, re.I):
                m = re.match(r"^(\d{1,3})\s*[|•·\-]?\s*[A-Za-z]", ln) or re.search(r"[A-Za-z0-9\)]\s*[|•·\-]?\s*(\d{1,3})$", ln)
                if m:
                    num = int(m.group(1))
                    if num >= 1900:
                        num = None
            if num is not None and 0 < num < 600:
                off = (i + 1) - num
                if 0 <= off <= 40:
                    votes.setdefault(off, set()).add(i)
                break
    if not votes:
        return None
    off, pages = max(votes.items(), key=lambda kv: len(kv[1]))
    if len(pages) >= 2:
        return off
    return None


# Remuneration report in its many names: Australian "Remuneration Report", UK-style "Directors' Remuneration Report" /
# "Report on Directors' Remuneration" / "Remuneration Committee Report", Canadian/US "Compensation Discussion and Analysis".
REM_ANY = (r"(?:(?:directors'?\s+)?remuneration(?:\s+policy)?\s+(?:committee\s+)?report|report\s+on\s+(?:directors'?\s+)?remuneration|"
           r"(?:remuneration|compensation)(?:\s+(?:and|&)\s+\w+){0,2}\s+committee\s+report|"
           r"(?:people|nominations?|governance)\s+(?:and|&)\s+(?:remuneration|compensation)\s+committee\s+report|"
           r"compensation\s+discussion\s+(?:and|&)\s+analysis|(?:statement\s+of\s+)?executive\s+compensation|compensation\s+report)")
# 1.2.8: a contents page entry that is only "Remuneration" (Summerset: "Remuneration 110") is the remuneration report; used for contents entries only,
# not for the heading scan, where a bare "Remuneration" line is too common to trust
REM_CONTENTS_RX = rx(REM_ANY + r"|^\W*(?:directors'?\s+|executive\s+)?remuneration\W*$")
CG_CONTENTS_RX = rx(SECTION_PATTERNS["corporate_governance"] + r"|^\W*governance\W*$")
_REM_HEAD_RX = rx(r"^\W*" + REM_ANY + r"\b")
_CG_HEAD_RX = rx(r"^\W*corporate\s+governance(?:\s+statement)?\b")
_DIR_HEAD_RX = rx(r"^\W*directors?'?s?'?\s+report\b")
_CG_SEPARATE_RX = rx(r"(?:available|published|found|located|set\s+out|accessible|viewed?|can\s+be\s+(?:found|viewed|accessed))\s+(?:\w+\s+){0,3}?(?:on|at|via|from)\s+(?:our|the|its)?\s*(?:company'?s?\s+)?(?:website|web\s?site|www\.)|"
                     r"lodged\s+(?:separately|with\s+(?:the\s+)?asx)|separately\s+(?:lodged|released|published|provided)|"
                     r"(?:provided|released|issued|published|submitted|made\s+available)\s+separately|"
                     r"separate(?:ly)?\s+(?:from|to)\s+(?:this|the)\s+(?:annual|corporate)\s+report|released\s+in\s+conjunction\s+with")


_HEAD_SQ = {id(_REM_HEAD_RX): ("remunerationreport", "directorsremunerationreport", "remunerationcommitteereport", "directorsremunerationcommitteereport",
                        "reportonremuneration", "reportondirectorsremuneration", "compensationdiscussionandanalysis",
                        "executivecompensation", "statementofexecutivecompensation", "compensationreport", "compensationcommitteereport"),
            id(_CG_HEAD_RX): ("corporategovernance",),
            id(_DIR_HEAD_RX): ("directorsreport", "directorreport")}


_AGENDA_PAGE_RX = rx(r"business\s+of\s+the\s+meeting|to\s+receive\s+and\s+(?:consider|adopt|table)|ordinary\s+business|special\s+business|"
                     r"\bitems?\s+\d|\bresolutions?\s+\d|notice\s+is\s+(?:hereby\s+)?given")
_AR_ONLY_HEAD_RX = rx(r"^\W*(?:independent\s+auditor'?s?'?\s+report|auditor'?s?'?\s+report|notes\s+to\s+(?:the\s+)?(?:consolidated\s+)?financial\s+statements|"
                      r"(?:consolidated\s+)?statements?\s+of\s+(?:profit\s+or\s+loss|financial\s+position|comprehensive\s+income|cash\s+flows?|changes\s+in\s+equity))\b")


def head_lines_match(text, regex, nlines=10, sq=None):
    """Heading in the first lines of a page; also tries two adjacent lines joined (headings wrapped over lines)."""
    lines = [flat(x) for x in text.split("\n") if flat(x)][:nlines + 1]
    cands = list(lines[:nlines])
    cands += [lines[k] + " " + lines[k + 1] for k in range(min(len(lines) - 1, nlines))
              if len(lines[k]) <= 40 and len(lines[k + 1]) <= 40]
    for ln in cands:
        if len(ln) > 70 or re.search(r"(?:\s|\.)\d{1,3}$", ln):
            continue
        if regex.search(ln):
            return True
        if sq and any(squeeze(ln).startswith(p) for p in sq):
            return True
    return False


_REM_LOOSE_RX = rx(r"^\W*(?:(?:\d{1,2}[.)]|section\s+\d{1,2})\s+)?(?:(?:20\d\d|fy\s?\d{2,4})\s+)?(?:(?:audited|abridged|unaudited)\s+)*"
                   r"(?:(?:directors'?\s+|annual\s+|financial\s+)report\s*[\u2013\u2014\-:|>]+\s*)?" + REM_ANY +
                   r"(?:\s*[\u2013\u2014\-:(]\s*(?:audited|unaudited)\s*\)?)?\s*$")
_REM_RUNHEAD_RX = rx(REM_ANY + r"\s*$")
_CONTINUED_RX = re.compile(r"\s*[\(\[\-\u2013\u2014]?\s*(?:conti\s?nued|cont'?d\.?)\s*[\)\]]?\s*$", re.I)
_REM_START_MARK_RX = rx(r"^\W*\(?\s*start\s+of\s+(?:the\s+)?(?:audited\s+)?remuneration\s+report|"
                        r"(?:presents?|submits?|are\s+pleased\s+to\s+present)\s+(?:the\s+|our\s+)?(?:\d{4}(?:/\d{2,4})?\s+|fy\s?\d{2,4}\s+)?(?:audited\s+)?remuneration\s+report|"
                        r"remuneration\s+report\s+(?:has\s+been\s+|is\s+)?(?:set\s+out|structured|organi[sz]ed|divided)\s+(?:under|into|as\s+follows|in\s+the\s+following)")
_RUNHEAD_STOP = {"the", "our", "this", "in", "to", "of", "see", "and", "a", "an", "refer", "with", "on", "for", "within", "from"}


def rem_head_loose(text):
    """Remuneration Report heading as a page heading or running head that head_lines_match misses: a page number or
    '(continued)' after it, 'Audited' / '2026' / "Directors' Report -" before it, or a running head after another label
    ('Remuneration outcomes for FY2026   Remuneration Report'). Not used on contents-like pages (many lines ending in a page number)."""
    lines = [flat(x) for x in text.split("\n") if flat(x)]
    if len(lines) < 3:
        return False
    contents_like = sum(1 for ln in lines if re.search(r"[A-Za-z\)]\s\d{1,3}$", ln)) >= 6
    if any(_REM_START_MARK_RX.search(ln) for ln in lines[:14]):
        return True
    cands = lines[:10] + lines[-6:]
    for ln in cands:
        if len(ln) > 100:
            continue
        if contents_like and re.search(r"\s\d{1,3}$", ln):
            continue
        s = re.sub(r"\s+\d{1,3}$", "", ln).strip()
        s = _CONTINUED_RX.sub("", s).strip()
        s = re.sub(r"\s+\d{1,3}$", "", s).strip()
        if not s or s.endswith((".", ",", ";", ":")):
            continue
        if _REM_LOOSE_RX.search(s):
            return True
        m = _REM_RUNHEAD_RX.search(s)
        if m and m.start() > 0:
            before = s[:m.start()].split()
            if 0 < len(before) <= 6 and before[-1].lower().strip("'\u2019") not in _RUNHEAD_STOP and not re.search(r"\b(?:see|refer|page|pages)\b", s, re.I):
                return True
    return False


def _g4_title_line(tp):
    """'Appendix 4G' as a title line of the page, not as a bullet or a sentence in a cover note
    (an ASX release listing 'Appendix 4G' among separately lodged documents is not itself the 4G)."""
    for ln in (tp or "").splitlines():
        if not G4_TITLE_RX.search(ln):
            continue
        st = ln.strip()
        if re.match(r"^[\u2022\u25CF\u25AA\-\u2013*\u00b7]", st):
            continue
        if len(st.split()) > 18:
            continue
        return True
    return False


BODY_NAME_CONFIRM_MENTIONS = 4
_ENTITY_SUFFIX_RX = re.compile(r"\b(?:limited|ltd|plc|inc|incorporated|corporation|corp|company|holdings|group|trust|fund|nl|pty|llc|lp|ag|n\.?v|s\.?a|reit|partners|bank|capital|resources|energy|mining|minerals)\b", re.I)
_PROVIDER_RX = re.compile(r"computershare|automic|link\s+market|boardroom|mufg|mpms|registry|registrar|investor\s+services|share\s*registry|"
                          r"auditor|pricewaterhouse|\bpwc\b|deloitte|\bkpmg\b|ernst|\bey\b|\bbdo\b|grant\s+thornton|\brsm\b|moore\s+stephens|"
                          r"law\s+firm|solicitor|\bcorrs\b|allens|herbert\s+smith|king\s*&\s*wood|ashurst|clayton\s+utz", re.I)


_STRONG_SUFFIX_RX = re.compile(r"\b(?:limited|ltd|plc|inc|incorporated|corporation|corp|pty|nl|llc|lp|n\.?v)\b\.?", re.I)
_HEADING_WORD_RX = re.compile(r"\b(?:management|risk|risks|review|report|details|overview|statement|governance|remuneration|directors?|key|summary|financial)\b", re.I)


def _noise_entity(name):
    """A name found near the cover that is not another listed entity: a section heading, a share registry, an auditor, a law firm."""
    n = flat(name or "")
    if not n:
        return True
    if _PROVIDER_RX.search(n):
        return True
    # 1.2.7: "Services Pty Ltd" is the tail of a registry name ("Computershare Investor Services Pty Ltd") cut at a line break
    if re.fullmatch(r"\W*(?:\w+\s+)?services\W*", re.sub(r"\b(?:pty|ltd|limited|inc|corp|plc|nl)\b\.?", "", n, flags=re.I).strip(), re.I):
        return True
    if not _ENTITY_SUFFIX_RX.search(n):
        return True
    return bool(_HEADING_WORD_RX.search(n)) and not _STRONG_SUFFIX_RX.search(n)


def _declared_is_target(declared, company_name):
    if not declared or not company_name:
        return False
    d = squeeze(re.sub(r"[.\s]+$", "", declared))
    for v in name_variants(company_name):
        v = squeeze(re.sub(r"[.\s]+$", "", v))
        if v and len(v) >= 5 and (v == d or v in d or d in v):
            return True
    return False


def _name_mentions(pages, company_name):
    """Most occurrences of any name variant of the target in the text of the given pages (spacing and punctuation ignored)."""
    if not company_name:
        return 0
    t = squeeze("\n".join(pages))
    best = 0
    for v in name_variants(company_name):
        v = squeeze(v)
        if v and len(v) >= 6:
            best = max(best, t.count(v))
    return best


def foot_heading_with_number(text, regex, sq, printed):
    """Section label printed at the foot/sidebar immediately followed by the page's own printed number."""
    if printed is None:
        return False
    tail = [flat(x) for x in text.split("\n") if flat(x)][-10:]
    for k in range(len(tail)):
        for span in (1, 2):
            if k + span >= len(tail):
                continue
            seg = " ".join(tail[k:k + span])
            if re.fullmatch(r"0*%d" % printed, tail[k + span]) and (regex.search(seg) or (sq and any(squeeze(seg).startswith(p) for p in sq))):
                return True
    return False


_REM_BODY_RX = rx(r"^the\s+(?:directors|board)\s+(?:present|submit|are\s+pleased\s+to\s+present)\s+(?:the\s+)?[\w\s'.\-]{0,40}?remuneration\s+report")


def rem_body_start(text):
    lines = [flat(x) for x in text.split("\n") if flat(x)][:3]
    return any(_REM_BODY_RX.search(ln) for ln in lines)


def rem_separate_in(text):
    """Text near a mention of the remuneration report saying it is published separately / on the website."""
    ft = flat(text)
    for m in re.finditer(r"remuneration\s+report|compensation\s+discussion", ft, re.I):
        win = ft[max(0, m.start() - 250): m.end() + 300]
        if _CG_SEPARATE_RX.search(win):
            return flat(win)[:160]
    return None


def cg_separate_in(text):
    ft = flat(text)
    for m in re.finditer(r"corporate\s+governance", ft, re.I):
        win = ft[max(0, m.start() - 250): m.end() + 300]
        if _CG_SEPARATE_RX.search(win):
            return flat(win)[:160]
    return None


_NOT_AGM_TITLE_RX = rx(r"(?:extraordinary|special)\s+general\s+meeting|scheme\s+meeting|court[\s\-]convened|capital\s+(?:return|reduction)|"
                       r"asset\s+sale|sale\s+of\b|demerger|buy[\s\-]?back|class\s+meeting|\begm\b|"
                       r"(?<!annual )(?<!annual\s\s)\bgeneral\s+meeting")


def _title_text(lines):
    """The line(s) carrying 'Notice of ...' (plus a wrapped continuation line), not the lead sentence."""
    for k, ln in enumerate(lines):
        sq = squeeze(ln)
        if re.search(r"notice\s+of", ln, re.I) or sq.startswith("noticeof"):
            txt = ln
            if k + 1 < len(lines) and not re.search(r"meeting|agm", ln, re.I) and len(lines[k + 1]) < 80:
                txt += " " + lines[k + 1]
            elif k + 1 < len(lines) and len(lines[k + 1]) < 60 and re.match(r"(?:and|&)\s", lines[k + 1], re.I):
                txt += " " + lines[k + 1]
            return txt
    return None


def classify_notice(pages, ft8, V):
    """Decide AGM vs other meeting from the title line(s) of the page carrying the notice title."""
    for pg in pages:
        lines = [flat(x) for x in pg.split("\n") if flat(x)][:5]
        title = _title_text(lines)
        block = " ".join(lines)
        sq = squeeze(block)
        if title is None:
            if not (NOM_ANY_RX.search(block) or NOM_OTHER_RX.search(block) or ("noticeof" in sq and "meeting" in sq)):
                continue
            title = block
        tsq = squeeze(title)
        tsq = squeeze_noyear(title)
        agm_t = bool(NOM_AGM_RX.search(title) or "noticeofannualgeneralmeeting" in tsq or "noticeofannualgeneralandspecialmeeting" in tsq or "noticeofagm" in tsq)
        other_m = _NOT_AGM_TITLE_RX.search(title)
        if agm_t and not other_m:
            return "AGM"
        if agm_t and other_m:
            V.warn("title also names: %s" % flat(other_m.group(0)))
            return "other"
        if other_m:
            return "other"
        # plain "Notice of Meeting" / "Notice of Meeting of Shareholders": decide from the body
        agm_body = bool(AGM_BODY_RX.search(ft8))
        not_agm_body = bool(NOT_AGM_BODY_RX.search(ft8))
        if agm_body and not (not_agm_body and not re.search(r"re-?elect|remuneration\s+report", ft8, re.I)):
            return "AGM"
        return "other"
    agm_body = bool(AGM_BODY_RX.search(ft8))
    return "AGM" if agm_body else "other"


def check_file(path, kind, code, year, company_name, fy_end_month, fast, pypdf, abn_ctx=None):
    res = base_result(path)
    res["kind"] = kind
    abn_ctx = abn_ctx or {"abn": None, "alts": [], "map": {}, "warnings": [], "info": []}
    res["abn_expected"] = abn_ctx.get("abn")
    res["abn_alt_expected"] = list(abn_ctx.get("alts", []))
    res["abn_source"] = abn_ctx.get("abn_source")
    res["company_name_used"] = company_name
    for _fn in (abn_ctx.get("former_names") or []):      # 1.2.7: accept the former name(s) of a renamed company as the same entity
        if _fn and company_name and _fn.lower() not in company_name.lower():
            company_name = company_name + " | " + _fn
    res["company_name_source"] = abn_ctx.get("name_source")
    V = Verdict(res)
    t0 = time.time()

    try:
        res["size_bytes"] = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(2048)
        res["sha256"] = sha256_of(path)
    except OSError as e:
        V.w("cannot read file: %s" % _short(e))
        V.finish()
        return res

    res["pdf_header_ok"] = head[:4] == b"%PDF"
    if res["size_bytes"] == 0:
        V.w("empty file")
        V.finish()
        return res
    if not res["pdf_header_ok"]:
        hl = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        if hl.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<?xml", b"<!--")) or b"<html" in head.lower():
            V.w("HTML saved as .pdf (not a PDF)")
        else:
            V.w("not a PDF (missing %PDF header)")
        V.finish()
        return res
    res["checks_made"].append("pdf header")

    doc = Doc(path, pypdf)
    doc.open()
    res["encrypted"] = doc.encrypted
    res["decrypt_ok"] = doc.decrypt_ok
    res["pages"] = doc.pages
    if doc.encrypted and not doc.decrypt_ok:
        V.s("encrypted, could not read" + (" (%s)" % doc.error if doc.error else ""))
        V.finish()
        return res
    if doc.encrypted:
        V.warn("encrypted (opened with empty user password)")
    if doc.pages is None:
        V.s("PDF could not be parsed: %s" % (doc.error or "unknown error"))
        V.finish()
        return res
    if doc.pages == 0:
        V.w("PDF has zero pages")
        V.finish()
        return res
    res["checks_made"].append("page count (%d)" % doc.pages)

    n = doc.pages
    # ---- text extraction (first 12 pages, lazily) ----
    p8 = [doc.text(i) for i in range(min(n, 8))]
    p12 = p8 + [doc.text(i) for i in range(8, min(n, 12))]
    # blank / watermark-only pages do not count towards "the first 3 pages"
    tx_idx = [i for i in range(len(p12)) if len(flat(p12[i])) >= 20]
    first3 = "\n".join(p12[i] for i in tx_idx[:3])
    nchars3 = len(flat(first3))
    res["text_extractable"] = nchars3 >= 200
    res["first_page_excerpt"] = flat(p8[0])[:300] if p8 else ""
    if not res["text_extractable"]:
        if nchars3 < 30:
            V.s("text not extractable (first 3 pages give %d chars): scanned/image PDF, content checks not made" % nchars3)
        else:
            V.s("very short text (%d chars in first 3 pages of a %d-page file): content checks not made" % (nchars3, n))
        res["checks_skipped"].append("entity/doctype/period checks (no extractable text)")
        V.finish()
        return res
    res["checks_made"].append("text extractable")

    # ---- entity: must be in the cover header block (first text page), not only in body text ----
    # header block = first text page (plus the next text page when the first is only a few lines, e.g. a short letter)
    cpage = tx_idx[0] if tx_idx else 0
    hdr = header_lines(p12[cpage], 25)
    if len(flat(p12[cpage])) < 120 and len(tx_idx) > 1:
        hdr += header_lines(p12[tx_idx[1]], max(0, 25 - len(hdr)))
    letter, attach, headline_seen = extract_cover_letter_attachments(doc, 4)
    lcodes, issuer_codes = all_labelled_codes([p12[i] for i in tx_idx[:3]])
    # ABN evidence: cover zone = header block of the first text page, plus the next text page when the first is a short
    # logo page or the next page is also a cover letter
    cover_pages = {cpage}
    if len(tx_idx) > 1 and (len(flat(p12[cpage])) < 120 or COVER_LETTER_RX.search(flat(p12[tx_idx[1]]))):
        cover_pages.add(tx_idx[1])
    abn_recs, abn_invalid, abn_dropped = abn_collect(p12, cpage, cover_pages, code, company_name, abn_ctx)
    abn_pos = abn_positive(abn_recs) if (abn_ctx.get("abn") or abn_ctx.get("alts")) else []
    cover_lines = [ln_ for pi_ in sorted(cover_pages) for ln_ in header_lines(p12[pi_], ABN_COVER_LINES)]
    H = entity_in_header(strip_role_lines(hdr), code, company_name)
    ocodes, odisplay, declared = find_other_entities(hdr, code, company_name)
    res["other_entities"] = odisplay
    if declared:
        res["other_entities_declared_name"] = declared
    who = "%s%s" % (code.upper(), (" / " + company_name) if company_name else "")
    paren_codes = []
    for ln_ in hdr[:14]:
        for m_ in re.finditer(r"\(\s*ASX\s*[:\-]\s*([A-Z][A-Z0-9]{1,4})\s*\)", ln_):
            if m_.group(1) not in paren_codes:
                paren_codes.append(m_.group(1))
    # an issuer-labelled line ("Company:", "Issuer:", "Entity:") that names a different entity
    issuer_other_name = None
    issuer_label_pos = None
    if company_name:
        vq = [squeeze(v) for v in name_variants(company_name)]
        for pj_, t_ in [(i, p12[i]) for i in tx_idx[:3]]:
            for lj_, ln_ in enumerate(header_lines(t_, 14)):
                if _ISSUER_LABEL_RX.match(ln_):
                    content = _ISSUER_LABEL_RX.sub("", ln_).strip()
                    if (re.search(r"\b(?:limited|ltd|pty|plc|holdings|group|trust|fund|corporation|nl|inc)\b", content, re.I)
                            and not any(v_ and v_ in squeeze(content) for v_ in vq)
                            and not (code and re.search(r"(?<![A-Za-z0-9])" + re.escape(code.upper()) + r"(?![A-Za-z0-9])", content))):
                        issuer_other_name = content[:80]
                        issuer_label_pos = (pj_ + 1, lj_)
    # veto first, whatever name evidence follows: several listed entities named, or another entity labelled issuer
    if issuer_other_name:
        # a "Name of entity: <older name>" label with a target/alt ABN next to it (within 3 lines) is a possible renamed entity
        near_abn = [r_ for r_ in abn_recs if issuer_label_pos and r_["class"] in ("target", "alt")
                    and r_["pdf_page"] == issuer_label_pos[0] and abs(r_["line"] - issuer_label_pos[1]) <= 3]
        if near_abn and re.match(r"^\s*(?:name\s+of\s+entity|entity|company)\b", header_lines(p12[issuer_label_pos[0] - 1], 14)[issuer_label_pos[1]], re.I):
            V.s("name of entity differs: renamed entity? ('%s' printed beside the %s ABN %s)" % (issuer_other_name, near_abn[0]["class"], near_abn[0]["abn"]))
        else:
            V.w("letter labels '%s' as the issuer, not the target" % issuer_other_name)
    if code and issuer_codes and code.upper() not in issuer_codes:
        V.w("letter labels another entity as issuer (ASX code %s), not %s" % (", ".join(issuer_codes), code.upper()))
    elif code and len([c_ for c_ in lcodes if not (c_ != code.upper() and c_.startswith(code.upper()))]) >= 2:
        # (1.2.7: a second class of the same issuer, such as NWS and NWSLV, is not another entity)
        V.s("cover letter names several listed entities: %s" % ", ".join(lcodes))
    elif (code and lcodes and code.upper() not in lcodes and H["status"] == "header_ok" and H["type"] in ("name", "name+code")
          and H["type"] == "name"):
        V.s("cover/letter shows ASX code(s) %s but not %s; name evidence alone" % (", ".join(lcodes), code.upper()))
    if H["status"] == "header_ok":
        res["entity_found"], res["entity_match_type"] = H["matched"], H["type"]
        res["checks_made"].append("entity in cover header (%s)" % H["type"])
        if H["type"] in ("code_asx", "code_bare"):
            V.warn("entity matched by ASX code only")
            named = [x for x in odisplay if not re.fullmatch(r"[A-Z0-9]{2,5}", x)]
            if company_name and (named or declared):
                V.s("cover names a different entity (%s); target matched by ASX code only" % ", ".join(named[:3] or [declared]))
        if odisplay:
            V.warn("sibling/other entities named on cover: " + ", ".join(odisplay))
    elif H["status"] == "other_code":
        res["checks_made"].append("entity in cover header (name followed by another ASX code)")
        V.w("cover shows '%s' with ASX code %s, not %s" % (H["matched"], ", ".join(H["other_codes"]), code.upper()))
    elif H["status"] == "longer":
        res["checks_made"].append("entity in cover header (longer name)")
        if ocodes and not re.search(r"(?<![A-Za-z0-9])" + re.escape(code.upper()) + r"(?![A-Za-z0-9])", "\n".join(hdr)):
            V.w("name matches a longer entity name: %s; cover shows ASX code(s) %s, not %s" % (H["longer"], ", ".join(ocodes), code.upper()))
        else:
            V.s("name matches a longer entity name: %s" % H["longer"])
    elif letter and code and lcodes and code.upper() not in lcodes:
        res["checks_made"].append("entity: cover letter shows another ASX code")
        V.w("cover letter shows ASX code %s, not %s" % (", ".join(lcodes), code.upper()))
    elif letter and code and code_word_in(strip_role_lines(first3.split("\n")), code):
        # ASX cover letter / Appendix 4E wrapper naming the company by its ASX code: never sufficient alone
        if len(lcodes) >= 2:
            pass  # already suspect: several listed entities named (see veto above)
        else:
            pages8 = [(i + 1, p12[i]) for i in tx_idx[:8]]
            best, longer_h, other_h = (name_hits_in_pages(pages8, company_name, code) if company_name else (None, None, None))
            if other_h:
                V.w("name on page %d is followed by ASX code %s, not %s" % (other_h[0], ", ".join(other_h[2]), code.upper()))
            elif best and best[2]:
                res["entity_found"] = "%s (code on cover letter + name on page %d)" % (code.upper(), best[0])
                res["entity_match_type"] = "code_cover_letter_name"
                res["checks_made"].append("entity: ASX code on cover letter + company name on page %d" % best[0])
                V.warn("entity matched by ASX code and body-text name, not cover header")
                if odisplay:
                    V.warn("sibling/other entities named on cover: " + ", ".join(odisplay))
            elif longer_h and not best:
                V.s("name matches a longer entity name: %s" % longer_h[1])
            elif abn_pos:
                fol, fol_own, fol_stems = abn_followup_entities(p12, tx_idx, abn_recs, code, company_name, abn_ctx)
                for st_ in fol_stems:
                    V.warn("report that follows the cover letter mentions %s by a name stem only (not counted as another entity)" % st_)
                aliases = []
                for r_ in abn_pos:
                    if r_["class"] == "alt":
                        for cand in (r_.get("line_prefix", ""), r_.get("prev_line", "")):
                            mn = _NAME_LINE_RE.search(cand or "")
                            if mn:
                                aliases.append(clean_entity_name(mn.group(1)))
                                break
                pos_ev, pos_longer = (False, None) if fol else abn_followup_positive(p12, tx_idx, abn_recs, code, company_name, aliases)
                if fol:
                    # N1: the letter matches the target but the report that follows names another entity
                    res["entity_found"] = None
                    res["entity_match_type"] = "code_cover_letter_only"
                    V.warn("entity matched by ASX code only")
                    why = "cover letter matches target but the report that follows names another entity: %s" % ", ".join(fol[:3])
                    if fol_own:
                        V.s(why)
                    else:
                        V.w(why + "; the target name/ABN is not in the headers of pages 2-6")
                elif not pos_ev:
                    # code + ABN on the letter is the only entity evidence and the following report does not name the target
                    res["entity_found"] = None
                    res["entity_match_type"] = "code_cover_letter_only"
                    V.warn("entity matched by ASX code only")
                    V.s("cover letter matches target but the following report does not name the target"
                        + ((" (it names a longer entity name: %s)" % pos_longer) if pos_longer else ""))
                else:
                    # rule 1: code on the cover letter + target/alt ABN in the header block next to the name or code
                    res["entity_found"] = "%s (code on cover letter + ABN match)" % code.upper()
                    res["entity_match_type"] = "code_cover_letter_abn"
                    res["checks_made"].append("entity: ASX code on cover letter + ABN %s match (page %d); target evidence in the report that follows"
                                              % (abn_pos[0]["abn"], abn_pos[0]["pdf_page"]))
                    V.warn("entity matched by ASX code and ABN")
                    if odisplay:
                        V.warn("sibling/other entities named on cover: " + ", ".join(odisplay))
            else:
                res["entity_found"] = None
                res["entity_match_type"] = "code_cover_letter_only"
                V.warn("entity matched by ASX code only")
                if best:
                    V.s("entity matched by ASX code only; name found on page %d but not as a defined-term occurrence "
                        "(name followed by a bracketed/quoted short form or code)" % best[0])
                else:
                    V.s("entity matched by ASX code only; name not found")
    else:
        ent, etype = find_entity(first3, code, company_name)
        diff_reason = None
        # section headings read as "entities" (Risk management, Executive Management), share registries and the like are not other
        # entities; a declared entity that is the target itself (full stops, case, 'Limited' variants) is not a different one
        odisplay_real = [x for x in odisplay if not _noise_entity(x)]
        declared_real = None if (declared and _declared_is_target(declared, company_name)) else declared
        if ocodes:
            diff_reason = "cover shows different ASX code(s): %s" % ", ".join(ocodes)
        elif company_name and declared_real:
            diff_reason = "cover declares entity '%s'" % declared_real
        elif company_name and odisplay_real:
            diff_reason = "cover names other entity: %s" % ", ".join(odisplay_real[:3])
        if ent:
            res["entity_found"], res["entity_match_type"] = ent, "body_only"
            res["checks_made"].append("entity searched in first 3 pages (body mention only)")
            n_name = _name_mentions(p12, company_name)
            if diff_reason and (company_name or ocodes):
                V.w("target only mentioned in body text and %s" % diff_reason)
            elif abn_pos:
                res["entity_match_type"] = "body_abn"
                res["checks_made"].append("entity: name in body text + target ABN on the first 12 pages (cover has no printed name)")
                V.warn("company name not printed in the cover header; matched by name in the body text and the target ABN")
            elif declared and declared_real is None:
                res["entity_match_type"] = "declared_name"
                V.warn("cover declares the target entity ('%s'); not matched in the header block itself" % declared)
            elif n_name >= BODY_NAME_CONFIRM_MENTIONS and not odisplay_real and not ocodes:
                res["entity_match_type"] = "body_name_repeated"
                res["checks_made"].append("entity: name repeated %d times on the first 12 pages, no other entity named (cover has no printed name)" % n_name)
                V.warn("company name not printed in the cover header (designed cover?); it appears %d times on the first 12 pages and no other entity is named" % n_name)
            else:
                V.s("target only mentioned in body text (%s); not in the cover header" % ent)
        else:
            res["checks_made"].append("entity on first 3 pages (not found)")
            if diff_reason and (company_name or ocodes):
                V.w("entity not found (%s) and %s" % (who, diff_reason))
            else:
                V.s("entity not found on first 3 pages (%s)" % who)

    # ---- ABN rules (2, 3, 5 and the info lines); rule 1 was applied above where the entity is decided ----
    abn_apply(V, res, abn_recs, abn_invalid, abn_ctx, cover_lines, code, company_name)
    if abn_dropped:
        V.warn("ABN records truncated at %d (%d further ABN occurrences on the first 12 pages not listed)" % (ABN_MAX_RECORDS, abn_dropped))
    if n > 12 and (abn_ctx.get("abn") or abn_ctx.get("alts")):
        # info only: back-cover ABN (many annual reports print the company ABN on the last page)
        sparse = [""] * n
        for bi in (n - 2, n - 1):
            sparse[bi] = doc.text(bi)
        back, _, _ = abn_collect(sparse, -1, set(), code, company_name, abn_ctx)
        for r_ in back[:3]:
            if r_["class"] in ("target", "alt") or r_["class"].startswith("other-registry:"):
                V.info("ABN %s (%s) printed on back page %d, outside the first 12 pages (info only, no effect on the verdict)"
                       % (r_["abn"], r_["class"], r_["pdf_page"]))
    if abn_pos and (not res["entity_found"] or V.wrong):
        V.warn("target ABN %s printed in the header block but the target is not confirmed as the issuer (counterparty ABN?)"
               % abn_pos[0]["abn"])
    elif abn_pos:
        V.note("ABN %s (%s) printed in the header block next to the target on page %d" % (abn_pos[0]["abn"], abn_pos[0]["class"], abn_pos[0]["pdf_page"]))

    # ---- doc type ----
    lowers12 = [flat(t) for t in p12]
    tops = [flat(t)[:700 if i == 0 else 400] for i, t in enumerate(p12)]
    if len(tops) > 1 and len(flat(p12[0])) < 60:
        tops[0] = tops[0] + " " + tops[1]
    cover_letter_p1 = bool(COVER_LETTER_RX.search(tops[0])) if tops else False
    ft8 = " ".join(lowers12[:8])
    ft12 = " ".join(lowers12)
    ft3 = " ".join(lowers12[:3])

    scores = {"AR": 0, "NOM": 0, "CGS": 0, "APPENDIX_4G": 0, "HALF_YEAR": 0, "PRESENTATION": 0, "RESULTS": 0}
    feats = {}

    # AR
    ctn = ar_contents_scan(doc, 12)
    if ctn:
        scores["AR"] += 6
        feats["contents_page"] = ctn["page"] + 1
    ar_tops = [i for i, tp in enumerate(tops) if AR_TITLE_RX.search(tp) or any(sq in squeeze(tp) for sq in AR_TITLE_SQ)]
    # a cover letter's own text is not a report cover; require the hit not to be only on a notice/4G/cgs title page
    if ar_tops:
        scores["AR"] += 4
    ar_sections = {k for k, r_ in SECTION_RX.items() if k not in ("corporate_governance",) and r_.search(ft12)}
    scores["AR"] += min(4, len(ar_sections))
    feats["ar_sections_in_first_12"] = sorted(ar_sections)

    # NOM
    nom_title_pages = []
    for i, tp in enumerate(tops):
        if NOM_ANY_RX.search(tp) or NOM_OTHER_RX.search(tp) or "noticeofannualgeneralmeeting" in squeeze_noyear(tp) or "noticeofmeeting" in squeeze_noyear(tp):
            nom_title_pages.append(i)
    nom_title_strong = [i for i in nom_title_pages if not (i == 0 and cover_letter_p1)]
    if nom_title_strong:
        scores["NOM"] += 8
    elif nom_title_pages:
        scores["NOM"] += 2
    if re.search(r"notice\s+is\s+(?:hereby\s+)?given", ft8, re.I):
        scores["NOM"] += 3
    if re.search(r"proxy\s+form|voting\s+by\s+proxy|how\s+to\s+vote|explanatory\s+(?:notes|memorandum|statement)", ft8, re.I):
        scores["NOM"] += 2
    if re.search(r"ordinary\s+business|special\s+business|resolution\s+1\b|\bitem\s+1\b", ft8, re.I):
        scores["NOM"] += 2

    # CGS / 4G
    tops3 = [tops[i] for i in tx_idx[:3] if i < len(tops)]
    cgs_title = any(CGS_TITLE_RX.search(tp) for tp in tops3[:2])
    g4_title = any(_g4_title_line(tp) for tp in tops3[:2])
    g4_form_hits = sum(1 for r_ in G4_FORM_RX if r_.search(ft8))
    # "strong" 4G evidence = a form title; the yes/no sentence alone is only supporting evidence
    g4_key = bool(G4_FORM_RX[0].search(ft8))
    g4_strong = bool(g4_title or g4_key)
    principles = set(re.findall(r"principle\s*([1-8])\b", ft8, re.I))
    recs = len(set(re.findall(r"\b[1-9]\.\d{1,2}\b", ft8))) if re.search(r"recommendation", ft8, re.I) else 0
    if cgs_title:
        scores["CGS"] += 6
    scores["CGS"] += min(len(principles), 8)
    if re.search(r"approved\s+by\s+the\s+board", ft8, re.I):
        scores["CGS"] += 2
    if re.search(r"asx\s+corporate\s+governance\s+council", ft3, re.I):
        scores["CGS"] += 2
    if recs >= 5:
        scores["CGS"] += 1
    if g4_title:
        scores["APPENDIX_4G"] += 8
    elif re.search(r"appendix\s+4g", ft8, re.I):
        scores["APPENDIX_4G"] += 1
    if g4_form_hits:
        scores["APPENDIX_4G"] += (6 if g4_strong else 1) * min(g4_form_hits, 2)
    if re.search(r"[☐☑☒]", " ".join(p8)):
        scores["APPENDIX_4G"] += 2

    # others
    if any(HALF_TITLE_RX.search(tp) for tp in tops3):
        scores["HALF_YEAR"] += 8
        # a half-year / interim / Appendix 4D title on the cover must beat incidental AR markers
        if HALF_TITLE_RX.search(tops[0]) and not re.search(r"\b(?:annual|corporate|integrated)\s+report\b", tops[0], re.I):
            scores["HALF_YEAR"] = max(scores["HALF_YEAR"], scores["AR"] + 5)
    if any(PRES_TITLE_RX.search(tp) for tp in tops3):
        scores["PRESENTATION"] += 6
    if any(RESULTS_TITLE_RX.search(tp) for tp in tops3):
        scores["RESULTS"] += 4

    # combined CGS + 4G
    combined = False
    g4_present_later = False
    if g4_strong:
        long_sent = 0
        for sent in re.split(r"(?<=[.!?])\s+", " ".join(p8)):
            if len(sent.split()) >= 18 and not re.search(r"should|recommendation", sent, re.I):
                long_sent += 1
        feats["long_sentences"] = long_sent
        if (cgs_title and g4_key and not g4_title) or (g4_title and long_sent >= 10):
            combined = True
    elif (scores["CGS"] >= 5) and not fast and kind in ("CGS", "APPENDIX_4G"):
        # section-start search: is the 4G form further into the file?
        for i in range(8, n):
            if time.time() - t0 > SCAN_BUDGET_SECONDS:
                V.warn("Appendix 4G section scan stopped at time budget")
                break
            tx = doc.text(i)
            if G4_FORM_RX[0].search(tx) or head_lines_match(tx, G4_TITLE_RX, 8):
                g4_present_later = True
                combined = True
                break
        res["checks_made"].append("section-start scan for Appendix 4G beyond page 8")
    elif (scores["CGS"] >= 5) and fast and kind in ("CGS", "APPENDIX_4G"):
        res["checks_skipped"].append("Appendix 4G section scan beyond page 8 (--fast)")
    res["combined_cgs_4g"] = combined
    if combined:
        scores["CGS"] = max(scores["CGS"], 6)
        scores["APPENDIX_4G"] = max(scores["APPENDIX_4G"], 6)
        if kind in ("CGS", "APPENDIX_4G"):
            V.warn("combined")

    # kind NOM: a notice title on the first two text pages beats annual-report vocabulary that merely appears in the resolutions,
    # unless the file carries annual-report-only markers (Directors' Report heading, financial statements, auditor's report)
    if kind == "NOM":
        early = " ".join(flat(p12[i])[:700] for i in tx_idx[:2])
        nom_early = bool(NOM_ANY_RX.search(early) or "noticeofmeeting" in squeeze_noyear(early) or re.search(r"notice\s+is\s+(?:hereby\s+)?given", early, re.I))
        # 1.2.7: an agenda item such as "To receive and consider the Financial Report, Directors' Report and Auditor's Report" wraps
        # onto a line that looks like a report heading ("Auditor's Report"); a page of meeting business is not an annual-report page
        ar_only = any((head_lines_match(p12[i], _DIR_HEAD_RX, 6, _HEAD_SQ[id(_DIR_HEAD_RX)])
                       or head_lines_match(p12[i], _AR_ONLY_HEAD_RX, 6)) and not _AGENDA_PAGE_RX.search(flat(p12[i]))
                      for i in range(len(p12)))
        feats["nom_title_early"], feats["ar_only_markers"] = nom_early, ar_only
        if nom_early and not ar_only and scores["AR"] >= scores["NOM"]:
            scores["NOM"] = scores["AR"] + 1
            V.warn("notice-of-meeting title on the first pages outweighs annual-report vocabulary in the resolutions")

    # guess
    eff = dict(scores)
    if eff["AR"] >= 4:
        eff["RESULTS"] = 0   # headline words in front are not disqualifying
    # 4G wins ties with CGS only through form markers; nothing else needed
    prio = ["NOM", "APPENDIX_4G", "AR", "CGS", "HALF_YEAR", "PRESENTATION", "RESULTS"]
    best = max(prio, key=lambda k: (eff[k], -prio.index(k)))
    guess = best if eff[best] >= 4 else "UNKNOWN"
    meeting_type = None
    if guess == "NOM":
        meeting_type = classify_notice(p12[:3], ft8, V)
        if meeting_type == "other":
            guess = "NOM_NON_AGM"
    if combined and kind in ("CGS", "APPENDIX_4G") and guess in ("CGS", "APPENDIX_4G"):
        guess = kind
    res["doctype_guess"] = guess
    res["doctype_scores"] = scores
    res["meeting_type"] = meeting_type
    res["checks_made"].append("document type (%s)" % guess)

    # cover letter
    res["cover_letter_detected"] = letter
    res["cover_letter_attachments"] = attach

    # doctype vs kind
    def mismatch(severity, why):
        (V.w if severity == "wrong" else V.s)(why)

    g = guess
    if kind == "AR":
        if g == "AR":
            if nom_title_strong and not any(i == 0 for i in nom_title_strong):
                V.warn("report also contains a notice-of-meeting title page in first 12 pages")
        elif g == "HALF_YEAR":
            V.s("half-year report, not an annual report")
        elif g in ("NOM", "NOM_NON_AGM", "CGS", "APPENDIX_4G", "PRESENTATION"):
            mismatch("wrong", "document looks like %s, not an annual report" % g)
        elif g == "RESULTS":
            V.s("looks like a results announcement / Appendix 4E without annual-report markers")
        else:
            V.s("no annual-report markers found in first 12 pages")
    elif kind == "NOM":
        if g == "NOM":
            pass
        elif g == "NOM_NON_AGM":
            V.s("not an AGM notice")
        elif g == "AR":
            if nom_title_strong:
                V.s("looks like an annual report whose first pages also name a notice of meeting")
            else:
                mismatch("wrong", "document looks like an annual report, not a notice of meeting")
        elif g in ("CGS", "APPENDIX_4G", "HALF_YEAR", "PRESENTATION"):
            mismatch("wrong", "document looks like %s, not a notice of meeting" % g)
        else:
            V.s("no notice-of-meeting markers found")
    elif kind == "CGS":
        if g == "CGS":
            pass
        elif g == "APPENDIX_4G":
            V.s("this is the Appendix 4G checklist, not the governance statement")
        elif g == "AR":
            V.s("this is an annual report (governance statement may be inside it)")
        elif g in ("NOM", "NOM_NON_AGM", "HALF_YEAR", "PRESENTATION"):
            mismatch("wrong", "document looks like %s, not a corporate governance statement" % g)
        else:
            V.s("no corporate-governance-statement markers found")
    elif kind == "APPENDIX_4G":
        if g == "APPENDIX_4G":
            pass
        elif g == "CGS":
            extra = ""
            if fast:
                extra = " (later pages not scanned in --fast)"
            V.s("no Appendix 4G form title found (this looks like the governance statement)" + extra)
        elif g == "AR":
            V.s("this is an annual report, not the Appendix 4G checklist")
        elif g in ("NOM", "NOM_NON_AGM", "HALF_YEAR", "PRESENTATION"):
            mismatch("wrong", "document looks like %s, not an Appendix 4G" % g)
        else:
            V.s("no Appendix 4G markers found")

    elif kind == "REM":
        first = None
        for i in range(min(n, 15)):
            tx_ = doc.text(i)
            if tx_ and (head_lines_match(tx_, _REM_HEAD_RX, 12, _HEAD_SQ[id(_REM_HEAD_RX)]) or rem_body_start(tx_) or rem_head_loose(tx_)):
                first = i + 1
                break
        if first:
            res["remuneration_report_pdf_page_found"] = first
            res["remuneration_report_located_by"] = "scan"
            res["checks_made"].append("remuneration report heading found at pdf page %d" % first)
        else:
            V.s("no remuneration report / compensation heading found in the first %d pages" % min(n, 15))

    # minimum plausible length for the kind
    floors = {"AR": (20, 40, "short AR"), "CGS": (4, 6, "short CGS"), "NOM": (2, 4, "short notice"),
              "REM": (2, 4, "short remuneration report")}.get(kind)
    if floors:
        hard, soft, label = floors
        if n < hard:
            V.s("too short for this kind (%d pages; expected at least %d)" % (n, hard))
        elif n < soft:
            V.warn("%s (%d pages; typical %d or more)" % (label, n, soft))

    # ---- period ----
    ident_flat = flat("\n".join(p12 if kind in ("AR", "REM") else p8))
    # 1.2.7: a notice names forward dates ("for the year ended 30 June 2027 under the plan"); its own period cannot end after the AGM year
    per = find_periods(ident_flat, nom=(kind == "NOM"), max_year=(year if kind == "NOM" else year + 1))
    pdate, praw, pmode = choose_period(per)
    if per["half_seen"] and g != "HALF_YEAR":
        V.warn("half-year / interim period text seen (ignored for period check)")
    if pdate:
        res["period_end_found"] = praw
        res["period_end_date"] = pdate.isoformat()
        ok, why, ws = eval_period(pdate, year, fy_end_month)
        # a December-year-end report that only prints the PRIOR year's end date (comparatives: 'compared with the year ended 31 Dec 2024')
        # but is titled for the right year ('Annual Report 2025' for the 2026 AGM) is not a wrong-period document
        if ok is False and pdate.month == 12 and pdate.year == year - 2 and (year - 1) in per["hint_years"] and fy_end_month in (None, 12):
            ok, why = True, None
            ws = list(ws) + ["only the prior year's period end (%s) is printed; the document is titled for %d" % (pdate.isoformat(), year - 1)]
            res["period_end_note"] = "prior-year comparative end date; title year %d" % (year - 1)
        for w_ in ws:
            V.warn(w_)
        res["period_ok"] = ok
        if pmode == "uncontextualised":
            V.warn("period end taken from a month-end date without 'year ended' context")
        if ok is False:
            V.w(why)
        elif ok is None:
            V.s(why)
        else:
            res["checks_made"].append("period end (%s)" % pdate.isoformat())
    else:
        res["period_ok"] = None
        inferred = None
        # NOM / CGS / 4G fallback: issue-date year equals AGM year (stated as an inference, not a period)
        if kind == "NOM":
            pass  # handled below with meeting date
        elif kind in ("CGS", "APPENDIX_4G"):
            m = re.search(r"as\s+at\s+(?:the\s+date\s+of\s+)?(.{0,25})", ident_flat, re.I)
            for d in find_dates(ident_flat):
                pre = ident_flat[max(0, d["start"] - 40):d["start"]].lower()
                if re.search(r"as\s+at|approved|dated|date", pre) and d["date"]:
                    inferred = d["date"]
                    break
            if inferred is not None:
                res["period_end_found"] = None
                if inferred.year == year:
                    res["period_ok"] = True
                    V.warn("period inferred from as-at/approval date year %d; no period-end date stated" % inferred.year)
                    res["checks_made"].append("as-at date year (inference only)")
                else:
                    V.s("no period-end date found; as-at/approval date year %d differs from AGM year %d" % (inferred.year, year))
            else:
                V.s("no period-end date found in first %d pages" % (12 if kind == "AR" else 8))
        else:
            hint = per["hint_years"]
            V.s("no period-end date found in first 12 pages" + ((" (only year hint %s)" % ", ".join(map(str, hint))) if hint else ""))

    # ---- NOM specifics ----
    if kind == "NOM":
        if g in ("NOM", "NOM_NON_AGM", "UNKNOWN", "RESULTS"):
            cn_dates = cover_note_dates(p12[cpage]) if p12 else set()
            mt = extract_meeting("\n".join(p8), cn_dates)
            if mt["wd_printed"] is None:
                # words may interleave with side text in raw order: also try the layout-mode text of the first 3 pages
                lay = "\n".join(doc.layout_text(i) for i in tx_idx[:3])
                mt2 = extract_meeting(lay, cn_dates) if lay else None
                if mt2 and mt2["date"] is not None and mt2["wd_printed"] and (mt["date"] is None or mt2["date"] == mt["date"]):
                    mt = mt2 if mt["date"] is None else dict(mt, wd_printed=mt2["wd_printed"], venue=mt["venue"] or mt2["venue"], time=mt["time"] or mt2["time"])
            if mt["transposed"]:
                V.warn("labels transposed")
            md = mt["date"]
            if mt["date_invalid"]:
                V.s("meeting date '%s' is not a valid calendar date" % mt["date_raw"])
            elif md is None:
                V.s("meeting date not found")
            else:
                res["meeting_date"] = md.isoformat()
                comp = WEEKDAY_NAMES[md.weekday()]
                res["meeting_weekday_computed"] = comp
                res["meeting_time"] = mt["time"]
                res["meeting_venue"] = mt["venue"]
                if mt["wd_printed"]:
                    wi = weekday_index(mt["wd_printed"])
                    res["meeting_weekday_printed"] = mt["wd_printed"]
                    if wi is not None and wi != md.weekday():
                        V.s("printed weekday %s but %s is a %s" % (mt["wd_printed"], md.isoformat(), comp))
                    else:
                        res["checks_made"].append("weekday matches date")
                else:
                    V.warn("no weekday printed beside meeting date")
                if mt["time"] is None:
                    V.warn("meeting time not found")
                if mt["venue"] is None:
                    V.warn("meeting venue not found")
                res["checks_made"].append("meeting date extracted (%s)" % mt["source"])
                if res["period_end_date"] is None:
                    if md.year == year:
                        res["period_ok"] = True
                        V.warn("period not stated; inferred from meeting date year %d" % md.year)
                        res["checks_made"].append("meeting year (inference only)")
                    else:
                        V.s("no period-end date found; meeting year %d differs from AGM year %d" % (md.year, year))
                elif md.year != year:
                    V.s("meeting date year %d differs from AGM year %d" % (md.year, year))
                elif res["period_end_date"]:
                    # 1.2.7: a non-December year end in the previous calendar year (30 Sep 2025 for a Feb 2026 meeting) is right when the meeting
                    # follows the period end by 1 to 8 months; the period check alone cannot tell it from a stale notice
                    try:
                        pe = _dt.date.fromisoformat(res["period_end_date"])
                    except ValueError:
                        pe = None
                    if pe and pe.year == year - 1 and pe.month != 12 and res["period_ok"] is None and 30 <= (md - pe).days <= 240:
                        V.suspect[:] = [x for x in V.suspect if not x.startswith("period looks like prior year")]
                        res["period_ok"] = True
                        V.warn("period end %s is the previous calendar year; consistent with the meeting date %s" % (pe.isoformat(), md.isoformat()))
                        res["checks_made"].append("period end (%s) against meeting date" % pe.isoformat())
            if md is None and res["period_end_date"] is None:
                V.s("no period-end date found in first 8 pages")

    # 1.2.7: a registered managed investment scheme prints an ARSN and names its Responsible Entity; such a trust normally holds no AGM
    if kind in ("AR", "CGS"):
        _f12 = ft12.lower()
        res["managed_scheme"] = bool(re.search(r"responsible\s+entity", _f12)
                                     and (re.search(r"\barsn\b", _f12) or re.search(r"registered\s+managed\s+investment\s+scheme", _f12))
                                     # a stapled group (a company stapled to a trust) holds an AGM for its company; a trust alone does not
                                     and not re.search(r"\bstapled\b", _f12)
                                     and len(re.findall(r"annual\s+general\s+meeting|\bagm\b", _f12)) < 3)

    # ---- AR specifics ----
    if kind == "AR" or (g == "AR" and kind != "REM"):
        rem_p = cg_p = None
        if ctn:
            res["contents_page_pdf"] = ctn["page"] + 1
            style = dominant_style(ctn["entries"])
            e = pick_entry(ctn["entries"], REM_CONTENTS_RX, style)
            if e:
                rem_p = res["remuneration_report_page_printed"] = e[1]
            e = pick_entry(ctn["entries"], CG_CONTENTS_RX, style)
            if e:
                cg_p = res["corporate_governance_page_printed"] = e[1]
            if rem_p is None and cg_p is None and not any(en[1] is not None for en in ctn["entries"]):
                V.warn("contents page found but printed page numbers not parsed")
            else:
                res["checks_made"].append("contents page parsed (pdf page %d)" % (ctn["page"] + 1))
        skip = {ctn["page"]} if ctn else set()
        extra = [] if fast else [19, 29, 49, 79, 119]
        off = estimate_page_offset(doc, skip, extra)
        res["page_offset_pdf_minus_printed"] = off
        # printed pages that cannot exist in this file
        for lbl, pp in (("Remuneration Report", rem_p), ("Corporate Governance", cg_p)):
            if pp is not None and pp + (off or 0) > n:
                V.s("contents lists %s on printed page %d, beyond the end of a %d-page file" % (lbl, pp, n))
        # cover letter / first pages: is the governance statement stated to be separate?
        sep_hit = None
        sep_scope = [ctn["page"]] if ctn else []
        sep_scope += [i for i in range(min(n, 12)) if i not in sep_scope]
        for i in sep_scope:
            sep_hit = cg_separate_in(doc.text(i))
            if sep_hit:
                break
        body_evidence = bool(ctn)
        rem_ok = cg_ok = None
        if not fast:
            def verify(printed, regex):
                if printed is None or off is None:
                    return None
                pred = printed + off - 1
                for j in (pred, pred - 1, pred + 1, pred - 2, pred + 2):
                    if not (0 <= j < n):
                        continue
                    tx_ = doc.text(j)
                    sqs = _HEAD_SQ.get(id(regex))
                    if head_lines_match(tx_, regex, 12, sqs):
                        return j + 1
                    if foot_heading_with_number(tx_, regex, sqs, printed):
                        return j + 1
                    if regex is _REM_HEAD_RX and (rem_body_start(tx_) or rem_head_loose(tx_)):
                        return j + 1
                return None
            rem_found = verify(rem_p, _REM_HEAD_RX)
            cg_found = verify(cg_p, _CG_HEAD_RX)
            if rem_found:
                res["remuneration_report_pdf_page_found"] = rem_found
                rem_ok = True
                body_evidence = True
                res["checks_made"].append("Remuneration Report heading verified at pdf page %d" % rem_found)
            if cg_found:
                res["corporate_governance_pdf_page_found"] = cg_found
                cg_ok = True
                res["checks_made"].append("Corporate Governance heading verified at pdf page %d" % cg_found)
            need_rem = res["remuneration_report_pdf_page_found"] is None
            need_cg = res["corporate_governance_pdf_page_found"] is None and sep_hit is None
            need_body = (kind == "AR") and not body_evidence
            dir_found = None
            scanned_all = True
            did_scan = False
            rem_sep = None
            if (need_rem or need_cg or need_body) and n > 1:
                did_scan = True
                for i in range(1, n):
                    if ctn and i == ctn["page"]:
                        continue
                    if time.time() - t0 > SCAN_BUDGET_SECONDS:
                        V.warn("section-start scan stopped at time budget (page %d of %d)" % (i, n))
                        scanned_all = False
                        break
                    tx = doc.text(i)
                    if not tx:
                        continue
                    if need_rem and res["remuneration_report_pdf_page_found"] is None and (
                            head_lines_match(tx, _REM_HEAD_RX, 10, _HEAD_SQ[id(_REM_HEAD_RX)]) or rem_body_start(tx) or rem_head_loose(tx)):
                        res["remuneration_report_pdf_page_found"] = i + 1
                    if need_rem and rem_sep is None and res["remuneration_report_pdf_page_found"] is None:
                        rem_sep = rem_separate_in(tx)
                    if dir_found is None and head_lines_match(tx, _DIR_HEAD_RX, 10, _HEAD_SQ[id(_DIR_HEAD_RX)]):
                        dir_found = i + 1
                    if need_cg and i >= 3 and res["corporate_governance_pdf_page_found"] is None and head_lines_match(tx, _CG_HEAD_RX, 10, _HEAD_SQ[id(_CG_HEAD_RX)]):
                        res["corporate_governance_pdf_page_found"] = i + 1
                        sep_hit = sep_hit or cg_separate_in(tx)
                    done_rem = (not need_rem) or res["remuneration_report_pdf_page_found"]
                    done_cg = (not need_cg) or res["corporate_governance_pdf_page_found"]
                    done_body = (not need_body) or res["remuneration_report_pdf_page_found"] or dir_found
                    if done_rem and done_cg and done_body:
                        break
                if scanned_all:
                    res["checks_made"].append("section-start scan for Remuneration/Directors' Report and Corporate Governance headings")
                if res["remuneration_report_pdf_page_found"] or dir_found:
                    body_evidence = True
                res["remuneration_scan_complete"] = scanned_all
                if need_rem and res["remuneration_report_pdf_page_found"] is None:
                    res["rem_separate_evidence"] = rem_sep
                    V.warn("Remuneration Report heading not located by %s" % ("full scan" if scanned_all else "partial scan")
                           + ("; the report says it is published separately: " + rem_sep if rem_sep else ""))
            if res["corporate_governance_pdf_page_found"] and sep_hit is None:
                cgp = res["corporate_governance_pdf_page_found"] - 1
                for j in (cgp, cgp + 1):
                    if j < n:
                        sep_hit = sep_hit or cg_separate_in(doc.text(j))
            # heading found by scan: report the implied offset; two headings agreeing verifies both printed numbers
            rf, cf = res["remuneration_report_pdf_page_found"], res["corporate_governance_pdf_page_found"]
            if rem_p is not None and rf:
                res["remuneration_report_implied_offset"] = rf - rem_p
            if cg_p is not None and cf:
                res["corporate_governance_implied_offset"] = cf - cg_p
            if (did_scan and rem_p is not None and cg_p is not None and rf and cf and (rf - rem_p) == (cf - cg_p)
                    and 0 <= rf - rem_p <= 40):
                rem_ok = cg_ok = True
                res["page_offset_pdf_minus_printed"] = rf - rem_p
            if rem_p is not None and not rem_ok:
                V.warn("Remuneration Report printed page %d (from contents) could not be verified at the predicted page%s" % (
                    rem_p, ("; heading found at pdf page %d (implied offset %d)" % (rf, rf - rem_p)) if rf else ""))
            if cg_p is not None and not cg_ok:
                V.warn("Corporate Governance printed page %d (from contents) could not be verified at the predicted page%s" % (
                    cg_p, ("; heading found at pdf page %d (implied offset %d)" % (cf, cf - cg_p)) if cf else ""))
        else:
            res["checks_skipped"].append("section-body checks (Remuneration Report / Corporate Governance heading verification, section-start scan) (--fast)")
        res["remuneration_report_located_by"] = ("contents" if rem_p is not None else ("scan" if res["remuneration_report_pdf_page_found"] else None))
        res["remuneration_report_printed_unverified"] = None if rem_p is None else (not rem_ok)
        res["corporate_governance_printed_unverified"] = None if cg_p is None else (not cg_ok)
        if sep_hit:
            res["cg_statement_separate"] = True
            res["cg_separate_evidence"] = sep_hit
        elif res["corporate_governance_pdf_page_found"]:
            res["cg_statement_separate"] = False  # heading found inside the file and no 'separate' wording near it
        # an annual report needs a body: contents page, or a Directors'/Remuneration Report heading
        if kind == "AR" and g == "AR" and not body_evidence:
            if scores.get("RESULTS", 0) > 0 or headline_seen:
                res["doctype_guess"] = "RESULTS"
                V.s("results announcement only, no annual report body (no contents page and no Directors'/Remuneration Report heading found%s)"
                    % ("; section scan skipped in --fast" if fast else ""))
            else:
                V.s("no annual report body found (no contents page and no Directors'/Remuneration Report heading%s)"
                    % ("; section scan skipped in --fast" if fast else ""))
        if kind == "AR" and g == "AR" and body_evidence and (letter or headline_seen):
            V.note("ASX cover letter / results headline ignored; body shows annual-report markers")
        if kind == "AR" and letter:
            res["checks_made"].append("ASX cover letter detected; attachments listed")

    # --fast honesty
    if fast and "section-body checks" not in " ".join(res["checks_skipped"]) and kind in ("CGS", "APPENDIX_4G", "NOM"):
        res["checks_skipped"].append("full-text section scans (--fast)")

    V.finish()
    return res


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

FOLDER_RE = re.compile(r"^(?P<code>[A-Za-z0-9]+)_(?P<year>\d{4})_(?P<kind>[A-Za-z0-9_]+?)\.pdf$", re.I)


def exit_for(verdicts):
    if any(v == "wrong" for v in verdicts):
        return EXIT_WRONG
    if any(v == "suspect" for v in verdicts):
        return EXIT_SUSPECT
    return EXIT_OK


def _abn_found_summary(recs):
    if not recs:
        return "none"
    seen = {}
    for x in recs:
        k = (x["abn"], x["class"])
        seen.setdefault(k, []).append(x)
    out = []
    for (abn, cls), xs in list(seen.items())[:6]:
        pages = sorted({x["pdf_page"] for x in xs})
        tag = "header" if any(x["header_block"] for x in xs) else ("cover" if any(x["cover_zone"] for x in xs) else "")
        out.append("%s[%s p%s%s]" % (abn, cls, ",".join(map(str, pages[:4])), (" " + tag) if tag else ""))
    return " ".join(out) + (" ..." if len(seen) > 6 else "")


def print_result(r):
    p = print
    p("=" * 72)
    p("FILE: %s" % r["file"])
    p("KIND: %s   VERDICT: %s" % (r["kind"], r["verdict"].upper()))
    p("  size=%s sha256=%s" % (r["size_bytes"], (r["sha256"] or "")[:16]))
    p("  pdf_header_ok=%s pages=%s encrypted=%s decrypt_ok=%s text_extractable=%s" % (
        r["pdf_header_ok"], r["pages"], r["encrypted"], r["decrypt_ok"], r["text_extractable"]))
    p("  entity_found=%r (%s) other_entities=%s" % (r["entity_found"], r["entity_match_type"], r["other_entities"]))
    p("  period_end_found=%r period_ok=%s" % (r["period_end_found"], r["period_ok"]))
    p("  ABN: expected=%s alt=%s match=%s found=%s conflict=%s" % (
        r.get("abn_expected") or "-", ";".join(r.get("abn_alt_expected") or []) or "-", r.get("abn_match"),
        _abn_found_summary(r.get("abn_found") or []), ",".join(r.get("abn_conflict") or []) or "-"))
    p("  doctype_guess=%s scores=%s" % (r["doctype_guess"], r["doctype_scores"]))
    if r["kind"] == "NOM" or r["meeting_date"]:
        p("  meeting: date=%s printed_weekday=%s computed=%s time=%s venue=%s type=%s" % (
            r["meeting_date"], r["meeting_weekday_printed"], r["meeting_weekday_computed"],
            r["meeting_time"], r["meeting_venue"], r["meeting_type"]))
    if r["kind"] == "AR":
        p("  AR: contents_pdf_page=%s remuneration_printed=%s governance_printed=%s cg_separate=%s offset=%s" % (
            r["contents_page_pdf"], r["remuneration_report_page_printed"], r["corporate_governance_page_printed"],
            r["cg_statement_separate"], r["page_offset_pdf_minus_printed"]))
        if r["cover_letter_attachments"]:
            p("  cover letter attachments: %s" % r["cover_letter_attachments"])
    for x in r["reasons"]:
        p("  reason: %s" % x)
    for x in r["warnings"]:
        p("  warning: %s" % x)
    for x in r.get("info") or []:
        p("  info: %s" % x)
    if r["checks_skipped"]:
        p("  not checked: %s" % "; ".join(r["checks_skipped"]))


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(description="Check a downloaded PDF against its intended FY-pack role.")
    ap.add_argument("--file")
    ap.add_argument("--folder")
    ap.add_argument("--code", required=True)
    ap.add_argument("--kind")
    ap.add_argument("--year", required=True, type=int)
    ap.add_argument("--company-name")
    ap.add_argument("--abn", help="expected 11-digit ABN of the company (command line wins over the registry)")
    ap.add_argument("--abn-alt", help="other legitimate ABNs of the same group, digits separated by ';' "
                                      "(stapled trusts, renamed or older entities)")
    ap.add_argument("--registry", help="company registry csv (utf-8-sig; asx_code, company_name, abn, abn_alt, abn_verification); "
                                       "default reference/company_registry_seed.csv next to this script if present; 'none' disables")
    ap.add_argument("--fy-end-month", type=int)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--fast", action="store_true", help="skip full-text section scans / section-body checks")
    a = ap.parse_args(argv)

    if bool(a.file) == bool(a.folder):
        ap.error("give exactly one of --file or --folder")
    if a.file and not a.kind:
        ap.error("--kind is required with --file")
    if a.fy_end_month is not None and not 1 <= a.fy_end_month <= 12:
        ap.error("--fy-end-month must be 1..12")
    cli_abn, cli_alt = None, []
    try:
        if a.abn is not None and not a.abn.strip():
            raise ValueError("--abn is empty")
        if a.abn_alt is not None and not a.abn_alt.strip():
            raise ValueError("--abn-alt is empty")
        if a.abn:
            lst = abn_split_list(a.abn)
            if len(lst) != 1:
                raise ValueError("--abn takes exactly one ABN")
            cli_abn = lst[0]
        if a.abn_alt:
            cli_alt = abn_split_list(a.abn_alt)
    except ValueError as e:
        ap.error("bad ABN option: %s" % e)
    kind = None
    if a.kind:
        kind = a.kind.strip().upper()
        kind = KIND_ALIASES.get(kind, kind)

    # ---- held-out guard (names only; no file is opened) ----
    def guard_hit(fname, declared_kind=None, declared_year=None):
        m = FOLDER_RE.match(os.path.basename(fname))
        k, y = None, None
        if m:
            k, y = m.group("kind").upper(), int(m.group("year"))
        if declared_kind in HELD_OUT_KINDS:
            k = declared_kind
            y = y if y is not None else declared_year
        if k in HELD_OUT_KINDS and y is not None and y >= a.year:
            return k, y
        return None

    if a.file:
        hit = guard_hit(a.file, kind, a.year)
        if hit:
            print("REFUSED: %s material for year %d is held out (year >= --year %d); this tool will not read it." % (hit[0], hit[1], a.year))
            return EXIT_GUARD
        if kind in HELD_OUT_KINDS:
            print("kind %s is ASA held-out material and cannot be checked by this tool." % kind)
            return EXIT_USAGE
        if kind not in KINDS:
            ap.error("--kind must be one of %s" % ", ".join(KINDS))
    else:
        if not os.path.isdir(a.folder):
            print("folder not found: %s" % a.folder)
            return EXIT_USAGE
        for fn in sorted(os.listdir(a.folder)):
            hit = guard_hit(fn)
            if hit:
                print("REFUSED: %s contains held-out %s material for year %d (>= --year %d): %s. Nothing was read." % (
                    a.folder, hit[0], hit[1], a.year, fn))
                return EXIT_GUARD

    try:
        import pypdf  # noqa: WPS433
    except ImportError:
        print("ERROR: the 'pypdf' package is not installed. Install it with: pip install pypdf")
        return EXIT_USAGE
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)

    try:
        abn_ctx = build_abn_context(a.code, a.company_name, cli_abn, cli_alt, a.registry,
                                    os.path.dirname(os.path.abspath(__file__)))
    except OSError as e:
        print("ERROR: %s" % e)
        return EXIT_USAGE
    company_name = abn_ctx["company_name"]

    targets = []
    skipped = []
    if a.file:
        if not os.path.isfile(a.file):
            print("file not found: %s" % a.file)
            return EXIT_USAGE
        targets.append((a.file, kind))
    else:
        for fn in sorted(os.listdir(a.folder)):
            full = os.path.join(a.folder, fn)
            if not os.path.isfile(full):
                continue
            m = FOLDER_RE.match(fn)
            if not m:
                skipped.append({"file": fn, "why": "name does not match <CODE>_<year>_<KIND>.pdf"})
                continue
            k = KIND_ALIASES.get(m.group("kind").upper(), m.group("kind").upper())
            if m.group("code").upper() != a.code.upper() or int(m.group("year")) != a.year:
                skipped.append({"file": fn, "why": "code/year differs from --code %s --year %d" % (a.code.upper(), a.year)})
                continue
            if k not in KINDS:
                skipped.append({"file": fn, "why": "kind %s not checked by this tool" % k})
                continue
            targets.append((full, k))

    results = []
    for path, k in targets:
        try:
            r = check_file(path, k, a.code, a.year, company_name, a.fy_end_month, a.fast, pypdf, abn_ctx)
        except Exception as e:  # noqa: BLE001 - never crash on one bad file
            r = base_result(path)
            r["kind"] = k
            r["verdict"] = "suspect"
            r["reasons"] = ["internal error while checking: %s" % _short(e)]
        results.append(r)
        print_result(r)

    if a.folder:
        if not results:
            print("No <CODE>_<year>_<KIND>.pdf files found for %s %d in %s" % (a.code.upper(), a.year, a.folder))
        for s_ in skipped:
            print("skipped: %s (%s)" % (s_["file"], s_["why"]))
    code = exit_for([r["verdict"] for r in results]) if results else EXIT_SUSPECT
    print("=" * 72)
    print("overall: %s (exit %d)" % (", ".join("%s=%s" % (r["kind"], r["verdict"]) for r in results) or "nothing checked", code))

    if a.json:
        if a.file:
            out = a.file + ".check.json"
            payload = results[0]
        else:
            out = os.path.join(a.folder, "check_report.json")
            payload = {"folder": a.folder, "code": a.code.upper(), "year": a.year, "exit_code": code,
                       "results": results, "skipped": skipped}
        try:
            with open(out, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
            print("wrote %s" % out)
        except OSError as e:
            print("could not write %s: %s" % (out, e))
    return code


if __name__ == "__main__":
    sys.exit(main())
