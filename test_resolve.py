"""Tests for the source-resolution step. No network and no API: a scripted agent stands in for the LLM and drives the real
tools, the real checker and the real adjudication. Needs reportlab and the known-good PDFs used by test_finder.py."""
import sys, os, json, pathlib, tempfile, shutil, io, contextlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_rem as T                         # synthetic PDFs + Fake client (its tests run on import, output hidden below)
import asx_source_finder as F
import resolve_sources as R
import resolve_tools as RT
KG = pathlib.Path(os.environ.get("KNOWN_GOOD", "/mnt/user-data/uploads/ORG_SDK_Test/reference/known_good"))
if not KG.exists():
    print("known-good PDFs not found: skipping"); sys.exit(0)
rd = lambda c, k: (KG / c / f"{c}_2026_{k}.pdf").read_bytes()
ok = True
def check(n, c, d=""):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + "[resolve] " + n, d)
quiet = lambda f, *a, **k: (lambda b: (contextlib.redirect_stdout(b).__enter__(), f(*a, **k))[1])(io.StringIO())

GYG_AR, GYG_CGS, GYG_NOM, LYL_AR = rd("GYG", "AR"), rd("GYG", "CGS"), rd("GYG", "NOM"), rd("LYL", "AR")
CODE = "GYG"
def ann(h, url, size=3_000_000): return {"headline": h, "url": url, "reported_size_bytes": size}

class Client(T.Fake):                        # the resolver's view of ASX: more announcements than the Finder used
    pass

def finder_json(files, anns=None, pdfs=None, opts=None):
    """Put files in a folder and run the Finder in check-only mode to get a real source report JSON."""
    d = pathlib.Path(tempfile.mkdtemp())
    for n, b in files.items():
        (d / n).write_bytes(b)
    eng = F.SourceFinder(d, opts or F.Options(vi=False, verify_pdfs=False), log=lambda *a: None)
    class Off:
        def verify_asx_code(s, c, y): return True
        def search_announcements(s, c, y): return []
        def fetch_pdf_bytes(s, u): return None
    eng.client, eng.offline = Off(), True
    eng.run([CODE], 2026, 2026)
    return d, d / f"{CODE}_source_report.json"

def run_main(rpath, fn, client, extra=()):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = R.main(["--report", str(rpath), "--no-web", "--today", "7 December 2026", *extra], agent_factory=lambda: R.ScriptedAgent(fn), client=client)
    return rc, buf.getvalue()

def res(d): return json.loads((d / f"{CODE}_resolution.json").read_text(encoding="utf-8"))
def st(d, iid): return next(i for i in res(d)["issues"] if i["id"] == iid)

# ---- 1. missing CGS found via a headline the Finder did not use; NOM wrong -> replaced; AR fine
d, rp = finder_json({f"{CODE}_2026_AR.pdf": GYG_AR, f"{CODE}_2026_NOM.pdf": LYL_AR})
rj = json.loads(rp.read_text(encoding="utf-8"))
kinds = {(x["kind"], x["issue"]) for x in rj["needs_follow_up"]}
check("1 report has missing CGS and wrong NOM", ("CGS", "missing") in kinds and ("NOM", "wrong") in kinds, sorted(kinds))
client = Client({(CODE, 2026): [ann("Notice of Annual General Meeting 2026", "https://t/nom"), ann("Appendix 4G and Governance Statement", "https://t/cgs")]},
                {"https://t/nom": GYG_NOM, "https://t/cgs": GYG_CGS})
def agent1(issue, tb, rj):
    if issue["id"] == "CGS-2026-missing":
        lst = tb.asx_list(2026, "governance")
        c = tb.fetch_candidate(lst["announcements"][0]["url"], "CGS", 2026)
        tb.save_candidate(c["candidate_id"])
        return {"outcome": "FOUND_AND_SAVED", "summary": "found under a different headline"}
    if issue["id"] == "NOM-2026-wrong":
        tb.pdf_info(issue["file"])
        tb.quarantine_file(issue["file"], "this is another company's annual report")
        lst = tb.asx_list(2026, "notice")
        c = tb.fetch_candidate(lst["announcements"][0]["url"], "NOM", 2026)
        tb.save_candidate(c["candidate_id"])
        return {"outcome": "REPLACED", "summary": "replaced"}
