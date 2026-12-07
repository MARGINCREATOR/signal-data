#!/usr/bin/env python3
# ETF flow relay: scripts/pull_flows.py
# Author: Richard B. Price Jr.
#
# Fetches the farside.co.uk/btc/ daily US spot ETF flow table from GitHub's
# network (both flow vendors refuse Netlify's server egress: ByKaranteli 401,
# Farside 403, observed 07 Dec 2026) and commits parsed daily totals to this
# repo. The SIGNAL Netlify function then reads them from
# raw.githubusercontent.com, a route no data vendor gates.
#
# Honesty rules (same bug class discipline as the whole stack):
# - Parse doubt (under 3 dated rows) writes NOTHING over the last good file.
# - Every failure lands in data/etf_flows_manifest.json errors, never filled.
# - The reader (signals.js v7.8) enforces a 48h freshness window on the
#   "generated" stamp, so a stalled relay degrades to an honest GAP, never
#   stale data posing as live.
# - Values are US$m exactly as published; parenthesized cells are negative.
import json
import re
import sys
import datetime
import pathlib

import requests

# Source LIST: the relay itself is multi-source by construction. Every entry
# is tried in order each run; the first whose table parses wins; every failed
# attempt is named in the manifest. Add a verified mirror as one line here.
URL = "https://farside.co.uk/btc/"
SOURCES = [
    ("farside", URL),
    # ("mirror-name", "https://..."),   # add verified mirrors here
]
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}
MONTHS = {"Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04", "May": "05", "Jun": "06",
          "Jul": "07", "Aug": "08", "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12"}

TAG_RE = re.compile(r"<[^>]+>")
TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S | re.I)
DATE_RE = re.compile(r"^(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})$")


def parse_rows(html):
    """Mirror of parseFarsideRows in signals.js v7.7/v7.8 (shape-tested against
    the live table on 06 Dec 2026). Returns sorted [{date, total}] or None."""
    rows = []
    for tr in TR_RE.findall(html or ""):
        cells = [TAG_RE.sub("", c).replace("&nbsp;", " ").replace("&amp;", " ").strip()
                 for c in CELL_RE.findall(tr)]
        if not cells:
            continue
        dm = DATE_RE.match(cells[0])
        if not dm:
            continue
        mo = MONTHS.get(dm.group(2))
        if not mo:
            continue
        last = cells[-1]
        neg = last.startswith("(") and last.endswith(")")
        try:
            val = float(re.sub(r"[(),]", "", last))
        except ValueError:
            continue
        rows.append({"date": f"{dm.group(3)}-{mo}-{int(dm.group(1)):02d}",
                     "total": -val if neg else val})
    if len(rows) < 3:
        return None
    rows.sort(key=lambda r: r["date"])
    return rows


def fetch_url(url):
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.text


def main(outdir, html_getter=None):
    """html_getter is a test hook; production walks SOURCES in order."""
    out = pathlib.Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {"generated": now, "errors": [], "attempts": []}
    sources = [("test", html_getter)] if html_getter else [
        (name, (lambda u: (lambda: fetch_url(u)))(url)) for name, url in SOURCES]
    rows, served = None, None
    for name, getter in sources:
        try:
            got = parse_rows(getter())
            if got is None:
                raise ValueError("table not confidently parsed (under 3 dated rows)")
            rows, served = got, name
            break
        except Exception as e:  # try the next source; name the failure
            manifest["errors"].append(f"{name}: {str(e)[:300]}")
            manifest["attempts"].append(name)
    if rows is not None:
        payload = {
            "author": "Richard B. Price Jr.",
            "generated": now,
            "source": served,
            "asset": "BTC",
            "unit": "US$m",
            "row_count": len(rows),
            "rows": rows,
        }
        (out / "etf_flows.json").write_text(json.dumps(payload, indent=1))
        manifest["source"] = served
        manifest["row_count"] = len(rows)
        manifest["latest"] = rows[-1]
    # a run with no healthy source keeps the last good etf_flows.json untouched
    (out / "etf_flows_manifest.json").write_text(json.dumps(manifest, indent=1))
    print(json.dumps(manifest))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data"))
