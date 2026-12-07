"""Reading insider filings straight from the SEC.

Every insider trade at a US public company must be reported on Form 4 within two business days, and the SEC
publishes each one as structured XML on EDGAR for free. This module finds the newest filings and turns each
into plain records: who, what role, bought or sold, how many shares, at what price, what they owned afterward.

The SEC asks for a descriptive User-Agent with a contact and no more than ~10 requests a second. We stay well
under that.
"""
import json
import os
import re
import time
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

# The SEC requires every automated caller to identify itself with a name and a contact address, and it answers
# 403 to anything that doesn't. Set SEC_CONTACT to your email in the repo secrets to use your own.
UA = os.environ.get("SEC_USER_AGENT") or f"Insider personal insider-buying scanner {os.environ.get('SEC_CONTACT') or 'set SEC_CONTACT to your email'}"
SEARCH = "https://efts.sec.gov/LATEST/search-index"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data"
CURRENT = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&output=atom&count=100&start={start}"

_LAST = [0.0]


def _pace(min_gap=0.12):
    wait = _LAST[0] + min_gap - time.time()
    if wait > 0:
        time.sleep(wait)
    _LAST[0] = time.time()


def get(url, tries=3, timeout=30):
    """One polite request to the SEC (bytes). Retries on transient errors."""
    last = None
    for i in range(tries):
        _pace()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip, deflate", "Accept": "application/json, text/html, */*",
                                                       "Host": urllib.parse.urlparse(url).netloc})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as e:
            body = ""
            try:
                raw = e.read(4000)
                if e.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    raw = gzip.decompress(raw)
                body = re.sub(r"<[^>]+>|\s+", " ", raw.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001
                pass
            last = f"{e} :: {body[:400]}"
            if e.code in (403, 404):
                break
            time.sleep(1.5 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"SEC request failed: {url} ({last})")


# ------------------------------------------------------------------ finding new filings

def recent_filings(since, until=None, max_pages=20):
    """Form 4 filings filed between `since` and `until` (dates), newest first, from EDGAR full-text search.
    Each: {"adsh", "cik", "filed", "file", "names"}."""
    until = until or datetime.now(timezone.utc).date()
    out, seen = [], set()
    for page in range(max_pages):
        q = {"forms": "4", "dateRange": "custom", "startdt": since.isoformat(), "enddt": until.isoformat(), "from": page * 100}
        data = json.loads(get(SEARCH + "?" + urllib.parse.urlencode(q)).decode())
        hits = data.get("hits", {}).get("hits", [])
        for h in hits:
            src = h.get("_source", {})
            adsh, _, fname = (h.get("_id") or "").partition(":")
            if not adsh or adsh in seen or not fname.lower().endswith(".xml"):
                continue
            seen.add(adsh)
            ciks = src.get("ciks") or []
            out.append({"adsh": adsh, "cik": str(ciks[0]).lstrip("0") if ciks else "", "ciks": [str(c).lstrip("0") for c in ciks],
                        "filed": src.get("file_date", ""), "file": fname, "names": src.get("display_names") or []})
        if len(hits) < 100:
            break
    return out


DAILY = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/form.{ymd}.idx"


def daily_filings(day):
    """Every Form 4 / 4/A filed on `day` (a date), from the SEC's daily form index. Complete, unlike full-text search,
    which stops at 2,000 results. Published the evening after the day; raises if it isn't out yet."""
    url = DAILY.format(y=day.year, q=(day.month - 1) // 3 + 1, ymd=day.strftime("%Y%m%d"))
    txt = get(url).decode("latin-1", "replace")
    out, seen = [], set()
    for line in txt.splitlines():
        if not (line.startswith("4 ") or line.startswith("4/A ")):
            continue
        m = re.search(r"\s(\d+)\s+(\d{8}|\d{4}-\d{2}-\d{2})\s+(edgar/data/(\d+)/(\d{10}-\d{2}-\d{6})\.txt)\s*$", line)
        if not m:
            continue
        adsh = m.group(5)
        if adsh in seen:
            continue                                      # each filing is listed once per party (issuer, insider)
        seen.add(adsh)
        out.append({"adsh": adsh, "cik": m.group(4), "ciks": [m.group(4)], "filed": day.isoformat(), "file": "", "names": [line[4:66].strip()]})
    return out


def all_filings(since, until):
    """Every Form 4 filed from `since` to `until` inclusive: daily indexes for finished days, full-text search for days
    whose index isn't published yet (today, usually yesterday until the evening)."""
    out, seen, pending = [], set(), []
    d = since
    while d <= until:
        if d.weekday() < 5:
            try:
                got = daily_filings(d)
            except Exception:  # noqa: BLE001
                got = None
            if got is None:
                pending.append(d)
            else:
                for f in got:
                    if f["adsh"] not in seen:
                        seen.add(f["adsh"]); out.append(f)
        d += timedelta(days=1)
    if pending:
        try:
            for f in recent_filings(min(pending), until):
                if f["adsh"] not in seen:
                    seen.add(f["adsh"]); out.append(f)
        except Exception as e:  # noqa: BLE001
            print("full-text search failed for", min(pending), "→", until, e)
            for f in current_filings():
                if f["adsh"] not in seen:
                    seen.add(f["adsh"]); out.append(f)
    return out


def current_filings(pages=3):
    """Fallback: the SEC's 'latest filings' feed — the last few hundred Form 4s with links to their folders."""
    out = []
    for p in range(pages):
        xml = get(CURRENT.format(start=p * 100)).decode("utf-8", "replace")
        for m in re.finditer(r"<entry>(.*?)</entry>", xml, re.S):
            e = m.group(1)
            link = re.search(r'href="([^"]+)"', e)
            title = re.search(r"<title>(.*?)</title>", e, re.S)
            upd = re.search(r"<updated>(.*?)</updated>", e)
            if not link:
                continue
            mm = re.search(r"/data/(\d+)/(\d{18})/", link.group(1))
            if not mm:
                continue
            cik, raw = mm.group(1), mm.group(2)
            adsh = f"{raw[:10]}-{raw[10:12]}-{raw[12:]}"
            out.append({"adsh": adsh, "cik": cik, "ciks": [cik], "filed": (upd.group(1) if upd else "")[:10], "file": "",
                        "names": [re.sub(r"\s+", " ", title.group(1)).strip()] if title else [], "index": link.group(1)})
    return out


def filing_xml(f):
    """The Form 4 XML document of one filing (bytes)."""
    folder = f"{ARCHIVE}/{f['cik']}/{f['adsh'].replace('-', '')}"
    if f.get("file"):
        return get(f"{folder}/{f['file']}")
    # one request: the full submission text file carries the Form 4 XML inline
    try:
        txt = get(f"{ARCHIVE}/{f['cik']}/{f['adsh']}.txt")
        m = re.search(rb"<XML>\s*(.*?)\s*</XML>", txt, re.S)
        if m and b"ownershipDocument" in m.group(1):
            return m.group(1)
    except Exception:  # noqa: BLE001
        pass
    idx = get(folder + "/").decode("utf-8", "replace")
    names = re.findall(r'href="[^"]*?/([^"/]+\.xml)"', idx)
    names = [n for n in names if not n.lower().startswith(("primary_doc", "xslf345", "filingsummary"))] or names
    if not names:
        raise RuntimeError("no xml in filing folder")
    return get(f"{folder}/{names[0]}")


# ------------------------------------------------------------------ reading one Form 4

def _t(node, path, default=""):
    el = node.find(path) if node is not None else None
    return (el.text or "").strip() if el is not None and el.text else default


def _date(s):
    """Form 4 dates sometimes carry a timezone ('2026-11-25-05:00'); keep the calendar date only."""
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", s or "")
    return m.group(1) if m else ""


def _num(s, default=0.0):
    try:
        return float(str(s).replace(",", "").replace("$", "") or default)
    except ValueError:
        return default


PLAN_RE = re.compile(r"10b[-\u2010\u2011\s]?5(?:[-\u2010\u2011\s]?1)?\b", re.I)
NOT_PLAN_RE = re.compile(r"\bnot\b[^.;]{0,60}10b[-\u2010\u2011\s]?5", re.I)


def is_plan(notes, box=False):
    """A pre-scheduled (Rule 10b5-1) trade: the form's own tick-box, or the footnotes saying so. Footnotes that say a
    trade was NOT under a plan are common and must not count."""
    if NOT_PLAN_RE.search(notes or ""):
        return False
    return bool(box or PLAN_RE.search(notes or ""))


def owner_rank(o):
    """Which name leads when several file one form together: a named officer/director first, then any person,
    then entities. The others are kept as co-filers, not counted as extra insiders."""
    person = not looks_like_fund(o.get("name", ""))
    insider = bool(o.get("officer") or o.get("director"))
    return 3 if (person and insider) else 2 if person else 1 if insider else 0


def parse_form4(xml_bytes, adsh="", filed=""):
    """Every transaction in a Form 4 as a list of plain records: one per transaction. When several people or
    entities file the form together (a fund, its manager, its owner) the trade is still one trade: the lead filer
    is `owner`, the rest are listed in `co_owners`."""
    root = ET.fromstring(xml_bytes)
    if root.tag != "ownershipDocument":
        return []
    issuer = root.find("issuer")
    ticker = _t(issuer, "issuerTradingSymbol").upper().strip()
    if ticker in ("N/A", "NA", "NONE", "N.A.", "-", "--") or len(ticker) > 8:
        ticker = ""                                         # the filer left it blank; the SEC's company record fills it in later
    company = {"cik": _t(issuer, "issuerCik").lstrip("0"), "name": _t(issuer, "issuerName"), "ticker": ticker}
    foot = {f.get("id"): re.sub(r"\s+", " ", "".join(f.itertext())).strip() for f in root.iter("footnote")}
    owners = []
    for ro in root.findall("reportingOwner"):
        rel = ro.find("reportingOwnerRelationship")
        title = _t(rel, "officerTitle")
        owners.append({"cik": _t(ro, "reportingOwnerId/rptOwnerCik").lstrip("0"), "name": _t(ro, "reportingOwnerId/rptOwnerName"),
                       "director": _t(rel, "isDirector") in ("1", "true"), "officer": _t(rel, "isOfficer") in ("1", "true"),
                       "ten_percent": _t(rel, "isTenPercentOwner") in ("1", "true"), "other": _t(rel, "isOther") in ("1", "true"),
                       "title": title, "other_text": _t(rel, "otherText")})
    if not owners:
        return []
    lead = max(owners, key=owner_rank)                      # ties keep the form's own order
    co = [{"name": o["name"], "cik": o["cik"]} for o in owners if o is not lead]
    period = _date(_t(root, "periodOfReport"))
    filed_d = _date(filed) or period
    amends = _t(root, "documentType").upper().endswith("/A")
    box = _t(root, "aff10b5One").lower() in ("1", "true")

    def trade_date(tx):
        """The date on the row. A date after the filing date cannot be right (a typo): use the form's own report
        date instead and say so."""
        d = _date(_t(tx, "transactionDate/value")) or period
        try:
            datetime.strptime(d, "%Y-%m-%d")
        except ValueError:
            return (period if period and period <= filed_d else filed_d), d
        if filed_d and d > filed_d:
            return (period if period and period <= filed_d else filed_d), d
        return d, None

    # what the filer holds in each security after this form, across every account listed on it (direct, trusts, IRAs…)
    lines = {}
    table = root.find("nonDerivativeTable")
    for n, row in enumerate(list(table) if table is not None else []):
        sec = _t(row, "securityTitle/value")
        own = row.find("ownershipNature")
        # an account is told apart by direct/indirect, its description and the footnotes on it ("See footnote" x 5 is 5 accounts);
        # a holdings row (no trade) is always its own account
        line = (sec, _t(own, "directOrIndirectOwnership/value").upper(), _t(own, "natureOfOwnership/value"),
                tuple(f.get("id") for f in own.iter("footnoteId")) if own is not None else (), n if row.tag == "nonDerivativeHolding" else -1)
        lines[line] = _num(_t(row, "postTransactionAmounts/sharesOwnedFollowingTransaction/value"))
    held = {}
    for (sec, *_), n in lines.items():
        held[sec] = held.get(sec, 0.0) + n

    recs = []
    for i, tx in enumerate(root.findall("nonDerivativeTable/nonDerivativeTransaction")):
        notes = " ".join(foot.get(fid.get("id"), "") for fid in tx.iter("footnoteId"))
        shares = _num(_t(tx, "transactionAmounts/transactionShares/value"))
        price = _num(_t(tx, "transactionAmounts/transactionPricePerShare/value"))
        sec = _t(tx, "securityTitle/value")
        when, typo = trade_date(tx)
        rec = {
            "adsh": adsh, "row": f"n{i}", "filed": filed_d, "trade_date": when,
            "security": sec, "code": _t(tx, "transactionCoding/transactionCode").upper(),
            "ad": _t(tx, "transactionAmounts/transactionAcquiredDisposedCode/value").upper(),
            "shares": shares, "price": price, "value": round(shares * price, 2),
            "owned_after": _num(_t(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")),
            "owned_total": held.get(sec, 0.0),
            "direct": _t(tx, "ownershipNature/directOrIndirectOwnership/value").upper() != "I",
            "nature": _t(tx, "ownershipNature/natureOfOwnership/value"),
            "notes": notes, "plan_10b5_1": is_plan(notes, box),
            "company": company, "owner": lead,
        }
        if co:
            rec["co_owners"] = co
        if amends:
            rec["amends"] = True
        if typo:
            rec["date_fixed"] = typo
        recs.append(rec)
    # derivatives: options, warrants, RSUs — exercises, grants, conversions. Context, never a buy signal.
    for i, tx in enumerate(root.findall("derivativeTable/derivativeTransaction")):
        notes = " ".join(foot.get(fid.get("id"), "") for fid in tx.iter("footnoteId"))
        shares = _num(_t(tx, "transactionAmounts/transactionShares/value"))
        price = _num(_t(tx, "transactionAmounts/transactionPricePerShare/value"))
        when, typo = trade_date(tx)
        rec = {
            "adsh": adsh, "row": f"d{i}", "filed": filed_d, "trade_date": when, "derivative": True,
            "security": _t(tx, "securityTitle/value"), "code": _t(tx, "transactionCoding/transactionCode").upper(),
            "ad": _t(tx, "transactionAmounts/transactionAcquiredDisposedCode/value").upper(),
            "shares": shares, "price": price, "value": round(shares * price, 2),
            "exercise_price": _num(_t(tx, "conversionOrExercisePrice/value")),
            "expires": _date(_t(tx, "expirationDate/value")),
            "underlying": _t(tx, "underlyingSecurity/underlyingSecurityTitle/value"),
            "underlying_shares": _num(_t(tx, "underlyingSecurity/underlyingSecurityShares/value")),
            "owned_after": _num(_t(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")),
            "direct": _t(tx, "ownershipNature/directOrIndirectOwnership/value").upper() != "I",
            "nature": _t(tx, "ownershipNature/natureOfOwnership/value"),
            "notes": notes, "plan_10b5_1": is_plan(notes, box),
            "company": company, "owner": lead,
        }
        if co:
            rec["co_owners"] = co
        if amends:
            rec["amends"] = True
        if typo:
            rec["date_fixed"] = typo
        recs.append(rec)
    # shares bought together with warrants, or under a purchase agreement, were bought from the company in a
    # financing: code P, but not an open-market purchase. Shares sold through underwriters are not a market sale either.
    warrant_days = {r["trade_date"] for r in recs if r.get("derivative") and r.get("ad") == "A" and "warrant" in r["security"].lower()}
    for r in recs:
        if r.get("derivative"):
            continue
        if r["code"] == "P" and (r["trade_date"] in warrant_days or PLACEMENT_RE.search(r["notes"])):
            r["placement"] = True
        if r["code"] == "S" and OFFERING_RE.search(r["notes"]):
            r["offering"] = True
    # a swap opened on a form that also closes swaps of about the same size is an old position renewed, not a new one
    swaps = [r for r in recs if r.get("derivative") and "swap" in r["security"].lower()]
    opens = [r for r in swaps if r["code"] == "P" or r["ad"] == "A"]
    shut = sum(r["shares"] for r in swaps if r not in opens)
    if opens and shut >= 0.9 * sum(r["shares"] for r in opens):
        for r in opens:
            r["roll"] = True
    return recs


def trade_sig(r):
    """What makes two stored rows the same trade, whoever reported it."""
    return (r["company"].get("cik"), r["trade_date"], r.get("code"), r.get("ad"), r["shares"], r["price"], r.get("owned_after"),
            r.get("security", ""), r.get("nature", ""), bool(r.get("derivative")), r.get("exercise_price"), r.get("expires"))


def collapse(rows):
    """One row per trade. Folds together (a) the same trade stored once per joint filer by older versions of this
    scanner, (b) the same trade reported on separate forms by people who share the holding, and (c) originals that a
    later amended form (4/A) restates. Safe to run every time."""
    who = lambda r: (r["owner"].get("cik") or r["owner"].get("name", "")).lower()
    out, first = [], {}
    for r in sorted(rows, key=lambda r: r.get("filed", "")):          # stable: the original filing leads
        sig = trade_sig(r)
        f = first.get(sig)
        if f is None or (f["adsh"] == r["adsh"] and f.get("row") and r.get("row") and f["row"] != r["row"]):
            first.setdefault(sig, r)
            out.append(r)
            continue
        if who(f) != who(r):                                          # same trade, another name on it
            names = {c["name"] for c in f.get("co_owners", [])} | {f["owner"]["name"]}
            extra = [{"name": r["owner"]["name"], "cik": r["owner"].get("cik", "")}] + list(r.get("co_owners", []))
            if owner_rank(r["owner"]) > owner_rank(f["owner"]):
                extra.append({"name": f["owner"]["name"], "cik": f["owner"].get("cik", "")})
                f["owner"] = r["owner"]
                f.pop("plain", None)                                  # the sentence names the role: rebuild it
            f["co_owners"] = f.get("co_owners", []) + [c for c in extra if c["name"] not in names and c["name"] != f["owner"]["name"]]
            seen_n = set()
            f["co_owners"] = [c for c in f["co_owners"] if c["name"] != f["owner"]["name"] and not (c["name"] in seen_n or seen_n.add(c["name"]))]
    amended = {(r["company"].get("cik"), who(r), r["trade_date"], r.get("code"), r.get("security", ""), bool(r.get("derivative"))): r for r in out if r.get("amends")}
    if amended:
        def restated(r):
            a = amended.get((r["company"].get("cik"), who(r), r["trade_date"], r.get("code"), r.get("security", ""), bool(r.get("derivative"))))
            return bool(a) and not r.get("amends") and a["adsh"] != r["adsh"] and r.get("filed", "") <= a.get("filed", "")
        out = [r for r in out if not restated(r)]
    return out


CODES = {"P": "Open-market purchase", "S": "Open-market sale", "A": "Grant / award", "M": "Option exercise", "F": "Tax withholding",
         "G": "Gift", "D": "Sale back to company", "C": "Conversion", "X": "Option exercise (in-the-money)", "J": "Other (see note)",
         "W": "Will / inheritance", "I": "Discretionary (plan)", "Z": "Trust deposit/withdrawal", "K": "Equity swap", "U": "Tender of shares",
         "L": "Small acquisition", "H": "Expired long", "E": "Expired short", "O": "Out-of-the-money exercise"}


def describe(rec):
    """A short label for one transaction, the way a person would say it."""
    base = CODES.get(rec.get("code", ""), "Transaction " + rec.get("code", "?"))
    if rec.get("derivative"):
        sec = rec.get("security") or "derivative"
        if rec.get("code") == "A":
            return f"Granted {sec}"
        if rec.get("code") in ("M", "X"):
            return f"Exercised {sec}"
        return f"{base} — {sec}"
    if rec.get("plan_10b5_1") and rec.get("code") == "P":
        return "Purchase under a 10b5-1 plan"
    return base


def insider_filings(owner_cik, issuer_cik, limit=12):
    """Recent Form 4s this insider filed about this company (accession numbers, newest first), from their SEC record."""
    try:
        data = json.loads(get(f"https://data.sec.gov/submissions/CIK{int(owner_cik):010d}.json").decode())
    except Exception:  # noqa: BLE001
        return []
    rec = data.get("filings", {}).get("recent", {})
    out = []
    for form, adsh, date in zip(rec.get("form", []), rec.get("accessionNumber", []), rec.get("filingDate", [])):
        if form in ("4", "4/A"):
            out.append({"adsh": adsh, "filed": date})
        if len(out) >= limit:
            break
    return out


def insider_history(owner_cik, issuer_cik, months=12, limit=10):
    """This insider's own transactions at this company over the past year, parsed from their filings."""
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=30 * months)).isoformat()
    recs = []
    for f in insider_filings(owner_cik, issuer_cik, limit):
        if f["filed"] < cutoff:
            break
        try:
            xml = filing_xml({"cik": owner_cik, "adsh": f["adsh"], "file": ""})
            recs += [r for r in parse_form4(xml, adsh=f["adsh"], filed=f["filed"])
                     if r["company"]["cik"] == str(issuer_cik).lstrip("0")
                     and str(owner_cik).lstrip("0") in [(o.get("cik") or "").lstrip("0") for o in [r["owner"]] + r.get("co_owners", [])]]
        except Exception:  # noqa: BLE001
            continue
    return recs


VICE_RE = r"(?:(?:senior|sr\.?|executive|exec\.?|first|assistant|group)\s+)*vice[\s-]*president|vicepresident|\b[aes]?vp\b"
VCHAIR_RE = r"vice[\s-]*chair(?:man|woman|person)?"
ROLE_TESTS = ((r"chief exec|\bceo\b", "CEO"), (r"chief fin|\bcfo\b", "CFO"), (r"chair", "Chair"), (r"president", "President"),
              (r"chief oper|\bcoo\b", "COO"), (r"general counsel|chief legal", "General Counsel"), (r"chief", "C-suite"))


def role_of(owner):
    """A short, readable role: CEO, CFO, Chair, President, COO, General Counsel, C-suite, Vice Chair, VP, Officer,
    Director, 10% owner. The one place titles are read (the page mirrors it). "Vice President" is not the President,
    "Vice Chair" is not the Chair, and a former CEO is not the CEO."""
    t = re.sub(r"\s+", " ", (owner.get("title") or "").lower())
    t = re.sub(r"\b(?:former|retired|ex[\s-])[^,;/&]*", " ", t)
    is_officer = owner.get("officer") or (t.strip() and not owner.get("ten_percent") and not owner.get("director"))
    if is_officer:
        rest = re.sub(VICE_RE + "|" + VCHAIR_RE, " ", t)                 # what the title says besides any "vice ..." part
        for pat, lab in ROLE_TESTS:
            if re.search(pat, rest):
                return lab
        if re.search(VCHAIR_RE, t):
            return "Vice Chair"
        if re.search(VICE_RE, t):
            return "VP"
        return "Officer"
    if owner.get("director"):
        return "Director"
    if owner.get("ten_percent"):
        return "10% owner"
    return "Insider"


def is_open_market_buy(rec):
    """Common stock bought on the open market. Derivatives (options, swaps) are handled as 'bets' in explain.py."""
    return rec["code"] == "P" and rec.get("ad") == "A" and rec["shares"] > 0 and rec["price"] > 0 and not rec.get("derivative") and is_common(rec.get("security", ""))


def is_common(security):
    """Ordinary shares, as opposed to preferred stock, notes or bonds (which trade at unrelated prices and say less)."""
    return not re.search(r"prefer|\bpfd\b|\bnotes?\b|debenture|\bbonds?\b", (security or "").lower())


OFFERING_RE = re.compile(r"underwrit|public offering|secondary offering|registered (?:direct )?offering|selling (?:stock|share)holder", re.I)
PLACEMENT_RE = re.compile(r"private placement|securities purchase agreement|subscription agreement|registered direct|\bpipe\b|"
                          r"purchased? (?:directly )?from the (?:issuer|company)|public offering|underwrit", re.I)


def price_check(price, value, ctx):
    """Does a filing's per-share price fit the stock? Returns "" (fine), "class" (a different share class or currency:
    the dollars are probably right, the per-share price is not comparable) or "typo" (cannot be right: leave the row out
    of totals). Filers do mistype: $203 for $0.203 turned a $3M purchase into $3.2B."""
    lo, hi, cap = ctx.get("low_52w"), ctx.get("high_52w"), ctx.get("market_cap")
    if not price or not lo or not hi:
        return ""
    off = price > 5 * hi or price < 0.2 * lo
    # (never judged on company size alone: the share count behind it is often stale for a newly listed company)
    if price > 20 * hi or price < lo / 100 or (off and cap and value > 0.5 * cap):
        return "typo"
    return "class" if off else ""


def is_open_market_sale(rec):
    return rec["code"] == "S" and rec["ad"] == "D" and rec["shares"] > 0 and rec["price"] > 0 and not rec.get("derivative")


def looks_like_fund(name):
    """A company, fund or trust rather than a person."""
    return bool(re.search(r"\b(l\.?p\.?|llc|l\.l\.c\.|fund|capital|partners|holdings?|management|advisors|trust|ventures|investments?|group inc"
                          r"|inc|corp|corporation|ltd|limited|plc|gmbh|ag|n\.?v|b\.?v|s\.?a|s\.?a\.? ?r\.?l|sarl|scsp|s\.?c\.?a|company|co|associates|foundation|enterprises|l\.?l\.?p)\b\.?", name.lower()))


def window(days):
    today = datetime.now(timezone.utc).date()
    return today - timedelta(days=days), today


def ticker_ciks():
    """{TICKER: cik} for every listed company, from the SEC's own ticker file."""
    data = json.loads(get("https://www.sec.gov/files/company_tickers.json").decode())
    return {v["ticker"].upper(): str(v["cik_str"]) for v in data.values()}


def company_form4s(cik, since):
    """Form 4s filed about a company since `since` (ISO date), from the company's SEC record: [{adsh, filed, cik}]."""
    data = json.loads(get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json").decode())
    rec = data.get("filings", {}).get("recent", {})
    out = []
    for form, adsh, d in zip(rec.get("form", []), rec.get("accessionNumber", []), rec.get("filingDate", [])):
        if d < since:
            break
        if form in ("4", "4/A"):
            out.append({"adsh": adsh, "filed": d, "cik": str(cik), "file": ""})
    return out
