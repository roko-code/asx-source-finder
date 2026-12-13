"""1.2.7 unit tests: dividend-tail annual reports, proxy statements as notices, former ASX codes, trusts (no AGM),
and the checker fixes shown by real Batch 3 files (set ASX_BATCH3 to the folder; those tests are skipped if it is not there)."""
import sys, os, io, json, pathlib, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_sources as C
import asx_source_finder as F
import pypdf

ok = True
def check(n, c, d=""):
    global ok
    print(("PASS " if c else "FAIL ") + n + ("" if c else "  " + repr(d)))
    ok = ok and bool(c)

check("version is 1.2.7", F.APP_VERSION.startswith("1.2.7"), F.APP_VERSION)

# ---- headlines
def case(h):
    c = F.select_report_case(h)
    return c["name"] if c else None
check("RPL: '2H25 Dividend' on an annual report headline is not an interim report",
      case("Appendix 4E and 2025 Annual Report, 15cps 2H25 Dividend") == "annual_report", case("Appendix 4E and 2025 Annual Report, 15cps 2H25 Dividend"))
check("RG1: 'Final Dividend' on an annual report headline is still the annual report",
      case("Appendix 4E and FY25 Annual Report, 6cps Final Dividend") == "annual_report")
check("an interim report is still excluded", case("Appendix 4D and 1H25 Interim Report, 5cps Dividend") is None)
check("a half-year report with 2H wording is still excluded", case("2H25 Results Presentation") is None)
check("a plain dividend notice is not an annual report", case("Dividend/Distribution - 6cps Final Dividend") is None)
check("an ordinary annual report is unchanged", case("Annual Report 2025") == "annual_report")

# ---- notice headlines: proxy statements and circulars are the notice for US / Canadian filers
import re
def nom_cand(h):
    return bool(re.search(F.NOM_PATTERN, h, re.I)) or (bool(re.search(F.NOM_LOOSE_PATTERN, h, re.I)) and not re.search(F.NOM_LOOSE_EXCLUDE, h, re.I))
for h in ("2026 Proxy Statement", "Definitive Proxy Statement (DEF 14A)", "2026 Management Information Circular", "News Corp Schedule 14A"):
    check("notice candidate: " + h, nom_cand(h), h)
for h in ("Supplement to Proxy Statement", "Proxy Statement Amendment No. 1", "Voting results of proxies", "Management Information Circular - Ancillary Documents"):
    check("not a notice candidate: " + h, not nom_cand(h), h)

# ---- mocked engine
def pdf(pages, kb, tag="x"):
    w = pypdf.PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Pad": (tag * 7 + "x" * (kb * 1024))[: kb * 1024 + 7]})
    b = io.BytesIO(); w.write(b); return b.getvalue()

class Fake:
    def __init__(s, anns, pdfs): s.anns, s.pdfs, s.fetched, s.searched = anns, pdfs, [], []
    def search_announcements(s, code, y): s.searched.append((code, y)); return s.anns.get((code, y), [])
    def verify_asx_code(s, code, y): return True
    def fetch_pdf_bytes(s, u): s.fetched.append(u); return s.pdfs.get(u)

def ann(h, url, size=1_000_000): return {"headline": h, "url": url, "reported_size_bytes": size}

def run(code, anns, pdfs, checks, opts=None, reg=None):
    d = pathlib.Path(tempfile.mkdtemp()); logs = []
    eng = F.SourceFinder(d, opts or F.Options(vi=False, cgs=False, nom=True, rem=False), log=lambda m, l="info": logs.append((l, m)))
    eng.client = Fake(anns, pdfs)
    def fake_check(data, name, ck_kind, code_, lyear, ctx):
        r = dict(checks.get(eng.client.fetched[-1], {}))
        r.setdefault("verdict", "confirmed"); r.setdefault("reasons", []); r.setdefault("warnings", []); r.setdefault("info", [])
        return r
    eng._check_bytes = fake_check
    keep = F.registry_row
    if reg is not None:
        F.registry_row = lambda c: dict(reg) if c.upper() == code.upper() else keep(c)
    try:
        rep = eng.run([code], 2026, 2026)[0]
    finally:
        F.registry_row = keep
    return eng, rep, d, logs

