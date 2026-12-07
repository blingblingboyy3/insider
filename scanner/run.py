"""One scan: new Form 4s → open-market buys → scores → pushes → data files for the phone page.

Runs every 10 minutes on GitHub Actions. All state lives in docs/data/*.json, committed back to the repo, so
the page and the scanner share one source of truth and nothing needs a database.

    python scanner/run.py            # a real run
    python scanner/run.py --dry      # no pushes
    python scanner/run.py --days 14  # look back further (first run / after an outage)
"""
import argparse
import json
import os
import re
import sys
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import edgar  # noqa: E402
import market  # noqa: E402
import notify  # noqa: E402
import score  # noqa: E402
import detail  # noqa: E402
import bigmoney  # noqa: E402
import explain  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("INSIDER_DATA") or (ROOT / "docs" / "data"))
KEEP_BUYS_DAYS = 120
KEEP_ALERTS_DAYS = 400
MAX_FILINGS_PER_RUN = 6000
TIME_BUDGET = 19 * 60          # seconds spent reading filings per run; the rest is left for scoring and saving (job limit 28 min)
KEEP_FLOWS_DAYS = 90
BIG_SALE = 1_000_000           # open-market sales at least this size are kept for every company
BET_KEEP = 100_000             # options/swap trades at least this size are kept for every company
BET_ALERT = 250_000            # ...and alerted on at this size (Strong, pushed, from $1M)
BET_STRONG = 1_000_000
DEFAULT_WATCH = ["NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD", "NFLX", "PLTR", "JPM"]
MAX_PUSHES_PER_RUN = 5
REALERT_GAP_DAYS = 30
PERF_MIN_DAYS = 14             # an alert joins the track record once it is this old
KEEP_SEEN_DAYS = 21            # how long a filing stays on the "already read" list; must cover the longest look-back


def load(name, default):
    p = DATA / name
    try:
        txt = p.read_text()
    except OSError:
        return default                                    # not there yet: a first run
    try:
        return json.loads(txt)
    except ValueError:
        # a damaged file must stop the run: treating it as empty would re-score and re-alert everything
        raise SystemExit(f"{name} is damaged (not valid JSON); refusing to run on it")


def clean_dates(rows):
    """Older runs stored some dates with a timezone suffix ('2026-11-25-05:00'); keep only the calendar date."""
    for r in rows:
        for k in ("trade_date", "filed", "expires", "exercisable", "date"):
            v = r.get(k)
            if isinstance(v, str) and len(v) > 10 and v[4] == "-" and v[7] == "-":
                r[k] = v[:10]
    return rows


def have_f_adsh(flows, _cache={}):
    key = id(flows), len(flows)
    if _cache.get("k") != key:
        _cache["k"], _cache["v"] = key, {f["adsh"] for f in flows}
    return _cache["v"]


def watchlist():
    """Tickers whose every insider transaction is kept (sells, gifts, grants, plan trades), not just buys.
    Edit docs/data/watchlist.json, or open a GitHub issue labelled `watch` whose body lists tickers."""
    w = load("watchlist.json", None)
    if not isinstance(w, list) or not w:
        w = list(DEFAULT_WATCH)
        save("watchlist.json", w)
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if repo and token:
        try:
            for issue in notify._gh(f"/repos/{repo}/issues?labels=watch&state=open&per_page=50", token):
                w += re.findall(r"\b[A-Z]{1,5}(?:\.[A-Z])?\b", (issue.get("body") or "") + " " + (issue.get("title") or ""))
        except Exception as e:  # noqa: BLE001
            print("could not read watch issues:", e)
    return sorted({t.upper() for t in w if t.upper() not in ("WATCH", "ADD", "THE", "AND")})


def stamp_added(alerts, runs):
    """Older alerts were saved without the time they were added: recover it from the run log where we can."""
    for a in alerts:
        if a.get("kind") == "13d" and a.get("added_at") == "2026-12-07T06:37:17+00:00":
            # one-off: the 2026-12-07 re-score created these from older filings and stamped them as added that minute
            del a["added_at"]
            a["rescored"] = "2026-12-07"
        if a.get("added_at") or a.get("rescored"):
            continue
        tk = a.get("ticker") or ""
        exact = f"{tk} {a.get('label')} {a.get('score')}"
        same_day = [r for r in runs if r["at"][:10] == a["date"] and tk]
        hit = next((r for r in same_day if any(x.endswith(exact) for x in r.get("alerts", []))), None) \
            or next((r for r in same_day if any(tk in x.split() for x in r.get("alerts", []))), None)
        if hit:
            a["added_at"] = hit["at"]
        elif a.get("kind") == "13d" and a["date"] <= "2026-11-19":
            # the first batch of 13D alerts was created in one go; the repo's own history shows when (first commit 03:16Z)
            a["added_at"] = "2026-11-20T03:16:00+00:00"


