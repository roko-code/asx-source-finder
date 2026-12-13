#!/usr/bin/env python3
"""
ASX Source Finder: find, download and CHECK the documents an ASX company's FY pack needs.

Enter an ASX code, tick the document types (annual report, corporate governance statement, notice of meeting,
optionally ASA VI/AGM reports), choose a folder. The program downloads the documents from ASX announcements,
checks each file with check_sources.py (company name or ABN, period, document type; local, no network, no AI),
tries the next candidate when a file is not confirmed, and writes <CODE>_source_report.txt (for people) and
<CODE>_source_report.json (for a later program or LLM step) in the folder with the concerns, the missing documents
and a needs_follow_up list. If the remuneration report is not found in an annual report, it also searches ASX for a
separate remuneration report.

Windows or Mac window:   python asx_source_finder.py
Without a window:        python asx_source_finder.py --cli --code ORG --year 2026 --dir C:\\temp\\out

Built on the ASX Annual Reports Downloader (v2 fixes for notice ordering and fallback labelling).
No AI or paid service is used. For personal use; ASX terms apply to automated retrieval.
"""
from __future__ import annotations
import sys
import os
import io
import threading
import queue
import webbrowser
import subprocess
try:
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
except Exception:          # no tkinter (headless): --cli still works
    tk = ttk = messagebox = filedialog = None
from pathlib import Path
from datetime import datetime
import json
import csv
import re
import time

import requests
from bs4 import BeautifulSoup
import pypdf


# ---------------------------------------------------------------------------
# Frozen detection (PyInstaller / Nuitka) & platform-specific paths
# ---------------------------------------------------------------------------
if getattr(sys, "frozen", False):
    # Running as compiled executable
    BASE_DIR = Path(sys.executable).parent
    IS_FROZEN = True
else:
    # Running as script
    BASE_DIR = Path(__file__).resolve().parent
    IS_FROZEN = False


def get_app_data_dir() -> Path:
    """Get platform-appropriate writable application data directory."""
    if sys.platform == "darwin":
        # macOS: ~/Library/Application Support/AppName
        return Path.home() / "Library" / "Application Support" / "ASX_Annual_Reports"
    elif sys.platform == "win32":
        # Windows: %LOCALAPPDATA%\AppName
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "ASX_Annual_Reports"
    else:
        # Linux/Unix: ~/.local/share/AppName
        return Path.home() / ".local" / "share" / "ASX_Annual_Reports"


def get_default_download_dir() -> Path:
    """Get platform-appropriate default download directory."""
    if sys.platform == "darwin":
        return Path.home() / "Documents" / "ASX_Reports"
    elif sys.platform == "win32":
        return Path.home() / "Downloads" / "ASX_Reports"
    else:
        return Path.home() / "ASX_Reports"


# ---------------------------------------------------------------------------
# Constants & Configuration
# ---------------------------------------------------------------------------
ASX_API_BASE = "https://www.asx.com.au/asx/v2/statistics/announcements.do"
APP_DATA_DIR = get_app_data_dir()
DEFAULT_DOWNLOAD_DIR = get_default_download_dir()
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

AR_KEYWORDS = [
    "Annual Report",
    "Annual Financial Report",
    "Statutory Accounts",
    "Financial Statements",
]

CGS_KEYWORDS = [
    "Corporate Governance Statement",
    "Corporate Governance",
    "Appendix 4G",
    "CGC 4G",
]

# 'Notice of meetings' (plural) and 'Notice of AGM109' (page count glued on by the ASX page) must both match
NOM_PATTERN = r'\bnotices?\b.*\b(meetings?|agms?|egms?|gms?)(?![A-Za-z])'

# Some companies lodge the notice under a title with no "notice" in it (Auckland Airport: "2026 Annual Meeting"; the
# notice and proxy form are attachments). These are tried only AFTER every headline that says "notice", and only if they
# do not look like a meeting outcome, speech, webcast or presentation. The checker still has to confirm the file.
NOM_LOOSE_PATTERN = (r"\b(?:annual|general|special|extraordinary)\s+(?:general\s+)?meetings?\b|\b(?:agm|egm)s?\b|"
                     r"\bproxy\s+(?:statement|circular)\b|\binformation\s+circular\b|\bdef\s?14a\b|\bschedule\s+14a\b")      # 1.2.7: News Corp / Canadian filers
NOM_LOOSE_EXCLUDE = (r"result|outcome|poll|voting|proxies|chair|address|speech|presentation|webcast|web\s*cast|minutes|"
                     r"transcript|script|questions|update|trading|guidance|\bcall\b|conference|supplement|amend|ancillary|certificat|additional\s+materials")

# Case-Based AR Selection — matches the logic in src/fetch_annual_reports.py
# Cases are tried in order; the first match wins. Each case defines:
#   - pattern: regex to match the report headline (case-insensitive)
#   - exclude: keywords that invalidate a match
#   - min_pages: minimum PDF page count threshold
#   - min_size_bytes: minimum PDF file size threshold
AR_SELECTION_CASES = [
    {
        "name": "annual_report",
        "pattern": r"Annual Report|Annual Financial Report|Statutory Accounts",
        "exclude": ["Concise", "Notice", "Proxy", "Presentation", "Explanatory",
                    "Note", "Addendum", "Clarification", "Erratum", "Correction",
                    "Letter", "Covering", "Dividend", "Extract"],
        "min_pages": 30,             # 1.2.6: was 50 pages / 2 MB, which rejected genuine small-fund and US 10-K reports (CLW, GCI, GLS, MFF, QRI, RMD)
        "min_size_bytes": 500_000,
    },
    {
        "name": "financial_report",    # "FY2026 Financial Report": a full-year statutory report that is not called "Annual"
        "pattern": r"\bFinancial Report\b",
        "exclude": ["Concise", "Notice", "Proxy", "Presentation", "Explanatory",
                    "Note", "Addendum", "Clarification", "Erratum", "Correction",
                    "Letter", "Covering", "Dividend", "Extract"],
        "min_pages": 30,
        "min_size_bytes": 500_000,
    },
    {
        "name": "audited_financial",
        "pattern": r"Audited Financial Statements|Consolidated Annual Financial Statements|Financial Statements\b",
        "exclude": ["Letter"],
        "min_pages": 20,   # was 5: a 5-page interim certificate passed as audited statements
        "min_size_bytes": 100_000,
    },
    {
        "name": "appendix_4e",
        "pattern": r"Appendix 4E|Full Year Report|Corporate Report",
        "exclude": ["Letter", "Proxy", "Notice"],
        "min_pages": 5,
        "min_size_bytes": 100_000,
    },
    {
        "name": "preliminary_final",
        "pattern": r"Preliminary Final Report",
        "exclude": ["Letter"],
        "min_pages": 5,
        "min_size_bytes": 100_000,
    },
    {
        "name": "form_10k",
        "pattern": r"Form 10-K",
        "exclude": ["Letter"],
        "min_pages": 5,
        "min_size_bytes": 100_000,
    },
    {
        "name": "full_year_results",
        "pattern": r"Full Year Results|Full Year Financial Results",
        "exclude": ["Letter"],
        "min_pages": 5,
        "min_size_bytes": 100_000,
    },
    {
        "name": "annual_information_form",
        "pattern": r"Annual Information Form",
        "exclude": ["Concise", "Notice", "Proxy", "Presentation", "Explanatory"],
        "min_pages": 20,   # was 5: a real AIF runs to dozens of pages; a 5-page filing certificate is not one
        "min_size_bytes": 100_000,
    },
    {
        "name": "annual_results",
        "pattern": r"Annual Results",
        "exclude": ["Letter"],
        "min_pages": 5,
        "min_size_bytes": 100_000,
    },
    {
        "name": "fy_results",
        "pattern": r"FY\d{2}\s+Results",
        "exclude": ["Letter"],
        "min_pages": 10,
        "min_size_bytes": 10_000_000,  # 10 MB — disambiguate multiple FY Results matches
    },
    {
        "name": "integrated_report",
        "pattern": r"Integrated Report",
        "exclude": ["Letter"],
        "min_pages": 5,
        "min_size_bytes": 1_000_000,
    },
    {
        "name": "year_ended_results",     # 1.2.7: "Financial Results for the Year Ended 31 December 2025" (Summerset): a long full-year package, last resort
        "pattern": r"Financial Results\s+for\s+the\s+(?:Full\s+)?Year\s+Ended",
        "exclude": ["Letter"],
        "min_pages": 60,
        "min_size_bytes": 5_000_000,
    },
    {
        "name": "financial_results_full_year",
        "pattern": r"Financial Results\s+for\s+full\s+Year",
        "exclude": ["Letter"],
        "min_pages": 5,
        "min_size_bytes": 100_000,
    },
]

# Words that mean "this headline is not the annual report", whatever case it otherwise matches: interim and
# quarterly filings, certificates, ancillary documents and results presentations (v1.2.1)
COMMON_AR_EXCLUDES = ["Interim", "Half Year", "Half-Year", "Quarter", "Certificate", "Certification", "Form 52-109",
                      "Ancillary", "Appendix 4D", "Appendix 4C", "Appendix 5B", "Presentation", "Webcast",
                      "Teleconference", "Conference Call"]
for _case in AR_SELECTION_CASES:
    for _word in COMMON_AR_EXCLUDES:
        if _word not in _case["exclude"]:
            _case["exclude"].append(_word)

# "Q2 2024 Financial Statements", "H1 Results", "six months ended ..." are interim documents, never the annual report
INTERIM_RE = re.compile(r"\b(?:Q[1-4]|[1-4]Q|H[12]|[12]H)\b|\b[12]H(?:FY)?\d{2,4}\b|\bH[12]FY\d{2,4}\b|\bFY\d{2,4}[\s-]*[12]H\b|\b(?:3|6|9|three|six|nine)[\s-]*months?\b", re.IGNORECASE)

REVIEW_DIR = "_review"   # closest candidates the checker called WRONG are kept here, never under the standard file name

_TAIL_RE = re.compile(r"(\d*)\s*pages?\s*[\d\.]+\s*[KM]?B?\s*$", re.IGNORECASE)


def clean_headline(raw: str) -> str:
    """Headline without the 'NNN pages3.4MB' tail the ASX page appends. The page count arrives glued to the last
    word ('Notice of AGM109pages1.2MB'), so it is removed too; a year at the end of the headline is kept
    ('Annual Report 2026109pages...' -> 'Annual Report 2026')."""
    raw = raw or ""
    m = _TAIL_RE.search(raw)
    if not m:
        return raw.strip()
    head, digits = raw[:m.start(1)], m.group(1)
    if len(digits) >= 4 and digits[:2] in ("19", "20"):
        head += digits[:4]
    return head.strip()


