import sys, os, types, tempfile, pathlib, shutil
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asx_source_finder as F
KG = pathlib.Path(os.environ.get("KNOWN_GOOD", "/mnt/user-data/uploads/ORG_SDK_Test/reference/known_good"))
def rd(c,k): return (KG/c/f"{c}_2026_{k}.pdf").read_bytes()
ok=True
def check(n,c,d=""):
    global ok; ok&=bool(c); print(("PASS " if c else "FAIL ")+n, d)

class Fake:
    def __init__(s, anns, pdfs, valid=True): s.anns=anns; s.pdfs=pdfs; s.valid=valid; s.fetched=[]
    def search_announcements(s,code,y): return s.anns.get((code,y),[])
    def verify_asx_code(s,code,y): return s.valid
    def fetch_pdf_bytes(s,u): s.fetched.append(u); return s.pdfs.get(u)
def ann(h,url,size=1_000_000): return {"headline":h,"url":url,"reported_size_bytes":size}

def run(code, anns, pdfs, opts=None, start=2026, end=2026, valid=True):
    d=pathlib.Path(tempfile.mkdtemp()); logs=[]
    eng=F.SourceFinder(d, opts or F.Options(), log=lambda m,l="info": logs.append((l,m)))
    eng.client=Fake(anns,pdfs,valid)
    reps=eng.run([code],start,end)
    return eng,reps[0],d,logs

# 1) good run: GYG AR/CGS/NOM all confirmed, report written
gyg_ar,gyg_cgs,gyg_nom=rd("GYG","AR"),rd("GYG","CGS"),rd("GYG","NOM")
anns={("GYG",2026):[ann("Annual Report 2026","http://t/ar",20_000_000),ann("Corporate Governance Statement","http://t/cgs"),ann("Notice of Annual General Meeting","http://t/nom")]}
eng,rep,d,lg=run("GYG",anns,{"http://t/ar":gyg_ar,"http://t/cgs":gyg_cgs,"http://t/nom":gyg_nom})
v={x["kind"]:x["verdict"] for x in rep["docs"] if x["kind"] in ("AR","CGS","NOM")}   # VI is not identity-checked
check("1 all three confirmed", v=={"AR":"confirmed","CGS":"confirmed","NOM":"confirmed"}, v)
check("1 files + report exist", all((d/f).exists() for f in ("GYG_2026_AR.pdf","GYG_2026_CGS.pdf","GYG_2026_NOM.pdf","GYG_source_report.txt")))
check("1 no HIGH concerns", not [c for c in rep["concerns"] if c[0]=="HIGH"], rep["concerns"][:4])
check("1 work dir cleaned", not (d/"_work").exists())

# 2) wrong document first (LYL's AR offered first for GYG): rejected, next candidate accepted
lyl_ar=rd("LYL","AR")
anns={("GYG",2026):[ann("Annual Report 2026 (wrong)","http://t/lyl",30_000_000),ann("Annual Report 2026","http://t/ar",20_000_000)]}
eng,rep,d,lg=run("GYG",anns,{"http://t/lyl":lyl_ar,"http://t/ar":gyg_ar},F.Options(cgs=False,nom=False))
ar=[x for x in rep["docs"] if x["kind"]=="AR"][0]
tr=rep["trials"]["AR 2026"]
check("2 wrong doc rejected, right doc saved", ar["verdict"]=="confirmed" and len(tr)==2 and tr[0]["outcome"].startswith(("WRONG","SUSPECT")), [t["outcome"][:60] for t in tr])
check("2 saved file is GYG's", (d/"GYG_2026_AR.pdf").read_bytes()==gyg_ar)

# 3) only a wrong document available: saved but flagged HIGH
eng,rep,d,lg=run("GYG",{("GYG",2026):[ann("Annual Report 2026","http://t/lyl",30_000_000)]},{"http://t/lyl":lyl_ar},F.Options(cgs=False,nom=False))
ar=[x for x in rep["docs"] if x["kind"]=="AR"][0]
check("3 only-wrong: NOT saved as the AR (kept in _review), flagged HIGH", ar["verdict"]=="wrong" and ar["status"]=="review" and not (d/"GYG_2026_AR.pdf").exists() and (d/"_review"/"GYG_2026_AR.pdf").exists() and any(c[0]=="HIGH" for c in rep["concerns"]), (ar["status"],rep["concerns"][:2]))

