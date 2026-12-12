"""Tests for the v1.2.1 fixes: notice-of-meeting pattern, headline cleanup, exclusions and size floors,
the 'WRONG candidates are not saved as the document' policy, and the already-in-the-folder warning.

Uses small synthetic PDFs and a mocked checker, so it needs no real documents and no network:
    python test_fixes.py
"""
import sys, os, io, json, tempfile, pathlib, types
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pypdf
import asx_source_finder as F

ok = True


def check(n, c, d=""):
    global ok
    ok &= bool(c)
    print(("PASS " if c else "FAIL ") + n, d)


def pdf(pages, kb, tag="x"):
    w = pypdf.PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Pad": (tag * 7 + "x" * (kb * 1024))[: kb * 1024 + 7]})
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


# ---------------------------------------------------------------- 1) notice-of-meeting pattern
should = ["Notice of AGM", "Notice of Annual General Meeting", "2026 Notice of meetings", "Notice of Meetings",
          "Notice of AGM109", "Notice of Meeting and Proxy Form", "Notices of AGMs", "Notice of General Meeting",
          "Notice of Extraordinary General Meeting", "Notice of GM"]
should_not = ["Notice of Dividend", "Notification of Meetings", "Annual Report 2026", "Change of Director's Interest Notice",
          "Results of Meeting", "Appendix 4G"]
import re
bad = [h for h in should if not re.search(F.NOM_PATTERN, h, re.I)]
check("1 NOM pattern matches the real headline forms (incl. plural and glued digits)", not bad, bad)
bad = [h for h in should_not if re.search(F.NOM_PATTERN, h, re.I)]
check("1 NOM pattern does not match unrelated headlines", not bad, bad)

# ---------------------------------------------------------------- 2) headline cleanup
cases = {"Notice of AGM109pages3.4MB": "Notice of AGM",
         "2026 Notice of meetings9pages120KB": "2026 Notice of meetings",
         "Annual Report 2026109pages12.3MB": "Annual Report 2026",
         "Annual Report 2026 109 pages12.3MB": "Annual Report 2026",
         "Appendix 4E and Full Year Report45pages2.2MB": "Appendix 4E and Full Year Report",
         "Annual Report 2026": "Annual Report 2026",
         "": ""}
bad = {k: F.clean_headline(k) for k, v in cases.items() if F.clean_headline(k) != v}
check("2 headline tail (page count and size) removed, year kept", not bad, bad)


class Resp:
    def __init__(s, text): s.text = text
    def raise_for_status(s): pass


class Sess:
    def __init__(s, html): s.html = html; s.headers = {}
    def get(s, *a, **k): return Resp(s.html)


html = ('<html><body><a href="/asx/v2/statistics/displayAnnouncement.do?idsId=1">2026 Notice of meetings9pages1.2MB</a>'
        '<a href="/asx/v2/statistics/displayAnnouncement.do?idsId=2">Notice of AGM109pages340KB</a></body></html>')
cl = F.ASXClient()
cl.session = Sess(html)
got = cl.search_announcements("TCL", 2026)
check("2 search page parsed: clean headlines and sizes", [g["headline"] for g in got] == ["2026 Notice of meetings", "Notice of AGM"]
      and got[0]["reported_size_bytes"] == 1_200_000 and got[1]["reported_size_bytes"] == 340_000, [(g["headline"], g["reported_size_bytes"]) for g in got])
check("2 both now count as notices of meeting", all(re.search(F.NOM_PATTERN, g["headline"], re.I) for g in got))

# ---------------------------------------------------------------- 3) exclusions
none_of = ["Interim Financial Statements", "Quarterly Financial Statements Q1 2025", "Half Year Financial Statements",
           "Certification of Annual Filings - Annual Information Form", "Certificate of Interim Filings",
           "Appendix 4D Half Year Report", "Ancillary Document - Financial Statements", "Full Year Results Presentation",
           "FY25 Results Presentation", "Annual Results Webcast"]
bad = [h for h in none_of if F.select_report_case(h) is not None]
check("3 interim / certificate / presentation headlines are not annual-report candidates", not bad, bad)
good = {"Annual Report 2026": "annual_report", "Consolidated Financial Statements - December 31, 2024": "audited_financial",
        "Appendix 4E and Full Year Report": "appendix_4e", "Annual Information Form": "annual_information_form",
        "Full Year Results": "full_year_results"}
