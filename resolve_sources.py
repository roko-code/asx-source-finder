#!/usr/bin/env python3
"""Source resolution step: reads <CODE>_source_report.json (written by the Source Finder) and works through every
issue in it with an LLM that has a small set of guarded tools. A fixed course of action exists for each issue type.

    python resolve_sources.py --report C:\\...\\inputs\\ORG\\ORG_source_report.json --plan-only     # no network, no API
    python resolve_sources.py --report ...\\ORG_source_report.json --dry-run                        # builds everything, no API call
    python resolve_sources.py --report ...\\ORG_source_report.json                                  # the real step (API cost)

The model PROPOSES; this program DECIDES. After each issue the program (a) checks every quote the model cites against the
PDF text, (b) re-runs the deterministic checker on every file the model saved, (c) refuses 'not published' conclusions that
were not backed by real searches, and only then assigns the final status. A document the checker calls WRONG is never
accepted by the model: at most it can say FALSE_ALARM_SUGGESTED and a person decides.

Credentials: the same environment variables as run_pack.py (ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN or ANTHROPIC_API_KEY, ORG_MODEL).
Outputs, beside the report: <CODE>_resolution.json, <CODE>_resolution.md, <CODE>_resolution_log.jsonl
"""
import argparse, asyncio, hashlib, json, os, re, sys, time
from datetime import datetime
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import asx_source_finder as F            # noqa: E402
from resolve_tools import Toolbox, TOOL_SPECS, KINDS   # noqa: E402

VERSION = "1.0 (7 Dec 2026)"
SCHEMA = 1
CS, pypdf = F.CS, F.pypdf

# ------------------------------------------------------------------------------------------ playbook
CHECKLIST_NOTE = ("Evidence: every claim needs a quote copied exactly from the PDF text (12 to 300 characters) with the PDF page number. "
                  "Quotes are machine-checked; a claim without a verified quote is discarded.")