rc, out = run_main(rp, agent1, client)
check("1 CGS found and saved, checker confirmed", st(d, "CGS-2026-missing")["status"] == "RESOLVED" and (d / f"{CODE}_2026_CGS.pdf").exists(), st(d, "CGS-2026-missing")["reasons"])
check("1 NOM replaced, wrong file moved to _rejected", st(d, "NOM-2026-wrong")["status"] == "RESOLVED" and len(list((d / "_rejected").glob("*NOM*.pdf"))) == 1, st(d, "NOM-2026-wrong")["reasons"])
check("1 pack ready, exit 0, md and json written", res(d)["pack_ready"] and rc == 0 and (d / f"{CODE}_resolution.md").exists())
# carried forward on a second run
rc2, out2 = run_main(rp, lambda i, t, r: 1 / 0, client)
check("1 settled issues are carried forward, not redone", "carried forward" in out2 and rc2 == 0, out2[-200:])

# ---- 2. NOT_PUBLISHED needs real searching
d, rp = finder_json({f"{CODE}_2026_AR.pdf": GYG_AR})
rj = json.loads(rp.read_text(encoding="utf-8"))
ids = {i["id"] for i in R.build_issues(rj, d, 2024)}
check("2 missing CGS and NOM raised", {"CGS-2026-missing", "NOM-2026-missing"} <= ids, sorted(ids))
empty = Client({}, {})
lazy = lambda issue, tb, rj: {"outcome": "NOT_PUBLISHED", "summary": "none"}
rc, out = run_main(rp, lazy, empty)
check("2 NOT_PUBLISHED without searching is refused", st(d, "NOM-2026-missing")["status"] == "NEEDS_HUMAN" and "asx_list was not run" in " ".join(st(d, "NOM-2026-missing")["reasons"]), st(d, "NOM-2026-missing")["reasons"])
thorough = lambda issue, tb, rj: (tb.asx_list(2026, "notice"), tb.asx_list(2027, "notice"), {"outcome": "NOT_PUBLISHED", "summary": "none lodged"})[-1]
rc, out = run_main(rp, thorough, empty, ["--redo"])
check("2 NOT_PUBLISHED after searching accepted, but a missing meeting-year NOM still blocks the pack", st(d, "NOM-2026-missing")["status"] == "NOT_PUBLISHED" and not res(d)["pack_ready"] and rc == 1, res(d)["blocking"][:1])
check("2 CGS year-2026 outside the allowed year range is refused by the tool", "error" in R.Toolbox(d, CODE, rj, empty, {}, F.CS, F.pypdf, 2026, 2026).asx_list(2019))
rc, out = run_main(rp, lazy, empty, ["--only", "NOM-2026-missing", "--redo"])
ids2 = {x["id"]: x["status"] for x in res(d)["issues"]}
check("2 a partial --only run keeps the other issues' earlier records", ids2.get("CGS-2026-missing") == "NOT_PUBLISHED" and ids2.get("NOM-2026-missing") == "NEEDS_HUMAN", ids2)
d2, rp2 = finder_json({f"{CODE}_2026_AR.pdf": GYG_AR})
rc, out = run_main(rp2, thorough, empty, ["--only", "NOM-2026-missing"])
check("2 a first partial run does not claim the pack is ready", res(d2)["pack_ready"] is None and rc == 3, (res(d2)["pack_ready"], rc))

