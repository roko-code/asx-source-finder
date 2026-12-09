# ASX Source Finder

Enter an ASX code, tick the documents you want, choose a folder, press Start. The program finds the documents on
the ASX announcements site, downloads them, **checks each file's own text** (company name or ABN, financial period,
document type) and writes `<CODE>_source_report.txt` in the folder: what was found, what is missing, and every
concern, worst first. No AI and no paid service is used; the checks are local rules.

## Run it
* Window: `python asx_source_finder.py` (needs `pip install requests beautifulsoup4 pypdf cryptography`)
* Without a window: `python asx_source_finder.py --cli --code ORG --year 2026 --dir C:\temp\out`
* Check files you already have (no internet): add `--check-only`, files named `<CODE>_<year>_<AR|CGS|NOM>.pdf`

## Make the single-file program
* Windows: double-click `build_windows.bat` -> `dist\ASX_Source_Finder.exe` (Windows may warn: unsigned program)
* Mac: `./build_mac.sh` on a Mac -> `dist/ASX_Source_Finder.app` (first open: right-click > Open)
Each must be built on its own system. To update the company list without rebuilding, put a newer
`reference\company_registry_seed.csv` next to the program; it is used in preference to the built-in copy.

## What the options do
* Meeting year + earlier annual reports (default 4 earlier, so 5 annual reports in all: the meeting year and the 4 before it): AR is searched year by year. The governance statement and the notice of meeting are fetched for the meeting year only (the notice search also looks in the previous calendar year, only to find an early-year meeting; a notice for another year is saved under its own year and flagged).
* Check each file: on = download candidates are tried in order (up to 3 for AR/CGS, 5 for notices) until one is CONFIRMED. If none is, a SUSPECT closest candidate is saved and flagged; a WRONG one is kept only in `_review\` (never under the standard file name) and the document is reported as not found. If the folder already holds files for the code, the log and report say so: a file with its standard name is checked, not searched for again.
* Annual-report headline matches are saved as `<CODE>_<year>_AR.pdf`; fallback matches (Appendix 4E, full year results...) as `<CODE>_<year>_AR_<case>.pdf`.
* A notice for a different meeting year is saved under its own year, never as the target year.
* ASA VI/AGM reports are ON by default: up to 5 years before the meeting year (never the meeting year itself), saved in a `vi_reports` subfolder; not checked. The old split-remuneration download for BHP, RIO, TCL, NAB, WBC, ANZ, WES, CSL and CSC has been removed.

## Limits
* CONFIRMED is evidence from the file's text, not proof that every page is there. About 10% of genuine files may come out SUSPECT.
* Headline matching can miss unusual titles; the report lists every candidate tried.
* For personal use; ASX terms apply to automated retrieval. Tell Claude about any file it gets wrong.

## Version 1.1 (7 Dec 2026): remuneration report and JSON output

* **Remuneration report.** The checker now records how the remuneration report was located in each annual report: `contents` (listed on the contents page), `scan` (heading found by scanning the file) or not located. Headings recognised include "Remuneration Report", "Directors' Remuneration Report", "Remuneration Committee Report", "Report on Directors' Remuneration", "Compensation Discussion and Analysis", "Executive Compensation" and "Compensation Committee Report".
* **Separate remuneration report (new tick box, on by default).** If an annual report does not contain one, the program searches the same year's ASX announcements for a separate remuneration report (or compensation report, information circular or proxy statement that is not a notice of meeting). It saves it as `<CODE>_<year>_REM.pdf`, checks it (company, period, a remuneration or compensation heading) and reports it. If none is found the report shows `MISSING REM` (HIGH for the meeting year).
* **Pack:** `run_pack.py` does not yet know `REM` files, so they are saved in the download folder but not copied to the pack inputs.
* **`<CODE>_source_report.json`** is written beside the text report. It lists every document (status, verdict, reasons, candidate URLs tried), the concerns, and a `needs_follow_up` list (`missing`, `suspect`, `wrong`, `fallback`, `remuneration_report_missing`, `remuneration_report_not_located`) for a later program or LLM step.
* The exceptional-companies list has been removed; nothing in the program depends on company names.
* `--types` now accepts `REM` (default `AR,CGS,NOM,VI,REM`). `test_rem.py` needs `reportlab`.

## Version 1.2 (7 Dec 2026)
- **One folder per company.** By default each company's files, its `_source_report.txt` / `.json` and its `vi_reports\` subfolder go to
  `<chosen folder>\<CODE>\`. Tick or untick "One folder per company" in the window; `--flat` on the command line puts everything directly in `--dir`.
  If the chosen folder is already named for the code (for example `inputs\ORG`), or already holds that company's files flat from an earlier run,
  that folder is used as it is, so nothing is split or downloaded twice.
- A mistyped code writes its report to the chosen folder and creates no company folder.
- `run_pack.py` v3.2 reads `inputs\<CODE>\` and `inputs\<CODE>\vi_reports\`, so choosing `ORG_SDK_Test\inputs` as the folder is enough.
- Tests: `test_folders.py` (new), `test_rem.py` (now importable), plus the earlier tests.

## Follow-up step (7 Dec 2026)
`resolve_sources.py` reads the JSON report and works through every missing, suspect, wrong, fallback and remuneration-report issue with an LLM and guarded tools.
See `RESOLVE_README.md`. Tests: `test_resolve.py`.
