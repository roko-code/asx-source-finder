import sys, os, types, tempfile, pathlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asx_source_finder as F
html='''<div class="voting-intentions"><a href="/v/2026.pdf">2026 Voting Intentions</a><a href="/v/2025.pdf">2025 Voting Intentions</a><a href="/v/2021.pdf">2021 Voting Intentions</a><a href="/v/2020.pdf">2020 Voting Intentions</a><a href="/v/2019.pdf">2019 Voting Intentions</a></div>
<div class="meeting-reports"><a href="/m/2024.pdf">2024 AGM</a><a href="/m/2022e.pdf">2022 EGM</a></div>'''
class R:
    def __init__(s,code,text="",content=b""): s.status_code=code; s.text=text; s.content=content
class Sess:
    def get(s,url,**k):
        if url.endswith("/company/org/"): return R(200,html)
        return R(200,"",b"%PDF-1.4 fake")
class C:
    session=Sess()
    def verify_asx_code(s,c,y): return True
    def search_announcements(s,c,y): return []
    def fetch_pdf_bytes(s,u): return None
d=pathlib.Path(tempfile.mkdtemp())
eng=F.SourceFinder(d,F.Options(ar=False,cgs=False,nom=False),log=lambda *a:None); eng.client=C()
rep=eng.run(["ORG"],2026,2026)[0]
files=sorted(p.name for p in (d/"vi_reports").glob("*.pdf"))
print(files); print([ (x["kind"],x["status"],x["file"]) for x in rep["docs"]])
assert F.Options().vi is True
assert files==["ORG_2021_VIR.pdf","ORG_2022_EGM.pdf","ORG_2024_AGM.pdf","ORG_2025_VIR.pdf"], files  # 5 years before 2026; not 2026, not 2020 or earlier
print("OK")