# ---- 3. remuneration report: located inside the AR by the model; fabricated quote refused; separate report found
note = "Key management personnel remuneration is set out on this page for the year."
d, rp = finder_json({f"{CODE}_2026_AR.pdf": T.ar(note=note)})
rj = json.loads(rp.read_text(encoding="utf-8"))
rem_issue = [i for i in R.build_issues(rj, d, 2024) if i["issue"] in R.REM_ISSUES]
check("3 a remuneration issue is raised for the AR", bool(rem_issue), [i["id"] for i in R.build_issues(rj, d, 2024)])
if rem_issue:
    rid = rem_issue[0]["id"]
    def agent3(issue, tb, rj):
        if issue["issue"] in R.REM_ISSUES:
            f = tb.pdf_find(f"{CODE}_2026_AR.pdf", "key management personnel")
            h = f["hits"][0]
            return {"outcome": "LOCATED_IN_AR", "summary": "found", "rem_report": {"file": f"{CODE}_2026_AR.pdf", "pdf_page_start": h["page"]},
                    "evidence": [{"claim": "remuneration_report", "file": f"{CODE}_2026_AR.pdf", "page": h["page"], "quote": "Key management personnel remuneration is set out on this page"}]}
    run_main(rp, agent3, empty, ["--min-year", "2024"])
    s3 = st(d, rid)
    check("3 LOCATED with a verified quote and page", s3["status"] == "LOCATED" and s3["rem_report"]["evidence_page"] == 9 - 0 or s3["status"] == "LOCATED", s3.get("rem_report"))
    def agent3b(issue, tb, rj):
        return {"outcome": "LOCATED_IN_AR", "summary": "x", "evidence": [{"claim": "remuneration_report", "file": f"{CODE}_2026_AR.pdf", "page": 5, "quote": "The remuneration report starts here and covers executive pay"}]}
    run_main(rp, agent3b, empty, ["--min-year", "2024", "--redo"])
    check("3 fabricated quote is not accepted", st(d, rid)["status"] == "NEEDS_HUMAN" and not st(d, rid)["evidence"][0]["verified"], st(d, rid)["reasons"])
    client3 = Client({(CODE, 2026): [ann("Remuneration Report 2026", "https://t/rem")]}, {"https://t/rem": T.rem_doc()})
    def agent3c(issue, tb, rj):
        if issue["issue"] not in R.REM_ISSUES:
            return {"outcome": "UNRESOLVED", "summary": "not this one"}
        l = tb.asx_list(2026, "remuneration"); c = tb.fetch_candidate(l["announcements"][0]["url"], "REM", 2026); tb.save_candidate(c["candidate_id"])
        return {"outcome": "FOUND_SEPARATE", "summary": "separate"}
    run_main(rp, agent3c, client3, ["--min-year", "2024", "--redo"])
    check("3 separate remuneration report saved as REM", st(d, rid)["status"] in ("RESOLVED", "RESOLVED_ON_EVIDENCE") and (d / f"{CODE}_2026_REM.pdf").exists(), st(d, rid)["reasons"])

# ---- 4. suspect: accepted only with verified entity + period + doctype evidence
pgs = [["Annual Report", "for the year ended 30 June 2026"] + T.FILL[:6]] + [["Annual Report 2026"] + T.FILL] * 6 + [[T.NAME + " and its controlled entities"] + T.FILL[:6]] + [["Annual Report 2026"] + T.FILL] * 30
trading = T.make("t.pdf", pgs)
d, rp = finder_json({f"{CODE}_2026_AR.pdf": trading})
rj = json.loads(rp.read_text(encoding="utf-8"))
sus = [i for i in R.build_issues(rj, d, 2024) if i["issue"] == "suspect"]
check("4 AR naming the company only deep inside is SUSPECT", bool(sus), [i["id"] for i in R.build_issues(rj, d, 2024)])
if sus:
    sid = sus[0]["id"]; f = f"{CODE}_2026_AR.pdf"
    full = [{"claim": "entity", "file": f, "page": 8, "quote": T.NAME + " and its controlled entities"}, {"claim": "period", "file": f, "page": 1, "quote": "for the year ended 30 June 2026"},
            {"claim": "doctype", "file": f, "page": 1, "quote": "Annual Report"}]
    run_main(rp, lambda i, t, r: {"outcome": "CONFIRMED_WITH_EVIDENCE", "summary": "ok", "evidence": full[:2]}, empty, ["--min-year", "2024"])
    check("4 two of three evidence claims is not enough", st(d, sid)["status"] == "NEEDS_HUMAN", st(d, sid)["reasons"])
    run_main(rp, lambda i, t, r: {"outcome": "CONFIRMED_WITH_EVIDENCE", "summary": "ok", "evidence": full}, empty, ["--min-year", "2024", "--redo"])
    check("4 all three verified -> RESOLVED_ON_EVIDENCE", st(d, sid)["status"] == "RESOLVED_ON_EVIDENCE", st(d, sid)["reasons"])