bad = {h: (F.select_report_case(h) or {}).get("name") for h, c in good.items() if (F.select_report_case(h) or {}).get("name") != c}
check("3 real annual-report headlines still match their case", not bad, bad)
check("3 size floors: AIF and audited statements need 20+ pages",
      [c["min_pages"] for c in F.AR_SELECTION_CASES if c["name"] in ("annual_information_form", "audited_financial")] == [20, 20])


# ---------------------------------------------------------------- engine harness
class Fake:
    def __init__(s, anns, pdfs, valid=True): s.anns, s.pdfs, s.valid, s.fetched = anns, pdfs, valid, []
    def search_announcements(s, code, y): return s.anns.get((code, y), [])
    def verify_asx_code(s, code, y): return s.valid
    def fetch_pdf_bytes(s, u): s.fetched.append(u); return s.pdfs.get(u)


def ann(h, url, size=1_000_000): return {"headline": h, "url": url, "reported_size_bytes": size}


def run(code, anns, pdfs, verdicts, opts=None, folder=None, start=2026, end=2026):
    d = pathlib.Path(folder or tempfile.mkdtemp())
    logs = []
    eng = F.SourceFinder(d, opts or F.Options(vi=False, cgs=False, nom=False, rem=False), log=lambda m, l="info": logs.append((l, m)))
    eng.client = Fake(anns, pdfs)

    def fake_check(data, name, ck_kind, code_, lyear, ctx):
        v = verdicts.get(eng.client.fetched[-1], "confirmed")
        return {"verdict": v, "reasons": [] if v == "confirmed" else [f"mock: {v}"], "warnings": [], "info": []}
    eng._check_bytes = fake_check
    rep = eng.run([code], start, end)[0]
    return eng, rep, d, logs


AR = lambda: pdf(55, 2100, "a")          # passes annual_report floors (50 pages, 2 MB)
FB = lambda: pdf(25, 120, "f")           # passes appendix_4e / AIF floors

# ---------------------------------------------------------------- 4) size floor really rejects a 5-page 'AIF'
anns = {("CSC", 2026): [ann("Annual Information Form", "http://t/aif", 200_000)]}
eng, rep, d, lg = run("CSC", anns, {"http://t/aif": pdf(5, 150, "c")}, {})
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("4 a 5-page 'Annual Information Form' is rejected, not saved", ar["status"] == "missing" and not list(d.glob("CSC_*.pdf")),
      (ar["status"], [t["outcome"][:50] for t in rep["trials"]["AR 2026"]]))
eng, rep, d, lg = run("CSC", anns, {"http://t/aif": pdf(40, 150, "c")}, {})
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("4 a 40-page one is kept, as a flagged fallback", ar["status"] == "saved" and ar["fallback"] and ar["file"] == "CSC_2026_AR_annual_information_form.pdf", ar["file"])
check("4 fallback note says it is a fallback, not 'closest'", "fallback document" in ar["note"] and "closest" not in ar["note"], ar["note"])

# ---------------------------------------------------------------- 5) WRONG is not saved as the document
anns = {("CSC", 2026): [ann("Annual Report 2026", "http://t/ar", 20_000_000)]}
eng, rep, d, lg = run("CSC", anns, {"http://t/ar": AR()}, {"http://t/ar": "wrong"})
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("5 only a WRONG candidate: status review, kept in _review, nothing at the standard name",
      ar["status"] == "review" and (d / "_review" / "CSC_2026_AR.pdf").exists() and not (d / "CSC_2026_AR.pdf").exists(), (ar["status"], ar["file"]))
check("5 the note explains it", "NOT saved" in ar["note"] and "_review" in ar["note"], ar["note"])
check("5 HIGH concern for the meeting year, none claims the file is usable",
      any(c[0] == "HIGH" and c[1].startswith("MISSING AR 2026") for c in rep["concerns"]), rep["concerns"][:2])
js = F.build_json(rep, eng)
dj = [x for x in js["documents"] if x["kind"] == "AR"][0]
check("5 JSON: file empty, review_file set, follow-up issue 'missing', counted as missing",
      dj["file"] == "" and dj["review_file"].endswith("CSC_2026_AR.pdf") and js["needs_follow_up"][0]["issue"] == "missing"
      and js["summary"]["missing"] == 1 and js["summary"]["found"] == 0, (dj["file"], dj["review_file"], js["summary"]))