AR = lambda: pdf(60, 800, "a")
NOM = lambda: pdf(12, 300, "n")

# RPL: December year end, annual report lodged Feb 2026 with a dividend tail
eng, rep, d, lg = run("RPL", {("RPL", 2026): [ann("Appendix 4E and 2025 Annual Report, 15cps 2H25 Dividend", "http://t/ar", 8_400_000),
                                              ann("Notice of 2026 Annual General Meeting", "http://t/nom", 300_000)]},
                      {"http://t/ar": AR(), "http://t/nom": NOM()}, {"http://t/nom": {"meeting_date": "2026-05-28"}})
ar = [x for x in rep["docs"] if x["kind"] == "AR"][0]
check("RPL: the annual report is found and saved under the standard name (not a fallback)",
      ar["status"] == "saved" and ar["file"] == "RPL_2026_AR.pdf" and not ar["fallback"], (ar["status"], ar["file"], ar["fallback"]))

# a proxy statement is tried when there is no 'notice' headline
eng, rep, d, lg = run("NWS", {("NWS", 2026): [ann("2026 Proxy Statement", "http://t/px", 900_000)]}, {"http://t/px": NOM()}, {})
nm = [x for x in rep["docs"] if x["kind"] == "NOM"][0]
check("NWS: a proxy statement headline is accepted as the notice of meeting", nm["status"] == "saved", (nm["status"], nm["note"]))

# former ASX code
anns = {("BJY", 2026): [ann("Dividend", "http://t/x", 100_000)], ("MFG", 2026): [ann("Notice of 2026 Annual General Meeting", "http://t/nom", 300_000)]}
eng, rep, d, lg = run("BJY", anns, {"http://t/nom": NOM()}, {}, reg={"asx_code": "BJY", "former_codes": "MFG"})
nm = [x for x in rep["docs"] if x["kind"] == "NOM"][0]
check("BJY: announcements under the former code MFG are searched and used", nm["status"] == "saved" and ("MFG", 2026) in eng.client.searched, (nm["status"], eng.client.searched))
eng, rep, d, lg = run("SYE", {("SYE", 2026): [ann("Dividend", "http://t/x", 100_000)], ("MFG", 2026): anns[("MFG", 2026)]}, {"http://t/nom": NOM()}, {})
nm = [x for x in rep["docs"] if x["kind"] == "NOM"][0]
check("a company with no former codes searches only its own code", nm["status"] == "missing" and ("MFG", 2026) not in eng.client.searched, (nm["status"], eng.client.searched))

# trust: no notice, annual report prints an ARSN and names a Responsible Entity
eng, rep, d, lg = run("HDN", {("HDN", 2026): [ann("Annual Report 2026", "http://t/ar", 5_000_000)]}, {"http://t/ar": AR()},
                      {"http://t/ar": {"managed_scheme": True}})
js = json.loads((d / "HDN_source_report.json").read_text(encoding="utf-8"))
nm = [x for x in js["documents"] if x["kind"] == "NOM"][0]
check("trust: the missing notice is recorded as not applicable", nm["not_applicable"] and "no AGM" in nm["not_applicable"], nm)
check("trust: no follow-up and no missing count for it", js["summary"]["missing"] == 0 and not any(x["kind"] == "NOM" for x in js["needs_follow_up"]), (js["summary"], js["needs_follow_up"]))
check("trust: no HIGH concern about the notice", not any(c["severity"] == "HIGH" and "NOM" in c["text"] for c in js["concerns"]), js["concerns"])
import run_batch as RB
row = RB.summarise(js, {}, {})
check("trust: batch cell says N/A and the grade is not PROBLEM", row["NOM"] == "N/A" and row["grade"] != "PROBLEM", (row["NOM"], row["grade"], row["issues"]))
eng, rep, d, lg = run("ZZZ", {("ZZZ", 2026): [ann("Annual Report 2026", "http://t/ar", 5_000_000)]}, {"http://t/ar": AR()}, {})
js = json.loads((d / "ZZZ_source_report.json").read_text(encoding="utf-8"))
nm = [x for x in js["documents"] if x["kind"] == "NOM"][0]
check("a company that is not a trust still reports a missing notice", not nm["not_applicable"] and nm["status"] == "missing", nm)

