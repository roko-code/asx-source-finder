import sys, os, tempfile, pathlib, csv, io, contextlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asx_source_finder as F, run_batch as B
KG = pathlib.Path(os.environ.get("KNOWN_GOOD", "/mnt/user-data/uploads/ORG_SDK_Test/reference/known_good"))
def rd(c,k): return (KG/c/f"{c}_2026_{k}.pdf").read_bytes()
ok=True
def check(n,c,d=""):
    global ok; ok&=bool(c); print(("PASS " if c else "FAIL ")+n, d)
def ann(h,url,size=1_000_000): return {"headline":h,"url":url,"reported_size_bytes":size}
PDFS={"http://t/gar":rd("GYG","AR"),"http://t/gcgs":rd("GYG","CGS"),"http://t/gnom":rd("GYG","NOM"),"http://t/lar":rd("LYL","AR")}
ANNS={("GYG",2026):[ann("Annual Report 2026","http://t/gar",20_000_000),ann("Corporate Governance Statement","http://t/gcgs"),ann("Notice of Annual General Meeting","http://t/gnom")],
      ("LYL",2026):[ann("Annual Report 2026","http://t/lar",20_000_000)]}
class Fake:
    up=True
    def __init__(s): s.searched=[]
    def search_announcements(s,c,y): s.searched.append(c); return ANNS.get((c,y),[])
    def verify_asx_code(s,c,y):
        if not Fake.up: return False
        return c in ("BHP","GYG","LYL")
    def fetch_pdf_bytes(s,u): return PDFS.get(u)
def go(args, up=True):
    Fake.up=up; out=io.StringIO(); f=Fake()
    with contextlib.redirect_stdout(out):
        rc=B.main(args, client_factory=lambda: f)
    return rc, out.getvalue(), f
d=pathlib.Path(tempfile.mkdtemp())
base=["--dir",str(d),"--year","2026","--delay","0","--codes","GYG,LYL,ZZZ,NWSLV"]
rc,out,f=go(base)
check("1 exit 0", rc==0, out[-200:])
check("1 searched the three 4-letter codes, not NWSLV", f.searched.count("GYG")>=1 and "NWSLV" not in f.searched, f.searched[:6])
rows=list(csv.DictReader(open(d/"_batch_summary_2026.csv",encoding="utf-8-sig")))
g={r["code"]:r for r in rows}
check("2 three rows", set(g)=={"GYG","LYL","ZZZ"}, list(g))
check("2 GYG OK", g["GYG"]["grade"]=="OK" and g["GYG"]["AR"]=="OK" and g["GYG"]["NOM"]=="OK", g["GYG"])
check("2 LYL PROBLEM (NOM missing)", g["LYL"]["grade"]=="PROBLEM" and g["LYL"]["NOM"]=="MISSING", g["LYL"])
check("2 ZZZ PROBLEM no data", g["ZZZ"]["grade"]=="PROBLEM" and "NO_ASX_DATA" in g["ZZZ"]["issues"], g["ZZZ"])
check("3 txt summary written", "PROBLEM COMPANIES" in (d/"_batch_summary_2026.txt").read_text(encoding="utf-8"))
# resume: nothing searched again
rc,out,f=go(base)
check("4 resume skips done companies", [c for c in f.searched if c!="BHP"]==[], f.searched)
# redo
rc,out,f=go(base+["--redo","--limit","1"])
check("5 redo searches again", "GYG" in f.searched, f.searched)
# summary only needs no client
rc,out,f=go(["--dir",str(d),"--year","2026","--summary-only","--codes","GYG,LYL"])
check("6 summary-only", rc==0 and f.searched==[] and "OK " in out, out[:120])
# offline at start
d2=pathlib.Path(tempfile.mkdtemp())
rc,out,f=go(["--dir",str(d2),"--year","2026","--codes","GYG"],up=False)
check("7 offline at start refuses", rc==3 and not (d2/"GYG").exists(), out[:150])
# internet drops mid-run: ZZZ-like invalid result must not be recorded
d3=pathlib.Path(tempfile.mkdtemp())
class Drop(Fake):
    def search_announcements(s,c,y):
        r=super().search_announcements(c,y)
        if c=="GYG": Fake.up=False
        return r
Fake.up=True; out=io.StringIO()
with contextlib.redirect_stdout(out):
    rc=B.main(["--dir",str(d3),"--year","2026","--delay","0","--codes","GYG,LYL,GYG"],client_factory=lambda: Drop())
txt=out.getvalue()
check("8 drop mid-run: stops with message", "can no longer be reached" in txt, txt[-250:])
check("8 LYL not recorded as 'no ASX data'", B.report_json(d3,"LYL") is None)
# top list
import argparse
a=argparse.Namespace(codes=None,top=300,start_at=1,limit=0)
codes,by,rank,skipped=B.pick_companies(a)
check("9 top300: 298 codes + 2 skipped 5-letter", len(codes)+len(skipped)==300 and set(skipped)=={"NWSLV","SGLLV"} and codes[0]=="CBA", (len(codes),skipped))
print("ALL BATCH TESTS PASS" if ok else "SOME BATCH TESTS FAILED")