PLAYBOOK = {
    "missing": {
        "title": "Document not found by the Source Finder",
        "steps": [
            "Read candidates_tried: do not repeat those URLs; note why each failed.",
            "asx_list for the target year AND the following year (annual reports for non-June year ends are lodged the next calendar year), using headline variants: "
            "AR = 'annual report|financial report|integrated report|appendix 4e|form 20-f|form 10-k'; CGS = 'corporate governance|appendix 4g'; NOM = 'notice of (annual )?(general )?meeting|notice of agm'.",
            "fetch_candidate for the most likely announcements (largest first for AR). Read the checker's verdict and reasons.",
            "CONFIRMED: save_candidate. SUSPECT: investigate with pdf_find / pdf_read_pages; save only with a written reason and evidence quotes for entity, period and document type. WRONG: do not save; try the next candidate.",
            "Only if ASX has nothing usable: WebSearch the company's investor-relations pages for the PDF, then fetch_candidate its URL.",
            "CGS only: if no separate statement exists, pdf_find the same year's annual report for 'corporate governance statement'; if it is a section of the report, say IN_ANNUAL_REPORT with page and quote.",
            "Stop after about 12 candidates. Say NOT_PUBLISHED only after searching ASX for the year and the following year and, where web tools are on, the company's own site."],
        "outcomes": {"FOUND_AND_SAVED": "a usable document was found and saved under its standard name",
                     "IN_ANNUAL_REPORT": "CGS only: the statement is a section of the annual report (quote and page)",
                     "NOT_PUBLISHED": "searched thoroughly; no such document appears to exist (for a meeting year, it may not be lodged yet)",
                     "UNRESOLVED": "could not settle it (ASX unreachable, ambiguous candidates, budget): a person must look"}},
    "wrong": {
        "title": "The checker says the saved file is the wrong document",
        "steps": [
            "Read the checker reasons (wrong company, wrong year, wrong document type).",
            "pdf_info and pdf_read_pages on the first pages to see what the file really is.",
            "If it is clearly the wrong document: quarantine_file it (moved to _rejected, never deleted), then follow the 'missing' course of action to find the right one.",
            "If you believe the checker is mistaken (for example a renamed company, or a stapled-group name), do NOT keep it silently: say FALSE_ALARM_SUGGESTED with evidence quotes for entity, period and document type. A person will accept it with --accept-source.",
            "Never leave a WRONG file under its standard name when you say REPLACED or NOT_PUBLISHED."],
        "outcomes": {"REPLACED": "the wrong file was quarantined and the right document saved",
                     "NOT_PUBLISHED": "the wrong file was quarantined; the right document does not appear to exist",
                     "FALSE_ALARM_SUGGESTED": "evidence that the file is right after all; a person decides (file left in place)",
                     "UNRESOLVED": "could not settle it"}},
    "suspect": {
        "title": "The checker could not confirm the saved file",
        "steps": [
            "Read the checker reasons and decide which of three things is in doubt: the entity (name or ABN), the period (year end), the document type.",
            "pdf_read_pages on the cover and first pages; pdf_find for the company name or ABN, 'for the year ended', and the document's own title.",
            "Typical harmless causes: a trading name or a renamed entity; a short document (a notice or governance statement can be short); an unusual cover layout; date wording the checker did not recognise.",
            "If entity, period and document type are each evidenced by a verified quote: CONFIRMED_WITH_EVIDENCE.",
            "If any of the three contradicts the file: treat it as wrong (quarantine_file), then follow the 'missing' course of action: REPLACED.",
            "If you cannot decide: UNRESOLVED and say exactly which page a person should look at."],
        "outcomes": {"CONFIRMED_WITH_EVIDENCE": "entity, period and document type each evidenced by a verified quote",
                     "REPLACED": "the file was wrong; quarantined and replaced by a better document",
                     "UNRESOLVED": "could not decide"}},
    "fallback": {
        "title": "A fallback document was saved in place of an annual report",
        "steps": [
            "A fallback is a file that is not under an annual-report headline (for example a results release or shareholder review). Read headline and candidates_tried.",
            "asx_list for the year and the following year looking for a real annual report that the Finder passed over (size or page count too small, wrong year label); fetch_candidate it.",
            "If a confirmed annual report exists: save_candidate it (REPLACED).",
            "Otherwise inspect the fallback itself: pdf_info, pdf_find for 'directors. report', 'financial statements', 'remuneration report', 'independent auditor'. If it is the complete annual report in substance, ACCEPTED_WITH_EVIDENCE (the program renames it to the standard name); quotes needed for entity, period, and for the document type (what makes it the full report).",
            "If it is only a summary or a results release, UNRESOLVED."],
        "outcomes": {"ACCEPTED_WITH_EVIDENCE": "the fallback is the full annual report in substance (entity, period, document type evidenced)",
                     "REPLACED": "a proper annual report was found and saved",
                     "UNRESOLVED": "no full annual report found"}},
    "remuneration_report_missing": {
        "title": "No remuneration report in the annual report and no separate one found",
        "steps": [
            "pdf_find the annual report for remuneration markers: 'remuneration report', 'directors.? remuneration', 'compensation discussion', 'executive compensation', "
            "'key management personnel', 'short-term incentive|STI', 'long-term incentive|LTI', 'statutory remuneration'. The checker's heading rules can miss unusual layouts (UK-style, US-style, committee reports).",
            "If the report is inside the annual report: pdf_read_pages to confirm, then LOCATED_IN_AR with the first PDF page and a quote.",
            "Otherwise asx_list for the year and the following year with 'remuneration|compensation|proxy statement|information circular|annual report'. fetch_candidate any separate remuneration report (kind REM). Do not save a Notice of Meeting that merely mentions remuneration resolutions.",
            "Then WebSearch the company's investor pages for a separate remuneration report PDF; fetch_candidate its URL.",
            "If saved and confirmed: FOUND_SEPARATE. If neither inside the annual report nor separate after those searches: NOT_PUBLISHED_SEPARATELY, and say where pay may be disclosed instead (for example a Form 20-F, proxy statement or a UK-style report) in human_next_step."],
        "outcomes": {"LOCATED_IN_AR": "the remuneration report is inside the annual report (PDF page and quote)",
                     "FOUND_SEPARATE": "a separate remuneration report was found and saved as REM",
                     "NOT_PUBLISHED_SEPARATELY": "not in the annual report and no separate document found after real searching",
                     "UNRESOLVED": "could not settle it"}},
    "remuneration_report_not_located": {
        "title": "Annual report saved; the checker could not locate its remuneration report and no separate search was run",
        "steps": [
            "Same first step as 'remuneration_report_missing': pdf_find the annual report for the remuneration markers.",
            "If found: confirm by reading, then LOCATED_IN_AR with PDF page and quote.",
            "If not found: continue exactly as 'remuneration_report_missing' (separate announcement, then the company's site)."],
        "outcomes": {"LOCATED_IN_AR": "found inside the annual report (PDF page and quote)",
                     "FOUND_SEPARATE": "a separate remuneration report was found and saved as REM",
                     "NOT_PUBLISHED_SEPARATELY": "not in the annual report and no separate document found after real searching",
                     "UNRESOLVED": "could not settle it"}},
    "unchecked": {
        "title": "The file was saved but never identity-checked (checking was off)",
        "steps": ["No model needed: the program runs the deterministic checker on the file. A SUSPECT or WRONG result becomes a new issue handled above."],
        "outcomes": {"CHECKED": "the checker has now run"}},
}
FINAL_OK = ("RESOLVED", "RESOLVED_ON_EVIDENCE", "LOCATED", "NOT_PUBLISHED")
REM_ISSUES = ("remuneration_report_missing", "remuneration_report_not_located")
PRIORITY = {"wrong": 0, "missing": 3, "remuneration_report_missing": 2, "remuneration_report_not_located": 4, "suspect": 5, "fallback": 6, "unchecked": 1}

