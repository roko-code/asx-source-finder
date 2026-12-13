#!/usr/bin/env python3
"""run_batch.py - run the ASX Source Finder over many companies and show which ones still have problems.

Needs the internet (it searches and downloads from ASX), so run it while you are online. It works through the
S&P/ASX 300-sized list in the company registry (largest by market value first), one company at a time, and writes:

    <dir>\\<CODE>\\                       the finder's files and reports for each company (as the window does)
    <dir>\\_batch_summary_<year>.csv     one row per company: grade, status of AR / CGS / NOM / REM, concerns (open in Excel)
    <dir>\\_batch_summary_<year>.txt     the same, grouped: how many OK / CHECK / PROBLEM, which issues are most common
    <dir>\\_batch_log_<date>.txt         the finder's own log

It can be stopped (Ctrl+C) and started again: companies already done by THIS version of the finder are skipped.
After a new build of the finder, run it again and every company is searched afresh.

Examples (from the asx-source-finder folder, with the .venv active):
    python run_batch.py --dir C:\\Users\\jurok\\Downloads\\ASX_Batch --year 2026
    python run_batch.py --dir C:\\Users\\jurok\\Downloads\\ASX_Batch --year 2026 --limit 20         (a quick trial)
    python run_batch.py --dir C:\\Users\\jurok\\Downloads\\ASX_Batch --year 2026 --codes TCL,AIA,LYL,CSC
    python run_batch.py --dir C:\\Users\\jurok\\Downloads\\ASX_Batch --year 2026 --summary-only      (no internet needed)
    add --discard-pdfs to delete each company's PDFs once it has been checked (keeps the reports, saves disk space)
"""
import argparse
import csv
import json
import shutil
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import asx_source_finder as F

HERE = Path(__file__).resolve().parent
PROBE_CODE = "BHP"          # a code that must always work: used to tell "wrong code" from "no internet"
MARKER = "_batch_marker.json"


def say(msg=""):
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode(), flush=True)


# --------------------------------------------------------------------------------------------- the company list
def registry_rows():
    path = F.find_registry() or str(HERE / "reference" / "company_registry_seed.csv")
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]


def _cap(r):
    try:
        return float(r.get("mkt_cap_aud_m") or "")
    except ValueError:
        return -1.0


def pick_companies(a):
    rows = registry_rows()
    by_code = {r["asx_code"].upper(): r for r in rows if r.get("asx_code")}
    ranked = sorted(rows, key=_cap, reverse=True)
    rank = {r["asx_code"].upper(): i + 1 for i, r in enumerate(ranked)}
    if a.codes:
        txt = a.codes
        if txt.startswith("@"):
            txt = Path(txt[1:]).read_text(encoding="utf-8-sig").replace("\n", ",")
        codes = [c.strip().upper() for c in txt.replace(";", ",").split(",") if c.strip()]
    else:
        codes = [r["asx_code"].upper() for r in ranked[: a.top] if r.get("asx_code")]
    skipped = [c for c in codes if len(c) > 4]
    codes = [c for c in codes if len(c) <= 4]          # 5-letter codes are deferred-settlement lines (e.g. NWSLV), not companies
    if a.start_at > 1:
        codes = codes[a.start_at - 1:]
    if a.limit:
        codes = codes[: a.limit]
    return codes, by_code, rank, skipped


# --------------------------------------------------------------------------------------------- reading results
def report_json(base, code):
    """The company's report; for a code ASX has no data on the finder writes it straight into the batch folder, not a company folder."""
    for p in (Path(base) / code / f"{code}_source_report.json", Path(base) / f"{code}_source_report.json"):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
    return None


def done_already(base, code, year, any_version):
    js = report_json(base, code)
    if not js:
        return False
    if (js.get("run") or {}).get("meeting_year") != year:
        return False
    return any_version or js.get("tool_version") == F.APP_VERSION


