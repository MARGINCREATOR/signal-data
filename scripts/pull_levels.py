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




# ------------------------------------------------- computed MVRV-Z nowcast
# Z = (market cap - realized cap) / std(market cap), per the metric's
# published definition (Glassnode metric guide, fetched 2026-12-08).
# The free realized-cap feeds run ~7 days behind, so the CURRENT print is
# built by ANCHOR + DELTA: take the newest TRUE Z the delayed feed
# publishes (the anchor), then add the Z-movement since the anchor date
# computed from live market cap and supply, holding realized price at the
# anchor's last known value. Scale factors that are hard to reproduce
# exactly (history depth of the std, vendor smoothing) cancel in the
# delta. EVERY run proves the method on history first: it simulates this
# exact procedure at the operating lag across the overlap and REFUSES to
# emit a value when the simulated error exceeds the gates below. The
# delayed true print (dated honestly) is the fallback source.
Z_SANE_LO, Z_SANE_HI = -4.0, 12.0
NOWCAST_MIN_OVERLAP = 300      # days of lag-simulated history required
NOWCAST_P95_GATE = 0.15        # max allowed p95 |simulated - true|
NOWCAST_LAG_DAYS = 8           # operating lag the simulation mimics


def series_bgeometrics(endpoint, min_rows):
    """Full [(iso_date, value)] series from bitcoin-data.com, field detected."""
    j = _get_json("https://bitcoin-data.com/api/v1/" + endpoint)
    rows = []
    for r in (j if isinstance(j, list) else []):
        if not isinstance(r, dict) or not r.get("d"):
            continue
        val = None
        for k, v in r.items():
            if k in ("unixTs", "d"):
                continue
            if isinstance(v, (int, float)) and v == v:
                val = float(v)
        if val is None:
            continue
        rows.append((str(r["d"])[:10], val))
    rows.sort()
    if len(rows) < min_rows:
        raise ValueError("%s: only %d rows, need %d" % (endpoint, len(rows), min_rows))
    return rows


def closes_by_date(rows):
    """[(unix_ts, close)] -> {iso_date: close}, last write wins per date."""
    out = {}
    for ts, c in rows:
        d = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date().isoformat()
        out[d] = float(c)
    return out


# The scaling constant k = supply / std(market cap) is IMPLIED by the
# vendor's own series: on any day, z = supply*(price - realized_price)/std,
# so k_t = z_t / (price_t - realized_price_t). No market-cap vendor, no
# supply vendor, no API key: prices come from the same multi-source closes
# chain the 200WMA already uses (proven from GitHub runners), z and
# realized price from bitcoin-data.com (proven). k is taken as the median
# over a recent window, only on days where |price - rp| is large enough to
# divide by safely, and the whole procedure is re-proven on history every
# run before a value is allowed out.
K_MIN_GAP_FRAC = 0.05   # |price - rp| must exceed 5% of price to imply k
K_WINDOW = 45           # days of implied-k history the median is taken over
K_MIN_SAMPLES = 10      # medians over fewer implied points are refused