# ------------------------------------------------------------------------------------------ issues
def load_report(path):
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    if d.get("schema_version") != 1:
        raise SystemExit(f"STOP: unsupported source-report schema_version {d.get('schema_version')!r} (this step reads 1)")
    return d


def sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def build_issues(rj, folder, min_year):
    docs = rj.get("documents") or []
    by = {(d["kind"], d["year"]): d for d in docs}
    my = rj["run"]["meeting_year"]
    issues, seen = [], set()
    for f in rj.get("needs_follow_up") or []:
        k, y, it = f["kind"], f["year"], f["issue"]
        if it not in PLAYBOOK or k not in KINDS:
            continue
        d = by.get((k, y)) or {}
        ar = by.get(("AR", y)) or {}
        iid = f"{k}-{y}-{it}"
        if iid in seen:
            continue
        seen.add(iid)
        issues.append({"id": iid, "kind": k, "year": y, "issue": it, "file": f.get("file") or d.get("file") or "",
                       "checker_reasons": f.get("checker_reasons") or d.get("reasons") or [], "note": f.get("note") or d.get("note") or "",
                       "headline": d.get("headline") or "", "url": d.get("url") or "",
                       "candidates_tried": d.get("candidates_tried") or [],
                       "annual_report": {"file": ar.get("file") or "", "extras": {x: (ar.get("extras") or {}).get(x) for x in
                                         ("remuneration_report_located_by", "remuneration_scan_complete", "rem_separate_evidence", "contents_page_pdf")}} if it in REM_ISSUES else None,
                       "in_scope": y >= min_year})
    for d in docs:                                      # derived: saved but never checked
        if d["status"] in ("saved", "existing") and d.get("verdict") is None and d["kind"] in KINDS:
            iid = f"{d['kind']}-{d['year']}-unchecked"
            if iid not in seen:
                seen.add(iid)
                issues.append({"id": iid, "kind": d["kind"], "year": d["year"], "issue": "unchecked", "file": d.get("file") or "",
                               "checker_reasons": [], "note": "", "headline": d.get("headline") or "", "url": d.get("url") or "",
                               "candidates_tried": [], "annual_report": None, "in_scope": d["year"] >= min_year})
    issues.sort(key=lambda i: (not i["in_scope"], 0 if i["year"] == my else 1, PRIORITY[i["issue"]], -i["year"]))
    return issues


def plan_text(issue, rj):
    pb = PLAYBOOK[issue["issue"]]
    my = rj["run"]["meeting_year"]
    L = [f"### {issue['id']}  (meeting year {my})", f"Problem: {pb['title']}"]
    if issue["file"]:
        L.append(f"File: {issue['file']}")
    if issue["checker_reasons"]:
        L.append("Checker said: " + " | ".join(issue["checker_reasons"][:4]))
    if issue["note"]:
        L.append(f"Finder note: {issue['note']}")
    tr = issue.get("candidates_tried") or []
    if tr:
        L.append(f"Already tried ({len(tr)}): " + "; ".join(f"{(t.get('headline') or '')[:50]} -> {t.get('outcome') or t.get('verdict')}" for t in tr[:6]))
    if not issue["in_scope"]:
        L.append("OUT OF SCOPE for this run (older than --min-year); listed only.")
    L.append("Course of action:")
    L += [f"  {n}. {s}" for n, s in enumerate(pb["steps"], 1)]
    L.append("Possible outcomes: " + "; ".join(f"{k} ({v})" for k, v in pb["outcomes"].items()))
    return "\n".join(L)


# ------------------------------------------------------------------------------------------ prompts
SYSTEM = """You are a document-retrieval analyst for the Australian Shareholders' Association (ASA). You are fixing ONE problem in the set of source documents collected for an assessment of {name} ({code}) before analysts rely on them.

Context: meeting year {my} (financial years {first} to {my}); today is {today}. Registry: ABN {abn}; foreign-incorporated: {foreign}; document profile: {profile}.

Rules (the program enforces most of them; do not try to get round them):
1. You have only the tools listed. You cannot run commands or write files. Files change only through save_candidate, promote_fallback and quarantine_file.
2. Page numbers you give are PDF page numbers (1 = first page of the PDF), not printed page numbers.
3. {checklist}
4. Never accept a document the checker calls WRONG. If you think the checker is mistaken, finish with FALSE_ALARM_SUGGESTED and evidence; a person decides.
5. ASA Voting Intentions and AGM reports are out of scope. Never look for them and never fetch australianshareholders.com.au.
6. A URL already tried for the same document kind and year is refused. Do not repeat searches that returned nothing.
7. Be economical: aim for no more than {max_calls} tool calls. If you run out of road, say UNRESOLVED and what a person should do.
8. 'Not published' is a strong claim. Make it only after asx_list for the issue year and the following year{web_rule}.
9. Finish with exactly one fenced json block and nothing after it:
```json
{{"outcome": "<one allowed outcome>", "summary": "2 to 4 sentences: what you did and found",
  "files": ["files now in place for this issue"],
  "evidence": [{{"claim": "entity|period|doctype|remuneration_report|other", "file": "name or cand:<id>", "page": 1, "quote": "exact text from the PDF"}}],
  "rem_report": {{"file": "name", "pdf_page_start": 0}},
  "human_next_step": "what a person should do, or empty"}}
```"""