txt = F.render_report(rep, eng)
check("5 text report says NOT FOUND and names _review", "NOT FOUND" in txt and "_review" in txt and "FOUND   CSC_2026_AR.pdf" not in txt)
# a later run in the same folder must search again (no standard-name file to 'keep')
anns2 = {("CSC", 2026): [ann("Annual Report 2026", "http://t/ar2", 20_000_000)]}
eng2, rep2, d2, lg2 = run("CSC", anns2, {"http://t/ar2": pdf(55, 2100, "b")}, {"http://t/ar2": "confirmed"}, folder=d)
ar2 = [x for x in rep2["docs"] if x["kind"] == "AR"][0]
check("5 re-run in the same folder searches again and saves the right one", ar2["status"] == "saved" and eng2.client.fetched == ["http://t/ar2"], ar2["status"])

# wrong first, confirmed second: right one saved, no _review
anns = {("CSC", 2026): [ann("Annual Report 2026 (a)", "http://t/w", 30_000_000), ann("Annual Report 2026 (b)", "http://t/r", 20_000_000)]}
eng, rep, d, lg = run("CSC", anns, {"http://t/w": pdf(55, 2100, "w"), "http://t/r": pdf(55, 2100, "r")}, {"http://t/w": "wrong", "http://t/r": "confirmed"})
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("5 wrong then right: right one saved, no _review folder", ar["status"] == "saved" and ar["verdict"] == "confirmed" and not (d / "_review").exists())

# suspect only: still saved under the standard name, flagged
anns = {("CSC", 2026): [ann("Annual Report 2026", "http://t/s", 20_000_000)]}
eng, rep, d, lg = run("CSC", anns, {"http://t/s": AR()}, {"http://t/s": "suspect"})
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("5 SUSPECT is saved under the standard name and flagged MED", ar["status"] == "saved" and (d / "CSC_2026_AR.pdf").exists()
      and "SUSPECT" in ar["note"] and any(c[0] == "MED" for c in rep["concerns"]), ar["note"])

# ---------------------------------------------------------------- 6) NOM end to end with the plural headline
anns = {("TCL", 2026): [ann("2026 Notice of meetings", "http://t/nom", 300_000)]}
opts = F.Options(vi=False, cgs=False, ar=False, rem=False)
eng, rep, d, lg = run("TCL", anns, {"http://t/nom": pdf(8, 100, "n")}, {"http://t/nom": "confirmed"}, opts)
nm = [x for x in rep["docs"] if x["kind"] == "NOM"][0]
check("6 'Notice of meetings' is found and saved as the 2026 NOM", nm["status"] == "saved" and (d / "TCL_2026_NOM.pdf").exists(), (nm["status"], nm["file"]))

# ---------------------------------------------------------------- 7) files already in the folder
d = pathlib.Path(tempfile.mkdtemp())
(d / "CSC_2024_AR_annual_information_form.pdf").write_bytes(pdf(30, 150, "o"))
anns = {("CSC", 2026): [ann("Annual Report 2026", "http://t/ar", 20_000_000)]}
eng, rep, _, lg = run("CSC", anns, {"http://t/ar": AR()}, {}, folder=d)
warn = [m for l, m in lg if l == "warning" and "already holds" in m]
check("7 start-of-run warning names the old file and what it means", len(warn) == 1 and "CSC_2024_AR_annual_information_form.pdf" in warn[0]
      and "only checked" in warn[0], warn)
check("7 report carries a MED concern and the JSON lists the files", any(c[0] == "MED" and "already held" in c[1] for c in rep["concerns"])
      and F.build_json(rep, eng)["files_already_in_folder_at_start"] == ["CSC_2024_AR_annual_information_form.pdf"])
eng, rep, _, lg = run("CSC", anns, {"http://t/ar": AR()}, {}, F.Options(vi=False, cgs=False, nom=False, rem=False, skip_existing=False), folder=d)
check("7 with 'keep existing' off the warning says they will be replaced", any("will be replaced" in m for l, m in lg if "already holds" in m))
eng, rep, _, lg = run("CSC", anns, {"http://t/ar": AR()}, {})
check("7 empty folder: no warning", not [m for l, m in lg if "already holds" in m] and not any("already held" in c[1] for c in rep["concerns"]))
# an already-present standard-name file is reported as IN FOLDER, with the 'not searched' wording
d = pathlib.Path(tempfile.mkdtemp())
(d / "CSC_2026_AR.pdf").write_bytes(AR())
eng, rep, _, lg = run("CSC", anns, {"http://t/ar": AR()}, {}, folder=d)
ex = [x for x in rep["docs"] if x["kind"] == "AR"][0]
eng.client.fetched
check("7 standard-name file: not searched, wording says so", ex["status"] == "existing" and "NOT searched" in ex["note"] and eng.client.fetched == [], ex["note"])
txt = F.render_report(rep, eng)
check("7 report tag reads IN FOLDER", "IN FOLDER" in txt)