def cell(doc):
    """One word for a document: OK, FALLBACK, SUSPECT, REVIEW (only a wrong one found), MISSING, UNCHECKED, or - (not asked for)."""
    if not doc:
        return "-"
    st, v = doc.get("status"), doc.get("verdict")
    if doc.get("not_applicable"):
        return "N/A"            # 1.2.7: e.g. a trust holds no AGM
    if st in ("missing", "failed"):
        return "MISSING"
    if st == "review":
        return "REVIEW"
    if v == "wrong":
        return "WRONG"
    if v == "suspect":
        return "SUSPECT"
    if doc.get("fallback"):
        return "FALLBACK"
    if v is None:
        return "UNCHECKED"
    return "OK"


def summarise(js, reg, rank):
    run, docs = js.get("run") or {}, js.get("documents") or []
    my = run.get("meeting_year")
    code = (js.get("company") or {}).get("code", "")

    def one(kind):
        # the document for this meeting: the latest year the finder looked for (a December year-end company's AR for a 2026 meeting is FY2025)
        c = sorted((d for d in docs if d["kind"] == kind), key=lambda d: d["year"])
        return c[-1] if c else None

    ar, cgs, nom, rem = one("AR"), one("CGS"), one("NOM"), one("REM")
    cells = {"AR": cell(ar), "CGS": cell(cgs), "NOM": cell(nom), "REM": cell(rem)}
    conc = js.get("concerns") or []
    sev = Counter(c.get("severity") for c in conc)
    high = [c["text"] for c in conc if c.get("severity") == "HIGH"]
    issues = []
    if not run.get("valid_code", True):
        issues.append("NO_ASX_DATA")
    else:
        for k in ("AR", "NOM", "CGS", "REM"):
            if cells[k] not in ("OK", "-", "N/A"):
                issues.append(f"{k}:{cells[k]}")
    problem = ("NO_ASX_DATA" in issues or cells["AR"] in ("MISSING", "REVIEW", "WRONG") or cells["NOM"] in ("MISSING", "REVIEW", "WRONG")
               or sev.get("HIGH", 0) > 0)
    check = any(i for i in issues if not i.startswith("CGS:MISSING") and not i.startswith("REM:MISSING")) or "REM:MISSING" in issues
    grade = "PROBLEM" if problem else ("CHECK" if check else "OK")
    nm = nom
    return {
        "rank": rank.get(code, ""), "code": code, "name": (js.get("company") or {}).get("name") or reg.get("company_name", ""),
        "mkt_cap_aud_m": reg.get("mkt_cap_aud_m", ""), "gics_group": reg.get("gics_group", ""),
        "doc_profile": (js.get("company") or {}).get("doc_profile", ""), "country": (js.get("company") or {}).get("country_of_incorporation", ""),
        "asa_report_2024_25": reg.get("asa_report_2024_25", ""),
        "grade": grade, "AR": cells["AR"], "CGS": cells["CGS"], "NOM": cells["NOM"], "REM": cells["REM"],
        "meeting_date": ((nm or {}).get("extras") or {}).get("meeting_date") or "",
        "high": sev.get("HIGH", 0), "med": sev.get("MED", 0), "low": sev.get("LOW", 0),
        "first_high_concern": (high[0] if high else "")[:200], "issues": " ".join(issues),
        "tool_version": js.get("tool_version", ""), "meeting_year": my,
    }


COLS = ["rank", "code", "name", "mkt_cap_aud_m", "gics_group", "doc_profile", "country", "asa_report_2024_25", "grade", "AR", "CGS", "NOM",
        "REM", "meeting_date", "high", "med", "low", "first_high_concern", "issues", "tool_version", "meeting_year"]


