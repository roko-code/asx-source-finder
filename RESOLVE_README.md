# Source resolution step (resolve_sources.py v1.0, 7 Dec 2026)

The Source Finder finds, downloads and checks documents. This step takes its JSON report (`<CODE>_source_report.json`) and works
through **every issue in it**, using an LLM with a small set of guarded tools, then writes what happened.

```
python resolve_sources.py --report C:\...\inputs\ORG\ORG_source_report.json --plan-only   # the course of action per issue; no network, no API
python resolve_sources.py --report ...\ORG_source_report.json --dry-run                   # builds prompts, tools and SDK options; no API call
python resolve_sources.py --report ...\ORG_source_report.json                             # the real step (API cost)
```
Run it from the project's `.venv` (it needs `claude-agent-sdk`, `pypdf`, `requests`, `beautifulsoup4`). Credentials are the same environment
variables as `run_pack.py` (`ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY`, optional `ORG_MODEL`).
Useful flags: `--only NOM-2026-missing`, `--min-year 2024` (default meeting year minus 2: the pack reads three annual reports; older issues are listed and skipped),
`--no-web` (ASX search only), `--budget-per-issue 1.0`, `--budget-total 8.0`, `--redo`, `--effort low|medium|high`.

## Course of action for every issue in the JSON

| Issue (JSON `needs_follow_up.issue`) | What the model does | Outcomes it may propose |
|---|---|---|
| `missing` (AR, CGS, NOM) | Reads the candidates already tried (never repeats a URL). Lists ASX announcements for the issue year **and the next year** with headline variants, fetches the likeliest, reads the checker's verdict, saves a confirmed one. A suspect one is saved only with a written reason and evidence. If ASX has nothing usable, web-searches the company's investor pages. CGS: if no separate statement exists, looks inside the annual report. | FOUND_AND_SAVED, IN_ANNUAL_REPORT (CGS), NOT_PUBLISHED, UNRESOLVED |
| `wrong` | Looks at what the file really is. If clearly wrong, moves it to `_rejected\` (never deletes) and follows the `missing` course. If it thinks the checker is mistaken it cannot keep the file; it can only suggest a false alarm with evidence. | REPLACED, NOT_PUBLISHED, FALSE_ALARM_SUGGESTED, UNRESOLVED |
| `suspect` | Reads the checker's reasons, then the cover and first pages, and searches the PDF for the entity (name or ABN), the period end and the document type. Harmless causes (trading name, short document, odd layout) can be confirmed; a real contradiction means quarantine and replace. | CONFIRMED_WITH_EVIDENCE, REPLACED, UNRESOLVED |
| `fallback` | Looks for a proper annual report the Finder passed over; otherwise inspects the fallback for a directors' report, financial statements, remuneration report and auditor's report. | ACCEPTED_WITH_EVIDENCE, REPLACED, UNRESOLVED |
| `remuneration_report_missing` | Searches the annual report for remuneration markers (UK-style, US-style, committee reports, KMP, STI/LTI). If inside the report, reports the PDF page. Otherwise searches ASX for a separate remuneration report (kind REM), then the company's site. | LOCATED_IN_AR, FOUND_SEPARATE, NOT_PUBLISHED_SEPARATELY, UNRESOLVED |
| `remuneration_report_not_located` | Same first step as above; if found in the report it is located, if not it continues as for `missing`. | as above |
| `unchecked` (derived: saved with checking off) | No model: the program runs the deterministic checker. | RESOLVED or NEEDS_HUMAN |

`python resolve_sources.py --report ... --plan-only` prints and saves this plan for your actual report, issue by issue, including what the checker said and what was already tried.

## The model proposes; the program decides

* **Evidence is machine-checked.** Each claim (entity, period, document type, remuneration report) must carry a quote copied from the PDF text and a PDF page number.
  The program looks the quote up in the file; a quote it cannot find is discarded. Accepting a suspect or fallback file needs verified quotes for **entity, period and document type**.
* **The checker is never overridden.** A candidate the checker calls WRONG cannot be saved. A file saved by the model is re-checked by the program, not trusted.
* **"Not published" needs real searching.** It is accepted only if the tool log shows `asx_list` for the issue year or the next year, a web search (unless `--no-web`), and, for remuneration reports, a search of that year's annual report.
* **Nothing is deleted.** Replaced or rejected files go to `_rejected\` with a note; downloads are staged in `_resolve\candidates\` until saved.
* **Out of scope by construction.** Only AR, CGS, NOM and REM can be fetched or saved. ASA Voting Intentions / AGM reports and the ASA website are refused, so a held-out document cannot enter through this step. The model has no shell and no file-write tool.

## Final statuses (in `<CODE>_resolution.json` and `.md`)
`RESOLVED` (checker confirmed) · `RESOLVED_ON_EVIDENCE` (checker not sure, verified evidence) · `LOCATED` (remuneration report found in the annual report, with page) ·
`NOT_PUBLISHED` (searched thoroughly) · `NEEDS_HUMAN` (with the reason and the next step; for a false-alarm suggestion, the exact `--accept-source` line) · `SKIPPED_OUT_OF_SCOPE`.
`pack_ready` is false while any meeting-year AR, CGS, NOM or remuneration report, or the prior-year AR, is `NEEDS_HUMAN` or `NOT_PUBLISHED`. Exit code 0 = ready, 1 = a person must act, 2 = setup problem, 3 = a partial `--only` run (readiness not assessed; earlier records of the other issues are kept).

A second run carries settled issues forward (checked against each file's hash) and only works on what is left; `--redo` repeats everything.
The original `<CODE>_source_report.*` files are never edited by this step; `<CODE>_resolution.json` is the later record.

## When a person has to step in (typical flow)
1. A required meeting-year document stays `NEEDS_HUMAN` or `NOT_PUBLISHED`: `<CODE>_resolution.md` says what and what to try. Find the document yourself and save it under its standard name (`ORG_2026_NOM.pdf`) in the company folder.
2. `python run_pack.py --company ORG --preflight` (free, offline) is all that is needed to see whether the pack can now run: it looks at the files directly, runs its own identity check, and needs no JSON. (`run_pack.py` has no `--check-only`; `--preflight` is its equivalent.)
3. Only if you want this step to work on the remaining issues again: refresh the Finder's report first, because the JSON was written before you added the file:
   `python asx_source_finder.py --cli --check-only --code ORG --year 2026 --dir C:\...\inputs` (writes a fresh `<CODE>_source_report.json` from the files now in the folder; it does not search or download).
   That refresh drops the list of URLs the first Finder run had tried, so the resolver may look at some of them again. Then run `resolve_sources.py`.

## How run_pack.py uses the resolution (run_pack v3.3)
`run_pack.py` looks for `<CODE>_resolution.json` in `inputs\<CODE>\` then `inputs\`. A file the checker calls SUSPECT is shown as "SUSPECT (reviewed: cleared by resolver on verified evidence)" and no longer blocks `--strict-source-check`, but only if
(a) the issue's status is `RESOLVED_ON_EVIDENCE`, (b) the file's SHA-256 still equals the one recorded, so any later edit or replacement cancels it, and (c) the record holds verified quotes for entity, period and document type (`run_pack.py` checks this again itself).
A WRONG file is never cleared this way; only `--accept-source` does that. The manifest records the resolution file's hash and which files it was used for. `--no-resolution` ignores the file.

## What has and has not been tested
Tested without any API call: the tools and every guard, evidence verification, the adjudication rules, the file moves, carry-forward, plan-only and dry-run, the SDK tool wrappers and the SDK stream handling (against a faked stream), using the real checker and real PDFs.
**Not yet tested: a live model run.** Prompts, turn counts and cost per issue are unmeasured. Run `--only` on one known issue first (for example a missing NOM) and read `<CODE>_resolution_log.jsonl` before running a batch.
