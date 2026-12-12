"""1.2.6 unit tests: REM heading locator, entity noise filter, 4G title line, NZ/US AGM wording, AR size thresholds."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_sources as C
import asx_source_finder as F

ok = True
def check(n, c, d=""):
    global ok
    print(("PASS " if c else "FAIL ") + n + ("" if c else "  " + repr(d)))
    ok = ok and bool(c)

def page(*lines): return "\n".join(lines)

# --- REM heading locator (positive)
pos = {
 "directors report prefix": page("DIRECTORS' REPORT – REMUNERATION REPORT", "51", "Introduction", "Dear shareholders, this year..."),
 "year prefix": page("2026 Remuneration Report", "Message from the Chair of the Committee", "text text text"),
 "audited + continued": page("Audited Remuneration Report (continued)", "Section 4: Executive remuneration outcomes", "text"),
 "audited suffix": page("Remuneration Report – audited", "Contents", "1. Overview"),
 "numeric prefix": page("16. Remuneration Report - Audited", "Introduction", "text"),
 "start mark": page("(Start of the Remuneration Report which has been audited)", "text", "text"),
 "structure sentence": page("Overview", "REPORT", "STRUCTURE", "The Remuneration Report has been set out under the following main headings:", "1. Overview"),
 "running head after label": page("Governance", "Remuneration Report", "Message from the Chair", "text"),
}
for k, v in pos.items():
    check("REM locator finds: " + k, C.rem_head_loose(v), v[:60])

# --- negatives: contents rows and sentences must not count
neg = {
 "contents rows": page("Contents", "Chair's letter 4", "Directors' report 20", "Remuneration report 31", "Financial statements 62", "Directors' declaration 120", "Auditor's report 121"),
 "sentence": page("The board has reviewed the effectiveness of the process described in the Remuneration Report on page 40.", "More text follows here about risk and strategy."),
 "pointer sentence": page("Directors' report", "The Remuneration Report is set out on pages 40 to 60 of this report.", "More text"),
 "see reference": page("Risk management", "Details of the approach are set out in the Remuneration Report", "text"),
}
for k, v in neg.items():
    check("REM locator ignores: " + k, not C.rem_head_loose(v), v[:60])

# --- entity noise filter
for n in ("Risk management", "Executive Management", "Key Risks and Risk Management, Debt and Capital", "Automic Pty Ltd",
          "Computershare Investor Services Pty Limited", "Link Market Services Limited"):
    check("noise entity: " + n, C._noise_entity(n))
for n in ("NexGen Energy Ltd", "Goodman Group", "Santos Limited", "Woodside Energy Group Ltd"):
    check("real entity kept: " + n, not C._noise_entity(n))
check("declared entity that is the target (full stop)", C._declared_is_target("Bravura Solutions Limited", "BRAVURA SOLUTIONS LIMITED."))
check("declared entity that is another company", not C._declared_is_target("Web Travel Group Limited", "WEBBEDS GROUP LIMITED"))

# --- Appendix 4G: a bullet in an ASX release is not the 4G title
check("4G title line", C._g4_title_line("Appendix 4G\nKey to Disclosures\nCorporate Governance Council Principles"))
check("4G inside a bullet is not a title", not C._g4_title_line("The following will be lodged separately:\n• Appendix 3A.1 - Notification of Dividend\n• Appendix 4G – Key to disclosures Corporate Governance Council Principles and Recommendations"))

# --- NZ / US AGM wording
for t in ("Notice of Annual Meeting", "Notice of Annual Shareholder Meeting", "Notice of Annual Shareholders' Meeting", "Notice of 2026 Annual Meeting"):
    check("AGM title wording: " + t, C.NOM_AGM_RX.search(t))
for t in ("upcoming Annual Meeting of Shareholders", "Annual Stockholders Meeting", "annual general meeting"):
    check("AGM body wording: " + t, C.AGM_BODY_RX.search(t))
check("EGM is not matched as AGM body", not C.AGM_BODY_RX.search("Extraordinary General Meeting of shareholders"))

# --- AR thresholds: small funds and a US 10-K pass, a 5-page cover letter does not
case = next(c for c in F.AR_SELECTION_CASES if c["name"] == "annual_report")
check("AR threshold <= 30 pages and <= 500 KB", case["min_pages"] <= 30 and case["min_size_bytes"] <= 500_000, (case["min_pages"], case["min_size_bytes"]))
check("version is 1.2.6", F.APP_VERSION.startswith("1.2.6"), F.APP_VERSION)


# ---------------------------------------------------------------- AGM-year look-back (engine, mocked ASX)
import io, pathlib, tempfile, pypdf

def pdf(pages, kb, tag="x"):
    w = pypdf.PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Pad": (tag * 7 + "x" * (kb * 1024))[: kb * 1024 + 7]})
    b = io.BytesIO(); w.write(b); return b.getvalue()

class Fake:
    def __init__(s, anns, pdfs): s.anns, s.pdfs, s.fetched = anns, pdfs, []
    def search_announcements(s, code, y): return s.anns.get((code, y), [])
    def verify_asx_code(s, code, y): return True
    def fetch_pdf_bytes(s, u): s.fetched.append(u); return s.pdfs.get(u)

def ann(h, url, size=1_000_000): return {"headline": h, "url": url, "reported_size_bytes": size}

def run(anns, pdfs, checks, opts=None):
    d = pathlib.Path(tempfile.mkdtemp()); logs = []
    eng = F.SourceFinder(d, opts or F.Options(vi=False, cgs=False, nom=True, rem=False), log=lambda m, l="info": logs.append((l, m)))
    eng.client = Fake(anns, pdfs)
    def fake_check(data, name, ck_kind, code_, lyear, ctx):
        r = dict(checks.get(eng.client.fetched[-1], {}))
        r.setdefault("verdict", "confirmed"); r.setdefault("reasons", []); r.setdefault("warnings", []); r.setdefault("info", [])
        return r
    eng._check_bytes = fake_check
    rep = eng.run(["SYE"], 2026, 2026)[0]
    return eng, rep, d, logs

AR = lambda: pdf(60, 800, "a")
NOM = lambda: pdf(12, 300, "n")
nom_ann = {("SYE", 2026): [ann("Notice of Annual General Meeting", "http://t/nom", 300_000)]}
nom_chk = {"http://t/nom": {"meeting_date": "2026-02-10"}}

# 1: September year end: AR lodged Nov 2025 for the Feb 2026 meeting is found by look-back and labelled 2026
anns = dict(nom_ann); anns[("SYE", 2025)] = [ann("Annual Report 2025", "http://t/ar25", 5_000_000)]
chk = dict(nom_chk); chk["http://t/ar25"] = {"period_end_date": "2025-09-30"}
eng, rep, d, lg = run(anns, {"http://t/nom": NOM(), "http://t/ar25": AR()}, chk)
ar = [x for x in rep["docs"] if x["kind"] == "AR" and x["year"] == 2026]
check("look-back: Sept-year-end AR found in the year before and labelled by the AGM year",
      len(ar) == 1 and ar[0]["status"] == "saved" and ar[0]["file"] == "SYE_2026_AR.pdf" and "look-back" in ar[0]["note"], ar and (ar[0]["status"], ar[0]["file"], ar[0]["note"]))
check("look-back: the file is on disk under the AGM year", (d / "SYE_2026_AR.pdf").exists())

# 2: the previous meeting's report (period end 14 months before this meeting) is not taken
chk2 = dict(nom_chk); chk2["http://t/ar25"] = {"period_end_date": "2024-09-30"}
eng, rep, d, lg = run(anns, {"http://t/nom": NOM(), "http://t/ar25": AR()}, chk2)
ar = [x for x in rep["docs"] if x["kind"] == "AR" and x["year"] == 2026]
check("look-back: a report whose period end is 14 months before the meeting is rejected",
      len(ar) == 1 and ar[0]["status"] == "missing" and not (d / "SYE_2026_AR.pdf").exists(), ar and (ar[0]["status"], ar[0]["note"]))

# 3: no notice of meeting, so no meeting date: no look-back, with a note
anns3 = {("SYE", 2025): [ann("Annual Report 2025", "http://t/ar25", 5_000_000)]}
eng, rep, d, lg = run(anns3, {"http://t/ar25": AR()}, {"http://t/ar25": {"period_end_date": "2025-09-30"}})
ar = [x for x in rep["docs"] if x["kind"] == "AR" and x["year"] == 2026]
check("look-back: not made without a meeting date, and says so", len(ar) == 1 and ar[0]["status"] == "missing" and any("look-back" in i for i in ar[0]["info"]), ar and ar[0]["info"])
check("look-back: nothing was downloaded from the earlier year", "http://t/ar25" not in eng.client.fetched, eng.client.fetched)

# 4: a normal AR for the meeting year: the earlier year is never searched
anns4 = dict(nom_ann); anns4[("SYE", 2026)] = nom_ann[("SYE", 2026)] + [ann("Annual Report 2026", "http://t/ar26", 5_000_000)]
anns4[("SYE", 2025)] = [ann("Annual Report 2025", "http://t/ar25", 5_000_000)]
eng, rep, d, lg = run(anns4, {"http://t/nom": NOM(), "http://t/ar26": AR(), "http://t/ar25": AR()}, dict(nom_chk, **{"http://t/ar26": {"period_end_date": "2026-06-30"}}))
check("look-back: not used when the meeting year has its own AR", "http://t/ar25" not in eng.client.fetched, eng.client.fetched)

# 5: a short confirmed 'notice' does not end the search; the full notice wins; if only the short one exists it is kept with a note
two = {("SYE", 2026): [ann("Notice of AGM", "http://t/short", 40_000), ann("Notice of Annual General Meeting", "http://t/full", 300_000)]}
eng, rep, d, lg = run(two, {"http://t/short": pdf(2, 30, "s"), "http://t/full": NOM()}, {})
nm = [x for x in rep["docs"] if x["kind"] == "NOM"][0]
check("short notice: the full notice is preferred over a 2-page release", nm["status"] == "saved" and nm["pages"] == 12, (nm["status"], nm["pages"]))
eng, rep, d, lg = run({("SYE", 2026): [ann("Notice of AGM", "http://t/short", 40_000)]}, {"http://t/short": pdf(2, 30, "s")}, {})
nm = [x for x in rep["docs"] if x["kind"] == "NOM"][0]
check("short notice: kept when it is the only confirmed one, with a note", nm["status"] == "saved" and "short" in (nm["note"] or ""), (nm["status"], nm["note"]))

print("\nALL 1.2.6 TESTS PASS" if ok else "\nSOME FAILED")
sys.exit(0 if ok else 1)