def user_prompt(issue, rj):
    pb = PLAYBOOK[issue["issue"]]
    slim = {k: issue[k] for k in ("id", "kind", "year", "issue", "file", "checker_reasons", "note", "headline", "url", "annual_report") if issue.get(k)}
    slim["candidates_already_tried"] = [{k: t.get(k) for k in ("headline", "url", "outcome", "verdict")} for t in (issue.get("candidates_tried") or [])][:12]
    return (f"Problem type: {pb['title']}\n\nIssue record:\n{json.dumps(slim, indent=1, default=str)}\n\nCourse of action:\n"
            + "\n".join(f"{n}. {s}" for n, s in enumerate(pb["steps"], 1))
            + "\n\nAllowed outcomes:\n" + "\n".join(f"- {k}: {v}" for k, v in pb["outcomes"].items())
            + "\n\nWork through the course of action now.")


def parse_final(text):
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text or "", re.S)
    cand = blocks[-1] if blocks else None
    if cand is None:
        m = list(re.finditer(r"\{[^{}]*\"outcome\"[^{}]*\}", text or "", re.S))
        cand = m[-1].group(0) if m else None
    if cand is None:
        return None
    try:
        return json.loads(cand)
    except Exception:
        return None


# ------------------------------------------------------------------------------------------ adjudication
def is_blocking(issue, status, my):
    k, y = issue["kind"], issue["year"]
    if status in ("RESOLVED", "RESOLVED_ON_EVIDENCE", "LOCATED"):
        return False
    if status == "SKIPPED_OUT_OF_SCOPE":
        return False
    rem_related = k == "REM" or issue["issue"] in REM_ISSUES
    if status == "NOT_PUBLISHED":              # a document that does not exist still leaves a gap in the pack
        return (k in ("AR", "NOM", "CGS") and y == my) or (k == "AR" and y == my - 1) or (rem_related and y == my)
    return (k in ("AR", "NOM", "REM", "CGS") and y == my) or (k == "AR" and y == my - 1) or (rem_related and y >= my - 1)


