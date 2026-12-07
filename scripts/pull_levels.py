#!/usr/bin/env python3
# Levels relay: scripts/pull_levels.py
# Author: Richard B. Price Jr.
#
# Commits the three dip-protocol levels to this repo every 6 hours so the
# dashboard never depends on a hand-typed browser entry again:
#   wma200         computed here from raw daily closes (pure math, no vendor
#                  can gate it): SMA of the last 200 completed weekly
#                  (Sunday UTC) closes
#   realized_price pulled from on-chain vendors
#   mvrv_z         pulled from bitcoin-data.com (same endpoint the Netlify
#                  function already uses in production; free tier may lag
#                  days behind - the true as-of date is recorded and the
#                  dashboard judges freshness itself)
#
# Honesty rules (same bug-class discipline as the whole stack):
# - Each metric is independent: one failing never blocks the others.
# - A failed metric KEEPS the previous good value in data/levels.json
#   (its old as-of date stands; the reader judges staleness by date).
# - A run where every metric fails writes NOTHING over the good file.
# - Every failed attempt is named in data/levels_manifest.json.
# - No value is ever fabricated, interpolated, or carried with a fresher
#   date than its source gave it.
import json
import statistics
import sys
import datetime
import pathlib

import requests

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json",
}
DAY = 86400
# 200 weeks of Sunday closes needs ~1407 daily closes; pull margin on top.
NEED_DAYS = 1407
WMA_WEEKS = 200

# ---------------------------------------------------------------- fetchers

def _get_json(url, params=None):
    r = requests.get(url, params=params, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def closes_cryptocompare():
    j = _get_json("https://min-api.cryptocompare.com/data/v2/histoday",
                  {"fsym": "BTC", "tsym": "USD", "limit": 1500})
    if j.get("Response") != "Success":
        raise ValueError("cryptocompare: " + str(j.get("Message", "bad response"))[:120])
    rows = j["Data"]["Data"]
    return [(int(r["time"]), float(r["close"])) for r in rows if r.get("close")]


def closes_coinbase():
    # 300 candles per page; walk back 5 pages for ~1500 days.
    out = {}
    end = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0)
    for _ in range(5):
        start = end - datetime.timedelta(days=299)
        j = _get_json("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                      {"granularity": 86400,
                       "start": start.isoformat(), "end": end.isoformat()})
        if not isinstance(j, list):
            raise ValueError("coinbase: unexpected shape")
        for c in j:  # [time, low, high, open, close, volume]
            out[int(c[0])] = float(c[4])
        end = start - datetime.timedelta(days=1)
    return sorted(out.items())


def closes_bitstamp():
    out = {}
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    for page in range(2):
        start = now - DAY * 1000 * (page + 1)
        j = _get_json("https://www.bitstamp.net/api/v2/ohlc/btcusd/",
                      {"step": 86400, "limit": 1000, "start": start})
        for c in j.get("data", {}).get("ohlc", []):
            out[int(c["timestamp"])] = float(c["close"])
    return sorted(out.items())


CLOSES_SOURCES = [
    ("cryptocompare", closes_cryptocompare),
    ("coinbase", closes_coinbase),
    ("bitstamp", closes_bitstamp),
]


def realized_bgeometrics():
    # Field name is detected, not assumed: the row's single finite numeric
    # field besides unixTs is the price. Endpoint follows the proven
    # /api/v1/mvrv-zscore pattern; first live run proves or names it.
    j = _get_json("https://bitcoin-data.com/api/v1/realized-price")
    if not isinstance(j, list) or not j:
        raise ValueError("bgeometrics realized: unexpected shape")
    latest = None
    for r in j:
        if not isinstance(r, dict) or not r.get("d"):
            continue
        val = None
        for k, v in r.items():
            if k in ("unixTs", "d"):
                continue
            if isinstance(v, (int, float)) and v == v and v > 0:
                val = float(v)
        if val is None:
            continue
        if latest is None or str(r["d"]) > str(latest[1]):
            latest = (val, str(r["d"]))
    if latest is None:
        raise ValueError("bgeometrics realized: no valid rows")
    if not (5000 <= latest[0] <= 500000):
        raise ValueError("bgeometrics realized: implausible value %r" % latest[0])
    return {"value": round(latest[0], 2), "asOf": latest[1],
            "source": "bitcoin-data.com (BGeometrics)"}


def realized_bitbo():
    # Keyless attempt; docs show an api_key param, so this may 401/403.
    # If it does, the manifest names it and the chain moves on.
    end = datetime.date.today()
    start = end - datetime.timedelta(days=14)
    j = _get_json("https://charts.bitbo.io/api/v1/realized-price/",
                  {"start_date": start.isoformat(), "end_date": end.isoformat()})
    rows = j.get("data")
    if not isinstance(rows, list) or not rows:
        raise ValueError("bitbo realized: unexpected shape")
    d, v = rows[-1][0], float(rows[-1][1])
    if not (5000 <= v <= 500000):
        raise ValueError("bitbo realized: implausible value %r" % v)
    return {"value": round(v, 2), "asOf": str(d), "source": "charts.bitbo.io"}


REALIZED_SOURCES = [
    ("bgeometrics", realized_bgeometrics),
    ("bitbo", realized_bitbo),
]


