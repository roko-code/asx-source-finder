"""Tests for per-company folders (v1.2). Needs reportlab; nothing is downloaded."""
import sys, os, json, pathlib, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_rem as T          # reuses the synthetic PDFs and Fake client (its own tests run on import)
F = T.F
ok = True
def check(n, c, d=""):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + "[folders] " + n, d)

def go(base, **o):
    eng = F.SourceFinder(base, F.Options(cgs=False, nom=False, vi=False, verify_pdfs=False, **o), log=lambda m, l="info": None)
    eng.client = T.Fake({(T.CODE, 2026): [T.AR_ANN]}, {"http://t/ar": T.ar(heading="Remuneration Report")})
    return eng, eng.run([T.CODE], 2026, 2026)[0]

# 1 on: files, txt and json report all go to <base>\<CODE>\
b = pathlib.Path(tempfile.mkdtemp()); eng, rep = go(b, company_folders=True)
sub = b / T.CODE
check("1 AR in <base>/<CODE>", (sub / f"{T.CODE}_2026_AR.pdf").exists() and not (b / f"{T.CODE}_2026_AR.pdf").exists())
check("1 reports in company folder", (sub / f"{T.CODE}_source_report.txt").exists() and (sub / f"{T.CODE}_source_report.json").exists())
check("1 json run.folder is the company folder", json.loads((sub / f"{T.CODE}_source_report.json").read_text(encoding="utf-8"))["run"]["folder"] == str(sub))
check("1 download_dir restored to base after run", eng.download_dir == b)
# 2 off (default): flat
b = pathlib.Path(tempfile.mkdtemp()); eng, rep = go(b)
check("2 flat when off", (b / f"{T.CODE}_2026_AR.pdf").exists() and not (b / T.CODE).exists())
# 3 base already named for the code: no GYG\GYG
b = pathlib.Path(tempfile.mkdtemp()) / T.CODE; b.mkdir(); eng, rep = go(b, company_folders=True)
check("3 no double folder", (b / f"{T.CODE}_2026_AR.pdf").exists() and not (b / T.CODE).exists())
# 4 legacy flat files already present: keep using the flat folder (no split, no re-download)
b = pathlib.Path(tempfile.mkdtemp()); (b / f"{T.CODE}_2026_AR.pdf").write_bytes(T.ar(heading="Remuneration Report"))
eng, rep = go(b, company_folders=True)
check("4 legacy flat folder reused", not (b / T.CODE).exists() and (b / f"{T.CODE}_source_report.txt").exists())
# 5 invalid code: report in base, no empty company folder
class Bad(T.Fake):
    def verify_asx_code(s, c, y): return False
b = pathlib.Path(tempfile.mkdtemp())
eng = F.SourceFinder(b, F.Options(cgs=False, nom=False, vi=False, verify_pdfs=False, company_folders=True), log=lambda m, l="info": None)
eng.client = Bad({}, {}); eng.run(["ZZZ"], 2026, 2026)
check("5 bad code: no ZZZ folder", not (b / "ZZZ").exists() and (b / "ZZZ_source_report.txt").exists())
# 6 two companies, separate folders (identity checking off: LYL is given GYG's PDF, and a WRONG one is no longer saved under its name)
b = pathlib.Path(tempfile.mkdtemp())
eng = F.SourceFinder(b, F.Options(cgs=False, nom=False, vi=False, verify_pdfs=False, check=False, company_folders=True), log=lambda m, l="info": None)
eng.client = T.Fake({("GYG", 2026): [T.AR_ANN], ("LYL", 2026): [T.AR_ANN]}, {"http://t/ar": T.ar(heading="Remuneration Report")})
eng.run(["GYG", "LYL"], 2026, 2026)
check("6 two company folders", (b / "GYG" / "GYG_2026_AR.pdf").exists() and (b / "LYL" / "LYL_2026_AR.pdf").exists() and not list(b.glob("*.pdf")))
print("ALL FOLDER TESTS PASS" if ok else "SOME FOLDER TESTS FAILED"); sys.exit(0 if ok else 1)
