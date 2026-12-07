"""Plain English for every Form 4 transaction: what kind of trade it was, one sentence a person can read, which way it
leans, and the possible reasons behind it.

The reasons are rule-based and say "possible" on purpose: a Form 4 records what was traded, not why. They come from
the filing itself (footnotes, the 10b5-1 box, the security's wording) and from the size of the trade against what the
insider owns. Nothing here is a prediction.
"""
import re
from datetime import date

from edgar import role_of as role  # noqa: E402,F401  one reader of job titles, shared with the scorer


def _money(v):
    a = abs(v or 0)
    for div, s in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= div:
            return f"${a / div:.1f}{s}".replace(".0" + s, s)
    return f"${a:,.0f}"


def _n(v):
    return f"{v:,.0f}"


def _date(s):
    try:
        return date.fromisoformat(s[:10]).strftime("%b %-d, %Y")
    except (ValueError, TypeError):
        return s or "?"


def instrument(rec):
    """What was traded: stock | comp (awards, employee options, RSUs, phantom units) | option | swap | forward | units."""
    if not rec.get("derivative"):
        return {"kind": "stock"}
    t = (rec.get("security") or "").lower()
    if re.search(r"restricted|\brsu|phantom|performance|award|deferred|share unit|stock unit|\bpsu", t):
        return {"kind": "comp"}
    if re.search(r"swap", t):
        return {"kind": "swap", "side": "short" if re.search(r"obligation to sell|short|sell", t) else "long"}
    if re.search(r"forward|collar|variable prepaid|prepaid variable", t):
        return {"kind": "forward"}
    is_put = bool(re.search(r"\bput", t) or re.search(r"right to sell", t))
    is_call = bool(re.search(r"\bcall", t))
    if is_put or is_call:
        written = bool(re.search(r"obligation|written|short|sold", t))
        return {"kind": "option", "cp": "put" if is_put else "call", "side": "short" if written else "long"}
    if re.search(r"option|warrant|right to buy|sar\b|appreciation", t):
        # employee stock options and warrants: granted/exercised as pay, unless bought or sold on the market for cash
        if rec.get("code") in ("P", "S") and (rec.get("price") or 0) > 0 and "warrant" in t:
            return {"kind": "option", "cp": "call", "side": "long", "warrant": True}
        return {"kind": "comp"}
    if re.search(r"\bunits?\b|depositary|receipt", t):
        return {"kind": "units"}
    return {"kind": "comp"}


