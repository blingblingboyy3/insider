# Research — design (approved 2026-12-06)

**What:** a search bar for any stock, ETF or top crypto, and a breakdown page for whatever is tapped: price and chart,
plain-English chart observations, news and SEC events, and significant purchases. Mockup: `design/research-mockup.html`.

**Why:** Insider only speaks when an insider buys. Research answers "what is going on with X?" for any name, in words a
non-professional can read. Information, not advice: no buy/sell language, no price targets, no orders.

## Must not change
The 10-minute scans, alert rules, push notifications, every current tab, and `insider-trigger`. The app must open as
fast as it does today: nothing new loads until search is tapped.

## Approaches considered
1. **Thin Worker + maths on the phone (chosen).** A new Cloudflare Worker, `insider-data`, passes public data through
   with caching; the page computes averages, RSI and observations itself. Fits the free plan (10 ms of processing per
   request), keeps scans untouched, works for any ticker on demand.
2. **Scanner precomputes research files.** No Worker, but only covers names chosen in advance, adds minutes to each
   scan and megabytes to `docs/data`. Rejected: "any stock" is the point.
3. **Worker does the maths.** Simpler page, but parsing five years of prices blows the free plan's processing limit.

## Parts
- **`cloudflare/insider-data.js`** — fixed endpoints only (`/chart /search /symbols/* /news /news/day /sec/* /earnings
  /crypto/*`), every parameter pattern-checked, answers only the GitHub Pages address and localhost, caches at
  Cloudflare, `/health` tests every source. `SEC_CONTACT` is a Worker secret.
- **Search** — Companies tab becomes Research; search icon in the header on every tab. The list (SEC tickers, a built-in
  list of major ETFs, top 250 coins) downloads on first use, is saved on the phone, and is searched locally. Recent
  searches kept on the phone. Anything not in the list falls back to a live lookup.
- **Product page** — chart 1D/5D/1M/6M/1Y/5Y with 20/50/200-day averages and volume; observations (trend, position vs
  averages and 52-week range, RSI, volatility vs normal, unusual-volume days, levels, biggest moves matched to same-day
  news or filings); events (8-K items in plain English, offerings, earnings dates); purchases (Insider's own data plus
  older Form 4s on demand; for crypto: SEC-disclosed company purchases, company holdings, ETF volume, large recent
  trades, unusual volume, with paid routes shown beside, not connected).
- **Failure rule** — each section loads on its own. A dead source shows "couldn't load X" with a retry; the rest of the
  page still works. Fallbacks: Yahoo → Nasdaq (stocks/ETFs), Yahoo → Coinbase → Kraken (crypto), Yahoo → Google News
  (headlines), CoinGecko → CoinPaprika (coin list).

## Sources tested 2026-12-06
Work: Yahoo chart/search/headline feed, Nasdaq history and earnings calendar, Google News feed, SEC filing lists and
text search, CoinGecko, CoinPaprika, Coinbase, Kraken. Block automated readers, so not used: Stooq, Farside,
CryptoPanic, CoinDesk. CoinGecko without a key refuses after a handful of requests a minute (free Demo key fixes it).

## Left to the builder
JavaScript port of the plain-sentence rules in `scanner/explain.py` for on-demand Form 4s, tested on the same sample
filings. Exact wording thresholds for observations. Where the Worker's address is stored for the page.