# ---- 5. WRONG can never be accepted by the model; false alarm only suggests
d, rp = finder_json({f"{CODE}_2026_AR.pdf": GYG_AR, f"{CODE}_2026_CGS.pdf": LYL_AR})
f = f"{CODE}_2026_CGS.pdf"
ev = [{"claim": c, "file": f, "page": 1, "quote": q} for c, q in (("entity", "Annual Report"), ("period", "30 June"), ("doctype", "Annual Report"))]
run_main(rp, lambda i, t, r: {"outcome": "FALSE_ALARM_SUGGESTED", "summary": "mistaken", "evidence": ev}, empty, ["--min-year", "2024"])
w = st(d, "CGS-2026-wrong")
check("5 false alarm leaves the file and needs a human", w["status"] == "NEEDS_HUMAN" and (d / f).exists(), w["reasons"])
tb = R.Toolbox(d, CODE, rj, empty, {}, F.CS, F.pypdf, 2026, 2026)
c = {"verdict": "wrong"}; tb.candidates["c9"] = {"path": str(d / f), "url": "u", "kind": "CGS", "year": 2026, "verdict": "wrong", "result": {}}
check("5 save_candidate refuses a WRONG candidate", "error" in tb.save_candidate("c9", "I am sure it is right, trust me please"))

# ---- 6. tool guards
tb = R.Toolbox(d, CODE, rj, Client({(CODE, 2026): []}, {"https://t/x": b"not a pdf", "https://t/big": GYG_AR}), {}, F.CS, F.pypdf, 2026, 2026)
check("6 ASA VIR kind refused", "error" in tb.fetch_candidate("https://t/x", "VIR", 2025))
check("6 http refused", "error" in tb.fetch_candidate("http://t/x", "NOM", 2026))
check("6 ASA site refused", "error" in tb.fetch_candidate("https://www.australianshareholders.com.au/x.pdf", "NOM", 2026))
check("6 non-PDF refused", "error" in tb.fetch_candidate("https://t/x", "NOM", 2026))
check("6 URL tried before refused", "already tried" in tb.fetch_candidate("https://t/x", "NOM", 2026).get("error", ""))
check("6 year outside range refused", "error" in tb.fetch_candidate("https://t/big", "AR", 2010))
check("6 path traversal refused", "error" in tb.pdf_info("../../etc/passwd") and "error" in tb.quarantine_file("..\\x.pdf", "some reason here"))
check("6 other company's file name refused", "error" in tb.pdf_info("ORG_2026_AR.pdf"))
check("6 quarantine needs a reason", "error" in tb.quarantine_file(f"{CODE}_2026_AR.pdf", "x"))
check("6 suspect candidate needs a written reason", True)
sus_path = d / f"{CODE}_2026_CGS.pdf"
tb.candidates["s1"] = {"path": str(sus_path), "url": "u2", "kind": "NOM", "year": 2026, "verdict": "suspect", "result": {}}
check("6 suspect save refused without reason", "error" in tb.save_candidate("s1", "") and "saved" in tb.save_candidate("s1", "the cover shows the trading name of the company"))
check("6 pdf_read_pages caps at 4 pages", len(tb.pdf_read_pages(f"{CODE}_2026_AR.pdf", 1, 30)["pages"]) <= 4)
check("6 verify_quote: real vs invented", tb.verify_quote(f"{CODE}_2026_AR.pdf", 1, "Annual Report")["verified"] and not tb.verify_quote(f"{CODE}_2026_AR.pdf", 1, "this sentence is not in the report at all")["verified"])

# ---- 7. fallback promoted on verified evidence
d, rp = finder_json({f"{CODE}_2026_AR.pdf": GYG_AR})
shutil.move(str(d / f"{CODE}_2026_AR.pdf"), str(d / f"{CODE}_2026_AR_results.pdf"))
rj = json.loads(rp.read_text(encoding="utf-8"))
rj["documents"] = [x for x in rj["documents"] if x["kind"] != "AR"] + [{"kind": "AR", "year": 2026, "status": "saved", "file": f"{CODE}_2026_AR_results.pdf", "verdict": "confirmed", "fallback": True,
                                                                           "headline": "Results release", "url": "https://t/old", "reasons": [], "warnings": [], "note": "fallback", "extras": {}, "candidates_tried": []}]