# ---------------------------------------------------------------- 8) interim labels and the checker's 'years ended'
interim = ["Q2 2024 Financial Statements", "Q1 2025 Financial Statements", "H1 FY26 Financial Statements",
           "Financial Statements for the six months ended 30 June 2025", "3 months ended March 31, 2025 Financial Statements"]
bad = [h for h in interim if F.select_report_case(h) is not None]
check("8 quarter / half / six-month statements are not annual-report candidates", not bad, bad)
check("8 'Consolidated Financial Statements - December 31, 2024/2023' still matches",
      (F.select_report_case("Consolidated Financial Statements - December 31, 2024/2023") or {}).get("name") == "audited_financial")
if F.CS is not None:
    # Canadian-style statements: 'Years Ended December 31, 2024' (plural) is the period; an auditor's reference to the
    # prior-year audit ('for the year ended December 31, 2023') must not win
    txt = ("CONSOLIDATED FINANCIAL STATEMENTS December 31, 2024 and 2023 "
           "Key audit matter: was of most significance in our audit of the consolidated financial statements for the year ended December 31, 2023. "
           "Consolidated Statements of Income (Loss) Years Ended December 31, 2024 and 2023 "
           "Consolidated Statements of Cash Flows Years Ended December 31, 2024 and 2023")
    pd, raw, how = F.CS.choose_period(F.CS.find_periods(F.CS.flat(txt)))
    check("8 checker: plural 'Years Ended' gives the latest year as the period", pd is not None and pd.year == 2024, (str(pd), raw))
    check("8 checker: that period is right for the following meeting year", F.CS.eval_period(pd, 2025, None)[0] is True)
    # and the singular form still works
    pd2, _, _ = F.CS.choose_period(F.CS.find_periods(F.CS.flat("Annual Report for the year ended 30 June 2026")))
    check("8 checker: singular 'year ended' unchanged", pd2 is not None and pd2.year == 2026 and pd2.month == 6, str(pd2))

# ---------------------------------------------------------------- 9) notice lodged without the word "notice" (Auckland Airport)
anns = {("AIA", 2026): [ann("AIA - Auckland Airport 2026 Annual Meeting", "http://t/agm", 2_523_000),
                        ann("AIA - Results of 2026 Annual Meeting", "http://t/res", 90_000),
                        ann("AIA - Chair and CEO addresses to 2026 Annual Meeting", "http://t/addr", 300_000),
                        ann("AIA - FY26 Annual Results", "http://t/ar", 29_000_000)]}
opts = F.Options(vi=False, cgs=False, ar=False, rem=False)
eng, rep, d, lg = run("AIA", anns, {"http://t/agm": pdf(12, 150, "m"), "http://t/res": pdf(2, 100, "r"), "http://t/addr": pdf(3, 100, "d")},
                      {"http://t/agm": "confirmed"}, opts)
nm = [x for x in rep["docs"] if x["kind"] == "NOM"][0]
check("9 'Annual Meeting' headline is tried, and the results / address announcements are not",
      nm["status"] == "saved" and eng.client.fetched == ["http://t/agm"], (nm["status"], eng.client.fetched))
# a headline that says 'notice' always goes first
anns = {("AIA", 2026): [ann("2026 Annual Meeting", "http://t/a", 3_000_000), ann("Notice of Annual General Meeting", "http://t/n", 500_000)]}
eng, rep, d, lg = run("AIA", anns, {"http://t/a": pdf(12, 150, "a"), "http://t/n": pdf(12, 150, "n")}, {}, opts)
check("9 a headline with 'notice' is tried before one without", eng.client.fetched[0] == "http://t/n", eng.client.fetched)
bad = [h for h in ("Results of Annual General Meeting", "Chair's address to the AGM", "AGM presentation", "Annual Meeting webcast",
                   "Proxy voting results - AGM", "Trading update ahead of AGM") if re.search(F.NOM_LOOSE_PATTERN, h, re.I) and not re.search(F.NOM_LOOSE_EXCLUDE, h, re.I)]