def write_summary(base, year, by_code, rank):
    base = Path(base)
    rows = []
    names = {p.name for p in base.iterdir() if p.is_dir() and not p.name.startswith("_")}
    names |= {p.name.split("_source_report")[0] for p in base.glob("*_source_report.json")}
    for nm in sorted(names):
        js = report_json(base, nm)
        if js and (js.get("run") or {}).get("meeting_year") == year:
            rows.append(summarise(js, by_code.get(nm.upper(), {}), rank))
    rows.sort(key=lambda r: (r["rank"] if isinstance(r["rank"], int) else 99999, r["code"]))
    csv_path = base / f"_batch_summary_{year}.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)
    g = Counter(r["grade"] for r in rows)
    L = [f"ASX Source Finder batch summary - meeting year {year} - {len(rows)} companies - written {datetime.now():%Y-%m-%d %H:%M}",
         f"Finder version(s): {', '.join(sorted({r['tool_version'] for r in rows if r['tool_version']}))}", "",
         f"OK {g['OK']}   CHECK {g['CHECK']}   PROBLEM {g['PROBLEM']}",
         "  OK      AR, NOM (and CGS, REM where they apply) found and confirmed, no high concerns",
         "  CHECK   everything needed was found but something is only SUSPECT, a fallback, or a CGS/REM is missing",
         "  PROBLEM no ASX data, or the annual report or notice of meeting is missing / only a wrong one was found, or a high concern", "",
         "MOST COMMON ISSUES (companies affected)"]
    ic = Counter(i for r in rows for i in r["issues"].split())
    for k, n in ic.most_common():
        L.append(f"  {n:4d}  {k}")
    L += ["", "PROBLEM COMPANIES (largest first)"]
    for r in rows:
        if r["grade"] == "PROBLEM":
            L.append(f"  {r['code']:<5} {r['name'][:34]:<34} AR {r['AR']:<9} NOM {r['NOM']:<9} {r['issues']}")
    L += ["", "CHECK COMPANIES (largest first)"]
    for r in rows:
        if r["grade"] == "CHECK":
            L.append(f"  {r['code']:<5} {r['name'][:34]:<34} AR {r['AR']:<9} NOM {r['NOM']:<9} {r['issues']}")
    txt_path = base / f"_batch_summary_{year}.txt"
    txt_path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return rows, csv_path, txt_path, "\n".join(L)


# --------------------------------------------------------------------------------------------- the run
def clear_old_files(base, code):
    """Fresh search: remove this company's PDFs and _review from an earlier run. Only inside a folder this script created."""
    d = Path(base) / code
    if not (Path(base) / MARKER).exists() or not d.is_dir():
        return
    for p in d.glob(f"{code}_*.pdf"):
        p.unlink()
    for sub in ("_review", "_rejected"):
        if (d / sub).is_dir():
            shutil.rmtree(d / sub, ignore_errors=True)


def discard_pdfs(base, code):
    d = Path(base) / code
    for p in d.glob("*.pdf"):
        p.unlink()
    for sub in ("_review", "_rejected", "vi_reports"):
        if (d / sub).is_dir():
            shutil.rmtree(d / sub, ignore_errors=True)