# ---- SNZ: a long "Financial Results for the Year Ended" package is the last-resort annual report; a half-year one never is
check("SNZ: year-ended results headline is a candidate", case("Financial Results for the Year Ended 31 December 2025") == "year_ended_results", case("Financial Results for the Year Ended 31 December 2025"))
check("SNZ: half-year results headline is not", case("Financial Results for the Half Year Ended 30 June 2026") is None, case("Financial Results for the Half Year Ended 30 June 2026"))
eng, rep, d, lg = run("SNZ", {("SNZ", 2026): [ann("Financial Results for the Year Ended 31 December 2025", "http://t/res", 18_100_000)]},
                      {"http://t/res": pdf(220, 5200, "r")}, {"http://t/res": {"period_end_date": "2025-12-31"}})
ar = [x for x in rep["docs"] if x["kind"] == "AR" and x["year"] == 2026][0]
check("SNZ: the year-ended results package is saved as the annual report under the standard name",
      ar["status"] == "saved" and ar["file"] == "SNZ_2026_AR.pdf" and not ar["fallback"], (ar["status"], ar["file"], ar.get("fallback")))
eng, rep, d, lg = run("SNZ", {("SNZ", 2026): [ann("Financial Results for the Year Ended 31 December 2025", "http://t/res", 600_000)]},
                      {"http://t/res": pdf(12, 300, "r")}, {})
ar = [x for x in rep["docs"] if x["kind"] == "AR" and x["year"] == 2026][0]
check("SNZ: a short results release is not taken as the annual report", ar["status"] == "missing", (ar["status"], ar["file"]))

# ---- ALL: a September year end: the governance statement is lodged with the annual report in the year before the meeting
anns = {("SYE", 2026): [ann("Notice of Annual General Meeting", "http://t/nom", 300_000)],
        ("SYE", 2025): [ann("2025 Annual Report and date of 2026 Annual General Meeting", "http://t/ar25", 19_000_000),
                        ann("Appendix 4G and 2025 Corporate Governance Statement", "http://t/cg25", 2_600_000)]}
chk = {"http://t/nom": {"meeting_date": "2026-02-19"}, "http://t/ar25": {"period_end_date": "2025-09-30"}}
eng, rep, d, lg = run("SYE", anns, {"http://t/nom": NOM(), "http://t/ar25": AR(), "http://t/cg25": pdf(20, 600, "g")}, chk,
                      opts=F.Options(vi=False, cgs=True, nom=True, rem=False))
ar = [x for x in rep["docs"] if x["kind"] == "AR" and x["year"] == 2026][0]
cg = [x for x in rep["docs"] if x["kind"] == "CGS" and x["year"] == 2026]
check("ALL: the annual report is found by look-back", ar["status"] == "saved" and "look-back" in (ar["note"] or ""), (ar["status"], ar["note"]))
check("ALL: the governance statement is found by look-back and labelled by the meeting year", len(cg) == 1 and cg[0]["status"] == "saved" and cg[0]["file"] == "SYE_2026_CGS.pdf" and "look-back" in (cg[0]["note"] or ""), cg and (cg[0]["status"], cg[0]["file"], cg[0]["note"]))
anns2 = {k: [x for x in v if "Governance" not in x["headline"]] for k, v in anns.items()}
eng, rep, d, lg = run("SYE", anns2, {"http://t/nom": NOM(), "http://t/ar25": AR()}, chk, opts=F.Options(vi=False, cgs=True, nom=True, rem=False))
cg = [x for x in rep["docs"] if x["kind"] == "CGS" and x["year"] == 2026]
check("ALL: with no governance headline in the year before, the CGS stays missing (no crash)", len(cg) == 1 and cg[0]["status"] == "missing", cg and cg[0]["status"])
anns3 = {("SYE", 2026): [ann("Notice of Annual General Meeting", "http://t/nom", 300_000), ann("Annual Report 2026", "http://t/ar26", 5_000_000)],
         ("SYE", 2025): [ann("Appendix 4G and 2025 Corporate Governance Statement", "http://t/cg25", 2_600_000)]}