def save(name, obj):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = DATA / (name + ".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False))
    os.replace(tmp, DATA / name)                          # all-or-nothing: a killed run never leaves half a file


HOME_FIELDS = ("id", "kind", "ticker", "name", "date", "added_at", "rescored", "label", "score",
               "n_insiders", "total_value", "percent", "lead", "dir")


def home_rows(alerts, points=24):
    """One slim line per alert: just what the app's lists show. The app opens from this and fetches the full
    alerts file afterwards, so the first screen does not wait for every chart, buyer and paragraph."""
    rows = []
    for a in alerts:
        r = {k: a[k] for k in HOME_FIELDS if a.get(k) is not None}
        if a.get("revised"):
            r["revised"] = 1
        if (a.get("owner") or {}).get("name"):
            r["owner"] = {"name": a["owner"]["name"]}
        sp = [p[1] for p in (a.get("spark") or [])]
        if len(sp) > points:                              # the row's little chart only needs its shape
            step = (len(sp) - 1) / (points - 1)
            sp = [sp[round(i * step)] for i in range(points)]
        r["spark"] = sp
        rows.append(r)
    return rows


def load_seen(name, today):
    """{accession: filing date} for filings already read. Stored grouped by date so old days can be dropped; the
    old format was a bare list capped by sort order, which threw away recent filings once it filled up."""
    raw = load(name, {})
    if isinstance(raw, list):
        raw = {today.isoformat(): raw}                    # no dates on file: they all age out together
    return {a: d for d, ids in raw.items() for a in ids}


def save_seen(name, seen, today, keep_days=KEEP_SEEN_DAYS):
    cut = (today - timedelta(days=keep_days)).isoformat()
    by = {}
    for a, d in seen.items():
        if d >= cut:
            by.setdefault(d, []).append(a)
    save(name, {d: sorted(v) for d, v in sorted(by.items())})


KEEP = ("adsh", "filed", "trade_date", "code", "ad", "shares", "price", "value", "owned_after", "direct", "nature", "security", "plan_10b5_1", "company", "owner",
        "derivative", "exercise_price", "expires", "underlying", "underlying_shares",
        "row", "co_owners", "amends", "owned_total", "date_fixed", "placement", "offering", "suspect", "px_note", "roll")


def compact(b):
    """The fields of a transaction worth keeping around."""
    out = {k: b[k] for k in KEEP if k in b}
    out["notes"] = (b.get("notes") or "")[:300]
    out["owner"] = {k: v for k, v in b["owner"].items() if k != "other_text"}
    explain.annotate(out)
    return out


def perf_since(alert, hist, spy):
    """How the stock and the S&P 500 have each moved since the alert, both measured from the same day's close (the
    last close the alert saw) and both from today's price history, so share splits since then are already allowed
    for. None until there has been a full trading day after the alert: "0.0% since alert" on a fresh alert says nothing."""
    if not hist or not spy:
        return None
    d0 = date.fromisoformat(((alert.get("ctx") or {}).get("as_of") or alert["date"])[:10])
    d0 = min(d0, date.fromisoformat(alert["date"]))
    last_day, now = hist[-1]
    p0, s0 = market.price_on(hist, d0), market.price_on(spy, d0)
    if last_day <= d0 or not p0 or not s0:
        return None
    return {"price": now, "from": round(p0, 4), "ret": now / p0 - 1, "spy": market.price_on(spy, last_day) / s0 - 1, "days": (last_day - d0).days}


def may_alert(prev, score_now, label_now, today):
    """The repeat rule, the same for every kind of alert: one per company per 30 days, unless the score has jumped
    15+ points since the last one, or it has just become Strong (a new Strong is never held back)."""
    if not prev or (today - date.fromisoformat(prev["date"])).days >= REALERT_GAP_DAYS:
        return True
    return score_now >= prev["score"] + 15 or (label_now == "Strong" and prev["label"] != "Strong")


def last_alert(alerts, key, kind):
    return next((a for a in reversed(alerts) if a["key"] == key and (a.get("kind") or "insider") == kind), None)


def new_id(alerts, base):
    ids = {a["id"] for a in alerts}
    n, out = 2, base
    while out in ids:
        out, n = f"{base}-{n}", n + 1
    return out


def keep_flow(e, watch):
    """Does this transaction belong in flows: a watchlist company, a $1M+ open-market sale, or a $100K+ options/swap bet."""
    tick = (e["company"].get("ticker") or "").upper()
    ex = explain.explain(e)
    return tick in watch or (edgar.is_open_market_sale(e) and e["value"] >= BIG_SALE and not ex.get("suspect")) or ((ex["bet"] or e.get("roll")) and e.get("derivative") and e["value"] >= BET_KEEP)


def reparse(buys, flows, events, watch, log, t0):
    """Read every stored filing again with the current reader, so fixes to the reader reach what is already on file
    (joint filers, missing rows, plan and offering flags, holdings in other accounts). A filing that cannot be fetched
    keeps its old rows."""
    src = {}
    for name, rows in (("buys", buys), ("flows", flows), ("events", events)):
        for r in rows:
            src.setdefault(r["adsh"], {"cik": r["company"]["cik"], "filed": r.get("filed", ""), "in": set()})["in"].add(name)
    fresh, streak = {}, 0
    for adsh, f in sorted(src.items(), key=lambda kv: kv[1]["filed"], reverse=True):
        if time.time() - t0 > TIME_BUDGET - 240 or streak >= 10:
            break
        try:
            fresh[adsh] = edgar.parse_form4(edgar.filing_xml({"cik": f["cik"], "adsh": adsh, "file": ""}), adsh=adsh, filed=f["filed"])
            streak = 0
        except Exception as e:  # noqa: BLE001
            streak += 1
            log["errors"] += 1
            print("reparse skip", adsh, e)
    log["reparsed"] = f"{len(fresh)} of {len(src)}"
    print("reparsed", log["reparsed"], "filings")

    def rebuilt(rows, name, want):
        out = [r for r in rows if r["adsh"] not in fresh]
        for adsh, recs in fresh.items():
            if name in src[adsh]["in"] or name == "buys":
                for r in recs:
                    if want(r):
                        c = compact(r)
                        if name == "flows":
                            c["label"] = edgar.describe(r)
                            c["watch"] = (r["company"].get("ticker") or "").upper() in watch
                        out.append(c)
        return out
    return (rebuilt(buys, "buys", edgar.is_open_market_buy), rebuilt(flows, "flows", lambda r: keep_flow(r, watch)),
            rebuilt(events, "events", lambda r: not edgar.is_open_market_buy(r)))


def recheck(alerts, groups, flows, events, log):
    """Score past alerts again from the corrected rows, as of the day each was raised. One that changes keeps a note of
    what it said before (`revised`) so the page can show it was corrected, never silently rewritten."""
    changed = 0
    for a in alerts:
        was = {"label": a["label"], "score": a["score"]}
        if a.get("kind") == "option":
            t = a.get("trade") or {}
            row = next((f for f in flows if f["adsh"] == t.get("adsh") and f["shares"] == t.get("shares") and f.get("security") == t.get("security")), None)
            if row and row.get("roll") and a["label"] != "Weak":
                a.update(label="Weak", dir="neutral", plain=row["plain"], why=row["why"], reasons=row["why"], take=row["plain"], trade=row,
                         revised=dict(was, on=log["at"][:10], why="The same filing closes a swap of the same size: an existing position renewed, not a new one"))
                changed += 1
            continue
        if a.get("kind"):
            continue
        day = date.fromisoformat(a["date"])
        grp = [b for b in groups.get(a["key"], []) if b.get("filed", "") <= a["date"]]
        try:
            sc = score.score_company(grp, dict(a.get("ctx") or {}), day) if grp else None
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            sc = None
        if not sc:
            if a["label"] != "Weak" and not a.get("revised"):
                # nothing behind this alert qualifies any more (the purchases were preferred stock, or belong to another filing)
                a.update(label="Weak", revised=dict(was, on=log["at"][:10], n_insiders=a.get("n_insiders"), total_value=a.get("total_value"),
                                                    why="Read again, the purchases behind this alert were not open-market buys of common stock (for example preferred shares), so it no longer counts as a signal."))
                changed += 1
            continue
        was.update(n_insiders=a.get("n_insiders"), total_value=a.get("total_value"))
        old_hist = {b["name"]: b["history"] for b in a.get("buyers") or [] if b.get("history")}
        buyers = detail.buyers(sc["buyers"], grp, events, a.get("ctx") or {})
        for b in buyers:
            if b["name"] in old_hist:
                b["history"] = old_hist[b["name"]]
        a.update(label=sc["label"], score=sc["score"], reasons=sc["reasons"], points=sc["points"], buyers=buyers, n_insiders=sc["n_insiders"],
                 total_value=sc["total_value"], avg_price=sc["avg_price"], first_trade=sc["first_trade"], last_trade=sc["last_trade"], take=sc["take"])
        if (was["label"], was["score"]) != (a["label"], a["score"]) or was["n_insiders"] != a["n_insiders"] or abs((was["total_value"] or 0) - a["total_value"]) > 1:
            first = (a.get("revised") or {})
            a["revised"] = {"on": log["at"][:10], "label": first.get("label", was["label"]), "score": first.get("score", was["score"]),
                            "n_insiders": first.get("n_insiders", was["n_insiders"]), "total_value": first.get("total_value", was["total_value"])}
            changed += 1
    log["rechecked"] = changed
    print("recheck: alerts changed:", changed)


def tkey(b):
    if b.get("row"):
        return (b["adsh"], b["row"])                      # its place in the filing: two look-alike rows stay two rows
    return (b["adsh"], b["owner"].get("cik") or b["owner"].get("name"), b["trade_date"], b.get("code"), b["shares"], b.get("security", ""), bool(b.get("derivative")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--days", type=int, default=0, help="how far back to look for filings (default: since last run, min 3)")
    ap.add_argument("--fixtures", help="folder of Form 4 XML files to use instead of EDGAR (tests)")
    ap.add_argument("--no-market", action="store_true", help="skip price/market-cap lookups (tests)")
    ap.add_argument("--rescore", action="store_true", help="re-score every company on file (after a scoring change)")
    ap.add_argument("--backfill", action="store_true", help="fill trade detail and insider histories into existing alerts")
    ap.add_argument("--reparse", action="store_true", help="read every stored filing again with the current reader (after a reader fix)")
    ap.add_argument("--recheck", action="store_true", help="score past insider/options alerts again and mark the ones that change")
    args = ap.parse_args()
    t0 = time.time()
    today = datetime.now(timezone.utc).date()
    seen = load_seen("seen.json", today)
    buys = [b for b in clean_dates(load("buys.json", [])) if not b.get("derivative") and edgar.is_common(b.get("security", ""))]   # option/swap buys live in flows as bets; preferred stock is not a common-stock buy
    for b in buys:
        if b["company"].get("ticker") in ("N/A", "NA", "NONE", "N.A.", "-", "--"):
            b["company"]["ticker"] = ""                   # older rows: "N/A" is not a ticker, and merged unrelated companies
        if "plain" not in b:
            explain.annotate(b)
    alerts = clean_dates(load("alerts.json", []))
    runs = load("runs.json", [])
    stamp_added(alerts, runs)
    filed_by = {b["adsh"]: b["filed"] for b in buys if b.get("filed")}
    for a in alerts:   # older alerts lack each trade's filing date: fill it in so the app can show the disclosure delay
        for byr in a.get("buyers") or []:
            for t in byr.get("trades") or []:
                if not t.get("filed") and t.get("adsh") in filed_by:
                    t["filed"] = filed_by[t["adsh"]]
    last_run = runs[-1]["at"][:10] if runs else None
    since = today - timedelta(days=args.days or (max(3, (today - date.fromisoformat(last_run)).days + 2) if last_run else 14))
    resume = next((r.get("resume_from") for r in reversed(runs[-5:]) if r.get("resume_from")), None) if runs and runs[-1].get("resume_from") else None
    if resume and not args.days:
        since = max(min(since, date.fromisoformat(resume)), today - timedelta(days=10))   # the last run stopped early or had failures: go back for them (10 days at most)
    log = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "since": since.isoformat(), "filings": 0, "new": 0, "buys": 0, "alerts": [], "errors": 0}

    # 1. new filings ------------------------------------------------------------------------------
    new_buys, new_events = [], []
    if args.fixtures:
        for p in sorted(Path(args.fixtures).glob("*.xml")):
            recs = edgar.parse_form4(p.read_bytes(), adsh=p.stem, filed=today.isoformat())
            new_buys += [r for r in recs if edgar.is_open_market_buy(r)]
            new_events += [r for r in recs if not edgar.is_open_market_buy(r)]
            log["filings"] += 1
            log["new"] += 1
    else:
        filings = edgar.all_filings(since, today)
        log["filings"] = len(filings)
        todo = sorted([f for f in filings if f["adsh"] not in seen], key=lambda f: f["filed"])[:MAX_FILINGS_PER_RUN]   # oldest first: a backlog drains in order
        log["backlog"] = len(todo)
        streak, failed = 0, []
        for f in todo:
            if streak >= 10:
                # the SEC is refusing us: stop asking (hammering makes a block last longer) and pick up here next run
                print(f"10 filings in a row failed: stopping, {len(todo) - log['new'] - log['errors']} left for the next run")
                break
            if time.time() - t0 > TIME_BUDGET:
                print(f"time budget reached: {len(todo) - log['new'] - log['errors']} filings left for the next run")
                log["resume_from"] = f["filed"][:10]
                break
            try:
                recs = edgar.parse_form4(edgar.filing_xml(f), adsh=f["adsh"], filed=f["filed"])
            except Exception as e:  # noqa: BLE001
                log["errors"] += 1
                streak += 1
                failed.append(f["filed"][:10])
                print("skip", f["adsh"], e)
                continue
            streak = 0
            seen[f["adsh"]] = (f.get("filed") or "")[:10] or today.isoformat()
            log["new"] += 1
            new_buys += [r for r in recs if edgar.is_open_market_buy(r)]
            new_events += [r for r in recs if not edgar.is_open_market_buy(r)]
        if failed and "resume_from" not in log:
            log["resume_from"] = min(failed)              # a filing that failed is asked for again, not left to fall out of the window
    log["buys"] = len(new_buys)
    print(f"{log['new']} new filings, {len(new_buys)} open-market buys")

    # 2. merge, trim ------------------------------------------------------------------------------
    have = {tkey(b) for b in buys}
    for b in new_buys:
        if tkey(b) not in have:
            buys.append(compact(b))
            have.add(tkey(b))
    cutoff = (today - timedelta(days=KEEP_BUYS_DAYS)).isoformat()
    buys = [explain.annotate(b) if "plain" not in b else b for b in edgar.collapse(b for b in buys if b["trade_date"] >= cutoff)]
    # context events: only for companies that have a buy on file (keeps the file small), 120 days
    events = clean_dates(load("events.json", []))
    # flows: every big open-market sale anywhere, and every transaction at a watchlist company — so a company in the
    # news is never silent here just because nobody bought
    watch = watchlist()
    flows = clean_dates(load("flows.json", []))
    for f in flows:
        if "plain" not in f:
            explain.annotate(f)
    if args.reparse and not args.fixtures:
        buys, flows, events = reparse(buys, flows, events, watch, log, t0)
        buys = [explain.annotate(b) if "plain" not in b else b for b in edgar.collapse(b for b in buys if b["trade_date"] >= cutoff)]
    have_f = {tkey(e) for e in flows}
    new_bets = []
    for e in new_events + new_buys:
        tick = (e["company"].get("ticker") or "").upper()
        if edgar.is_open_market_sale(e) and e["value"] >= 25_000_000 and tick and not args.no_market:
            # a very large sale: make sure the filing's price fits the stock before it is listed as "$3B sold"
            try:
                yr = [c for _, c in market.price_history(tick)]
                if yr and edgar.price_check(e["price"], e["value"], {"low_52w": min(yr), "high_52w": max(yr)}) == "typo":
                    e["suspect"] = True
            except Exception:  # noqa: BLE001
                pass
        ex = explain.explain(e)
        if ex["bet"] and e.get("derivative") and e["value"] >= BET_ALERT:
            new_bets.append(dict(compact(e)))
        if keep_flow(e, watch) and tkey(e) not in have_f:
            c = compact(e)
            c["label"] = edgar.describe(e)
            c["watch"] = tick in watch
            flows.append(c)
            have_f.add(tkey(e))
    fcut = (today - timedelta(days=KEEP_FLOWS_DAYS)).isoformat()
    # once a day: pull each watchlist company's own Form 4 record, so its 90-day history is complete even for days
    # this scanner missed or before it started watching
    if not args.fixtures and (not runs or runs[-1].get("watch_sync") != today.isoformat()):
        try:
            tmap = edgar.ticker_ciks()
            for t in watch:
                cik = tmap.get(t)
                if not cik:
                    continue
                for f in edgar.company_form4s(cik, fcut):
                    if f["adsh"] in have_f_adsh(flows):
                        continue
                    try:
                        recs = edgar.parse_form4(edgar.filing_xml(f), adsh=f["adsh"], filed=f["filed"])
                    except Exception:  # noqa: BLE001
                        continue
                    for e in recs:
                        if tkey(e) not in have_f:
                            c = compact(e); c["label"] = edgar.describe(e); c["watch"] = True
                            flows.append(c); have_f.add(tkey(e))
            log["watch_sync"] = today.isoformat()
        except Exception as e:  # noqa: BLE001
            print("watchlist sync failed:", e)
    flows = [f for f in flows if f["trade_date"] >= fcut and (f.get("watch") or (f["value"] >= BIG_SALE and not f.get("suspect")) or ((f.get("bet") or f.get("roll")) and f.get("derivative") and f["value"] >= BET_KEEP))]
    flows = [explain.annotate(f) if "plain" not in f else f for f in edgar.collapse(flows)]
    for f in flows:
        f["watch"] = (f["company"].get("ticker") or "").upper() in watch
    buy_cos = {b["company"]["cik"] for b in buys}
    have_e = {tkey(e) for e in events}
    for e in new_events:
        if e["company"]["cik"] in buy_cos and tkey(e) not in have_e and e.get("trade_date", "") >= cutoff:
            events.append(compact(e))
            have_e.add(tkey(e))
    events = [explain.annotate(e) if "plain" not in e else e for e in edgar.collapse(e for e in events if e["company"]["cik"] in buy_cos and e["trade_date"] >= cutoff)]
    people = load("people.json", {})

    # 3. score every company that got a new buy -----------------------------------------------------
    groups = score.group_buys(buys)
    touched = {(b["company"]["ticker"] or "cik" + b["company"]["cik"]) for b in new_buys}
    companies = load("companies.json", {})
    companies.pop("N/A", None)
    # nothing is listed here forever: a company drops off once it has had no buy for as long as buys are kept
    companies = {k: v for k, v in companies.items() if k in groups}
    touched |= set(runs[-1].get("retry", [])) & set(groups) if runs else set()   # companies whose price lookup failed last run
    if args.rescore or not companies:
        touched = set(groups)                       # first run, or after a scoring change: score everything on file
    pushes = []
    for key in touched:
        grp = groups.get(key, [])
        if not grp:
            continue
        comp = grp[0]["company"]
        try:
            ctx = {"tier": "unknown"} if args.no_market else market.context(comp["ticker"], comp["cik"])
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            ctx = {"tier": "unknown"}
        try:
            if ctx.get("lookup_failed"):
                log.setdefault("retry", []).append(key)    # the price service did not answer: score again next run
            sc = score.score_company(grp, ctx, today)
        except Exception:  # noqa: BLE001  one odd filing must not stop every other company
            traceback.print_exc()
            log["errors"] += 1
            continue
        if not sc:
            continue
        for b in grp:
            explain.annotate(b)                           # the scorer may have marked a row's price as wrong: say so in its sentence
        if not comp["ticker"] and ctx.get("ticker"):
            comp = dict(comp, ticker=ctx["ticker"])
        entry = {"ticker": comp["ticker"], "name": comp["name"], "cik": comp["cik"], "updated": today.isoformat(), "ctx": {k: v for k, v in ctx.items() if k != "history"},
                 "spark": ctx.get("history", [])[-90:], "score": sc}
        companies[key] = entry
        # alert? new Strong/Notable, or a clear upgrade since the last alert for this company
        prev = last_alert(alerts, key, "insider")           # compared with the last insider alert, never a 13D or options one
        sc["buyers"] = detail.buyers(sc["buyers"], grp, events, ctx)
        sc["sells_90d"] = detail.sells(comp["cik"], events + flows, today)
        entry["score"] = sc
        if sc["label"] in ("Strong", "Notable") and may_alert(prev, sc["score"], sc["label"], today):
            if not args.no_market:
                detail.histories(sc["buyers"], comp["cik"], people, today)
            alert = {"id": new_id(alerts, f"{key}-{today.isoformat()}"), "key": key, "ticker": comp["ticker"], "name": comp["name"], "cik": comp["cik"],
                     "date": today.isoformat(), "label": sc["label"], "score": sc["score"], "reasons": sc["reasons"], "points": sc["points"],
                     "buyers": sc["buyers"], "n_insiders": sc["n_insiders"], "total_value": sc["total_value"], "avg_price": sc["avg_price"],
                     "first_trade": sc["first_trade"], "last_trade": sc["last_trade"], "take": sc["take"],
                     "ctx": entry["ctx"], "price_at_alert": ctx.get("price"), "perf": {}, "spark": entry["spark"],
                     "filings": sorted({b["adsh"] for b in grp}), "sells_90d": sc["sells_90d"]}
            alert["added_at"] = log["at"]
            alerts.append(alert)
            pushes.append(alert)
            log["alerts"].append(f"{comp['ticker']} {sc['label']} {sc['score']}")
    pushes.sort(key=lambda a: -a["score"])
    # Nothing is pushed from here. Pushes are queued in outbox.json and sent by scanner/send.py only after this
    # run's results are safely saved, so a run that fails late can never push the same alert twice.

    # 3a. options and swap bets: an insider buying puts/calls or writing options with real money ----------------
    for b in sorted(new_bets, key=lambda x: -x["value"]):
        comp = b["company"]
        key = comp.get("ticker") or ("cik" + comp["cik"])
        owner = b["owner"].get("cik") or b["owner"].get("name")
        if b.get("roll") or not b.get("bet"):
            continue                                      # a renewed swap is not a new position
        label = "Strong" if b["value"] >= BET_STRONG else "Notable"
        bscore = min(100, 50 + int(b["value"] / 100_000))
        if not may_alert(last_alert(alerts, key, "option"), bscore, label, today):
            continue
        try:
            ctx = {"tier": "unknown"} if args.no_market else market.context(comp.get("ticker", ""), comp["cik"])
        except Exception:  # noqa: BLE001
            ctx = {"tier": "unknown"}
        a = {"id": new_id(alerts, f"opt-{b['adsh']}-{owner}"), "kind": "option", "key": key, "ticker": comp.get("ticker") or ctx.get("ticker", ""), "name": comp["name"], "cik": comp["cik"],
             "date": today.isoformat(), "label": label, "score": bscore, "owner_id": owner, "owner": b["owner"], "role": explain.role(b["owner"]),
             "trade": b, "plain": b["plain"], "why": b["why"], "dir": b["dir"], "total_value": b["value"], "expires": b.get("expires"),
             "ctx": {k: v for k, v in ctx.items() if k != "history"}, "price_at_alert": ctx.get("price"), "perf": {}, "spark": ctx.get("history", [])[-90:],
             "filings": [b["adsh"]], "reasons": b["why"], "points": {}, "take": b["plain"]}
        a["added_at"] = log["at"]
        alerts.append(a)
        pushes.append(a)
        log["alerts"].append(f"OPT {a['ticker']} {label} {explain._money(b['value'])} {b['dir']}")

    # 3b. big money: new 13D stakes ------------------------------------------------------------------
    stakes = load("stakes.json", [])
    seen13 = load_seen("seen13d.json", today)
    if not args.fixtures:
        try:
            f13 = bigmoney.recent_13d(since, today)
        except Exception as e:  # noqa: BLE001
            print("13D search failed:", e)
            f13 = []
        f13 = [f for f in f13 if f["adsh"] not in seen13][:150]
        for f in f13:
            try:
                doc = bigmoney.filing_doc(f)
                rec = bigmoney.parse_13d(doc, adsh=f["adsh"], filed=f["filed"], form=f.get("form", ""))
            except Exception as e:  # noqa: BLE001
                print("skip 13D", f["adsh"], e)
                log["errors"] += 1
                seen13[f["adsh"]] = (f.get("filed") or "")[:10] or today.isoformat()
                continue
            seen13[f["adsh"]] = (f.get("filed") or "")[:10] or today.isoformat()
            # the subject company: the search hit lists it as "Name  (TICK)  (CIK n)"; match on the XML's issuerCIK, else the non-filer name
            parsed = []
            for n in f["names"]:
                m = re.search(r"^(.*?)\s*(?:\(([A-Z.\-]{1,6})(?:,\s*[A-Z.\-]{1,8})*\))?\s*\(CIK (\d+)\)", n)   # "(EVTL, EVAWF)" → EVTL
                if m:
                    parsed.append({"name": m.group(1).strip(), "ticker": (m.group(2) or "").upper(), "cik": m.group(3).lstrip("0")})
            filer_cik = f["adsh"][:10].lstrip("0")
            comp = next((x for x in parsed if rec["issuer_cik"] and x["cik"] == rec["issuer_cik"]), None) or \
                   next((x for x in parsed if x["cik"] != filer_cik), None) or {"name": rec["issuer"], "ticker": "", "cik": rec["issuer_cik"]}
            if not rec["filers"]:
                filer = next((x for x in parsed if x["cik"] == filer_cik), None)
                if filer:
                    rec["filers"] = [{"name": filer["name"], "percent": rec["percent"], "shares": rec["shares"], "cik": filer["cik"]}]
            rec["company"] = comp
            prior = next((x["percent"] for x in reversed(stakes) if x["company"]["cik"] == comp["cik"] and x["filers"] and rec["filers"] and x["filers"][0]["name"] == rec["filers"][0]["name"]), None)
            try:
                ctx = {"tier": "unknown"} if args.no_market else market.context(comp["ticker"], comp["cik"])
            except Exception:  # noqa: BLE001
                ctx = {"tier": "unknown"}
            if not comp["ticker"] and ctx.get("ticker"):
                comp["ticker"] = ctx["ticker"]
            sc = bigmoney.score_13d(rec, ctx, prior)
            rec.update({"score": sc, "ctx": {k: v for k, v in ctx.items() if k != "history"}, "spark": ctx.get("history", [])[-90:], "listed_days": len(ctx.get("history") or [])})
            stakes.append(rec)
            prev13 = next((a for a in reversed(alerts) if a.get("kind") == "13d" and a["cik"] == comp["cik"]), None)   # per company, whoever filed
            if sc["label"] in ("Strong", "Notable") and may_alert(prev13, sc["score"], sc["label"], today):
                alert = {"id": f"13d-{f['adsh']}", "kind": "13d", "added_at": log["at"], "filed": f["filed"], "key": comp["ticker"] or ("cik" + comp["cik"]), "ticker": comp["ticker"], "name": comp["name"], "cik": comp["cik"],
                         "date": today.isoformat(), "label": sc["label"], "score": sc["score"], "reasons": sc["reasons"], "points": sc["points"], "take": sc["take"],
                         "filers": rec["filers"], "percent": rec["percent"], "shares": rec["shares"], "stake_value": sc["stake_value"], "purpose": rec["purpose"],
                         "form": rec["form"], "amendment": rec["amendment"], "event_date": rec["event_date"], "lead": sc["lead"], "kinds": sc["kinds"],
                         "ctx": rec["ctx"], "price_at_alert": ctx.get("price"), "perf": {}, "spark": rec["spark"], "filings": [f["adsh"]]}
                alerts.append(alert)
                pushes.append(alert)
                log["alerts"].append(f"13D {comp['ticker'] or comp['name'][:12]} {sc['label']} {sc['score']}")
        stakes = [x for x in stakes if x["filed"] >= (today - timedelta(days=KEEP_ALERTS_DAYS)).isoformat()]

    if args.reparse and not args.fixtures:
        # stakes that read as under 5% (a 13D means 5%+): read the filing again, now that group totals are understood
        for rec in [r for r in stakes if (r.get("percent") or 0) < 5][:60]:
            try:
                doc = bigmoney.filing_doc({"cik": (rec.get("company") or {}).get("cik") or rec["adsh"][:10].lstrip("0"), "adsh": rec["adsh"], "file": ""})
                again = bigmoney.parse_13d(doc, adsh=rec["adsh"], filed=rec["filed"], form=rec.get("form", ""))
                if again["percent"] and again["filers"]:
                    rec.update({k: again[k] for k in ("percent", "shares", "filers") if again.get(k)})
                    if again.get("group"):
                        rec["group"] = again["group"]
            except Exception as e:  # noqa: BLE001
                print("13D reparse skip", rec["adsh"], e)

    if args.rescore:
        # re-score stored 13D filings under current rules and rebuild their alerts
        added13 = {a["id"]: a.get("added_at") for a in alerts if a.get("kind") == "13d"}
        rescored13 = {a["id"]: a.get("rescored") for a in alerts if a.get("kind") == "13d"}
        alerts = [a for a in alerts if a.get("kind") != "13d"]
        for rec in sorted(stakes, key=lambda r: r["filed"]):
            comp = rec.get("company") or {}
            ctx = dict(rec.get("ctx") or {}, history=[0] * rec.get("listed_days", 200))
            sc = bigmoney.score_13d(rec, ctx, None)
            rec["score"] = sc
            if sc["label"] in ("Strong", "Notable"):
                norm = lambda n: re.sub(r"[^a-z0-9]", "", (n or "").lower())
                prev13 = next((a for a in reversed(alerts) if a.get("kind") == "13d" and a["cik"] == comp.get("cik")), None)
                if not may_alert(prev13, sc["score"], sc["label"], date.fromisoformat(rec["filed"])):
                    continue
                alerts.append({"id": f"13d-{rec['adsh']}", "kind": "13d", "key": comp.get("ticker") or ("cik" + comp.get("cik", "")), "ticker": comp.get("ticker", ""), "name": comp.get("name", ""), "cik": comp.get("cik", ""),
                               "date": rec["filed"], "label": sc["label"], "score": sc["score"], "reasons": sc["reasons"], "points": sc["points"], "take": sc["take"],
                               "filers": rec["filers"], "percent": rec["percent"], "shares": rec["shares"], "stake_value": sc["stake_value"], "purpose": rec["purpose"],
                               "form": rec["form"], "amendment": rec["amendment"], "event_date": rec["event_date"], "lead": sc["lead"], "kinds": sc["kinds"],
                               "ctx": rec["ctx"], "price_at_alert": rec["ctx"].get("price"), "perf": {}, "spark": rec.get("spark", []), "filings": [rec["adsh"]],
                               **({"added_at": added13[f"13d-{rec['adsh']}"]} if added13.get(f"13d-{rec['adsh']}")
                                  else {"rescored": rescored13.get(f"13d-{rec['adsh']}") or today.isoformat()})})   # an older filing first flagged by a re-score is not "new today"
        alerts.sort(key=lambda a: a["date"])

    if args.recheck:
        recheck(alerts, groups, flows, events, log)

    if args.backfill:
        for a in alerts:
            grp = groups.get(a["key"], [])
            if not grp:
                continue
            a["buyers"] = detail.buyers(a["buyers"], grp, events, a.get("ctx", {}))
            a["sells_90d"] = detail.sells(a["cik"], events, today)
            if a["label"] == "Strong" and not args.no_market and (today - date.fromisoformat(a["date"])).days <= 21:
                detail.histories(a["buyers"], a["cik"], people, today)
                save("people.json", people)              # keep progress even if the job is cut short
        for key, entry in companies.items():
            grp = groups.get(key, [])
            if grp:
                entry["score"]["buyers"] = detail.buyers(entry["score"]["buyers"], grp, events, entry.get("ctx", {}))
                entry["score"]["sells_90d"] = detail.sells(entry["cik"], events, today)

    # 4. how past alerts have done (once a day, cheap) ------------------------------------------------
    cutoff_a = (today - timedelta(days=KEEP_ALERTS_DAYS)).isoformat()
    alerts = [a for a in alerts if a["date"] >= cutoff_a]
    stale = [a for a in alerts if a.get("perf", {}).get("as_of") != today.isoformat()] if not args.no_market else []
    if stale and (not runs or runs[-1]["at"][:10] != today.isoformat() or any(a["date"] == today.isoformat() for a in stale)):
        spy = market.price_history("SPY")
        for a in stale:
            try:
                hist = market.price_history(a["ticker"]) if a["ticker"] else []
                p = perf_since(a, hist, spy)
                if p:
                    a["perf"] = dict(p, as_of=today.isoformat())
            except Exception:  # noqa: BLE001
                continue

    # 5. write ---------------------------------------------------------------------------------------
    # at most MAX_PUSHES_PER_RUN pushes in a run across every kind of alert, strongest first; Strong only
    text = {"13d": notify.stake_text, "option": notify.option_text}
    queue = []
    for a in sorted([p for p in pushes if p["label"] == "Strong"], key=lambda a: -a["score"])[:MAX_PUSHES_PER_RUN]:
        try:
            queue.append((a, text[a["kind"]](a) if a.get("kind") else notify.alert_text(a["ticker"], a["name"], a, a["ctx"])))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            log["errors"] += 1
    outbox = load("outbox.json", [])
    for a, msg in queue:
        if args.dry:
            print("[dry] would queue a push:", msg["title"])
        else:
            outbox.append({"id": a["id"], "at": log["at"], "msg": msg})
            log.setdefault("pushed", []).append(msg["title"])
    save("outbox.json", outbox)
    save_seen("seen.json", seen, today, max(KEEP_SEEN_DAYS, args.days + 3))
    save_seen("seen13d.json", seen13, today, max(KEEP_SEEN_DAYS, args.days + 3))
    save("stakes.json", stakes)
    save("buys.json", buys)
    save("alerts.json", alerts)
    save("companies.json", companies)
    save("events.json", events)
    save("flows.json", sorted(flows, key=lambda f: (f["trade_date"], f["filed"]), reverse=True))
    save("people.json", {k: v for k, v in people.items() if v.get("as_of", "") >= (today - timedelta(days=60)).isoformat()})
    if "watch_sync" not in log and runs and runs[-1].get("watch_sync"):
        log["watch_sync"] = runs[-1]["watch_sync"]
    log["seconds"] = round(time.time() - t0, 1)
    runs = (runs + [log])[-300:]
    save("runs.json", runs)
    # a small summary the page reads first
    def age(d):
        try:
            return (today - date.fromisoformat(str(d)[:10])).days
        except ValueError:
            return 10 ** 6
    strong = [a for a in alerts if a["label"] == "Strong"]
    # the record so far: alerts at least two weeks old with both numbers. The middle value (median) is shown beside
    # the average because one stock that triples would otherwise speak for all of them.
    perf = [a["perf"] for a in alerts if a.get("perf", {}).get("ret") is not None and a["perf"].get("spy") is not None and a["perf"]["days"] >= PERF_MIN_DAYS]
    edge = sorted(p["ret"] - p["spy"] for p in perf)
    summary = {
        "updated": log["at"], "alerts_30d": sum(1 for a in alerts if age(a["date"]) <= 30),
        "strong_30d": sum(1 for a in strong if age(a["date"]) <= 30),
        "buys_30d": sum(1 for b in buys if age(b["trade_date"]) <= 30),
        "stakes_30d": sum(1 for a in alerts if a.get("kind") == "13d" and age(a["date"]) <= 30),
        "big_sales_30d": sum(1 for f in flows if edgar.is_open_market_sale(f) and f["value"] >= BIG_SALE and age(f["trade_date"]) <= 30),
        "watchlist": watch,
        "companies_tracked": len(companies), "avg_ret": (sum(p["ret"] for p in perf) / len(perf)) if perf else None,
        "avg_vs_spy": (sum(edge) / len(edge)) if edge else None, "n_perf": len(perf),
        "median_vs_spy": (edge[len(edge) // 2] if len(edge) % 2 else (edge[len(edge) // 2 - 1] + edge[len(edge) // 2]) / 2) if edge else None,
        "perf_min_days": PERF_MIN_DAYS,
        "hit_rate": (sum(1 for e in edge if e > 0) / len(edge)) if edge else None,
        "last_run": log,
    }
    save("summary.json", summary)
    save("home.json", {"summary": summary, "alerts": home_rows(alerts)})   # what the app opens from
    print(f"done in {log['seconds']}s · alerts: {log['alerts'] or 'none'}")


if __name__ == "__main__":
    main()