# ---------------------------------------------------------------------------
# ASX Client
# ---------------------------------------------------------------------------
class ASXClient:
    def __init__(self, logger=None):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.logger = logger

    def _log(self, msg, level="info"):
        if self.logger:
            getattr(self.logger, level)(msg)
        else:
            print(f"[{level.upper()}] {msg}")

    def search_announcements(self, asx_code: str, year: int, timeframe: str = "Y") -> list[dict]:
        """Search ASX announcements for a company/year. Parses HTML response."""
        params = {
            "by": "asxCode",
            "asxCode": asx_code.upper(),
            "timeframe": timeframe,
            "year": year,
        }
        try:
            resp = self.session.get(ASX_API_BASE, params=params, timeout=30)
            resp.raise_for_status()
            
            # Parse HTML response
            soup = BeautifulSoup(resp.text, "html.parser")
            announcements = []
            
            # Find all announcement links
            for link in soup.find_all("a", href=True):
                href = link["href"]
                if "/asx/v2/statistics/displayAnnouncement.do" in href:
                    raw_text = link.get_text(strip=True)
                    # Extract reported file size (e.g., "pages3.4MB", "12 pages2.1MB")
                    size_match = re.search(r'pages?\s*(\d+(?:\.\d+)?)\s*([KM])B?', raw_text, re.IGNORECASE)
                    reported_size = 0
                    if size_match:
                        num = float(size_match.group(1))
                        unit = size_match.group(2).upper()
                        reported_size = int(num * (1000 if unit == "K" else 1_000_000))
                    # Clean up headline (remove size info like "pages6.7MB")
                    headline = clean_headline(raw_text)
                    
                    # Build full URL
                    if href.startswith("/"):
                        url = "https://www.asx.com.au" + href
                    else:
                        url = href
                    
                    announcements.append({
                        "headline": headline,
                        "reported_size_bytes": reported_size,
                        "url": url,
                        "documentUrl": url,
                        "pdfUrl": url,
                    })
            
            return announcements
        except Exception as e:
            self._log(f"Search failed for {asx_code} {year}: {e}", "error")
            return []

    def verify_asx_code(self, asx_code: str, year: int) -> bool:
        """Verify that an ASX code is valid by checking the announcements page responds with data.
        Returns True if the code exists and has announcement rows, False otherwise.
        """
        try:
            resp = self.session.get(
                ASX_API_BASE,
                params={
                    "by": "asxCode",
                    "asxCode": asx_code.upper(),
                    "timeframe": "Y",
                    "year": year,
                },
                timeout=15,
            )
            if resp.status_code == 404:
                self._log(f"ASX code '{asx_code}' not found (404)", "error")
                return False
            if resp.status_code != 200:
                self._log(f"ASX code '{asx_code}' returned HTTP {resp.status_code}", "warning")
                return False
            # Check if the page contains announcement table rows
            soup = BeautifulSoup(resp.text, "html.parser")
            has_announcements = bool(soup.find("a", href=re.compile(r"displayAnnouncement\.do")))
            if not has_announcements:
                self._log(f"ASX code '{asx_code}' — no announcements found for {year}", "warning")
                return False
            return True
        except Exception as e:
            self._log(f"ASX code verification failed for '{asx_code}': {e}", "error")
            return False

    def fetch_pdf_bytes(self, url: str) -> bytes | None:
        """Download PDF content from URL. Handles ASX HTML wrapper pages."""
        try:
            resp = self.session.get(url, timeout=60)
            resp.raise_for_status()
            content_type = resp.headers.get("Content-Type", "")
            
            # If already a PDF, return directly
            if "pdf" in content_type.lower() or url.lower().endswith(".pdf"):
                return resp.content
            
            # If HTML, extract actual PDF URL from page
            if "html" in content_type.lower():
                # Look for PDF URL in announcements.asx.com.au domain
                import re
                pdf_urls = re.findall(r'https?://announcements\.asx\.com\.au/asxpdf/[^"\s>]+\.pdf', resp.text)
                if pdf_urls:
                    real_pdf_url = pdf_urls[0]
                    self._log(f"Found real PDF URL: {real_pdf_url}")
                    pdf_resp = self.session.get(real_pdf_url, timeout=60)
                    pdf_resp.raise_for_status()
                    return pdf_resp.content
                
                # Fallback: look for any .pdf URL
                pdf_urls = re.findall(r'https?://[^"\s>]+\.pdf', resp.text)
                if pdf_urls:
                    real_pdf_url = pdf_urls[0]
                    self._log(f"Found fallback PDF URL: {real_pdf_url}")
                    pdf_resp = self.session.get(real_pdf_url, timeout=60)
                    pdf_resp.raise_for_status()
                    return pdf_resp.content
            
            self._log(f"URL does not appear to be a PDF and no PDF link found: {url}", "warning")
            return resp.content
        except Exception as e:
            self._log(f"PDF fetch failed for {url}: {e}", "error")
            return None


# ---------------------------------------------------------------------------
# PDF Verification
# ---------------------------------------------------------------------------
def verify_pdf(pdf_bytes: bytes, min_pages: int = 10, min_size_bytes: int = 1_000_000) -> tuple[int, int, bool]:
    """Verify PDF meets minimum page count and size. Returns (pages, size, valid)."""
    size = len(pdf_bytes)
    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        pages = len(reader.pages)
    except Exception:
        pages = 0

    valid = pages >= min_pages and size >= min_size_bytes
    return pages, size, valid


# ---------------------------------------------------------------------------
# Case-Based Report Matching Logic
# ---------------------------------------------------------------------------
# 1.2.7: "Appendix 4E and 2025 Annual Report, 15cps 2H25 Dividend" (RPL) is an annual report: "2H25" there names the dividend, not a half-year report
_DIV_TAIL_RE = re.compile(r"\b(?:[12]H|H[12])(?:FY)?\s?\d{2,4}\s+(?:final\s+|interim\s+|special\s+)?(?:dividend|distribution)s?\b", re.IGNORECASE)
_AR_WORDS_RE = re.compile(r"annual\s+report|financial\s+report", re.IGNORECASE)
_AR_DIV_OK_RE = re.compile(r"appendix\s+4e|\b(?:fy\s?)?\d{2,4}\s+annual\s+report|annual\s+report\s+(?:fy\s?)?\d{2,4}|\bfy\s?\d{2,4}\b", re.IGNORECASE)


def select_report_case(headline: str) -> dict | None:
    """Match a headline against AR selection cases. Returns the matched case dict or None."""
    headline_lower = headline.lower()
    scan = _DIV_TAIL_RE.sub("", headline) if _AR_WORDS_RE.search(headline) else headline
    if INTERIM_RE.search(scan):
        return None
    for case in AR_SELECTION_CASES:
        excl = case["exclude"]
        if case["name"] in ("annual_report", "financial_report") and _AR_DIV_OK_RE.search(headline):
            excl = [ex for ex in excl if ex != "Dividend"]       # "Appendix 4E and 2025 Annual Report, 15cps Final Dividend" is still the annual report
        if any(ex.lower() in headline_lower for ex in excl):
            continue
        if re.search(case["pattern"], headline, re.IGNORECASE):
            return case
    return None


def is_annual_report(headline: str) -> bool:
    """Check if announcement headline matches any annual report case. Maintains backward compat."""
    return select_report_case(headline) is not None


REM_HEADLINE = r"remuneration\s+report|compensation\s+(?:discussion|report)|(?:management\s+)?information\s+circular|proxy\s+(?:statement|circular)"


def is_rem_report(headline: str) -> bool:
    """A separate remuneration report: not an annual-report headline and not a notice of meeting."""
    if not re.search(REM_HEADLINE, headline, re.I):
        return False
    if re.search(r"ancillary|certificat|interim|half[\s-]*year|quarter|presentation|webcast", headline, re.I):
        return False   # e.g. "2026 Management Information Circular - Ancillary Documents" (5 pages of forms)
    return select_report_case(headline) is None and not re.search(NOM_PATTERN, headline, re.IGNORECASE)


# 1.2.7: headlines that appear only when a company is admitted to the ASX Official List
ADMISSION_RE = re.compile(r"Admission\s+and\s+Quotation|Admission\s+to\s+(?:the\s+)?Official\s+List|Appendix\s+1[ABC]\b|Information\s+Form\s+and\s+Checklist|Pre-Quotation\s+Disclosure", re.I)


def is_cgs_report(headline: str) -> bool:
    """Check if announcement headline matches CGS patterns."""
    headline_lower = headline.lower()
    return any(kw.lower() in headline_lower for kw in CGS_KEYWORDS)