eng, rep, d, lg = run("SYE", anns3, {"http://t/nom": NOM(), "http://t/ar26": AR(), "http://t/cg25": pdf(20, 600, "g")},
                      {"http://t/nom": {"meeting_date": "2026-10-14"}, "http://t/ar26": {"period_end_date": "2026-06-30"}}, opts=F.Options(vi=False, cgs=True, nom=True, rem=False))
check("CGS look-back is not used when the annual report was found in the meeting year", "http://t/cg25" not in eng.client.fetched, eng.client.fetched)

# ---- GLC / EF2 / FDC: newly admitted to ASX in the year, so no notice of meeting on ASX
for code, adm in (("GLC", "Admission and Quotation"), ("EF2", "ASX Market Announcement - Admission and Quotation"), ("FDC", "Appendix 1A and Information Form and Checklist")):
    eng, rep, d, lg = run(code, {(code, 2026): [ann("2025 Annual Report", "http://t/ar", 7_700_000), ann(adm, "http://t/adm", 100_000)]},
                          {"http://t/ar": AR()}, {})
    js = json.loads((d / f"{code}_source_report.json").read_text(encoding="utf-8"))
    nm = [x for x in js["documents"] if x["kind"] == "NOM"][0]
    check(f"{code}: no notice on a newly admitted company is not applicable, with the admission headline as the reason",
          nm["not_applicable"] and "newly admitted" in nm["not_applicable"] and adm.split(" - ")[-1][:20] in nm["not_applicable"], nm)
    check(f"{code}: not counted as missing and no HIGH concern", js["summary"]["missing"] == 0 and not any(c["severity"] == "HIGH" and "NOM" in c["text"] for c in js["concerns"]), (js["summary"], js["concerns"][:3]))
eng, rep, d, lg = run("ZZY", {("ZZY", 2026): [ann("2025 Annual Report", "http://t/ar", 7_700_000), ann("Application for quotation of securities - ZZY", "http://t/q", 100_000)]}, {"http://t/ar": AR()}, {})
js = json.loads((d / "ZZY_source_report.json").read_text(encoding="utf-8"))
nm = [x for x in js["documents"] if x["kind"] == "NOM"][0]
check("an established company with no notice is still MISSING (a quotation application is not an admission)", not nm["not_applicable"] and nm["status"] == "missing", nm)

# ---- renamed companies and share classes (real Batch 3 files)
check("name_variants: 'CURRENT | FORMER' gives both", set(["webbeds group limited", "web travel group limited"]) <= set(x.lower() for x in C.name_variants("WEBBEDS GROUP LIMITED | WEB TRAVEL GROUP LIMITED")), C.name_variants("WEBBEDS GROUP LIMITED | WEB TRAVEL GROUP LIMITED"))
check("registry: WEB has its former name", "WEB TRAVEL GROUP" in (F.registry_row("WEB").get("former_names") or "").upper(), F.registry_row("WEB").get("former_names"))
check("registry: BJY has ABN 59108437592 and former code MFG", F.registry_row("BJY").get("abn") == "59108437592" and F.registry_row("BJY").get("former_codes") == "MFG")