def adjudicate(issue, prop, tb, web_enabled, my):
    """Program decision from the model's proposal. Returns a dict with status, reasons and verified evidence."""
    out = {"status": "NEEDS_HUMAN", "reasons": [], "evidence": [], "files_final": [], "suggest_accept_source": None, "rem_report": None}
    r = out["reasons"]
    if not prop:
        r.append("the model did not finish with a readable result")
        return out
    allowed = PLAYBOOK[issue["issue"]]["outcomes"]
    oc = str(prop.get("outcome") or "").strip().upper()
    out["proposed_outcome"] = oc
    if oc not in allowed:
        r.append(f"outcome {oc!r} is not allowed for this issue type")
        return out
    ev = []
    for e in (prop.get("evidence") or [])[:12]:
        if isinstance(e, dict):
            v = tb.verify_quote(e.get("file"), e.get("page"), e.get("quote"))
            v["claim"] = str(e.get("claim") or "other").lower()
            ev.append(v)
    out["evidence"] = ev
    okc = {v["claim"] for v in ev if v["verified"]}
    bad = [v for v in ev if not v["verified"]]
    if bad:
        r.append(f"{len(bad)} quote(s) could not be verified in the PDF text and were discarded")
    saved = [c for c in tb.changes if c["action"] in ("saved", "promoted")]
    kind, year = issue["kind"], issue["year"]

    def final_check(name, k, y):
        p = tb._resolve(name)
        if p is None:
            return None
        res = tb.check(p, k, y)
        return res.get("verdict"), p

    def searched(years_needed, need_ar=False):
        ok_asx = any(c["args"].get("year") in years_needed for c in tb.calls_of("asx_list"))
        ok_web = (not web_enabled) or bool(tb.calls_of("WebSearch") or tb.calls_of("WebFetch"))
        ok_ar = (not need_ar) or bool([c for c in tb.calls_of("pdf_find") if str(c["args"].get("file", "")).startswith(f"{tb.code}_{year}_AR")])
        if not ok_asx:
            r.append("claimed not published but asx_list was not run for the issue year or the following year")
        if not ok_web:
            r.append("claimed not published but no web search of the company's site was made")
        if not ok_ar:
            r.append("claimed no remuneration report but the annual report was not searched with pdf_find")
        return ok_asx and ok_web and ok_ar

    if oc in ("FOUND_AND_SAVED", "REPLACED", "FOUND_SEPARATE"):
        k2 = "REM" if oc == "FOUND_SEPARATE" else kind
        mine = [c for c in saved if c["kind"] == k2 and c["year"] == year]
        if not mine:
            r.append(f"no {k2} {year} file was saved")
            return out
        name = mine[-1]["file"]
        fc = final_check(name, k2, year)
        v = fc[0] if fc else None
        out["files_final"].append({"file": name, "verdict": v, "sha256": mine[-1].get("sha256")})
        if v == "confirmed":
            out["status"] = "RESOLVED"
        elif v in ("suspect", "not_checked") and {"entity", "period", "doctype"} <= okc:
            out["status"] = "RESOLVED_ON_EVIDENCE"
            r.append(f"checker verdict {v}; accepted on verified evidence for entity, period and document type")
        else:
            r.append(f"saved file is {v or 'unchecked'} and the evidence for entity, period and document type is incomplete")
    elif oc in ("CONFIRMED_WITH_EVIDENCE", "ACCEPTED_WITH_EVIDENCE"):
        name = issue["file"]
        if oc == "ACCEPTED_WITH_EVIDENCE":
            if name and not name.endswith(f"{year}_AR.pdf") and not any(c["action"] == "promoted" for c in tb.changes):
                res = tb.promote_fallback(name, "accepted on verified evidence: " + (prop.get("summary") or "")[:200]) if {"entity", "period", "doctype"} <= okc else {"error": "evidence incomplete"}
                if "error" in res:
                    r.append("fallback not promoted: " + res["error"])
                    return out
            name = tb.canonical("AR", year)
        fc = final_check(name, kind, year)
        if not fc:
            r.append("the file is not in the company folder")
            return out
        v, p = fc
        out["files_final"].append({"file": name, "verdict": v, "sha256": tb.sha(p)})
        if v == "wrong":
            r.append("the checker verdict on the file is WRONG; the model cannot override it")
        elif {"entity", "period", "doctype"} <= okc:
            out["status"] = "RESOLVED_ON_EVIDENCE" if v != "confirmed" else "RESOLVED"
        else:
            r.append("evidence for entity, period and document type was not all verified (have: " + ", ".join(sorted(okc & {"entity", "period", "doctype"})) + ")")
    elif oc == "LOCATED_IN_AR":
        arf = tb.canonical("AR", year)
        pages = [e for e in ev if e["verified"] and e["claim"] == "remuneration_report" and e["file"] == arf]
        if pages:
            out["status"] = "LOCATED"
            out["rem_report"] = {"file": arf, "pdf_page_start": (prop.get("rem_report") or {}).get("pdf_page_start") or pages[0]["found_on_page"],
                                 "evidence_page": pages[0]["found_on_page"]}
        else:
            r.append(f"no verified remuneration_report quote from {arf}")
    elif oc == "IN_ANNUAL_REPORT":
        arf = tb.canonical("AR", year)
        pages = [e for e in ev if e["verified"] and e["file"] == arf]
        if pages:
            out["status"] = "RESOLVED_ON_EVIDENCE"
            out["rem_report"] = {"file": arf, "evidence_page": pages[0]["found_on_page"]}
        else:
            r.append(f"no verified quote from {arf} showing the document is a section of it")
    elif oc in ("NOT_PUBLISHED", "NOT_PUBLISHED_SEPARATELY"):
        if searched({year, year + 1}, need_ar=issue["issue"] in REM_ISSUES):
            out["status"] = "NOT_PUBLISHED"
    elif oc == "FALSE_ALARM_SUGGESTED":
        r.append("the model thinks the checker is mistaken; a person must decide")
        if {"entity", "period", "doctype"} <= okc:
            out["suggest_accept_source"] = issue["file"]
    else:                                              # UNRESOLVED
        r.append("the model could not settle it")
    # a wrong file must not be left under its standard name when the model says it replaced it or that nothing exists
    if issue["issue"] == "wrong" and oc in ("REPLACED", "NOT_PUBLISHED") and issue["file"]:
        p = tb._resolve(issue["file"])
        if p is not None and not any(c["action"] == "quarantined" and c["file"] == issue["file"] for c in tb.changes):
            if tb.check(p, kind, year).get("verdict") == "wrong":
                tb.quarantine_file(issue["file"], "wrong document (program action after the model's outcome)")
                r.append("the wrong file had not been moved; the program quarantined it")
    return out


# ------------------------------------------------------------------------------------------ drivers
class ScriptedAgent:
    """Test driver: a function (issue, toolbox, rj) -> proposal dict. No LLM."""
    def __init__(self, fn):
        self.fn = fn
        self.cost = 0.0

    async def run(self, issue, tb, rj, args, system, prompt, log):
        prop = self.fn(issue, tb, rj)
        return {"proposal": prop, "text": json.dumps(prop), "cost": 0.0, "turns": len(tb.calls), "error": None}