def extract_report_year(headline: str, pub_year: int) -> int:
    """Extract the financial year from headline, fallback to publication year."""
    # Look for FY2026, 2026, year ending 2026, etc.
    patterns = [
        r"FY\s*(\d{4})",
        r"(\d{4})\s*Annual Report",
        r"year ending\s+(\d{4})",
        r"financial year\s+(\d{4})",
    ]
    for pat in patterns:
        m = re.search(pat, headline, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return pub_year


# ---------------------------------------------------------------------------
# v2 fixes: NoM ordering and labelling, fallback AR labelling
# ---------------------------------------------------------------------------
# AR cases whose file is a genuine annual report and may be saved as <CODE>_<year>_AR.pdf.
# Every other case (Appendix 4E, full year results, FY results ...) is a FALLBACK document: it is saved as
# <CODE>_<year>_AR_<case>.pdf so it cannot be mistaken for an annual report, and is flagged in the log
# and in download_summary_*.csv. Rename it yourself if you decide it is acceptable.
PRIMARY_AR_CASES = {"annual_report", "financial_report", "integrated_report", "year_ended_results"}   # 1.2.7: Summerset lodges its annual report as "Financial Results for the Year Ended ..." (confirmed by Robert)

_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_HELD_RE = re.compile(
    r"(?:will\s+be|is\s+to\s+be|are\s+to\s+be|to\s+be)\s+held.{0,250}?\b\d{1,2}(?:st|nd|rd|th)?\s+(?:%s)\s+(20\d{2})" % _MONTHS,
    re.IGNORECASE | re.DOTALL)
_WEEKDAY_RE = re.compile(
    r"\b(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day,?\s+\d{1,2}(?:st|nd|rd|th)?\s+(?:%s)\s+(20\d{2})" % _MONTHS,
    re.IGNORECASE)


def nom_sort_key(headline: str, reported_size_bytes: int = 0) -> tuple:
    """Sort key for Notice of Meeting candidates, best first (ascending sort).
    Order: real notices before 'letter' announcements, ordinary/annual meetings before extraordinary/special
    ones, then LARGER reported size first (the notice itself is normally bigger than a proxy form or cover note).
    (v1 sorted letters first and smallest first, the opposite of its own comment.)"""
    h = headline or ""
    is_letter = bool(re.search(r"\bletter\b", h, re.IGNORECASE))
    is_special = bool(re.search(r"\b(extraordinary|egm|special)\b", h, re.IGNORECASE))
    return (is_letter, is_special, -int(reported_size_bytes or 0))


def pdf_meeting_year(pdf_bytes: bytes, max_pages: int = 5) -> int | None:
    """Year of the meeting date printed in the first pages ('... will be held ... on Wednesday, 14 October 2026'),
    or None. Used only to LABEL a downloaded notice with the year of the meeting it is for."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        text = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(max_pages, len(reader.pages))))
    except Exception:
        return None
    m = _HELD_RE.search(text) or _WEEKDAY_RE.search(text)
    return int(m.group(1)) if m else None


def label_nom_year(headline: str, search_year: int, pdf_bytes: bytes) -> tuple[int, str]:
    """Which meeting year is this notice for? Returns (year, basis). Priority: meeting date in the file, then a
    year in the headline, then the calendar year it was searched under."""
    py = pdf_meeting_year(pdf_bytes)
    if py:
        return py, "meeting date in file"
    m = re.search(r"\b(20\d{2})\b", headline or "")
    if m:
        return int(m.group(1)), "year in headline"
    return search_year, "announcement year only (no meeting date or year found)"



# ---------------------------------------------------------------------------
# Source checking: check_sources.py is bundled (local, no network, no LLM)
# ---------------------------------------------------------------------------
try:
    import logging
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
except Exception:
    pass
try:
    import check_sources as CS
    CS_ERROR = None
except Exception as _e:            # the checker is optional: the finder still downloads without it
    CS = None
    CS_ERROR = str(_e)

APP_NAME = "ASX Source Finder"
APP_VERSION = "1.2.9 (13 Dec 2026)"
RANK = {None: 0, "confirmed": 0, "suspect": 1, "wrong": 2}


def app_dir() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent


def find_registry() -> str | None:
    """A registry csv next to the program (reference/company_registry_seed.csv) wins over the bundled copy."""
    for base in (app_dir(), Path(getattr(sys, "_MEIPASS", app_dir()))):
        p = base / "reference" / "company_registry_seed.csv"
        if p.is_file():
            return str(p)
    return None


def registry_row(code: str) -> dict:
    p = find_registry()
    if not p:
        return {}
    try:
        with open(p, "r", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
                if r.get("asx_code", "").upper() == code.upper():
                    return r
    except Exception:
        pass
    return {}


def fmt_abn(a: str | None) -> str:
    d = re.sub(r"\D", "", a or "")
    return f"{d[:2]} {d[2:5]} {d[5:8]} {d[8:]}" if len(d) == 11 else (a or "-")


class _LogAdapter:
    """Lets ASXClient (which expects a logging-style object) write to the engine's log."""
    def __init__(self, f):
        self.f = f

    def info(self, m): self.f(m, "info")
    def warning(self, m): self.f(m, "warning")
    def error(self, m): self.f(m, "error")


class Options:
    def __init__(self, ar=True, cgs=True, nom=True, vi=True, check=True, verify_pdfs=True, skip_existing=True, rem=True, company_folders=False, lookback=True):
        self.ar, self.cgs, self.nom, self.vi = ar, cgs, nom, vi
        self.lookback = lookback   # 1.2.6: if no usable AR is found for the meeting year, look at the year before (AGM-year labelling)
        self.rem = rem
        self.company_folders = company_folders   # v1.2: put each company's files in <folder>\<CODE>\ (window and --cli turn this on)
        self.check, self.verify_pdfs, self.skip_existing = check, verify_pdfs, skip_existing

    def types(self):
        return [k for k, v in (("AR", self.ar), ("CGS", self.cgs), ("NOM", self.nom), ("VI", self.vi), ("REM", self.rem and self.ar)) if v]


# ---------------------------------------------------------------------------
# Engine (no GUI code: used by the window and by --cli)
# ---------------------------------------------------------------------------
class SourceFinder:
    MAX_TRIES = {"AR": 3, "CGS": 3, "NOM": 5, "REM": 3}

    def __init__(self, download_dir, opts, log=None, status=None, progress=None, should_stop=None):
        self.base_dir = Path(download_dir)
        self.download_dir = self.base_dir        # per company, set in run() when opts.company_folders
        self.opts = opts
        self._log_cb = log or (lambda m, lvl="info": print(f"[{lvl.upper()}] {m}"))
        self._status_cb = status or (lambda m: None)
        self._progress_cb = progress or (lambda p: None)
        self.should_stop = should_stop or (lambda: False)
        self.client = ASXClient(_LogAdapter(self._log))
        self._ann_cache = {}
        self.work_dir = self.base_dir / "_work"
        self.reports = []
        self.offline = False

    # ---- plumbing
    def _company_dir(self, code):
        """Folder for one company's downloads, reports and vi_reports subfolder.
        <base>/<CODE> when company_folders is on; the base folder itself when it is already named for the code
        (e.g. inputs/ORG), or when it already holds this company's files flat (older runs), so nothing is split."""
        base = self.base_dir
        if not self.opts.company_folders or base.name.upper() == code.upper():
            return base
        sub = base / code
        if not sub.exists() and any(base.glob(f"{code}_*.pdf")):
            self._log(f"{code}: files for this company are already directly in {base}; using that folder (move them into {code}\\ to use company folders)", "warning")
            return base
        return sub

    def _log(self, msg, level="info"):
        self._log_cb(msg, level)

    def _status(self, msg):
        self._status_cb(msg)

    def _ann(self, code, year):
        k = (code, year)
        if k not in self._ann_cache:
            anns = list(self.client.search_announcements(code, year))
            # 1.2.7: a company that changed its ASX code (Magellan MFG -> Barrenjoey BJY) lodged earlier documents under the old code;
            # the registry column former_codes lists them and their announcements are added to the new code's list
            for fc in [x.strip().upper() for x in re.split(r"[;,\s]+", (registry_row(code).get("former_codes") or "")) if x.strip()]:
                if fc != code.upper():
                    anns += self.client.search_announcements(fc, year)
            self._ann_cache[k] = anns
        return self._ann_cache[k]

    @staticmethod
    def _cand(a, search_year, case=None):
        url = a.get("url") or a.get("documentUrl") or a.get("pdfUrl") or ""
        if url and not url.startswith("http"):
            url = "https://www.asx.com.au" + url
        return {"headline": a.get("headline", ""), "url": url, "size": a.get("reported_size_bytes", 0),
                "search_year": search_year, "case": case}

    # ---- checking
    def _check_path(self, path, ck_kind, code, lyear, ctx):
        if not self.opts.check:
            return None
        if CS is None:
            return None
        try:
            return CS.check_file(str(path), ck_kind, code, lyear, ctx.get("company_name"), None, False, pypdf, ctx)
        except Exception as e:  # never let one bad file stop the run
            return {"verdict": "suspect", "reasons": [f"internal error while checking: {e}"], "warnings": [], "info": []}

    def _check_bytes(self, data, display_name, ck_kind, code, lyear, ctx):
        if not (self.opts.check and CS):
            return None
        self.work_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.work_dir / display_name
        try:
            tmp.write_bytes(data)
            return self._check_path(tmp, ck_kind, code, lyear, ctx)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    @staticmethod
    def _extras(r):
        if not r:
            return {}
        keys = ["entity_found", "entity_match_type", "abn_match", "abn_expected", "period_end_found", "period_end_date", "period_ok",
                "doctype_guess", "contents_page_pdf", "remuneration_report_page_printed",
                "corporate_governance_page_printed", "cg_statement_separate", "managed_scheme", "page_offset_pdf_minus_printed",
                "cover_letter_attachments", "cover_letter_detected", "combined_cgs_4g", "meeting_date",
                "meeting_weekday_printed", "meeting_time", "meeting_venue", "meeting_type", "other_entities",
                "encrypted", "remuneration_report_pdf_page_found", "remuneration_report_located_by",
                "remuneration_scan_complete", "rem_separate_evidence"]
        return {k: r.get(k) for k in keys}

    def _doc(self, rep, kind, year, status, **kw):
        d = {"kind": kind, "year": year, "status": status, "file": "", "headline": "", "case": None, "fallback": False,
             "pages": None, "size": None, "verdict": None, "reasons": [], "warnings": [], "info": [], "extras": {},
             "note": "", "tried": 0}
        d.update(kw)
        rep["docs"].append(d)
        return d

    def _finalize(self, rep, spec, item, ctx, note=""):
        name = spec["name_fn"](item["lyear"], item["case"])
        r = item.get("result")
        v = (r or {}).get("verdict")
        # A candidate the checker calls WRONG is not "the closest document", it is the wrong document. It is kept
        # for inspection in _review\ and is never written under the standard name, so nothing downstream (or a
        # later run with "keep files already in the folder") can mistake it for the real one.
        review = (v == "wrong")
        path = (self.download_dir / REVIEW_DIR / name) if review else (self.download_dir / name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(item["data"])
        except Exception as e:
            self._log(f"{rep['code']}: could not save {name}: {e}", "error")
            return self._doc(rep, spec["kind"], spec["target_year"], "failed", note=f"could not save {name}: {e}")
        fb = item["fallback"]
        d = self._doc(rep, spec["kind"], item["lyear"], "review" if review else "saved",
                      file=(REVIEW_DIR + os.sep + name) if review else name, headline=item["cand"]["headline"], url=item["cand"]["url"],
                      case=item["case"], fallback=fb, pages=item["pages"], size=item["size"], verdict=v,
                      reasons=list((r or {}).get("reasons") or []), warnings=list((r or {}).get("warnings") or []),
                      info=list((r or {}).get("info") or []), extras=self._extras(r), note=note,
                      tried=item.get("tried", 0))
        if review:
            self._log(f"{rep['code']} {spec['kind']} {item['lyear']}: no right document found; the closest candidate was WRONG "
                      f"and is kept in {REVIEW_DIR}{os.sep} as {name} ({item['pages']} pages, {item['size'] // 1024} KB)"
                      + ((" - " + str(((r or {}).get("reasons") or [""])[0])[:150]) if (r or {}).get("reasons") else ""), "warning")
            return d
        rep["_names"].add(name)
        lvl = "success" if v in (None, "confirmed") and not fb else "warning"
        self._log(f"{rep['code']} {spec['kind']} {item['lyear']}: saved {name} "
                  f"({item['pages']} pages, {item['size'] // 1024} KB)" + (f" - {v.upper()}" if v else "")
                  + (" - FALLBACK" if fb else "")
                  + ((" - " + str(((r or {}).get("reasons") or [""])[0])[:150]) if v in ("suspect", "wrong") and (r or {}).get("reasons") else ""), lvl)
        return d

    def _existing(self, rep, spec, ctx):
        """skip_existing: file for the target year is already there; check it instead of downloading."""
        name = spec["name_fn"](spec["target_year"], None)
        path = self.download_dir / name
        if not (self.opts.skip_existing and path.exists()):
            return None
        r = self._check_path(path, spec["ck_kind"], rep["code"], spec["target_year"], ctx)
        v = (r or {}).get("verdict")
        try:
            pages = len(pypdf.PdfReader(str(path)).pages)
        except Exception:
            pages = None
        d = self._doc(rep, spec["kind"], spec["target_year"], "existing", file=name, pages=pages,
                      size=path.stat().st_size, verdict=v, reasons=list((r or {}).get("reasons") or []),
                      warnings=list((r or {}).get("warnings") or []), info=list((r or {}).get("info") or []),
                      extras=self._extras(r), note="file was already in the folder, so ASX was NOT searched for this document; it was only checked")
        rep["_names"].add(name)
        self._log(f"{rep['code']} {spec['kind']} {spec['target_year']}: {name} already exists"
                  + (f" - checked: {v.upper()}" if v else ""), "warning" if v not in (None, "confirmed") else "info")
        return d

    def _acquire(self, rep, ctx, spec, cands):
        """Try candidates in order until one is confirmed by the checker (or the first valid one when checking is off)."""
        kind, tgt, code = spec["kind"], spec["target_year"], rep["code"]
        trials = rep["trials"].setdefault(f"{kind} {tgt}", [])
        ex = self._existing(rep, spec, ctx)
        if ex:
            return ex
        best, other, tries, short_ok = None, None, 0, None
        for cand in cands:
            if self.should_stop() or tries >= self.MAX_TRIES[kind]:
                break
            if not cand["url"]:
                continue
            tries += 1
            self._status(f"{code} {tgt}: downloading {kind} (candidate {tries})...")
            t = {"headline": cand["headline"], "size": cand["size"], "case": cand["case"], "url": cand["url"], "outcome": ""}
            trials.append(t)
            data = self.client.fetch_pdf_bytes(cand["url"])
            if not (data and data.startswith(b"%PDF")):
                t["outcome"] = "could not download a PDF"
                continue
            lyear, basis, case = spec["label_fn"](cand, data)
            pages, size, ok, why = spec["validate_fn"](cand, data)
            t.update(year=lyear, pages=pages, bytes=size)
            if self.opts.verify_pdfs and not ok:
                t["outcome"] = f"rejected: {why}"
                continue
            if spec["enforce_year"] and lyear != tgt:
                t["outcome"] = f"is for the {lyear} meeting, not {tgt} ({basis})"
                if other is None:
                    other = {"cand": cand, "data": data, "lyear": lyear, "case": case, "pages": pages, "size": size,
                             "fallback": True, "basis": basis, "tried": tries}
                continue
            name = spec["name_fn"](lyear, case)
            if name in rep["_names"]:
                t["outcome"] = f"duplicate: {name} was already saved in this run"
                continue
            fb = spec["fallback_fn"](case)
            r = self._check_bytes(data, name, spec["ck_kind"], code, lyear, ctx)
            v = (r or {}).get("verdict")
            t["verdict"] = v
            item = {"cand": cand, "data": data, "lyear": lyear, "case": case, "pages": pages, "size": size,
                    "fallback": fb, "result": r, "v": v, "tried": tries}
            if v in (None, "confirmed") and not fb:
                if kind == "NOM" and (pages or 0) < 5 and tries < min(len(cands), self.MAX_TRIES[kind]):
                    # 1.2.6: a 1-4 page 'notice' is usually a release or covering letter (RIO, PRN, WAF); look at the other candidates for the full notice first
                    t["outcome"] = f"confirmed but only {pages} page(s); other candidates are tried for a fuller notice first"
                    if short_ok is None:
                        short_ok = item
                    continue
                t["outcome"] = "accepted" + ("" if v else " (not checked)")
                return self._finalize(rep, spec, item, ctx, (f"only a short notice ({pages} page(s)) was confirmed; check that it is the full notice"
                                                             if kind == "NOM" and (pages or 0) < 5 else ""))
            if fb and v in (None, "confirmed"):
                t["outcome"] = f"fallback document ({case}); kept as a last resort" + (f"; {v.upper()}" if v else "")
            else:
                first = ((r or {}).get("reasons") or [""])[0]
                t["outcome"] = f"{(v or '').upper()}: {first}"[:220]
            if best is None or (RANK[v], 1 if fb else 0) < (RANK[best["v"]], 1 if best["fallback"] else 0):
                best = item
        if short_ok is not None:
            for tt in trials:
                if tt.get("url") == short_ok["cand"]["url"]:
                    tt["outcome"] = "accepted (the only confirmed notice; it is short)"
            return self._finalize(rep, spec, short_ok, ctx, f"only a short notice ({short_ok['pages']} page(s)) was confirmed; check that it is the full notice")
        if best is not None:
            note = ""
            if best["v"] == "wrong":
                note = (f"none of the {tries} candidate(s) tried was the right document (the closest one is WRONG). It is kept in "
                        f"{REVIEW_DIR}{os.sep} for inspection and is NOT saved as the {kind} {tgt} file")
            elif RANK[best["v"]] > 0:
                note = (f"the checker could not confirm any of the {tries} candidate(s) tried; this closest one is SUSPECT. "
                        f"Open it and check before using it")
            elif best["fallback"]:
                note = (f"no annual-report-type headline gave a usable file; this is a fallback document "
                        f"({best['case']}), not an annual report")
            return self._finalize(rep, spec, best, ctx, note)
        if other is not None:
            r = self._check_bytes(other["data"], spec["name_fn"](other["lyear"], other["case"]), spec["ck_kind"],
                                  code, other["lyear"], ctx)
            other["result"], other["v"] = r, (r or {}).get("verdict")
            note = (f"FALLBACK: no {tgt} {kind} found; this one is for {other['lyear']} ({other['basis']}); "
                    f"saved under that year")
            return self._finalize(rep, spec, other, ctx, note)
        return self._doc(rep, kind, tgt, "missing", tried=tries)

    # ---- document specs
    def _spec_ar(self, code, y):
        def label(c, data):
            hy, sy = extract_report_year(c["headline"], c["search_year"]), c["search_year"]
            if hy == sy - 1:
                # "2025 Annual Report" lodged in 2026: a December (or similar) year-end. The pack is labelled by the meeting
                # year, so this is the 2026 annual report (financial year 2025, 2026 AGM).
                return sy, f"headline year {hy} is the financial year; lodged in {sy}, so labelled by the {sy} meeting", c["case"]
            return hy, "headline", c["case"]

        def validate(c, data):
            case = c["_case_obj"]
            pages, size, ok = verify_pdf(data, case["min_pages"], case["min_size_bytes"])
            return pages, size, ok, f"{pages} pages, {size // 1024} KB (needs {case['min_pages']}+ pages and {case['min_size_bytes'] // 1000} KB for '{case['name']}')"

        return {"kind": "AR", "ck_kind": "AR", "target_year": y, "enforce_year": False,
                "name_fn": lambda ly, case: (f"{code}_{ly}_AR_{case}.pdf" if case and case not in PRIMARY_AR_CASES else f"{code}_{ly}_AR.pdf"),
                "label_fn": label, "validate_fn": validate,
                "fallback_fn": lambda case: bool(case) and case not in PRIMARY_AR_CASES}

    def _spec_cgs(self, code, y):
        def validate(c, data):
            pages, size, _ = verify_pdf(data, 0, 0)
            return pages, size, pages > 0, "no readable pages"
        return {"kind": "CGS", "ck_kind": "CGS", "target_year": y, "enforce_year": False,
                "name_fn": lambda ly, case: f"{code}_{ly}_CGS.pdf",
                "label_fn": lambda c, data: (y, "searched year", None), "validate_fn": validate,
                "fallback_fn": lambda case: False}

    def _spec_rem(self, code, y):
        def validate(c, data):
            pages, size, _ = verify_pdf(data, 0, 0)
            return pages, size, pages > 0, "no readable pages"
        return {"kind": "REM", "ck_kind": "REM", "target_year": y, "enforce_year": False,
                "name_fn": lambda ly, case: f"{code}_{ly}_REM.pdf",
                "label_fn": lambda c, data: (y, "searched year", None), "validate_fn": validate,
                "fallback_fn": lambda case: False}

    def _rem_followup(self, rep, ctx, code, y, ar_doc):
        """The checker did not find a remuneration report in this annual report (by contents or by scan):
        look for a separate remuneration report announcement for the same year."""
        if not self.opts.rem or self.should_stop() or rep.get("us_filer"):
            return None
        if ar_doc["status"] not in ("saved", "existing") or ar_doc.get("verdict") == "wrong":
            return None
        ex = ar_doc.get("extras") or {}
        if "remuneration_report_located_by" not in ex or ex.get("remuneration_report_located_by"):
            return None  # not checked, or already located inside the annual report
        self._status(f"{code} {y}: remuneration report not found in the annual report; searching ASX for a separate one...")
        ar_url = ar_doc.get("url") or ""
        cands = []
        for a in self._ann(code, y):
            h = a.get("headline", "")
            if is_rem_report(h):
                c = self._cand(a, y)
                if c["url"] and c["url"] != ar_url:
                    cands.append(c)
        cands.sort(key=lambda c: (0 if re.search(r"remuneration\s+report", c["headline"], re.I) else 1, -c["size"]))
        doc = self._acquire(rep, ctx, self._spec_rem(code, y), cands)
        doc["for_ar"] = ar_doc.get("file", "")
        if doc["status"] == "missing":
            self._log(f"{code} REM {y}: no separate remuneration report found" + (f" ({len(cands)} candidate headlines)" if cands else ""), "warning")
        return doc

    LOOKBACK_MIN_DAYS, LOOKBACK_MAX_DAYS = 30, 340     # period end must precede the meeting by 1 to 11 months

    def _ar_lookback(self, rep, ctx, code, y):
        """1.2.6. The rule is simple: every document year is the AGM year. A company whose financial year ends in, say, September lodges its
        annual report in y-1 for a meeting in y, so the search of year y does not see it. When there is no usable AR for y, look in the y-1
        announcements. The report is accepted only if its period end lies 1 to 11 months before this year's meeting date (read from the
        notice of meeting), so the previous meeting's report is never taken. Without a meeting date no look-back is made."""
        old = next((d for d in rep["docs"] if d["kind"] == "AR" and d["year"] == y), None)
        if old is None or rep.get("us_filer"):
            return
        reasons = " ".join(old.get("reasons") or [])
        weak = old["status"] in ("missing", "review") or (old.get("verdict") in ("suspect", "wrong")
                                                        and re.search(r"prior year|outside expected", reasons))
        if not weak:
            return
        nom = next((d for d in rep["docs"] if d["kind"] == "NOM" and d["year"] == y and d["status"] in ("saved", "existing")), None)
        md = ((nom or {}).get("extras") or {}).get("meeting_date")
        try:
            mdate = datetime.strptime(md, "%Y-%m-%d").date() if md else None
        except ValueError:
            mdate = None
        if mdate is None:
            self._log(f"{code} AR {y}: look-back to {y - 1} not made: no meeting date could be read from a notice of meeting", "info")
            old["info"] = list(old.get("info") or []) + [f"look-back to {y - 1} was not made because no meeting date was available"]
            return
        self._status(f"{code} {y}: no usable annual report; looking in the {y - 1} announcements (AGM-year rule)...")
        cands = []
        for ann in self._ann(code, y - 1):
            case = select_report_case(ann.get("headline", ""))
            if case:
                c = self._cand(ann, y, case["name"])
                c["_case_obj"] = case
                cands.append(c)
        prio = {c["name"]: i for i, c in enumerate(AR_SELECTION_CASES)}
        cands.sort(key=lambda c: (prio.get(c["case"], 99), -c["size"]))
        if not cands:
            self._log(f"{code} AR {y}: look-back found no annual-report headline in {y - 1}", "info")
            return
        spec = self._spec_ar(code, y)
        name = spec["name_fn"](y, None)
        old_path = self.download_dir / name
        backup = old_path.read_bytes() if (old["status"] in ("saved", "existing") and old_path.exists()) else None
        idx = rep["docs"].index(old)
        rep["docs"].remove(old)
        rep["_names"].discard(name)
        before = len(rep["docs"])
        keep_flag, self.opts.skip_existing = self.opts.skip_existing, False     # search ASX even though a file with this name exists
        try:
            new = self._acquire(rep, ctx, spec, cands)
        finally:
            self.opts.skip_existing = keep_flag
        good = False
        pend = (new.get("extras") or {}).get("period_end_date")
        if new["status"] in ("saved", "existing") and new.get("verdict") in (None, "confirmed", "suspect"):
            try:
                days = (mdate - datetime.strptime(pend, "%Y-%m-%d").date()).days if pend else None
            except ValueError:
                days = None
            good = days is not None and self.LOOKBACK_MIN_DAYS <= days <= self.LOOKBACK_MAX_DAYS
            if not good:
                new["info"] = list(new.get("info") or []) + [f"look-back candidate rejected: period end {pend} is not 1 to 11 months before the {mdate.isoformat()} meeting"]
        if good:
            new["note"] = (f"found by look-back: lodged in {y - 1} for the {y} meeting ({mdate.isoformat()}); period end {pend}. "
                           f"Labelled by the meeting year ({y}).")
            self._log(f"{code} AR {y}: found by look-back in {y - 1} announcements ({new['file']})", "info")
            self._rem_followup(rep, ctx, code, y, new)
            return
        # not usable: take the look-back result out again and put the original record (and file) back
        for d in list(rep["docs"][before:]):
            if d is new or d["kind"] == "AR":
                rep["docs"].remove(d)
        for pth in (self.download_dir / name, self.download_dir / REVIEW_DIR / name):
            try:
                if pth.exists() and new["status"] in ("saved", "review"):
                    pth.unlink()
            except OSError:
                pass
        if backup is not None:
            old_path.write_bytes(backup)
        rep["_names"].add(name) if old["status"] in ("saved", "existing") else None
        old["info"] = list(old.get("info") or []) + [f"look-back to {y - 1}: {len(cands)} candidate(s) tried; none had a period end 1 to 11 months before the meeting"]
        rep["docs"].insert(min(idx, len(rep["docs"])), old)

    def _cgs_lookback(self, rep, ctx, code, y):
        """1.2.7. When the annual report was found by the look-back (a September year end: lodged in y-1 for a meeting in y), the governance
        statement is lodged with it in y-1 as well (ALL: "Appendix 4G and 2025 Corporate Governance Statement", December 2025, AGM February 2026).
        Only the one cycle's statement can be in the y-1 list for such a company, so the best governance-statement headline there is tried."""
        ar = next((d for d in rep["docs"] if d["kind"] == "AR" and d["year"] == y and d["status"] in ("saved", "existing")), None)
        if ar is None or "found by look-back" not in (ar.get("note") or ""):
            return
        old = next((d for d in rep["docs"] if d["kind"] == "CGS" and d["year"] == y), None)
        if old is None or old["status"] not in ("missing",):
            return
        cg = [self._cand(a, y) for a in self._ann(code, y - 1) if is_cgs_report(a.get("headline", ""))]
        if not cg:
            old["info"] = list(old.get("info") or []) + [f"look-back to {y - 1}: no governance-statement headline"]
            return
        cg.sort(key=lambda c: (0 if re.search(r"corporate governance statement", c["headline"], re.I) else 1, -c["size"]))
        spec = self._spec_cgs(code, y)
        name = spec["name_fn"](y, None)
        idx = rep["docs"].index(old)
        rep["docs"].remove(old)
        rep["_names"].discard(name)
        before = len(rep["docs"])
        keep_flag, self.opts.skip_existing = self.opts.skip_existing, False
        try:
            new = self._acquire(rep, ctx, spec, cg)
        finally:
            self.opts.skip_existing = keep_flag
        if new["status"] in ("saved", "existing") and new.get("verdict") in (None, "confirmed", "suspect"):
            new["note"] = f"found by look-back: lodged in {y - 1} with the annual report for the {y} meeting. Labelled by the meeting year ({y})."
            self._log(f"{code} CGS {y}: found by look-back in {y - 1} announcements ({new['file']})", "info")
            return
        for d in list(rep["docs"][before:]):
            if d is new or d["kind"] == "CGS":
                rep["docs"].remove(d)
        for pth in (self.download_dir / name, self.download_dir / REVIEW_DIR / name):
            try:
                if pth.exists() and new["status"] in ("saved", "review"):
                    pth.unlink()
            except OSError:
                pass
        old["info"] = list(old.get("info") or []) + [f"look-back to {y - 1}: {len(cg)} governance-statement candidate(s) tried; none usable"]
        rep["docs"].insert(min(idx, len(rep["docs"])), old)

    def _spec_nom(self, code, y):
        def label(c, data):
            ly, basis = label_nom_year(c["headline"], c["search_year"], data)
            return ly, basis, None

        def validate(c, data):
            pages, size, _ = verify_pdf(data, 0, 0)
            return pages, size, pages > 0, "no readable pages"
        return {"kind": "NOM", "ck_kind": "NOM", "target_year": y, "enforce_year": True,
                "name_fn": lambda ly, case: f"{code}_{ly}_NOM.pdf",
                "label_fn": label, "validate_fn": validate, "fallback_fn": lambda case: False}

    # ---- the run
    def run(self, codes, start_y, end_y):
        self.reports = []
        steps = max(1, len(codes) * ((end_y - start_y + 1) * self.opts.ar + self.opts.cgs + self.opts.nom + self.opts.vi + 1))
        done = 0

        def tick():
            nonlocal done
            done += 1
            self._progress_cb(min(100.0, done / steps * 100))

        for code in codes:
            if self.should_stop():
                break
            rep = {"code": code, "start": start_y, "end": end_y, "docs": [], "trials": {}, "concerns": [],
                   "_names": set(), "ctx": None, "name": "", "report_file": "", "valid_code": True,
                   "started": datetime.now().strftime("%Y-%m-%d %H:%M"), "types": self.opts.types(), "offline": self.offline}
            self.reports.append(rep)
            self.download_dir = self._company_dir(code)
            self._status(f"{code}: starting...")
            ctx = {"company_name": None, "abn": None, "alts": [], "registry_file": None, "info": [], "warnings": [],
                   "map": {}, "names": {}}
            if CS is not None:
                try:
                    reg = find_registry()
                    ctx = CS.build_abn_context(code, None, None, [], reg if reg else "none", str(app_dir()))
                except Exception as e:
                    self._log(f"{code}: registry could not be read ({e}); identity check limited", "warning")
            rep["ctx"], rep["name"] = ctx, ctx.get("company_name") or ""
            rep["registry_row"] = registry_row(code)
            tick()

            if not self.client.verify_asx_code(code, end_y):
                rep["valid_code"] = False
                self._log(f"{code}: ASX returned no announcements for {end_y} (wrong code, or ASX could not be reached)", "error")
                for _ in range(steps // max(1, len(codes)) - 1):
                    tick()
                self.download_dir = self.base_dir        # a mistyped code does not get its own folder
                self._finish_report(rep)
                continue

            Path(self.download_dir).mkdir(parents=True, exist_ok=True)
            rep["preexisting"] = sorted(p.name for p in Path(self.download_dir).glob(f"{code}_*.pdf")) if not self.offline else []
            if rep["preexisting"]:
                self._log(f"{code}: the folder already holds {len(rep['preexisting'])} file(s) for this code: "
                          + ", ".join(rep["preexisting"][:8]) + (" ..." if len(rep["preexisting"]) > 8 else "")
                          + (". A file with its standard name (for example " + f"{code}_{end_y}_AR.pdf" + ") is only checked, ASX is not searched for it. "
                             "Delete the old files first, or untick 'Keep files already in the folder', to search afresh."
                             if self.opts.skip_existing else ". 'Keep files already in the folder' is off, so they will be replaced."), "warning")

            rep["us_filer"] = (rep.get("registry_row") or {}).get("doc_profile_suggested") == "US"
            if self.opts.ar:
                for y in range(start_y, end_y + 1):
                    if self.should_stop():
                        break
                    self._status(f"{code} {y}: searching annual report announcements...")
                    cands = []
                    anns_y = self._ann(code, y)
                    rep.setdefault("ann_counts", {})[y] = len(anns_y)
                    us = (rep.get("registry_row") or {}).get("doc_profile_suggested") == "US"
                    for ann in anns_y:
                        case = select_report_case(ann.get("headline", ""))
                        if case is None and us and re.search(r"\b10-?K\b", ann.get("headline", ""), re.I) and not INTERIM_RE.search(ann.get("headline", "")):
                            case = next((x for x in AR_SELECTION_CASES if x["name"] == "annual_report"), None)
                        if case:
                            c = self._cand(ann, y, case["name"])
                            c["_case_obj"] = case
                            cands.append(c)
                    prio = {c["name"]: i for i, c in enumerate(AR_SELECTION_CASES)}
                    cands.sort(key=lambda c: (prio.get(c["case"], 99), -c["size"]))
                    if us:      # US filer: the Form 10-K is the annual report
                        cands.sort(key=lambda c: 0 if re.search(r"\b10-?K\b", c["headline"], re.I) else 1)
                    doc = self._acquire(rep, ctx, self._spec_ar(code, y), cands)
                    self._rem_followup(rep, ctx, code, y, doc)
                    if doc["status"] == "missing":
                        self._log(f"{code} AR {y}: no annual report found" + (f" ({len(cands)} candidate headlines)" if cands else f" (ASX listed {len(anns_y)} announcement(s) for {y}; none had an annual-report type headline)"), "warning")
                    tick()

            if self.opts.cgs and not self.should_stop() and not rep["us_filer"]:
                self._status(f"{code} {end_y}: searching governance statements...")
                cg = [self._cand(a, end_y) for a in self._ann(code, end_y) if is_cgs_report(a.get("headline", ""))]
                cg.sort(key=lambda c: (0 if re.search(r"corporate governance statement", c["headline"], re.I) else 1, -c["size"]))
                doc = self._acquire(rep, ctx, self._spec_cgs(code, end_y), cg)
                if doc["status"] == "missing":
                    self._log(f"{code} CGS {end_y}: no governance statement announcement found (it may be inside the annual report)", "warning")
                tick()

            if self.opts.nom and not self.should_stop():
                self._status(f"{code} {end_y}: searching notices of meeting...")
                nom, loose = [], []
                for sy in (end_y, end_y - 1):
                    hits = [self._cand(a, sy) for a in self._ann(code, sy)
                            if re.search(NOM_PATTERN, a.get("headline", ""), re.IGNORECASE)]
                    hits.sort(key=lambda c: nom_sort_key(c["headline"], c["size"]))
                    nom += hits
                    lo = [self._cand(a, sy) for a in self._ann(code, sy)
                          if not re.search(NOM_PATTERN, a.get("headline", ""), re.IGNORECASE)
                          and re.search(NOM_LOOSE_PATTERN, a.get("headline", ""), re.IGNORECASE)
                          and not re.search(NOM_LOOSE_EXCLUDE, a.get("headline", ""), re.IGNORECASE)]
                    lo.sort(key=lambda c: nom_sort_key(c["headline"], c["size"]))
                    loose += lo
                nom += loose
                doc = self._acquire(rep, ctx, self._spec_nom(code, end_y), nom)
                if doc["status"] == "missing":
                    self._log(f"{code} NOM {end_y}: no notice of meeting found", "warning")
                    # 1.2.7: a company admitted to ASX in this year (GLC, EF2, FDC in 2026) has admission documents in its list and no earlier meeting on ASX
                    for sy in (end_y,):
                        adm = next((a_.get("headline", "") for a_ in self._ann(code, sy) if ADMISSION_RE.search(a_.get("headline", ""))), None)
                        if adm:
                            rep["newly_admitted"] = f"{adm} ({sy})"
                            break
                tick()

            if self.opts.ar and self.opts.lookback and not self.should_stop():
                try:
                    self._ar_lookback(rep, ctx, code, end_y)
                    if self.opts.cgs:
                        self._cgs_lookback(rep, ctx, code, end_y)
                except Exception as e:      # never let the look-back stop the run
                    self._log(f"{code} AR {end_y}: look-back failed: {e}", "warning")

            if self.opts.vi and not self.should_stop():
                self._status(f"{code}: ASA VI / AGM reports...")
                try:
                    vi = self._download_vi_reports(code, end_y)
                except Exception as e:
                    vi = None
                    self._log(f"{code}: ASA VI/AGM download failed: {e}", "warning")
                files = sorted(p.name for p in (self.download_dir / "vi_reports").glob(f"{code}_*.pdf")) if vi else []
                self._doc(rep, "VI", end_y, "saved" if vi else "missing",
                          file=(f"vi_reports{os.sep} ({len(files)} file(s): " + ", ".join(f.replace(code + "_", "").replace(".pdf", "") for f in files) + ")") if vi else "",
                          note="ASA material for the 5 years before the meeting year; not identity-checked")
                tick()
            self._finish_report(rep)
        self.download_dir = self.base_dir
        try:
            self.work_dir.rmdir()
        except OSError:
            pass
        self._progress_cb(100.0)
        return self.reports

    # ---- ASA VI download (unchanged from the original program)
    def _download_vi_reports(self, ticker: str, target_year: int) -> str | None:
        """Download VI/AGM/EGM reports from ASA website."""
        if self.offline:
            # check-only mode: no web access; report on any VI files already in the folder
            vdir = self.download_dir / "vi_reports"
            return str(vdir) if vdir.exists() and any(vdir.glob(f"{ticker}_*.pdf")) else None
        ASA_BASE_URL = "https://www.australianshareholders.com.au"
        HEADERS = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

        years_back = 5
        target_years = set(range(target_year - years_back, target_year))
        vi_dir = self.download_dir / "vi_reports"
        vi_dir.mkdir(parents=True, exist_ok=True)

        company_url = f"{ASA_BASE_URL}/company/{ticker.lower()}/"
        self._log(f"ASA: Scraping {company_url}")

        try:
            response = self.client.session.get(company_url, headers=HEADERS, timeout=15)
        except Exception as e:
            self._log(f"ASA: Error connecting for {ticker}: {e}", "warning")
            return None

        if response.status_code != 200:
            self._log(f"ASA: Page returned HTTP {response.status_code} for {ticker}", "warning")
            return None

        soup = BeautifulSoup(response.text, "html.parser")
        sections = [
            ("voting-intentions", "VI"),
            ("meeting-reports", None),
        ]

        count = 0
        for class_name, fixed_type in sections:
            section = soup.find("div", class_=class_name)
            if not section:
                continue

            for link in section.find_all("a", href=True):
                href = link["href"]
                link_text = link.get_text(strip=True)

                year_match = re.search(r"(\d{4})", link_text)
                if not year_match:
                    continue

                year = int(year_match.group(1))
                if year not in target_years:
                    continue

                if fixed_type:
                    report_type = fixed_type
                else:
                    report_type = "EGM" if re.search(r"\bEGM\b", link_text, re.IGNORECASE) else "AGM"

                pdf_url = href if href.startswith("http") else ASA_BASE_URL + href
                self._log(f"ASA: Downloading {link_text}")

                try:
                    pdf_response = self.client.session.get(pdf_url, headers=HEADERS, timeout=60)
                    if pdf_response.status_code != 200:
                        continue
                    if not pdf_response.content.startswith(b"%PDF"):
                        continue

                    suffix = "VIR" if report_type == "VI" else report_type
                    filename = f"{ticker}_{year}_{suffix}.pdf"
                    file_path = vi_dir / filename
                    with open(file_path, "wb") as f:
                        f.write(pdf_response.content)

                    size_kb = round(len(pdf_response.content) / 1024, 1)
                    self._log(f"ASA: Saved {filename} ({size_kb} KB)")
                    count += 1
                except Exception as e:
                    self._log(f"ASA: Error downloading {link_text}: {e}", "error")

        if count > 0:
            return str(vi_dir)
        self._log(f"ASA: No VI reports found for years {sorted(target_years)}")
        return None

    # ---- report
    def _finish_report(self, rep):
        rep["concerns"] = assess(rep)
        text = render_report(rep, self)
        self._write_json(rep)
        out = self.download_dir / f"{rep['code']}_source_report.txt"
        try:
            self.download_dir.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
            rep["report_file"] = str(out)
            self._log(f"{rep['code']}: report written to {out}", "success")
        except Exception as e:
            self._log(f"{rep['code']}: could not write report: {e}", "error")
        rep["text"] = text


    def _write_json(self, rep):
        out = self.download_dir / f"{rep['code']}_source_report.json"
        try:
            self.download_dir.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(build_json(rep, self), indent=2, ensure_ascii=False, default=str), encoding="utf-8")
            rep["json_file"] = str(out)
        except Exception as e:
            self._log(f"{rep['code']}: could not write the JSON report: {e}", "warning")


# ---------------------------------------------------------------------------
# Machine-readable report (for a later program or LLM step)
# ---------------------------------------------------------------------------
JSON_SCHEMA_VERSION = 1


def build_json(rep, eng) -> dict:
    """Everything a follow-up step needs: what was found, how sure the checker is, and what to chase."""
    ctx, row = rep.get("ctx") or {}, rep.get("registry_row") or {}
    docs, follow = [], []
    for d in rep["docs"]:
        key = f"{d['kind']} {d['year']}"
        tr = rep["trials"].get(key) or []
        docs.append({
            "kind": d["kind"], "year": d["year"], "status": d["status"],
            "file": "" if d["status"] == "review" else (d.get("file") or ""),
            "review_file": d.get("file") if d["status"] == "review" else "",
            "verdict": d.get("verdict"), "fallback": bool(d.get("fallback")), "headline": d.get("headline") or "",
            "url": d.get("url") or "", "pages": d.get("pages"), "size_bytes": d.get("size"),
            "reasons": d.get("reasons") or [], "warnings": d.get("warnings") or [], "note": d.get("note") or "",
            "for_annual_report": d.get("for_ar") or "", "extras": d.get("extras") or {}, "not_applicable": d.get("na") or "",
            "candidates_tried": [{k: t.get(k) for k in ("headline", "url", "size", "case", "outcome", "verdict", "year", "pages")} for t in tr],
        })
        issue = None
        if d.get("na"):
            pass
        elif d["status"] in ("missing", "failed", "review"):
            issue = "remuneration_report_missing" if d["kind"] == "REM" else "missing"
        elif d.get("verdict") == "wrong":
            issue = "wrong"
        elif d.get("verdict") == "suspect":
            issue = "suspect"
        elif d.get("fallback"):
            issue = "fallback"
        if issue and d["kind"] != "VI":
            follow.append({"kind": d["kind"], "year": d["year"], "issue": issue, "file": d.get("file") or "",
                           "checker_reasons": d.get("reasons") or [], "note": d.get("note") or "",
                           "candidates_tried": len(tr)})
        ex = d.get("extras") or {}
        if (d["kind"] == "AR" and d["status"] in ("saved", "existing") and "remuneration_report_located_by" in ex
                and not ex.get("remuneration_report_located_by") and d.get("verdict") != "wrong"
                and not any(x["kind"] == "REM" and x["year"] == d["year"] for x in rep["docs"])):
            follow.append({"kind": "AR", "year": d["year"], "issue": "remuneration_report_not_located", "file": d.get("file") or "",
                           "checker_reasons": [], "note": "not on the contents page, no heading found by scan, separate search not run", "candidates_tried": 0})
    found = [d for d in rep["docs"] if d["status"] in ("saved", "existing")]
    cnt = {v: sum(1 for d in found if d.get("verdict") == v) for v in ("confirmed", "suspect", "wrong")}
    sev = {s: sum(1 for x in rep["concerns"] if x[0] == s) for s in ("HIGH", "MED", "LOW")}
    return {
        "schema_version": JSON_SCHEMA_VERSION, "tool": APP_NAME, "tool_version": APP_VERSION,
        "generated": datetime.now().isoformat(timespec="seconds"),
        "company": {"code": rep["code"], "name": rep.get("name") or "", "abn": ctx.get("abn"), "other_abns": list(ctx.get("alts") or []),
                    "in_registry": bool(row), "country_of_incorporation": (row or {}).get("country_of_incorporation") or "",
                    "foreign_incorporated": ((row or {}).get("foreign_incorporated") or "").upper() == "Y",
                    "doc_profile": (row or {}).get("doc_profile_suggested") or ""},
        "run": {"first_year": rep["start"], "meeting_year": rep["end"], "types": rep["types"], "folder": str(eng.download_dir),
                "check_only": bool(rep.get("offline")), "checking": bool(eng.opts.check and CS), "valid_code": rep["valid_code"]},
        "summary": {"found": len(found), "missing": sum(1 for d in rep["docs"] if d["status"] in ("missing", "failed", "review") and not d.get("na")),
                    **cnt, "concerns": {k.lower(): v for k, v in sev.items()}},
        "documents": docs,
        "needs_follow_up": follow,
        "concerns": [{"severity": a, "text": b} for a, b in rep["concerns"]],
        "files_already_in_folder_at_start": list(rep.get("preexisting") or []),
    }


# ---------------------------------------------------------------------------
# Concerns and the plain-text report
# ---------------------------------------------------------------------------
def assess(rep):
    """List of (severity, text), most important first. HIGH = act before using; MED = look at it; LOW = for information."""
    C = []
    code, end, start = rep["code"], rep["end"], rep["start"]
    if not rep["valid_code"]:
        return [("HIGH", f"ASX returned no announcements for {code} in {end}: the code may be wrong, or ASX could not be reached (check your internet connection and try again). Nothing was downloaded.")]
    ctx, row = rep.get("ctx") or {}, rep.get("registry_row") or {}
    if CS is None:
        C.append(("HIGH", f"The identity checker could not be loaded ({CS_ERROR}); files were downloaded but NOT checked."))
    if rep.get("us_filer"):
        C.append(("LOW", f"{code} is a US filer: the annual report is the Form 10-K, the notice of meeting is the Proxy Statement, and the "
                         "governance and remuneration material is inside the proxy, so CGS and REM were not searched for."))
    if not row:
        C.append(("MED", f"{code} is not in the ASA company registry, so there is no ABN or registered name on record. "
                         "The check relies on the name printed in the document only (weaker identity evidence)."))
    else:
        if (row.get("foreign_incorporated", "").upper() == "Y") or (row.get("country_of_incorporation", "").upper() not in ("", "AUSTRALIA", "AU")):
            C.append(("MED", f"Registry marks {code} as foreign-incorporated ({row.get('country_of_incorporation') or 'country not set'}, "
                             f"profile {row.get('doc_profile_suggested') or 'n/a'}). Its documents and governance reporting may not follow the Australian pattern."))
        elif row.get("doc_profile_suggested") and row.get("doc_profile_suggested") != "AU_company":
            C.append(("MED", f"Registry document profile for {code} is '{row['doc_profile_suggested']}', not a standard Australian company."))
        if not ctx.get("abn"):
            C.append(("MED", f"No ABN on record for {code}; the ABN part of the identity check cannot run."))
        if ctx.get("alts"):
            C.append(("LOW", f"{code} is a group with several ABNs (stapled or renamed entities): {', '.join(fmt_abn(a) for a in [ctx.get('abn')] + list(ctx['alts']) if a)}."))
    for w in ctx.get("warnings") or []:
        C.append(("LOW", f"Registry: {w}"))
    pre = rep.get("preexisting") or []
    if pre and not rep.get("offline"):
        C.append(("MED", f"The folder already held {len(pre)} file(s) for {code} when this run started ({', '.join(pre[:6])}{' ...' if len(pre) > 6 else ''}). "
                         "Documents shown as EXISTS were checked, not searched for again; a bad old file is therefore re-reported rather than replaced. "
                         "Delete the old files (or untick 'Keep files already in the folder') for a fresh search."))

    for d in rep["docs"]:
        k, y = d["kind"], d["year"]
        label = f"{k} {y}"
        if d["status"] == "missing" and k in ("NOM", "REM"):
            # 1.2.7: a registered managed investment scheme (ARSN, Responsible Entity) normally holds no AGM; its unitholders meet only when requested or required
            if k == "NOM" and rep.get("newly_admitted"):
                d["na"] = (f"newly admitted to ASX in {y} (announcement: {rep['newly_admitted']}); no notice of meeting has been lodged on ASX "
                           "(any earlier meeting was held before admission, or the first one has not been called)")
                C.append(("LOW", f"No notice of meeting for {code}: the company was admitted to ASX in {y} ({rep['newly_admitted']}). "
                                 "A meeting held before admission is not on ASX, and a first meeting after admission may not have been called yet; run again once a notice is lodged."))
                continue
            _arx = next((x for x in rep["docs"] if x["kind"] == "AR" and x["status"] in ("saved", "existing")
                         and (x.get("extras") or {}).get("managed_scheme")), None)
            if _arx is not None:
                what = "notice of meeting" if k == "NOM" else "remuneration report"
                d["na"] = ("registered managed investment scheme (ARSN and Responsible Entity printed in " + (_arx.get("file") or "the annual report")
                           + ("): no AGM is held, so there is no notice of meeting" if k == "NOM"
                              else "): a trust has no remuneration report of its own (the Corporations Act requires one of a company)"))
                C.append(("LOW", f"No {what} for {code}: this looks like a registered managed investment scheme (a trust). "
                                 + ("It normally holds no AGM, so no ASA voting-intentions pack applies unless the trust has called a unitholder meeting."
                                    if k == "NOM" else "A trust is not required to publish one.")))
                continue
        if d["status"] == "missing":
            _ar = next((x for x in rep["docs"] if x["kind"] == "AR" and x["year"] == y), None) or {}
            _ev = (_ar.get("extras") or {}).get("rem_separate_evidence")
            rem_ev = (" The annual report says it is published separately: \"" + _ev[:120] + "\".") if _ev else ""
            sev = "HIGH" if ((k in ("AR", "REM") and y == end) or k == "NOM") else "MED"
            _n = (rep.get("ann_counts") or {}).get(y)
            _none = not (rep["trials"].get(f"{k} {y}") or [])
            extra = {"AR": ((f"ASX listed {_n} announcement(s) for {y} and none had an annual-report type headline "
                             "(the report may use different wording, or be filed under another year)." if (_n is not None and _none)
                             else "No announcement with an annual-report type headline produced a valid PDF.")
                            + (" It may not be published yet." if y == end else "")),
                     "CGS": "No governance-statement announcement was found; the statement may be inside the annual report (check the AR contents page).",
                     "NOM": "No notice-of-meeting announcement was found for this meeting year (it may not be lodged yet).",
                     "VI": "Nothing found on the ASA company page for the 5 years before the meeting year (not all companies have ASA reports).",
                     "REM": "The remuneration report was not found inside the annual report (contents page or heading scan) and no separate remuneration-report announcement produced a usable PDF." + rem_ev}.get(k, "")
            if k == "VI":
                sev = "LOW"
            if rep.get("offline"):
                sev, extra = "MED", "There is no such file in the folder (check-only mode did not search ASX)."
            C.append((sev, f"MISSING {label}. {extra}"))
            tr = rep["trials"].get(f"{k} {y}") or []
            if tr and not rep.get("offline"):
                C.append(("LOW", f"{label}: {len(tr)} candidate(s) were tried and none was usable (see the candidate list below)."))
            continue
        if d["status"] == "failed":
            C.append(("HIGH", f"{label}: {d['note']}"))
            continue
        if d["status"] == "review":
            sev = "HIGH" if ((k in ("AR", "REM") and y == end) or k == "NOM") else "MED"
            C.append((sev, f"MISSING {label}. No candidate was the right document; the closest was WRONG ("
                           + "; ".join(d["reasons"][:2]) + f") and is kept in {d['file']} only for inspection."))
            tr = rep["trials"].get(f"{k} {y}") or []
            if tr:
                C.append(("LOW", f"{label}: {len(tr)} candidate(s) were tried and none was usable (see the candidate list below)."))
            continue
        v = d.get("verdict")
        who = d["file"] or label
        if v == "wrong":
            C.append(("HIGH", f"{who} is WRONG: " + "; ".join(d["reasons"][:3])))
        elif v == "suspect":
            C.append(("MED", f"{who} is SUSPECT (not confirmed as the right document): " + "; ".join(d["reasons"][:3])))
        if d.get("fallback") and d["kind"] == "AR":
            C.append(("MED", f"{who}: this is a fallback document (matched '{d['case']}', headline \"{d['headline'][:80]}\"), not an annual-report headline. Rename it only if you accept it."))
        elif d.get("fallback"):
            C.append(("MED", f"{who}: {d['note']}"))
        elif d.get("note") and d["status"] != "existing":
            C.append(("MED", f"{who}: {d['note']}"))
        if d["status"] == "existing" and v in (None,):
            C.append(("LOW", f"{who} was already in the folder and was not re-checked (checking is off)."))
        ex = d.get("extras") or {}
        if k == "AR" and v:
            if ex.get("cover_letter_detected"):
                C.append(("LOW", f"{who}: starts with an ASX cover letter; the report itself follows it (normal for results-day releases)."))
            if ex.get("contents_page_pdf") is None:
                C.append(("MED", f"{who}: no contents page was found, so printed page numbers for the remuneration report and governance statement could not be read from it (unusual layout)."))
            elif ex.get("corporate_governance_page_printed") is None and ex.get("cg_statement_separate") is not True:
                C.append(("LOW", f"{who}: no corporate governance entry on the contents page; the statement may be separate or online-only."))
            by = ex.get("remuneration_report_located_by")
            rem_docs = [x for x in rep["docs"] if x["kind"] == "REM" and x["year"] == y]
            if by == "scan":
                C.append(("LOW", f"{who}: the remuneration report is not listed on the contents page; its heading was found by scanning, at PDF page {ex.get('remuneration_report_pdf_page_found')}."))
            elif by is None and "remuneration_report_located_by" in ex and v != "wrong" and not rep.get("us_filer"):
                part = "" if ex.get("remuneration_scan_complete") is not False else " (the scan stopped at its time limit, so it was only partial)"
                if rem_docs:
                    rd = rem_docs[0]
                    if rd["status"] in ("saved", "existing"):
                        C.append(("LOW", f"{who}: no remuneration report inside this annual report{part}; a separate remuneration report was found: {rd['file']} ({(rd.get('verdict') or 'not checked').upper()})."))
                    # a missing separate report is reported as MISSING REM below
                else:
                    C.append(("LOW" if ex.get("managed_scheme") else ("HIGH" if y == end else "MED"), f"{who}: the remuneration report was not found in this annual report (not on the contents page, and no matching heading by scan{part}). "
                                                              "The search for a separate remuneration report was not run (that document type is switched off, or checking is off)."))
            if ex.get("cg_statement_separate") is True:
                C.append(("LOW", f"{who}: the governance statement is a separate document from the annual report."))
        if k == "NOM" and v:
            miss = [n for n, key in (("weekday", "meeting_weekday_printed"), ("time", "meeting_time"), ("venue", "meeting_venue")) if not ex.get(key)]
            if not ex.get("meeting_date"):
                C.append(("MED", f"{who}: no meeting date could be read from the notice."))
            elif miss:
                C.append(("LOW", f"{who}: meeting date {ex['meeting_date']} read, but no {', '.join(miss)} found (may be formatted unusually)."))
        for wmsg in d.get("warnings") or []:
            C.append(("LOW", f"{who}: {wmsg}"))

    seen, out = set(), []
    for sev, t in sorted(C, key=lambda x: {"HIGH": 0, "MED": 1, "LOW": 2}[x[0]]):
        if t not in seen:
            seen.add(t)
            out.append((sev, t))
    return out


def render_report(rep, eng) -> str:
    L = []
    code = rep["code"]
    L.append(f"{APP_NAME} report: {code}" + (f"  {rep['name']}" if rep.get("name") else ""))
    L.append("=" * 78)
    ctx = rep.get("ctx") or {}
    L.append(f"Run:        {rep['started']}   years {rep['start']}-{rep['end']}   types: {', '.join(rep['types']) or '-'}")
    L.append(f"Folder:     {eng.download_dir}" + ("   MODE: check files already in the folder (no ASX search; 'missing' means not in the folder)" if getattr(eng, "offline", False) else ""))
    L.append(f"Identity:   registered name: {rep.get('name') or 'not in registry'}   ABN: {fmt_abn(ctx.get('abn')) if ctx.get('abn') else 'none on record'}"
             + (f"   other ABNs: {', '.join(fmt_abn(a) for a in ctx['alts'])}" if ctx.get("alts") else ""))
    L.append(f"Checking:   {'ON (check_sources, local: entity, ABN, period, document type)' if (eng.opts.check and CS) else 'OFF or unavailable'}"
             + (f"   registry: {os.path.basename(ctx['registry_file'])}" if ctx.get("registry_file") else ""))
    docs = [d for d in rep["docs"]]
    found = [d for d in docs if d["status"] in ("saved", "existing")]
    missing = [d for d in docs if d["status"] in ("missing", "failed", "review")]
    cnt = {"confirmed": 0, "suspect": 0, "wrong": 0}
    for d in found:
        if d.get("verdict") in cnt:
            cnt[d["verdict"]] += 1
    sev_cnt = {s: sum(1 for x in rep["concerns"] if x[0] == s) for s in ("HIGH", "MED", "LOW")}
    L.append("")
    if not rep["valid_code"]:
        L.append("SUMMARY: invalid ASX code; nothing downloaded.")
    else:
        L.append(f"SUMMARY: {len(found)} document(s) found, {len(missing)} missing. "
                 f"Checked: {cnt['confirmed']} confirmed, {cnt['suspect']} suspect, {cnt['wrong']} wrong. "
                 f"Concerns: {sev_cnt['HIGH']} high, {sev_cnt['MED']} medium, {sev_cnt['LOW']} low.")
    L.append("")
    L.append("DOCUMENTS")
    L.append("-" * 78)
    if not docs:
        L.append("  (none requested or searched)")
    for d in docs:
        tag = {"saved": "FOUND", "existing": "IN FOLDER", "missing": "MISSING", "failed": "FAILED", "review": "NOT FOUND"}[d["status"]]
        v = (d.get("verdict") or "not checked").upper()
        if d["status"] in ("missing", "failed"):
            L.append(f"  {d['kind']:<4} {d['year']}  {tag}")
        elif d["status"] == "review":
            L.append(f"  {d['kind']:<4} {d['year']}  {tag}  closest candidate was WRONG, kept for inspection only: {d['file']}"
                     + (f"  ({d['pages']} pp)" if d.get("pages") else ""))
            if d.get("headline"):
                L.append(f"            headline: {d['headline'][:100]}")
        else:
            pg = f"{d['pages']} pp, " if d.get("pages") else ""
            sz = f"{d['size'] / 1e6:.1f} MB" if d.get("size") else ""
            L.append(f"  {d['kind']:<4} {d['year']}  {tag:<7} {d['file']}  ({pg}{sz})  {v}" + ("  [FALLBACK]" if d.get("fallback") else ""))
            if d.get("headline"):
                L.append(f"            headline: {d['headline'][:100]}")
            ex = d.get("extras") or {}
            if d["kind"] == "NOM" and ex.get("meeting_date"):
                L.append(f"            meeting: {ex['meeting_date']} {ex.get('meeting_weekday_printed') or ''} {ex.get('meeting_time') or ''} {ex.get('meeting_venue') or ''}".rstrip())
            if d["kind"] == "AR" and ex:
                by = ex.get("remuneration_report_located_by")
                if by == "contents":
                    rem_txt = f"remuneration report printed p{ex.get('remuneration_report_page_printed') or '?'} (from the contents page)"
                elif by == "scan":
                    rem_txt = f"remuneration report found by heading scan at PDF p{ex.get('remuneration_report_pdf_page_found')} (not on the contents page)"
                elif "remuneration_report_located_by" in ex and d.get("verdict") != "wrong":
                    rem_txt = "remuneration report NOT located in this file"
                else:
                    rem_txt = ""
                cg_txt = f"governance printed p{ex.get('corporate_governance_page_printed') or '?'}" if ex.get("contents_page_pdf") is not None else ""
                line = "; ".join(x for x in (rem_txt, cg_txt) if x)
                if line:
                    L.append("            " + line)
            if d["kind"] == "REM" and d.get("for_ar"):
                L.append(f"            separate remuneration report for {d['for_ar']}")
    L.append("")
    L.append("CONCERNS (worst first)")
    L.append("-" * 78)
    if not rep["concerns"]:
        L.append("  None. Every requested document was found and confirmed.")
    for sev, t in rep["concerns"]:
        L.append(f"  [{sev}] {t}")
    if rep["trials"]:
        L.append("")
        L.append("HOW EACH DOCUMENT WAS CHOSEN (candidates tried, in order)")
        L.append("-" * 78)
        for k, tr in rep["trials"].items():
            L.append(f"  {k}: {len(tr)} candidate(s) tried")
            for i, t in enumerate(tr, 1):
                case = f" [{t['case']}]" if t.get("case") else ""
                L.append(f"    {i}. \"{t['headline'][:80]}\"{case} {t['size'] / 1e6:.1f} MB -> {t['outcome']}")
    L.append("")
    L.append("Notes: CONFIRMED means the file's own text matched the company (name or ABN), the period and the document type. "
             "It does not prove every page is present. SUSPECT files are saved and flagged so you can open them; "
             "a WRONG closest candidate is kept only in the _review folder, never under the standard file name. "
             "IN FOLDER means the file was already there, so ASX was not searched for it.")
    L.append(f"{APP_NAME} {APP_VERSION}. For personal use; ASX terms apply to automated retrieval.")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
class SourceFinderApp:
    def __init__(self, root):
        self.root = root
        root.title(f"{APP_NAME} v{APP_VERSION}  -  Find and download source documents for the ASA monitor pack")
        root.geometry("980x880")
        root.minsize(860, 720)
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.download_dir = DEFAULT_DOWNLOAD_DIR
        self.task_queue = queue.Queue()
        self.running = False
        self.reports = []
        self._main_thread = threading.current_thread()
        self._build_ui()
        self._load_settings()
        if CS is None:
            self._log(f"Identity checker not available ({CS_ERROR}); downloads will not be checked.", "error")

    def _build_ui(self):
        f = ttk.Frame(self.root, padding=10)
        f.pack(fill=tk.BOTH, expand=True)
        inp = ttk.LabelFrame(f, text="1. What do you want?", padding=10)
        inp.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(inp, text="ASX code:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.code_var = tk.StringVar()
        ttk.Entry(inp, textvariable=self.code_var, width=30).grid(row=0, column=1, sticky=tk.W, padx=5)
        ttk.Label(inp, text="e.g. ORG   (several codes: ORG, TCL, GYG)").grid(row=0, column=2, sticky=tk.W)
        ttk.Label(inp, text="Meeting year:").grid(row=1, column=0, sticky=tk.W, pady=2)
        yr = ttk.Frame(inp)
        yr.grid(row=1, column=1, sticky=tk.W, padx=5)
        cy = datetime.now().year
        self.end_year = tk.IntVar(value=cy)
        self.back_years = tk.IntVar(value=4)
        ttk.Spinbox(yr, from_=2005, to=cy + 1, textvariable=self.end_year, width=7).pack(side=tk.LEFT)
        ttk.Label(yr, text="  plus earlier annual reports:").pack(side=tk.LEFT)
        ttk.Spinbox(yr, from_=0, to=10, textvariable=self.back_years, width=4).pack(side=tk.LEFT, padx=3)
        ttk.Label(inp, text="(annual reports: meeting year + this many earlier; governance statement and notice: latest only)").grid(row=1, column=2, sticky=tk.W)
        ttk.Label(inp, text="Save to folder:").grid(row=2, column=0, sticky=tk.W, pady=2)
        dr = ttk.Frame(inp)
        dr.grid(row=2, column=1, columnspan=2, sticky=tk.EW, padx=5)
        self.dir_var = tk.StringVar(value=str(self.download_dir))
        ttk.Entry(dr, textvariable=self.dir_var, width=60).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(dr, text="Browse...", command=self._browse_dir).pack(side=tk.LEFT, padx=5)
        inp.columnconfigure(2, weight=1)

        opt = ttk.LabelFrame(f, text="2. Documents to retrieve", padding=10)
        opt.pack(fill=tk.X, pady=(0, 8))
        self.v_ar = tk.BooleanVar(value=True)
        self.v_cgs = tk.BooleanVar(value=True)
        self.v_nom = tk.BooleanVar(value=True)
        self.v_vi = tk.BooleanVar(value=True)
        self.v_rem = tk.BooleanVar(value=True)
        self.v_check = tk.BooleanVar(value=True)
        self.v_cf = tk.BooleanVar(value=True)
        self.v_verify = tk.BooleanVar(value=True)
        self.v_skip = tk.BooleanVar(value=True)
        r = ttk.Frame(opt)
        r.pack(fill=tk.X)
        ttk.Checkbutton(r, text="Annual reports", variable=self.v_ar).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(r, text="Separate remuneration report (only if not in the annual report)", variable=self.v_rem).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(r, text="Corporate governance statement", variable=self.v_cgs).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(r, text="Notice of meeting", variable=self.v_nom).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(r, text="ASA VI / AGM reports (up to 5 earlier years; not checked)", variable=self.v_vi).pack(side=tk.LEFT)
        r2 = ttk.Frame(opt)
        r2.pack(fill=tk.X, pady=(6, 0))
        ttk.Checkbutton(r2, text="Check each file (company name / ABN, period, document type)", variable=self.v_check).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(r2, text="One folder per company (<folder>\\<CODE>)", variable=self.v_cf).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(r2, text="Reject tiny files", variable=self.v_verify).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(r2, text="Keep files already in the folder", variable=self.v_skip).pack(side=tk.LEFT)

        note = ttk.LabelFrame(f, text="Important note: how files are labelled", padding=10)
        note.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(note, justify=tk.LEFT, wraplength=920, text=(
            "Every downloaded file is named <code>_<year>_<type>.pdf, for example ORG_2026_AR.pdf (AR = annual report, CGS = corporate governance "
            "statement, NOM = notice of meeting, REM = separate remuneration report). ASA material is saved in the vi_reports folder.\n"
            "Year labelling rule: the <year> is always the year of the company's AGM, even when the document itself describes the previous "
            "period. A report for the year ended 31 December 2025, published in early 2026 for a 2026 AGM, is labelled 2026. A report for the year "
            "ended 30 September 2025, lodged in late 2025 for an AGM in February 2026, is also labelled 2026. Earlier years follow the same rule "
            "(2025 = the report that went with the 2025 AGM).")).pack(anchor=tk.W)

        b = ttk.Frame(f)
        b.pack(fill=tk.X, pady=(0, 8))
        self.start_btn = ttk.Button(b, text="3. Start", command=self._start)
        self.start_btn.pack(side=tk.LEFT, padx=4)
        self.stop_btn = ttk.Button(b, text="Stop", command=self._stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=4)
        ttk.Button(b, text="Open folder", command=self._open_folder).pack(side=tk.LEFT, padx=4)
        ttk.Button(b, text="Open report", command=self._open_report).pack(side=tk.LEFT, padx=4)
        ttk.Button(b, text="Clear log", command=lambda: self.log_text.delete(1.0, tk.END)).pack(side=tk.LEFT, padx=4)

        pf = ttk.Frame(f)
        pf.pack(fill=tk.X, pady=(0, 6))
        self.progress_var = tk.DoubleVar()
        ttk.Progressbar(pf, variable=self.progress_var, maximum=100).pack(fill=tk.X)
        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(pf, textvariable=self.status_var).pack(anchor=tk.W)

        lf = ttk.LabelFrame(f, text="Log and report", padding=4)
        lf.pack(fill=tk.BOTH, expand=True)
        self.log_text = tk.Text(lf, height=18, wrap=tk.WORD, font=("Consolas", 9))
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(lf, orient=tk.VERTICAL, command=self.log_text.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.config(yscrollcommand=sb.set)
        self.summary_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.summary_var, font=("Segoe UI", 9, "bold")).pack(anchor=tk.W, pady=4)

    # ---- settings / helpers
    def _browse_dir(self):
        p = filedialog.askdirectory(initialdir=self.dir_var.get())
        if p:
            self.dir_var.set(p)

    def _load_settings(self):
        f = APP_DATA_DIR / "source_finder_settings.json"
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            self.dir_var.set(d.get("download_dir", self.dir_var.get()))
        except Exception:
            pass

    def _save_settings(self):
        try:
            (APP_DATA_DIR / "source_finder_settings.json").write_text(json.dumps({"download_dir": self.dir_var.get()}), encoding="utf-8")
        except Exception:
            pass

    def _log(self, msg, level="info"):
        """Safe from any thread: worker threads queue the message for the window thread."""
        if threading.current_thread() is not self._main_thread:
            self.task_queue.put(("log", (msg, level)))
            return
        ts = datetime.now().strftime("%H:%M:%S")
        pre = {"info": "-", "warning": "!", "error": "X", "success": "+"}.get(level, "-")
        self.log_text.insert(tk.END, f"[{ts}] {pre} {msg}\n")
        self.log_text.see(tk.END)

    def _open_path(self, p):
        try:
            if sys.platform == "win32":
                os.startfile(p)
            elif sys.platform == "darwin":
                subprocess.run(["open", str(p)])
            else:
                subprocess.run(["xdg-open", str(p)])
        except Exception as e:
            messagebox.showwarning("Open", f"Could not open {p}: {e}")

    def _open_folder(self):
        Path(self.dir_var.get()).mkdir(parents=True, exist_ok=True)
        self._open_path(self.dir_var.get())

    def _open_report(self):
        files = [r["report_file"] for r in self.reports if r.get("report_file")]
        if files:
            self._open_path(files[-1])
        else:
            messagebox.showinfo("Report", "No report yet. Run a search first.")

    # ---- run
    def _start(self):
        codes = [c.strip().upper() for c in re.split(r"[,\s;]+", self.code_var.get()) if c.strip()]
        bad = [c for c in codes if not re.fullmatch(r"[A-Z0-9]{2,6}", c)]
        if not codes or bad:
            messagebox.showwarning("ASX code", "Enter one or more ASX codes (2 to 6 letters or digits), e.g. ORG." + (f"\nNot valid: {', '.join(bad)}" if bad else ""))
            return
        try:
            end_y, back = int(self.end_year.get()), int(self.back_years.get())
        except Exception:
            messagebox.showwarning("Year", "Enter a valid meeting year.")
            return
        opts = Options(self.v_ar.get(), self.v_cgs.get(), self.v_nom.get(), self.v_vi.get(), self.v_check.get(),
                       self.v_verify.get(), self.v_skip.get(), self.v_rem.get(), self.v_cf.get())
        if not opts.types():
            messagebox.showwarning("Documents", "Tick at least one document type.")
            return
        try:
            d = Path(self.dir_var.get())
            d.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            messagebox.showerror("Folder", f"Cannot use that folder: {e}")
            return
        self._save_settings()
        self.running = True
        self.reports = []
        self.start_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)
        self.progress_var.set(0)
        self.summary_var.set("")
        self.eng = SourceFinder(d, opts, log=self._log, status=lambda m: self.task_queue.put(("status", m)),
                                progress=lambda p: self.task_queue.put(("progress", p)),
                                should_stop=lambda: not self.running)
        threading.Thread(target=self._worker, args=(codes, max(2000, end_y - back), end_y), daemon=True).start()
        self.root.after(100, self._poll)

    def _worker(self, codes, start_y, end_y):
        try:
            reps = self.eng.run(codes, start_y, end_y)
            self.task_queue.put(("done", reps))
        except Exception as e:
            self.task_queue.put(("log", (f"Unexpected error: {e}", "error")))
            self.task_queue.put(("done", getattr(self.eng, "reports", [])))

    def _stop(self):
        self.running = False
        self._log("Stopping after the current download...", "warning")

    def _poll(self):
        try:
            while True:
                kind, data = self.task_queue.get_nowait()
                if kind == "log":
                    self._log(*data)
                elif kind == "status":
                    self.status_var.set(data)
                elif kind == "progress":
                    self.progress_var.set(data)
                elif kind == "done":
                    self._finished(data)
                    return
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _finished(self, reps):
        self.running = False
        self.reports = reps
        self.start_btn.config(state=tk.NORMAL)
        self.stop_btn.config(state=tk.DISABLED)
        self.progress_var.set(100)
        self.status_var.set("Complete")
        for rep in reps:
            self.log_text.insert(tk.END, "\n" + rep.get("text", "") + "\n")
        self.log_text.see(tk.END)
        high = sum(1 for r in reps for s, _ in r["concerns"] if s == "HIGH")
        med = sum(1 for r in reps for s, _ in r["concerns"] if s == "MED")
        self.summary_var.set(f"Done: {len(reps)} company report(s). High concerns: {high}, medium: {med}. Reports are saved in the folder as <CODE>_source_report.txt")


# ---------------------------------------------------------------------------
# Command line (no window): python asx_source_finder.py --cli --code ORG --year 2026
# ---------------------------------------------------------------------------
def cli(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="asx_source_finder", description="Find, download and check FY pack documents for ASX codes (no window).")
    ap.add_argument("--cli", action="store_true")
    ap.add_argument("--code", required=True, help="ASX code(s), comma separated")
    ap.add_argument("--year", type=int, required=True, help="meeting year")
    ap.add_argument("--back", type=int, default=4, help="how many earlier annual reports in addition to the meeting year (default 4, so 5 in all)")
    ap.add_argument("--types", default="AR,CGS,NOM,VI,REM", help="comma list from AR,CGS,NOM,VI,REM (default all; REM = separate remuneration report, searched only when an annual report does not contain one)")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--no-check", action="store_true")
    ap.add_argument("--flat", action="store_true", help="put every company's files directly in --dir (default: --dir\\<CODE>)")
    ap.add_argument("--redownload", action="store_true", help="download even if the file exists")
    ap.add_argument("--check-only", action="store_true",
                    help="no ASX search or download: check the <CODE>_<year>_<KIND>.pdf files already in --dir and write the report")
    a = ap.parse_args(argv)
    t = {x.strip().upper() for x in a.types.split(",")}
    opts = Options("AR" in t, "CGS" in t, "NOM" in t, "VI" in t, not a.no_check, True, not a.redownload, "REM" in t, not a.flat)
    eng = SourceFinder(Path(a.dir), opts)
    if a.check_only:
        class _Offline:
            def verify_asx_code(self, c, y): return True
            def search_announcements(self, c, y): return []
            def fetch_pdf_bytes(self, u): return None
        eng.client, eng.offline = _Offline(), True
        opts.skip_existing, opts.check = True, True
    reps = eng.run([c.strip().upper() for c in a.code.split(",") if c.strip()], a.year - a.back, a.year)
    for r in reps:
        print("\n" + r.get("text", ""))
    return 0


def main():
    if "--cli" in sys.argv:
        sys.exit(cli(sys.argv[1:]))
    if tk is None:
        print("The window needs tkinter. Use --cli instead (see --help).")
        sys.exit(2)
    root = tk.Tk()
    try:
        st = ttk.Style()
        for th in ("vista", "aqua"):
            if th in st.theme_names():
                st.theme_use(th)
                break
    except Exception:
        pass
    SourceFinderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