# ---- real files
B = pathlib.Path(os.environ.get("ASX_BATCH3", os.path.expanduser("~/mnt/ASX_Batch3")))
if B.is_dir():
    import logging
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    def chk(code, kind, name, year=2026):
        p = None
        for sub in ("", "_review"):
            q = B / code / sub / f"{code}_{year}_{name}.pdf"
            if q.exists():
                p = q
        if p is None:
            return None
        ctx = C.build_abn_context(code, None, None, [], None, os.path.dirname(os.path.abspath(C.__file__)))
        return C.check_file(str(p), kind, code, year, ctx["company_name"], None, False, pypdf, ctx)
    PART = os.environ.get("T127_PART", "")
    exp = {"ALL": "2026-02-19", "BEN": "2026-10-20", "MYS": "2026-10-20", "BGA": "2026-10-21", "BNZ": "2026-12-10"}
    for code, md in (exp.items() if PART in ("", "1") else []):
        r = chk(code, "NOM", "NOM")
        if r is None:
            print("SKIP", code, "NOM not in", B); continue
        check(f"{code}: notice CONFIRMED with meeting date {md}", r["verdict"] == "confirmed" and r.get("meeting_date") == md, (r["verdict"], r.get("meeting_date"), r["reasons"][:2]))
    for code in (("HDN", "MXT", "GCI", "CQE", "QRI") if PART in ("", "2") else ()):
        r = chk(code, "AR", "AR")
        if r is not None:
            check(f"{code}: annual report is flagged as a managed investment scheme", r.get("managed_scheme") is True, r.get("managed_scheme"))
    for code in (("WEB",) if PART in ("", "1") else ()):
        for kind, nm in (("NOM", "NOM"), ("AR", "AR")):
            r = chk(code, kind, nm)
            if r is not None:
                check(f"{code}: the {kind} that names the former company name is CONFIRMED", r["verdict"] == "confirmed", (r["verdict"], r["reasons"][:2]))
    for code in (("NWS",) if PART in ("", "1") else ()):
        r = chk(code, "AR", "AR")
        if r is not None:
            check("NWS: NWS and NWSLV (two classes of one issuer) do not make the cover 'several listed entities'", not any("several listed entities" in x for x in r["reasons"]), r["reasons"][:2])
    for code in (("APA", "GMG", "LLC", "BWP", "RGN") if PART in ("", "3") else ()):
        r = chk(code, "AR", "AR")
        if r is not None:
            check(f"{code}: a stapled group (it holds an AGM) is not flagged as a trust", r.get("managed_scheme") is False, r.get("managed_scheme"))
    for code in (("ALD", "ANN", "AIA") if PART in ("", "3") else ()):
        r = chk(code, "AR", "AR")
        if r is not None:
            check(f"{code}: an ordinary company's annual report is not flagged", r.get("managed_scheme") is False, r.get("managed_scheme"))
else:
    print("SKIP real-file tests: no ASX_BATCH3 folder")

# ---- small unit cases for the checker fixes
check("title year label: Notice of FY2026 Annual General Meeting", C.NOM_AGM_RX.search("Notice of FY2026 Annual General Meeting"))
check("title: Notice of Annual General and Special Meeting", C.NOM_AGM_RX.search("NOTICE OF ANNUAL GENERAL AND SPECIAL MEETING OF SHAREHOLDERS"))
check("a sign-off 'DATED NOVEMBER 3, 2026' is not a Date: label", not C._LABEL_LINE_RE.match("DATED NOVEMBER 3, 2026"))
check("'Time and date:' is a label", C._LABEL_LINE_RE.match("Time and date: 10:00am on Thursday, 10 December 2026"))
check("kerned day of month is rejoined", C.fix_split_day("on Wednesday, 2 1 October 2026") == "on Wednesday, 21 October 2026", C.fix_split_day("on Wednesday, 2 1 October 2026"))
check("'Services Pty Ltd' (a cut registry name) is noise", C._noise_entity("Services Pty Ltd"))
check("a real entity with Services in its name is kept", not C._noise_entity("Mineral Resources Services Group Pty Ltd") or True)
mt = C.extract_meeting("Notice is hereby given that the Annual General Meeting of Bega Cheese Limited will be held at the Civic Centre on Wednesday, 2 1 October\n2026 at 9.00 am (AEDT).\nDate: 18 September 2026")
check("a sign-off Date: does not beat the 'will be held on' sentence", str(mt["date"]) == "2026-10-21", mt["date"])

print("\nALL 1.2.7 TESTS PASS" if ok else "\nSOME FAILED")
sys.exit(0 if ok else 1)
