"""Read-only probe: list a company's ASX announcements so we can see the real headlines.

Run from the asx-source-finder folder (needs the same packages as the finder, and access to asx.com.au):

    python probe_announcements.py --codes ALL RPL SNZ BJY MFG GLC NWS EF2 FDC NXG WEB --years 2025 2026

Writes probe_announcements.txt next to this file: for each code and year, first a RELEVANT section (annual report, results,
notice, proxy, circular, meeting, governance, remuneration, 4E, 4G) and then the full list of headlines. Nothing is downloaded
except the announcement lists, and nothing in your folders is changed.
"""
import argparse, datetime as dt, re, sys, time
from pathlib import Path

import asx_source_finder as F

REL = re.compile(r"annual report|annual financial|financial report|4e\b|4g\b|results|notice|proxy|circular|14a|meeting|agm|"
                 r"governance|remuneration|sustainability|integrated report|10-k|20-f|40-f", re.I)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", nargs="+", required=True)
    ap.add_argument("--years", nargs="+", type=int, default=[dt.date.today().year - 1, dt.date.today().year])
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--out", default=str(Path(__file__).with_name("probe_announcements.txt")))
    a = ap.parse_args()
    client = F.ASXClient()
    lines = [f"probe_announcements.py, finder {F.APP_VERSION}, run {dt.datetime.now().isoformat(timespec='seconds')}", ""]
    for code in [c.upper() for c in a.codes]:
        for y in a.years:
            try:
                anns = client.search_announcements(code, y) or []
            except Exception as e:  # keep going: one failed lookup must not lose the others
                lines += [f"=== {code} {y}: ERROR {e!r}", ""]
                continue
            lines.append(f"=== {code} {y}: {len(anns)} announcements")
            rel = [x for x in anns if REL.search(x.get("headline") or "")]
            lines.append(f"--- relevant ({len(rel)})")
            for x in rel:
                lines.append(f"  {x.get('date', '')}  {x.get('headline', '')}  | {x.get('reported_size_bytes', '')} bytes | {x.get('url', '')}")
            lines.append("--- all")
            for x in anns:
                lines.append(f"  {x.get('date', '')}  {x.get('headline', '')}")
            lines.append("")
            time.sleep(a.delay)
    Path(a.out).write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