check("9 meeting outcomes, speeches, webcasts and presentations are excluded", not bad, bad)

# ---------------------------------------------------------------- 10) ancillary documents are not a remuneration report
check("10 'Management Information Circular - Ancillary Documents' is not a REM candidate", not F.is_rem_report("2026 Management Information Circular - Ancillary Documents"))
check("10 a real remuneration report headline still is", F.is_rem_report("FY26 Remuneration Report"))

# ---------------------------------------------------------------- 11) checker: forward dates and company names
if F.CS is not None:
    txt = ("Annual results for the 12 months to 30 June 2026. Capital plan for the period to 30 June 2032. "
           "Result for the year ended 30 June 2026 was strong. For the year ended 30 June 2026 revenue rose.")
    pd, raw, how = F.CS.choose_period(F.CS.find_periods(F.CS.flat(txt), max_year=2027))
    check("11 checker: a forward date ('period to 30 June 2032') is not the period end", pd is not None and pd.year == 2026, (str(pd), raw))
    v = F.CS.name_variants("AUCKLAND INTERNATIONAL AIRPORT LIMITED")
    check("11 checker: 'Auckland Airport' is accepted for 'Auckland International Airport Limited'", "AUCKLAND AIRPORT" in v, v)
    check("11 checker: a bare 'X International' is not reduced to one word", F.CS.name_variants("Foo International Limited") == ["Foo International Limited", "Foo International"])

# ---------------------------------------------------------------- 12) "FY2026 Financial Report" (Lycopodium) and "1HFY26"
c = F.select_report_case("FY2026 Financial Report")
check("12 'FY2026 Financial Report' is a primary annual-report candidate", c is not None and c["name"] == "financial_report" and c["name"] in F.PRIMARY_AR_CASES, c and c["name"])
check("12 'FY2023 Annual Financial Report' still goes to the annual_report case", (F.select_report_case("FY2023 Annual Financial Report") or {}).get("name") == "annual_report")
bad = [h for h in ("Half Year Financial Report", "Appendix 4D Half Year Financial Report", "Interim Financial Report", "Concise Financial Report",
                   "1HFY26 Results Notification & Webinar", "H1FY26 Results", "FY26 1H Results", "Quarterly Financial Report")
       if F.select_report_case(h) is not None]
check("12 half-year / interim / concise 'financial report' headlines are not candidates", not bad, bad)
anns = {("LYL", 2026): [ann("Preliminary Final Report", "http://t/p", 441_000), ann("FY2026 Financial Report", "http://t/fr", 4_500_000),
                        ann("1HFY26 Results Notification & Webinar", "http://t/h", 100_000)]}
eng, rep, d, lg = run("LYL", anns, {"http://t/p": pdf(3, 440, "p"), "http://t/fr": pdf(90, 4500, "r"), "http://t/h": pdf(1, 110, "h")}, {"http://t/fr": "confirmed"})
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("12 the financial report is saved as the standard AR file, not a fallback", ar["status"] == "saved" and ar["file"] == "LYL_2026_AR.pdf" and not ar["fallback"], (ar["file"], ar["fallback"]))
if F.CS is not None:
    h = F.CS.classify_hit("LYCOPODIUM LIMITED FY2023 FINANCIAL REPORT", 0, len("LYCOPODIUM"), None, "LYL")[0]
    check("12 checker: 'LYCOPODIUM LIMITED FY2023 ...' is not read as a longer entity name", h == "ok", h)
    h2 = F.CS.classify_hit("LYCOPODIUM Engineering Services Pty", 0, len("LYCOPODIUM"), None, "LYL")[0]
    check("12 checker: a genuinely longer name is still caught", h2 == "longer", h2)