def implied_k(dates_sorted, px, rp, z, upto_date):
    """Median implied k over the K_WINDOW days ending at upto_date."""
    ks = []
    for d in reversed(dates_sorted):
        if d > upto_date:
            continue
        if len(ks) >= K_WINDOW:
            break
        p = px.get(d); r = rp.get(d); zz = z.get(d)
        if p is None or r is None or zz is None:
            continue
        gap = p - r
        if abs(gap) < K_MIN_GAP_FRAC * p:
            continue
        k = zz / gap
        if k == k and 0 < k:
            ks.append(k)
    if len(ks) < K_MIN_SAMPLES:
        raise ValueError("implied k: only %d usable days before %s, need %d"
                         % (len(ks), upto_date, K_MIN_SAMPLES))
    ks.sort()
    return ks[len(ks) // 2]


def compute_z_nowcast(px_by_date, rp_rows, z_rows, today_iso):
    """Anchor + delta via implied k. px_by_date: {iso_date: close}.
    rp_rows / z_rows: sorted [(iso_date, value)]. Raises by name."""
    px = dict(px_by_date)
    rp = dict(rp_rows)
    z = dict(z_rows)
    z_dates = [d for d, _ in z_rows]
    px_dates = sorted(px)
    if not px_dates or px_dates[-1] < (datetime.date.fromisoformat(today_iso)
                                       - datetime.timedelta(days=2)).isoformat():
        raise ValueError("nowcast: price data ends %s, too old for %s"
                         % (px_dates[-1] if px_dates else "never", today_iso))

    def last_at_or_before(sorted_dates, cutoff):
        lo, hi, best = 0, len(sorted_dates) - 1, None
        while lo <= hi:
            mid = (lo + hi) // 2
            if sorted_dates[mid] <= cutoff:
                best = sorted_dates[mid]; lo = mid + 1
            else:
                hi = mid - 1
        return best

    # re-prove the exact operating procedure at the operating lag
    errs = []
    for d, zt in z_rows[-900:]:
        if d not in px:
            continue
        cut = (datetime.date.fromisoformat(d)
               - datetime.timedelta(days=NOWCAST_LAG_DAYS)).isoformat()
        a = last_at_or_before(z_dates, cut)
        if a is None or a not in px:
            continue
        try:
            k_a = implied_k(z_dates, px, rp, z, a)
        except ValueError:
            continue
        z_hat = z[a] + k_a * (px[d] - px[a])
        errs.append(abs(z_hat - zt))
    if len(errs) < NOWCAST_MIN_OVERLAP:
        raise ValueError("nowcast: only %d simulated days, need %d"
                         % (len(errs), NOWCAST_MIN_OVERLAP))
    errs.sort()
    p95 = errs[int(0.95 * (len(errs) - 1))]
    mean_err = sum(errs) / len(errs)
    if p95 > NOWCAST_P95_GATE:
        raise ValueError("nowcast: simulated p95 error %.3f exceeds gate %.2f"
                         % (p95, NOWCAST_P95_GATE))

    # the live nowcast: the newest true print anchors the level
    anchor_d, anchor_z = z_rows[-1]
    if anchor_d not in px:
        raise ValueError("nowcast: anchor date %s missing from price data" % anchor_d)
    k_a = implied_k(z_dates, px, rp, z, anchor_d)
    p_now_date = px_dates[-1] if px_dates[-1] <= today_iso else today_iso
    z_now = anchor_z + k_a * (px[p_now_date] - px[anchor_d])
    if not (Z_SANE_LO <= z_now <= Z_SANE_HI):
        raise ValueError("nowcast: value %.3f outside sane range" % z_now)
    age = (datetime.date.fromisoformat(p_now_date)
           - datetime.date.fromisoformat(anchor_d)).days
    return {
        "value": round(z_now, 4), "asOf": p_now_date,
        "source": "computed: anchor+delta, implied k (multi-source closes + bgeometrics z/realized price)",
        "method": "z = anchor z + k*(price move since anchor); k = median implied supply/std from the vendor's own series",
        "anchor": {"date": anchor_d, "z": anchor_z, "ageDays": age,
                   "k": round(k_a, 10)},
        "calibration": {"simulatedDays": len(errs), "lagDays": NOWCAST_LAG_DAYS,
                        "meanAbsErr": round(mean_err, 4), "p95AbsErr": round(p95, 4),
                        "gate": NOWCAST_P95_GATE},
    }


def mvrvz_nowcast():
    today_iso = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    rows, errs = None, []
    for name, getter in CLOSES_SOURCES:
        try:
            rows = validate_closes(sorted(set(getter())), now_ts)
            break
        except Exception as e:
            errs.append("%s: %s" % (name, str(e)[:120]))
    if rows is None:
        raise ValueError("nowcast closes: all sources failed (%s)" % "; ".join(errs))
    rp_rows = series_bgeometrics("realized-price", 1000)
    z_rows = series_bgeometrics("mvrv-zscore", 1000)
    return compute_z_nowcast(closes_by_date(rows), rp_rows, z_rows, today_iso)


MVRVZ_SOURCES = [("computed-nowcast", mvrvz_nowcast),
                 ("bgeometrics", mvrvz_bgeometrics)]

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
