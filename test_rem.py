"""Tests for the remuneration-report follow-up, the widened headings and the JSON report.
Needs reportlab to build the small synthetic PDFs (pip install reportlab); nothing else is downloaded."""
import sys, os, json, pathlib, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asx_source_finder as F
try:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
except Exception:
    print("reportlab not installed: skipping (pip install reportlab)")
    sys.exit(0)

ok = True
def check(n, c, d=""):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + n, d)

CODE = "GYG"
ctx = F.CS.build_abn_context(CODE, None, None, [], F.find_registry() or "none", str(F.app_dir()))
NAME = ctx.get("company_name") or "Guzman y Gomez Limited"
FILL = ["Lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt."] * 12
TMP = pathlib.Path(tempfile.mkdtemp())

def make(name, pages):
    p = TMP / name
    c = canvas.Canvas(str(p), pagesize=A4)
    for lines in pages:
        y = 800
        for ln in lines:
            c.drawString(50, y, ln); y -= 18
        c.showPage()
    c.save()
    return p.read_bytes()

def ar(heading=None, contents_rem=None, note=None):
    pages = [[NAME, "Annual Report", "for the year ended 30 June 2026"]]
    ct = ["Contents", "Chair's letter 2", "Directors' Report 4", "Financial Report 20"] + ([contents_rem] if contents_rem else [])
    pages.append(ct)
    pages += [[NAME, "Annual Report 2026"] + FILL for _ in range(3, 45)]
    if heading:
        pages[12] = [heading, "The directors present the report for the year ended 30 June 2026."] + FILL[:8]
    if note:
        pages[8] = ["Governance", note] + FILL[:6]
    return make("ar.pdf", pages)

def rem_doc():
    return make("rem.pdf", [[NAME, "Remuneration Report", "for the year ended 30 June 2026"] + FILL[:6]] + [[NAME] + FILL] * 5)

def wrong_doc():
    return make("wrong.pdf", [[NAME, "Notice of Annual General Meeting", "for the year ended 30 June 2026"] + FILL[:6]] + [[NAME] + FILL] * 5)

class Fake:
    def __init__(s, anns, pdfs): s.anns, s.pdfs, s.fetched = anns, pdfs, []
    def search_announcements(s, code, y): return s.anns.get((code, y), [])
    def verify_asx_code(s, code, y): return True
    def fetch_pdf_bytes(s, u): s.fetched.append(u); return s.pdfs.get(u)

def ann(h, url, size=3_000_000): return {"headline": h, "url": url, "reported_size_bytes": size}

def run(anns, pdfs, **opt):
    d = pathlib.Path(tempfile.mkdtemp())
    eng = F.SourceFinder(d, F.Options(cgs=False, nom=False, vi=False, verify_pdfs=False, **opt), log=lambda m, l="info": None)
    eng.client = Fake(anns, pdfs)
    rep = eng.run([CODE], 2026, 2026)[0]
    return eng, rep, d

AR_ANN = ann("Annual Report 2026", "http://t/ar", 20_000_000)
REM_ANN = ann("Remuneration Report 2026", "http://t/rem")

# A) rem not in the AR, a separate REM announcement exists -> REM found and confirmed
eng, rep, d = run({(CODE, 2026): [AR_ANN, REM_ANN]}, {"http://t/ar": ar(), "http://t/rem": rem_doc()})
kinds = {x["kind"]: x for x in rep["docs"]}
check("A REM searched and confirmed", "REM" in kinds and kinds["REM"]["verdict"] == "confirmed" and (d / f"{CODE}_2026_REM.pdf").exists(), kinds.get("REM", {}).get("verdict"))
check("A no HIGH concern, one LOW about the separate report", not [c for c in rep["concerns"] if c[0] == "HIGH"] and any("separate remuneration report was found" in c[1] for c in rep["concerns"]), rep["concerns"][:3])
js = json.loads((d / f"{CODE}_source_report.json").read_text(encoding="utf-8"))
check("A json written, no follow-up needed", js["schema_version"] == 1 and js["needs_follow_up"] == [], js["needs_follow_up"])
check("A json carries candidate URLs", any(t.get("url") for doc in js["documents"] for t in doc["candidates_tried"]))

# B) rem not in the AR and no REM announcement -> REM missing, HIGH, follow-up item
eng, rep, d = run({(CODE, 2026): [AR_ANN]}, {"http://t/ar": ar()})
rem = [x for x in rep["docs"] if x["kind"] == "REM"]
check("B REM recorded as missing", rem and rem[0]["status"] == "missing")
check("B HIGH concern for the meeting year", any(c[0] == "HIGH" and "MISSING REM 2026" in c[1] for c in rep["concerns"]), [c for c in rep["concerns"] if "REM" in c[1]][:1])
js = json.loads((d / f"{CODE}_source_report.json").read_text(encoding="utf-8"))
check("B follow-up lists remuneration_report_missing", [f["issue"] for f in js["needs_follow_up"]] == ["remuneration_report_missing"], js["needs_follow_up"])