# 4) missing docs + invalid code
eng,rep,d,lg=run("GYG",{("GYG",2026):[]},{})
check("4 missing: 3 MISSING docs, HIGH concerns for AR and NOM", sum(1 for x in rep["docs"] if x["status"]=="missing" and x["kind"]!="VI")==3 and sum(1 for c in rep["concerns"] if c[0]=="HIGH")>=2, [c[1][:40] for c in rep["concerns"][:4]])
eng,rep,d,lg=run("ZZZ9",{}, {}, valid=False)
check("4 invalid code", rep["valid_code"] is False and rep["concerns"][0][0]=="HIGH" and (d/"ZZZ9_source_report.txt").exists())

# 5) fallback AR case saved under flagged name
anns={("GYG",2026):[ann("Appendix 4E and Full Year Report","http://t/fb",5_000_000)]}
eng,rep,d,lg=run("GYG",anns,{"http://t/fb":gyg_ar},F.Options(cgs=False,nom=False))
fn=[x for x in rep["docs"] if x["kind"]=="AR"][0]
check("5 fallback AR file name carries case and is flagged", fn["fallback"] and fn["file"]=="GYG_2026_AR_appendix_4e.pdf" and (d/fn["file"]).exists(), fn["file"])

# 6) NOM: prior-year notice only (blank PDF, year only in headline) -> saved under ITS year, never as the target year
import io, pypdf
w=pypdf.PdfWriter(); w.add_blank_page(width=200,height=200); b=io.BytesIO(); w.write(b); blank=b.getvalue()
anns={("GYG",2026):[],("GYG",2025):[ann("2025 Notice of Annual General Meeting","http://t/old",1_000_000)]}
eng,rep,d,lg=run("GYG",anns,{"http://t/old":blank},F.Options(ar=False,cgs=False))
nm=[x for x in rep["docs"] if x["kind"]=="NOM"][0]
check("6 prior-year NOM saved as 2025 and flagged, no 2026 file", nm["file"]=="GYG_2025_NOM.pdf" and nm["fallback"] and not (d/"GYG_2026_NOM.pdf").exists() and any("FALLBACK" in c[1] for c in rep["concerns"]), (nm["file"],nm["fallback"]))

# 7) checking off: first valid accepted, verdict None
eng,rep,d,lg=run("GYG",{("GYG",2026):[ann("Annual Report 2026","http://t/lyl",30_000_000)]},{"http://t/lyl":lyl_ar},F.Options(cgs=False,nom=False,check=False))
ar=[x for x in rep["docs"] if x["kind"]=="AR"][0]
check("7 check off: accepted unchecked", ar["verdict"] is None and ar["status"]=="saved")

# 8) skip_existing: existing file checked, not downloaded
d=pathlib.Path(tempfile.mkdtemp()); (d/"GYG_2026_NOM.pdf").write_bytes(gyg_nom)
eng=F.SourceFinder(d,F.Options(ar=False,cgs=False),log=lambda *a:None); eng.client=Fake({("GYG",2026):[ann("Notice of AGM","http://t/nom")]},{"http://t/nom":gyg_nom})
rep=eng.run(["GYG"],2026,2026)[0]
check("8 existing file checked, nothing fetched", rep["docs"][0]["status"]=="existing" and rep["docs"][0]["verdict"]=="confirmed" and eng.client.fetched==[], rep["docs"][0]["verdict"])

# 9) CLI-free text report content
txt=run("GYG",{("GYG",2026):[ann("Annual Report 2026","http://t/ar",20_000_000)]},{"http://t/ar":gyg_ar},F.Options(cgs=False,nom=False))[1]["text"]
check("9 report has the sections", all(s in txt for s in ("SUMMARY:","DOCUMENTS","CONCERNS","HOW EACH DOCUMENT WAS CHOSEN")))
print(txt)
print("ALL PASS" if ok else "SOME FAILED")