def mvrvz_bgeometrics():
    # Same endpoint + shape signals.js v7.8 serves in production.
    j = _get_json("https://bitcoin-data.com/api/v1/mvrv-zscore")
    if not isinstance(j, list) or not j:
        raise ValueError("bgeometrics mvrv-z: unexpected shape")
    latest = None
    for r in j:
        if not isinstance(r, dict) or not r.get("d"):
            continue
        v = r.get("mvrvZscore")
        if not isinstance(v, (int, float)) or v != v:
            continue
        if latest is None or str(r["d"]) > str(latest[1]):
            latest = (float(v), str(r["d"]))
    if latest is None:
        raise ValueError("bgeometrics mvrv-z: no valid rows")
    return {"value": round(latest[0], 4), "asOf": latest[1],
            "source": "bitcoin-data.com (BGeometrics)"}


MVRVZ_SOURCES = [("bgeometrics", mvrvz_bgeometrics)]

# ----------------------------------------------------------- wma200 math

def validate_closes(rows, now_ts):
    """rows: sorted [(unix_ts, close)]. Same gates as the replay engine:
    enough history, ascending, no >3d hole, fresh end, positive closes."""
    if not rows or len(rows) < NEED_DAYS:
        raise ValueError("closes: only %d days, need %d" % (len(rows or []), NEED_DAYS))
    prev = None
    for ts, c in rows:
        if c <= 0:
            raise ValueError("closes: non-positive close at %d" % ts)
        if prev is not None:
            if ts <= prev:
                raise ValueError("closes: not ascending at %d" % ts)
            if ts - prev > 3 * DAY:
                raise ValueError("closes: hole > 3d before %d" % ts)
        prev = ts
    if now_ts - rows[-1][0] > 3 * DAY:
        raise ValueError("closes: stale end (%.1fd old)" % ((now_ts - rows[-1][0]) / DAY))
    return rows


def wma200_from_closes(rows, now_ts):
    """SMA of the last 200 completed weekly (Sunday UTC) closes."""
    sundays = []
    for ts, c in rows:
        d = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        if d.weekday() == 6:  # Sunday
            sundays.append((d.date(), c))
    # completed weeks only: today's candle is still forming, so a Sunday
    # equal to today is a partial week and must not enter the average
    today = datetime.datetime.fromtimestamp(now_ts, datetime.timezone.utc).date()
    sundays = [s for s in sundays if s[0] < today]
    if len(sundays) < WMA_WEEKS:
        raise ValueError("wma200: only %d Sunday closes, need %d" % (len(sundays), WMA_WEEKS))
    last200 = sundays[-WMA_WEEKS:]
    for (d1, _), (d2, _) in zip(last200, last200[1:]):
        if (d2 - d1).days != 7:
            raise ValueError("wma200: non-consecutive weeks %s -> %s" % (d1, d2))
    if (today - last200[-1][0]).days > 8:
        raise ValueError("wma200: freshest Sunday %s too old" % last200[-1][0])
    return {"value": round(statistics.fmean(c for _, c in last200)),
            "asOf": last200[-1][0].isoformat(),
            "method": "SMA of last %d completed weekly (Sunday UTC) closes" % WMA_WEEKS}


def metric_wma200(closes_sources, now_ts, errors):
    for name, getter in closes_sources:
        try:
            rows = validate_closes(sorted(set(getter())), now_ts)
            out = wma200_from_closes(rows, now_ts)
            out["source"] = "computed from %s daily closes" % name
            return out
        except Exception as e:
            errors.append("wma200/%s: %s" % (name, str(e)[:200]))
    return None


def metric_chain(sources, label, errors):
    for name, getter in sources:
        try:
            return getter()
        except Exception as e:
            errors.append("%s/%s: %s" % (label, name, str(e)[:200]))
    return None

# ------------------------------------------------------------------ main

def main(outdir, overrides=None):
    """overrides is a test hook: {metric: callable} replacing the chains."""
    out = pathlib.Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = int(now.timestamp())
    errors, got = [], {}
    o = overrides or {}

    if "wma200" in o:
        try:
            got["wma200"] = o["wma200"]()
        except Exception as e:
            errors.append("wma200/test: %s" % str(e)[:200])
            got["wma200"] = None
    else:
        got["wma200"] = metric_wma200(CLOSES_SOURCES, now_ts, errors)

    for key, sources in (("realized_price", REALIZED_SOURCES), ("mvrv_z", MVRVZ_SOURCES)):
        if key in o:
            try:
                got[key] = o[key]()
            except Exception as e:
                errors.append("%s/test: %s" % (key, str(e)[:200]))
                got[key] = None
        else:
            got[key] = metric_chain(sources, key, errors)

    path = out / "levels.json"
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text()).get("metrics", {})
        except Exception:
            existing = {}

    metrics, kept = {}, []
    for key in ("wma200", "realized_price", "mvrv_z"):
        if got[key] is not None:
            m = dict(got[key])
            m["pulled"] = now_iso
            metrics[key] = m
        elif key in existing:
            metrics[key] = existing[key]  # old value, old asOf, old pulled
            kept.append(key)

    manifest = {"generated": now_iso, "errors": errors,
                "updated": [k for k in got if got[k] is not None],
                "kept_previous": kept}
    if metrics and any(got[k] is not None for k in got):
        payload = {"author": "Richard B. Price Jr.", "generated": now_iso,
                   "unit": "USD", "metrics": metrics}
        path.write_text(json.dumps(payload, indent=1))
    else:
        manifest["note"] = "no metric succeeded; levels.json left untouched"
    (out / "levels_manifest.json").write_text(json.dumps(manifest, indent=1))
    print(json.dumps(manifest))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data"))