# B2) AR says the report is published separately -> evidence appears in the concern
eng, rep, d = run({(CODE, 2026): [AR_ANN]}, {"http://t/ar": ar(note="The Remuneration Report is published separately and is available on our website at www.example.com.au.")})
check("B2 separate-publication evidence quoted", any("published separately" in c[1] for c in rep["concerns"] if "REM" in c[1]), [c[1][:160] for c in rep["concerns"] if "REM" in c[1]][:1])

# C) heading found by scan (UK-style name) -> no REM search, LOW concern only
for head in ("Directors' Remuneration Report", "Remuneration Committee Report", "Compensation Discussion and Analysis", "Report on Directors' Remuneration"):
    eng, rep, d = run({(CODE, 2026): [AR_ANN, REM_ANN]}, {"http://t/ar": ar(heading=head), "http://t/rem": rem_doc()})
    check(f"C '{head}' located by scan, no REM search", not [x for x in rep["docs"] if x["kind"] == "REM"] and "http://t/rem" not in eng.client.fetched
          and any("found by scanning" in c[1] for c in rep["concerns"]))

# D) contents page lists it -> nothing raised
eng, rep, d = run({(CODE, 2026): [AR_ANN, REM_ANN]}, {"http://t/ar": ar(heading="Remuneration Report", contents_rem="Remuneration Report 12"), "http://t/rem": rem_doc()})
check("D contents-listed: no REM search, no remuneration concern", "http://t/rem" not in eng.client.fetched and not [c for c in rep["concerns"] if c[0] != "LOW" or "separate remuneration" in c[1] or "not found in this" in c[1] or "scanning" in c[1]], rep["concerns"][:3])

# E) REM option off -> HIGH 'search not run' and a follow-up item
eng, rep, d = run({(CODE, 2026): [AR_ANN, REM_ANN]}, {"http://t/ar": ar(), "http://t/rem": rem_doc()}, rem=False)
js = json.loads((d / f"{CODE}_source_report.json").read_text(encoding="utf-8"))
check("E option off: not searched, HIGH concern, follow-up remuneration_report_not_located",
      "http://t/rem" not in eng.client.fetched and any(c[0] == "HIGH" and "not run" in c[1] for c in rep["concerns"])
      and [f["issue"] for f in js["needs_follow_up"]] == ["remuneration_report_not_located"], js["needs_follow_up"])

# F) a wrong document offered as the remuneration report -> suspect, kept, follow-up 'suspect'
eng, rep, d = run({(CODE, 2026): [AR_ANN, REM_ANN]}, {"http://t/ar": ar(), "http://t/rem": wrong_doc()})
js = json.loads((d / f"{CODE}_source_report.json").read_text(encoding="utf-8"))
check("F wrong REM candidate flagged for follow-up", any(f["kind"] == "REM" and f["issue"] in ("suspect", "wrong") for f in js["needs_follow_up"]), js["needs_follow_up"])

# G) candidate filtering
check("G headline filter", F.is_rem_report("Remuneration Report") and F.is_rem_report("Management Information Circular")
      and not F.is_rem_report("Annual Report incl Remuneration Report") and not F.is_rem_report("Notice of AGM and Remuneration Report")
      and not F.is_rem_report("Appendix 4G"))
eng, rep, d = run({(CODE, 2026): [AR_ANN, ann("Remuneration Report 2026", "http://t/ar")]}, {"http://t/ar": ar()})
check("G the AR's own URL is not offered again as a REM", [x for x in rep["docs"] if x["kind"] == "REM"][0]["status"] == "missing")

# H) the exceptional-companies list is gone
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "asx_source_finder.py"), encoding="utf-8").read()
check("H no exceptional-companies list or wording", "EXCEPTIONAL" not in src.upper() and "original program treated" not in src)

# I) checker: REM kind and widened headings (direct)
CS = F.CS
cr = CS.check_file(str(TMP / "rem.pdf"), "REM", CODE, 2026, NAME, 6, False, F.pypdf, ctx) if (TMP / "rem.pdf").exists() else None
check("I checker REM kind confirms a remuneration report", cr and cr["verdict"] == "confirmed", cr and cr["reasons"][:1])

print("\nALL PASS" if ok else "\nSOME FAILED")
if __name__ == "__main__":
    sys.exit(0 if ok else 1)