def main(argv=None, client_factory=None):
    ap = argparse.ArgumentParser(prog="run_batch", description="Run the ASX Source Finder over many companies.")
    ap.add_argument("--dir", required=True, help="folder for the batch (use a NEW folder, separate from your manual tests)")
    ap.add_argument("--year", type=int, default=datetime.now().year, help="meeting year (default: this year)")
    ap.add_argument("--top", type=int, default=300, help="how many companies, largest by market value first (default 300)")
    ap.add_argument("--codes", help="comma list of ASX codes, or @file.txt, instead of --top")
    ap.add_argument("--start-at", type=int, default=1, help="start at the Nth company of the list")
    ap.add_argument("--limit", type=int, default=0, help="stop after this many companies (for a trial)")
    ap.add_argument("--back", type=int, default=0, help="earlier annual reports as well as the meeting year (default 0: meeting year only)")
    ap.add_argument("--types", default="AR,CGS,NOM,REM", help="from AR,CGS,NOM,VI,REM (default AR,CGS,NOM,REM)")
    ap.add_argument("--no-check", action="store_true")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds to wait between companies (default 1)")
    ap.add_argument("--max-minutes", type=float, default=0, help="stop cleanly after this long (0 = no limit)")
    ap.add_argument("--redo", action="store_true", help="search again even for companies already done by this version")
    ap.add_argument("--any-version", action="store_true", help="treat companies done by an older version as done")
    ap.add_argument("--discard-pdfs", action="store_true", help="delete each company's PDFs after it has been checked (reports are kept)")
    ap.add_argument("--summary-only", action="store_true", help="only rebuild the summary from the reports already in --dir (no internet needed)")
    a = ap.parse_args(argv)

    base = Path(a.dir)
    base.mkdir(parents=True, exist_ok=True)
    codes, by_code, rank, skipped = pick_companies(a)
    if a.summary_only:
        rows, csvp, txtp, text = write_summary(base, a.year, by_code, rank)
        say(text)
        say(f"\nWritten: {csvp}\n         {txtp}")
        return 0

    marker = base / MARKER
    if not marker.exists():
        marker.write_text(json.dumps({"created": datetime.now().isoformat(timespec="seconds"), "by": "run_batch.py"}), encoding="utf-8")
    logf = open(base / f"_batch_log_{datetime.now():%Y-%m-%d}.txt", "a", encoding="utf-8")

    def log(m, lvl="info"):
        logf.write(f"{datetime.now():%H:%M:%S} [{lvl}] {m}\n")
        logf.flush()

    types = {x.strip().upper() for x in a.types.split(",")}
    opts = F.Options("AR" in types, "CGS" in types, "NOM" in types, "VI" in types, not a.no_check, True, False, "REM" in types, True)
    eng = F.SourceFinder(base, opts, log=log)
    if client_factory:
        eng.client = client_factory()

    say(f"ASX Source Finder {F.APP_VERSION}: batch for meeting year {a.year}, {len(codes)} companies, folder {base}")
    if skipped:
        say(f"Skipped {len(skipped)} code(s) longer than 4 characters (deferred-settlement lines): {', '.join(skipped)}")
    try:
        probe_ok = bool(eng.client.verify_asx_code(PROBE_CODE, a.year))
    except Exception:
        probe_ok = False
    if not probe_ok:
        say("\nCannot reach the ASX announcements page (test code BHP returned nothing). Check the internet connection and run again.\n"
            "Nothing was changed. (Use --summary-only to look at results already in the folder.)")
        return 3

    t0, failures, n_done, n_skip = time.time(), 0, 0, 0
    try:
        for i, code in enumerate(codes, 1):
            if a.max_minutes and (time.time() - t0) / 60 >= a.max_minutes:
                say(f"\nStopping: --max-minutes {a.max_minutes} reached. Run again to continue.")
                break
            if not a.redo and done_already(base, code, a.year, a.any_version):
                n_skip += 1
                continue
            clear_old_files(base, code)
            c0 = time.time()
            try:
                reps = eng.run([code], a.year - a.back, a.year)
                rep = reps[0]
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001 - one bad company must not stop the sweep
                failures += 1
                log(f"{code}: failed: {e!r}", "error")
                say(f"[{i}/{len(codes)}] {code}: FAILED ({e!r})")
                if failures >= 5:
                    say("\nStopping: 5 companies in a row failed (internet down?). Run again to continue.")
                    break
                continue
            if not rep["valid_code"]:
                try:
                    alive = bool(eng.client.verify_asx_code(PROBE_CODE, a.year))
                except Exception:
                    alive = False
                if not alive:       # the internet went away mid-run: do not record this company as 'no ASX data'
                    for ext in ("txt", "json"):
                        for p in (base / code / f"{code}_source_report.{ext}", base / f"{code}_source_report.{ext}"):
                            if p.exists():
                                p.unlink()
                    say(f"\nStopping at {code}: the ASX page can no longer be reached. Run again to continue.")
                    break
            failures = 0
            n_done += 1
            js = report_json(base, code)
            row = summarise(js, by_code.get(code, {}), rank) if js else {"grade": "?", "AR": "?", "CGS": "?", "NOM": "?", "REM": "?", "issues": ""}
            say(f"[{i}/{len(codes)}] {code:<5} {row['grade']:<7} AR {row['AR']:<9} CGS {row['CGS']:<9} NOM {row['NOM']:<9} REM {row['REM']:<9} "
                f"({time.time() - c0:.0f}s)")
            if a.discard_pdfs:
                discard_pdfs(base, code)
            if a.delay:
                time.sleep(a.delay)
    except KeyboardInterrupt:
        say("\nStopped by you (Ctrl+C). Run the same command again to continue.")

    rows, csvp, txtp, text = write_summary(base, a.year, by_code, rank)
    say("\n" + text)
    say(f"\nThis run: {n_done} searched, {n_skip} already done. {(time.time() - t0) / 60:.1f} minutes.")
    say(f"Written: {csvp}\n         {txtp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