def make_sdk_tools(tb):
    """The Toolbox methods as in-process SDK tools (each runs in a worker thread: the tools do file and network I/O)."""
    from claude_agent_sdk import tool

    def mk(name, desc, schema):
        @tool(name, desc, schema)
        async def _h(a, _n=name):
            res = await asyncio.to_thread(getattr(tb, _n), **{k: v for k, v in (a or {}).items()})
            return {"content": [{"type": "text", "text": json.dumps(res, default=str)[:24000]}], "is_error": "error" in res}
        return _h
    return [mk(*s) for s in TOOL_SPECS]


def sdk_options(tb, args, system):
    from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server
    server = create_sdk_mcp_server(name="src", version="1.0.0", tools=make_sdk_tools(tb))
    names = [f"mcp__src__{s[0]}" for s in TOOL_SPECS]
    allowed = names + (["WebSearch", "WebFetch"] if args.web else [])
    kw = dict(system_prompt=system, mcp_servers={"src": server}, allowed_tools=allowed,
              tools=(["WebSearch", "WebFetch"] if args.web else []),
              disallowed_tools=["AskUserQuestion", "Bash", "Write", "Edit", "Read", "Glob", "Grep"]
              + (["WebFetch(domain:australianshareholders.com.au)", "WebFetch(domain:www.australianshareholders.com.au)"] if args.web else []),
              permission_mode="default", setting_sources=[], max_turns=args.max_turns, max_budget_usd=args.budget_per_issue,
              model=os.environ.get("ORG_MODEL") or None, max_buffer_size=16 * 1024 * 1024)
    if args.effort:
        kw["effort"] = args.effort
    return ClaudeAgentOptions(**kw), allowed


class SdkAgent:
    def __init__(self):
        self.cost = 0.0

    async def run(self, issue, tb, rj, args, system, prompt, log):
        from claude_agent_sdk import query, AssistantMessage, ResultMessage
        opts, _ = sdk_options(tb, args, system)
        texts, cost, turns, err = [], 0.0, 0, None
        try:
            async for m in query(prompt=prompt, options=opts):
                if isinstance(m, AssistantMessage):
                    for b in m.content:
                        nm, inp = getattr(b, "name", None), getattr(b, "input", None)
                        if nm:
                            base = nm.replace("mcp__src__", "")
                            if nm in ("WebSearch", "WebFetch"):
                                tb._rec(nm, {"arg": (inp or {}).get("url") or (inp or {}).get("query")}, True)
                            log.write(json.dumps({"issue": issue["id"], "tool": base, "input": inp}, default=str)[:3000] + "\n")
                            print(f"    {base} {json.dumps(inp, default=str)[:110]}")
                        t = getattr(b, "text", None)
                        if t:
                            texts.append(t)
                elif isinstance(m, ResultMessage):
                    cost = getattr(m, "total_cost_usd", 0.0) or 0.0
                    turns = getattr(m, "num_turns", 0) or 0
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        text = "\n".join(texts)
        return {"proposal": parse_final(text), "text": text, "cost": cost, "turns": turns, "error": err}


# ------------------------------------------------------------------------------------------ main
def render_md(res):
    L = [f"# Source resolution: {res['company']['code']}  {res['company'].get('name') or ''}", "",
         f"Run {res['generated']} | resolver {VERSION} | report {res['source_report']['file']} | meeting year {res['meeting_year']}", ""]
    s = res["summary"]
    L.append(f"**Pack ready: {({True: 'YES', False: 'NO', None: 'not assessed (partial --only run)'})[res['pack_ready']]}.** {s['issues']} issue(s): "
             + ", ".join(f"{v} {k}" for k, v in s["by_status"].items()) + f". Cost ${s['cost_usd']:.2f}.")
    if res["blocking"]:
        L += ["", "## Blocking: a person must act", ""]
        for b in res["blocking"]:
            L.append(f"- **{b['id']}**: {b['why']} {('Next step: ' + b['next']) if b.get('next') else ''}")
    L += ["", "## Every issue", ""]
    for i in res["issues"]:
        L.append(f"### {i['id']}: {i['status']}")
        L.append(f"Problem: {i['problem']}")
        if i.get("proposed_outcome"):
            L.append(f"Model proposed: {i['proposed_outcome']}. {i.get('summary') or ''}")
        for rr in i.get("reasons") or []:
            L.append(f"- {rr}")
        for e in i.get("evidence") or []:
            L.append(f"- evidence [{e['claim']}] {'VERIFIED' if e['verified'] else 'NOT VERIFIED'} {e['file']} p{e.get('found_on_page') or e.get('page')}: \"{e['quote'][:140]}\"")
        for c in i.get("changes") or []:
            L.append(f"- change: {c['action']} {c['file']}" + (f" ({c.get('reason')})" if c.get("reason") else ""))
        if i.get("suggest_accept_source"):
            L.append(f"- if you agree the checker is mistaken: run_pack.py --accept-source {i['suggest_accept_source']}")
        if i.get("human_next_step"):
            L.append(f"- next step: {i['human_next_step']}")
        L.append("")
    return "\n".join(L)