def explain(rec):
    """{"plain": one sentence, "why": [possible reasons], "dir": bullish|bearish|neutral|hedge, "bet": bool}"""
    who = role(rec.get("owner") or {})
    code, ad = rec.get("code", ""), rec.get("ad", "")
    sh, px, val, after = rec.get("shares") or 0, rec.get("price") or 0, rec.get("value") or 0, rec.get("owned_after") or 0
    notes = (rec.get("notes") or "").lower()
    plan = bool(rec.get("plan_10b5_1"))
    ins = instrument(rec)
    tick = (rec.get("company") or {}).get("ticker") or (rec.get("company") or {}).get("name", "")
    why, direction, bet = [], "neutral", False

    def note_reasons():
        out = []
        if plan:
            out.append("Pre-scheduled under a 10b5-1 plan set up months earlier, so it says little about today's news")
        if re.search(r"hedg", notes):
            out.append("The filing's own notes call it a hedge")
        if re.search(r"tax|withh", notes):
            out.append("Notes mention taxes")
        if re.search(r"estate|charit|foundation|family trust|gift", notes):
            out.append("Notes point to estate or charitable planning")
        if re.search(r"margin|loan|pledg|collateral", notes):
            out.append("Notes mention a loan or pledged shares, which can force sales")
        if re.search(r"divers", notes):
            out.append("Notes say diversification")
        return out

    if ins["kind"] == "stock" and (rec.get("suspect") or (px > 10_000 and val > 50_000_000)):
        # filers sometimes type the total or a wrong decimal into the per-share price box; `suspect` is set by the
        # scanner when the price cannot fit the stock's own trading range
        return {"plain": f"{who} reported {'buying' if code == 'P' else 'selling' if code == 'S' else 'a transaction in'} {_n(sh)} shares of {tick} at a stated ${px:,.2f} a share. That price does not fit this stock, so it is almost certainly a typo in the filing and the dollar amount is unreliable.",
                "why": ["Check the filing before trusting the size"], "dir": "neutral", "bet": False, "suspect": True}

    if ins["kind"] == "stock":
        # what they hold across every account on the form, where the form says (older rows only know the one account)
        total = rec.get("owned_total") or after
        before = total + sh if ad == "D" else max(total - sh, 0)
        frac = (sh / before) if before else None
        if code == "P" and ad == "A" and px > 0:
            direction, bet = "bullish", True
            grew = (f"; their stake grew {frac:.0%}" if frac >= 0.005 else "; under 1% more than they held") if before else "; their first shares"
            if rec.get("placement"):
                plain = f"{who} bought {_n(sh)} shares of {tick} directly from the company in a financing for {_money(val)} at ${px:,.2f} (now owns {_n(total)}{grew})."
                why += note_reasons()
                why.append("Bought in a placement or offering at a negotiated price, often with warrants attached: funding the company, not a purchase at the market price")
            else:
                plain = f"{who} bought {_n(sh)} shares of {tick} on the open market for {_money(val)} at ${px:,.2f}{' under a pre-set plan' if plan else ''} (now owns {_n(total)}{grew})."
                why += note_reasons() or []
                if not plan:
                    why.append("Spent their own cash at market price: the only insider trade type with a long research record of predicting returns")
                if frac is not None and frac >= 0.5:
                    why.append("Large relative to what they already held, which signals conviction more than a token top-up")
            if rec.get("px_note"):
                why.append("Priced as a different share class or in another currency: the per-share price is not comparable with the listed price")
        elif code == "P" and ad == "A":
            plain = f"{who} acquired {_n(sh)} shares of {tick}; the filing gives no price, so this is not counted as a purchase."
            why += note_reasons()
        elif code == "S" and ad == "D" and rec.get("offering"):
            plain = f"{who} sold {_n(sh)} shares of {tick} in a public offering run by underwriters for {_money(val)} at ${px:,.2f} (still owns {_n(total)}{(f'; sold {frac:.0%} of their stake' if frac >= 0.005 else '; under 1% of their stake') if frac else ''})."
            why += note_reasons()
            why.append("A planned sale through an offering at a price set for the deal, not selling into the market on a given day; common when a large early investor reduces its holding")
        elif code == "S" and ad == "D":
            direction = "neutral" if plan else "bearish"
            plain = f"{who} sold {_n(sh)} shares of {tick} on the open market for {_money(val)} at ${px:,.2f}{' under a pre-set plan' if plan else ''} (still owns {_n(total)}{(f'; sold {frac:.0%} of their stake' if frac >= 0.005 else '; under 1% of their stake') if frac else ''})."
            why += note_reasons()
            if not plan:
                if frac is not None and frac >= 0.5:
                    why.append(f"Sold most of their stake ({frac:.0%}): more than routine diversification")
                elif frac is not None and frac < 0.1:
                    why.append(f"A small slice of their holding ({frac:.0%}): typical of diversification, a purchase or taxes")
                else:
                    why.append("Discretionary sale: usually diversification, taxes or a large purchase; insiders sell for many reasons and buy for one")
        elif code == "F":
            plain = f"{_n(sh)} {tick} shares were withheld to pay taxes when the {who}'s stock awards vested (not a market trade)."
            why.append("Automatic tax withholding on vesting; carries no view on the stock")
        elif code == "G":
            plain = f"{who} {'gave away' if ad == 'D' else 'received as a gift'} {_n(sh)} shares of {tick} (no money changed hands)."
            why.append("Gifts are usually estate or charitable planning, often for tax reasons")
        elif code == "A":
            plain = f"{who} was granted {_n(sh)} shares of {tick} as pay."
            why.append("Compensation, not a decision to buy")
        elif code in ("M", "X", "C", "O"):
            plain = f"{who} received {_n(sh)} {tick} shares by exercising or converting options/units{f' at ${px:,.2f}' if px else ''}."
            why.append("Turning previously granted options into shares; watch whether the shares are then held or sold")
        elif code == "D":
            plain = f"{who} sold {_n(sh)} shares of {tick} back to the company{f' for {_money(val)}' if val else ''}."
            why.append("Usually a buyback from insiders or a plan settlement")
        else:
            plain = f"{who}: {rec.get('label') or 'transaction'} of {_n(sh)} {tick} shares{f' at ${px:,.2f}' if px else ''}."
        return {"plain": plain, "why": why[:3], "dir": direction, "bet": bet}

    if ins["kind"] == "option":
        exp = rec.get("expires")
        strike = rec.get("exercise_price") or 0
        under = rec.get("underlying_shares") or 0
        cp, side = ins["cp"], ins["side"]
        opening = (side == "long" and code == "P") or (side == "short" and code == "S") or (ad == "A" and side == "long" and code not in ("M", "X"))
        closing = not opening
        contracts = f"{_n(sh)} {cp} option{'s' if sh != 1 else ''}"
        rights = (f"the right to {'sell' if cp == 'put' else 'buy'}" if side == "long" else f"an obligation to {'buy' if cp == 'put' else 'sell'}")
        terms = f"{rights} {_n(under) + ' ' if under else ''}{tick} shares{f' at ${strike:,.2f}' if strike else ''}{f', expiring {_date(exp)}' if exp else ''}"
        if side == "long":
            verb = "bought" if opening else "sold"
            plain = f"{who} {verb} {contracts} on {tick} for {_money(val)} — {terms}."
        else:
            verb = "wrote (sold)" if opening else "bought back"
            plain = f"{who} {verb} {contracts} on {tick}, collecting {_money(val)} — {terms}." if opening else f"{who} {verb} {contracts} on {tick} for {_money(val)} ({terms})."
        bet = opening and val > 0
        if opening:
            if cp == "put" and side == "long":
                direction = "hedge" if re.search(r"hedg", notes) else "bearish"
                why.append("A bet the stock falls before expiry" + (f" (pays off below ${strike:,.2f})" if strike else ""))
                why.append("Or insurance on shares they already own — insiders usually hold a lot of stock, and puts offset a fall")
            elif cp == "call" and side == "long":
                direction = "bullish"
                why.append("A leveraged bet the stock rises before expiry" + (f" (pays off above ${strike:,.2f})" if strike else ""))
            elif cp == "call" and side == "short":
                direction = "neutral"
                why.append("Selling calls against shares they own for income; caps their upside above the strike")
                why.append("Can signal they'd be happy to sell at that price")
            else:
                direction = "bullish"
                why.append("Writing puts: paid now, and obliged to buy if the stock falls below the strike — they'd be glad to own more there")
        else:
            why.append("Closing or rolling an existing options position")
        why = note_reasons() + why
        return {"plain": plain, "why": why[:3], "dir": direction, "bet": bet}

    if ins["kind"] == "swap":
        long_ = ins["side"] == "long"
        opening = code == "P" or (ad == "A")
        ends = f", ends {_date(rec.get('expires'))}" if rec.get("expires") else ""
        if opening and rec.get("roll"):
            # the same filing closes a swap of the same size: an existing position carried forward, not a new one
            plain = f"{who} renewed an existing equity swap on {tick} ({_n(sh)} units, about {_money(val)} of exposure{ends}): the same filing closes a swap of the same size, so nothing was added."
            return {"plain": plain, "why": (note_reasons() + ["Carrying an existing position forward to a new end date; no new view on the stock"])[:3], "dir": "neutral", "bet": False}
        plain = f"{who} {'entered' if opening else 'closed'} an equity swap on {tick}: {'gains if it rises' if long_ else 'gains if it falls'}, {_n(sh)} units, about {_money(val)} of exposure (not cash paid){ends}."
        direction = ("bullish" if long_ else "bearish") if opening else "neutral"
        why = note_reasons() + ["Swaps give stock exposure without owning shares — used by funds for size, privacy or financing"]
        return {"plain": plain, "why": why[:3], "dir": direction, "bet": opening and val > 0}

    if ins["kind"] == "forward":
        plain = f"{who} used a forward/collar contract on {_n(sh)} {tick} shares{f', settling {_date(rec.get('expires'))}' if rec.get('expires') else ''}."
        why = note_reasons() + ["Prepaid forwards and collars let an insider raise cash and protect against a fall without selling outright — a hedge, and a quiet way to reduce exposure"]
        return {"plain": plain, "why": why[:3], "dir": "hedge", "bet": False}

    if ins["kind"] == "units":
        verb = {"P": "bought", "S": "sold", "A": "received", "D": "disposed of"}.get(code, "traded")
        plain = f"{who} {verb} {_n(sh)} {rec.get('security') or 'units'} of {tick}{f' for {_money(val)}' if val else ''}."
        return {"plain": plain, "why": note_reasons()[:3], "dir": "bullish" if code == "P" else "neutral", "bet": code == "P" and val > 0}

    # compensation instruments
    sec = rec.get("security") or "award"
    if code == "A":
        plain = f"{who} was granted {_n(sh)} {sec}{f' (strike ${rec.get('exercise_price'):,.2f})' if rec.get('exercise_price') else ''}."
    elif code in ("M", "X", "C"):
        plain = f"{who} converted {_n(sh)} {sec} into shares."
    elif code == "F":
        plain = f"{_n(sh)} {sec} were withheld for taxes."
    else:
        plain = f"{who}: {rec.get('label') or code} — {_n(sh)} {sec}."
    return {"plain": plain, "why": ["Part of their pay package; not a market decision"], "dir": "neutral", "bet": False}


def annotate(rec):
    """Add plain/why/dir/bet to a stored record in place (idempotent)."""
    try:
        rec.update(explain(rec))
    except Exception as e:  # noqa: BLE001
        rec.setdefault("plain", "")
        rec.setdefault("why", [])
        rec.setdefault("dir", "neutral")
        rec.setdefault("bet", False)
        print("explain failed:", e)
    return rec