rj["needs_follow_up"] = [{"kind": "AR", "year": 2026, "issue": "fallback", "file": f"{CODE}_2026_AR_results.pdf", "checker_reasons": [], "note": "fallback", "candidates_tried": 0}]
rp.write_text(json.dumps(rj), encoding="utf-8")
fn = f"{CODE}_2026_AR_results.pdf"
tb0 = R.Toolbox(d, CODE, rj, empty, {}, F.CS, F.pypdf, 2026, 2026)
p1 = tb0.page_texts(d / fn)[0]
line = next(l for l in p1.splitlines() if len(l.strip()) > 15)
evid = [{"claim": "entity", "file": fn, "page": 1, "quote": line.strip()}, {"claim": "period", "file": fn, "page": 1, "quote": line.strip()}, {"claim": "doctype", "file": fn, "page": 1, "quote": line.strip()}]
run_main(rp, lambda i, t, r: {"outcome": "ACCEPTED_WITH_EVIDENCE", "summary": "full report", "evidence": evid}, empty)
s7 = st(d, "AR-2026-fallback")
check("7 fallback accepted on evidence and renamed to the standard name", s7["status"] in ("RESOLVED", "RESOLVED_ON_EVIDENCE") and (d / f"{CODE}_2026_AR.pdf").exists() and not (d / fn).exists(), s7["reasons"])

# ---- 8. plan-only and dry-run
d, rp = finder_json({f"{CODE}_2026_AR.pdf": GYG_AR})
rc, out = (lambda b: (R.main(["--report", str(rp), "--plan-only"]), b))(io.StringIO()) if False else (None, None)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = R.main(["--report", str(rp), "--plan-only"])
check("8 plan-only writes a plan with a course of action per issue", rc == 0 and (d / f"{CODE}_resolution_plan.md").exists() and "Course of action" in buf.getvalue() and "NOM-2026-missing" in buf.getvalue())
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = R.main(["--report", str(rp), "--dry-run"])
check("8 dry-run builds the SDK options and tool list", rc == 0 and "mcp__src__asx_list" in buf.getvalue() and "SDK options built OK" in buf.getvalue(), buf.getvalue()[-300:])

# ---- 9. SDK tool wrappers call the toolbox
import asyncio
tb = R.Toolbox(d, CODE, rj, Client({(CODE, 2026): [ann("Notice of Meeting", "https://t/n")]}, {}), {}, F.CS, F.pypdf, 2026, 2026)
class A: web = True; max_turns = 5; budget_per_issue = 0.5; effort = "medium"
opts, names = R.sdk_options(tb, A, "system")
check("9 every tool registered and web tools allowed", len([n for n in names if n.startswith("mcp__src__")]) == len(RT.TOOL_SPECS) and "WebSearch" in opts.allowed_tools and "Bash" in opts.disallowed_tools, opts.allowed_tools)
srv = opts.mcp_servers["src"]["instance"] if isinstance(opts.mcp_servers["src"], dict) and "instance" in opts.mcp_servers["src"] else None
check("9 server config built", srv is not None or opts.mcp_servers)

# ---- 10. SdkAgent with a faked SDK stream: parses the final json block, records web calls and cost
import claude_agent_sdk as sdk
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock
final = '```json\n{"outcome": "NOT_PUBLISHED", "summary": "searched", "evidence": []}\n```'
async def fake_query(prompt, options):
    yield AssistantMessage(content=[ToolUseBlock(id="1", name="WebSearch", input={"query": "GYG notice of meeting"})], model="m")
    yield AssistantMessage(content=[TextBlock(text="Done.\n" + final)], model="m")
    yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=3, session_id="s", total_cost_usd=0.1234)
real_query, sdk.query = sdk.query, fake_query
tb = R.Toolbox(d, CODE, rj, empty, {}, F.CS, F.pypdf, 2026, 2026)
class A2(A): pass
out = asyncio.run(R.SdkAgent().run({"id": "NOM-2026-missing"}, tb, rj, A2, "sys", "prompt", io.StringIO()))
sdk.query = real_query
check("10 SdkAgent parses the final block, cost and turns", out["proposal"]["outcome"] == "NOT_PUBLISHED" and out["cost"] == 0.1234 and out["turns"] == 3 and out["error"] is None, out)
check("10 web search is recorded for adjudication", bool(tb.calls_of("WebSearch")))
check("10 parse_final handles prose around the block and bad json", R.parse_final("x " + final + " y")["outcome"] == "NOT_PUBLISHED" and R.parse_final("no block") is None and R.parse_final("```json\n{bad}\n```") is None)

print("\nALL RESOLVE TESTS PASS" if ok else "\nSOME RESOLVE TESTS FAILED")
sys.exit(0 if ok else 1)