def main(argv=None, agent_factory=None, client=None):
    ap = argparse.ArgumentParser(prog="resolve_sources", description="LLM follow-up on the Source Finder's JSON report.")
    ap.add_argument("--report", required=True, help="path to <CODE>_source_report.json")
    ap.add_argument("--folder", help="company folder (default: the folder holding the report)")
    ap.add_argument("--plan-only", action="store_true", help="write the course of action for every issue; no network, no API")
    ap.add_argument("--dry-run", action="store_true", help="build prompts, tools and SDK options for every issue; no API call, no network")
    ap.add_argument("--min-year", type=int, help="ignore issues older than this year (default meeting year - 2: the pack reads three annual reports)")
    ap.add_argument("--only", help="comma list of issue ids to run, e.g. NOM-2026-missing")
    ap.add_argument("--redo", action="store_true", help="redo issues a previous resolution already settled")
    ap.add_argument("--no-web", dest="web", action="store_false", help="no WebSearch/WebFetch (ASX search only)")
    ap.add_argument("--budget-per-issue", type=float, default=1.0)
    ap.add_argument("--budget-total", type=float, default=8.0)
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--max-calls", type=int, default=25, help="tool-call allowance told to the model")
    ap.add_argument("--effort", default="medium", choices=["low", "medium", "high"])
    ap.add_argument("--today", default=datetime.now().strftime("%d %B %Y"))
    a = ap.parse_args(argv)

    rpath = Path(a.report).resolve()
    rj = load_report(rpath)
    code = rj["company"]["code"]
    folder = Path(a.folder).resolve() if a.folder else rpath.parent
    my, first = rj["run"]["meeting_year"], rj["run"]["first_year"]
    min_year = a.min_year if a.min_year is not None else my - 2
    issues = build_issues(rj, folder, min_year)
    all_issues = list(issues)
    if a.only:
        want = {x.strip() for x in a.only.split(",")}
        issues = [i for i in issues if i["id"] in want]
    print(f"resolve_sources {VERSION}: {code}, meeting year {my}, {len(issues)} issue(s), folder {folder}")

    prev, prev_all = {}, {}
    rjson = folder / f"{code}_resolution.json"
    if rjson.exists():
        try:
            prev_all = {i["id"]: i for i in json.loads(rjson.read_text(encoding="utf-8")).get("issues", [])}
        except Exception:
            prev_all = {}
        prev = {} if a.redo else prev_all

    if a.plan_only:
        txt = [f"# Course of action: {code} (meeting year {my})", ""] + [plan_text(i, rj) + "\n" for i in issues]
        if not issues:
            txt.append("No issues in the report: nothing to resolve.")
        out = folder / f"{code}_resolution_plan.md"
        out.write_text("\n".join(txt), encoding="utf-8")
        print("\n".join(txt))
        print(f"\nplan written to {out}")
        return 0

    if CS is None:
        print(f"STOP: the identity checker could not be loaded ({getattr(F, 'CS_ERROR', '')})")
        return 2
    ctx = {"company_name": None, "abn": None, "alts": []}
    try:
        reg = F.find_registry()
        ctx = CS.build_abn_context(code, None, None, [], reg if reg else "none", str(F.app_dir()))
    except Exception as e:
        print(f"registry could not be read ({e}); identity check limited")
    tried = {(t.get("url"), d["kind"], d["year"]) for d in rj["documents"] for t in (d.get("candidates_tried") or []) if t.get("url")}
    tried |= {(d.get("url"), d["kind"], d["year"]) for d in rj["documents"] if d.get("url") and d["status"] in ("saved", "existing")}
    cl = client or F.ASXClient(None)
    tb = Toolbox(folder, code, rj, cl, ctx, CS, pypdf, first, my, web_enabled=a.web, tried=tried)
    co = rj["company"]
    system = SYSTEM.format(name=co.get("name") or code, code=code, my=my, first=first, today=a.today, abn=co.get("abn") or "none on record",
                           foreign="yes" if co.get("foreign_incorporated") else "no", profile=co.get("doc_profile") or "n/a",
                           checklist=CHECKLIST_NOTE, max_calls=a.max_calls,
                           web_rule=" and a WebSearch of the company's investor pages" if a.web else "")

    if a.dry_run:
        _, names = sdk_options(tb, a, system)
        print("DRY RUN: SDK options built OK. tools:", ", ".join(names))
        for i in issues:
            print(f"  {i['id']}: prompt {len(user_prompt(i, rj))} chars" + ("" if i["in_scope"] else "  (out of scope)"))
        return 0

    agent = agent_factory() if agent_factory else SdkAgent()
    if not agent_factory and not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        print("STOP: set credentials in this window first (same as run_pack.py).")
        return 2
    log = open(folder / f"{code}_resolution_log.jsonl", "a", encoding="utf-8")
    results, total = [], 0.0
    for i in issues:
        rec = {"id": i["id"], "kind": i["kind"], "year": i["year"], "issue": i["issue"], "problem": PLAYBOOK[i["issue"]]["title"],
               "status": None, "reasons": [], "evidence": [], "changes": [], "files_final": [], "cost_usd": 0.0}
        if not i["in_scope"]:
            rec["status"] = "SKIPPED_OUT_OF_SCOPE"
            rec["reasons"].append(f"older than --min-year {min_year}")
            results.append(rec)
            continue
        pv = prev.get(i["id"])
        if pv and pv.get("status") in FINAL_OK and all((not f.get("sha256")) or (folder / f["file"]).exists() and sha_file(folder / f["file"]) == f["sha256"] for f in pv.get("files_final") or []):
            pv["carried_forward"] = True
            results.append(pv)
            print(f"  {i['id']}: already {pv['status']} (carried forward; --redo to repeat)")
            continue
        if total >= a.budget_total:
            rec["status"] = "NEEDS_HUMAN"
            rec["reasons"].append(f"total budget ${a.budget_total:.2f} reached before this issue")
            results.append(rec)
            continue
        print(f"  {i['id']}: {PLAYBOOK[i['issue']]['title']}")
        tb.reset_session()
        if i["issue"] == "unchecked":
            p = tb._resolve(i["file"])
            r = tb.check(p, i["kind"], i["year"]) if p else {"verdict": "not_checked", "reasons": ["file not in the folder"]}
            rec["status"] = "RESOLVED" if r.get("verdict") == "confirmed" else "NEEDS_HUMAN"
            rec["reasons"] = [f"checker verdict {r.get('verdict')}"] + list(r.get("reasons") or [])[:3]
            rec["files_final"] = [{"file": i["file"], "verdict": r.get("verdict")}]
            results.append(rec)
            continue
        prompt = user_prompt(i, rj)
        run = asyncio.run(agent.run(i, tb, rj, a, system, prompt, log))
        total += run["cost"]
        adj = adjudicate(i, run["proposal"], tb, a.web, my)
        rec.update(status=adj["status"], reasons=adj["reasons"] + ([f"agent error: {run['error']}"] if run["error"] else []),
                   evidence=adj["evidence"], files_final=adj["files_final"], cost_usd=round(run["cost"], 4),
                   proposed_outcome=adj.get("proposed_outcome"), summary=(run["proposal"] or {}).get("summary", ""),
                   human_next_step=(run["proposal"] or {}).get("human_next_step", ""), suggest_accept_source=adj["suggest_accept_source"],
                   rem_report=adj["rem_report"], changes=list(tb.changes), tool_calls=len(tb.calls), turns=run["turns"])
        log.write(json.dumps({"issue": i["id"], "final_text": run["text"][-3000:], "adjudication": adj["status"]}, default=str) + "\n")
        log.flush()
        results.append(rec)
        print(f"    -> {rec['status']}" + (f"  ({'; '.join(rec['reasons'][:2])})" if rec["reasons"] else ""))
    log.close()

    if a.only:                      # a partial run keeps the earlier records of the issues it did not touch
        done = {r["id"] for r in results}
        valid = {i["id"] for i in all_issues}
        results += [p for pid, p in prev_all.items() if pid not in done and pid in valid]
    by = {}
    for r in results:
        by[r["status"]] = by.get(r["status"], 0) + 1
    blocking = []
    byid = {i["id"]: i for i in all_issues}
    for r in results:
        if is_blocking(byid[r["id"]], r["status"], my) and r["status"] != "SKIPPED_OUT_OF_SCOPE":
            blocking.append({"id": r["id"], "status": r["status"], "why": (r.get("reasons") or [r["status"]])[0] if r["status"] == "NEEDS_HUMAN" else "document not published; the pack cannot run this part",
                             "next": r.get("human_next_step") or ""})
    res = {"schema_version": SCHEMA, "tool": "resolve_sources", "tool_version": VERSION, "generated": datetime.now().isoformat(timespec="seconds"),
           "company": co, "meeting_year": my, "source_report": {"file": str(rpath), "generated": rj.get("generated")},
           "settings": {"min_year": min_year, "web": a.web, "effort": a.effort, "model": os.environ.get("ORG_MODEL") or "default",
                        "budget_per_issue": a.budget_per_issue, "budget_total": a.budget_total},
           "pack_ready": (None if a.only and len(results) < len(all_issues) else not blocking), "partial_run": bool(a.only),
           "blocking": blocking,
           "summary": {"issues": len(results), "by_status": by, "cost_usd": round(total, 4)}, "issues": results}
    rjson.write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    (folder / f"{code}_resolution.md").write_text(render_md(res), encoding="utf-8")
    ready = {True: "YES", False: "NO", None: "not assessed (partial --only run)"}[res["pack_ready"]]
    print(f"\npack ready: {ready}; {res['summary']['by_status']}; cost ${total:.2f}")
    print(f"written: {rjson}\n         {folder / (code + '_resolution.md')}")
    return 0 if res["pack_ready"] else (1 if res["pack_ready"] is False else 3)


if __name__ == "__main__":
    sys.exit(main())