# ---------------------------------------------------------------- 13) company name wrapped over two cover lines (CBA)
if F.CS is not None:
    def hdr(txt, code="CBA", name="COMMONWEALTH BANK OF AUSTRALIA."):
        return F.CS.entity_in_header(F.CS.header_lines(txt, 25), code, name)["status"]
    check("13 'Commonwealth Bank' / 'of Australia' on two cover lines is the target", hdr("Commonwealth Bank \nof Australia\n2026\nAnnual Report\nFor personal use only") == "header_ok")
    check("13 wrapped name followed by 'Limited' is still the target", hdr("Commonwealth Bank \nof Australia Limited\n2026") == "header_ok")
    check("13 wrapped name that continues into a longer entity is caught", hdr("Commonwealth Bank\nof Australia Superannuation Fund\n2026") == "longer")
    check("13 half a name on its own is not a match", hdr("Annual Report\nCommonwealth Bank") == "none")
    check("13 an unrelated heading line is not glued to the next", hdr("Notice of Annual General Meeting of the Commonwealth.\nBank of Australia pays") == "none")

# ---------------------------------------------------------------- 14) December year-ends are labelled by the meeting year; US filers
anns = {("LYL", 2026): [ann("2025 Annual Report", "http://t/dec", 8_000_000)]}
eng, rep, d, lg = run("LYL", anns, {"http://t/dec": pdf(90, 4500, "d")}, {"http://t/dec": "confirmed"}, F.Options(cgs=False, nom=False))
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("14 '2025 Annual Report' lodged in 2026 is the 2026 AR (meeting-year label)", ar["year"] == 2026 and ar["file"] == "LYL_2026_AR.pdf" and (d / "LYL_2026_AR.pdf").exists(), (ar["year"], ar["file"]))
anns = {("LYL", 2026): [ann("2026 Annual Report", "http://t/jun", 8_000_000)]}
eng, rep, d, lg = run("LYL", anns, {"http://t/jun": pdf(90, 4500, "j")}, {"http://t/jun": "confirmed"}, F.Options(cgs=False, nom=False))
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("14 '2026 Annual Report' lodged in 2026 stays 2026", ar["year"] == 2026 and ar["file"] == "LYL_2026_AR.pdf", (ar["year"], ar["file"]))
anns = {("NEM", 2026): [ann("2025 Annual Report to Security Holders", "http://t/n1", 8_700_000), ann("2025 Annual Report (10-K)", "http://t/n2", 4_800_000),
                        ann("Appendix 4G and Corporate Governance Statement", "http://t/n3", 500_000)]}
eng, rep, d, lg = run("NEM", anns, {"http://t/n1": pdf(90, 8000, "a"), "http://t/n2": pdf(90, 4500, "b"), "http://t/n3": pdf(12, 500, "c")},
                      {"http://t/n1": "confirmed", "http://t/n2": "confirmed", "http://t/n3": "confirmed"}, F.Options(nom=False))
ars = [x for x in rep["docs"] if x["kind"] == "AR"]
check("14 US filer: the Form 10-K is tried first and saved as the AR", ars and ars[0]["headline"].endswith("(10-K)") and ars[0]["file"] == "NEM_2026_AR.pdf", ars and (ars[0]["headline"], ars[0]["file"]))
check("14 US filer: no CGS or REM search, and a LOW note says why", not [x for x in rep["docs"] if x["kind"] in ("CGS", "REM")]
      and any(c[0] == "LOW" and "US filer" in c[1] for c in rep["concerns"]), [x["kind"] for x in rep["docs"]])
anns = {("NEM", 2026): [ann("Form 10-K", "http://t/k", 4_800_000)]}
eng, rep, d, lg = run("NEM", anns, {"http://t/k": pdf(90, 4500, "k")}, {"http://t/k": "confirmed"}, F.Options(cgs=False, nom=False))
ars = [x for x in rep["docs"] if x["kind"] == "AR"]
check("14 US filer: a bare 'Form 10-K' headline is an AR candidate", ars and ars[0]["status"] == "saved", ars and ars[0]["status"])
anns = {("LYL", 2026): [ann("Annual Report 10-K", "http://t/k", 4_800_000)]}
eng, rep, d, lg = run("LYL", anns, {"http://t/k": pdf(90, 4500, "k")}, {"http://t/k": "confirmed"}, F.Options(cgs=False, nom=False))
eng, rep, d, lg = run("LYL", anns, {"http://t/k": pdf(90, 4500, "k")}, {"http://t/k": "confirmed"}, F.Options(nom=False))
check("14 non-US company: CGS is still searched and there is no US note", any(x["kind"] == "CGS" for x in rep["docs"]) and not any("US filer" in c[1] for c in rep["concerns"]), [x["kind"] for x in rep["docs"]])

print("\nALL FIX TESTS PASS" if ok else "\nSOME FAILED")
sys.exit(0 if ok else 1)
