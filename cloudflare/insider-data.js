// insider-data — a read-only Cloudflare Worker that fetches public market data for Insider's Research pages.
//
// Why it exists: the Insider app is a static page, and a page on a phone can't read Yahoo, the SEC or Nasdaq directly
// (those sites don't allow cross-site reads). This Worker fetches on the page's behalf, caches the answer at
// Cloudflare, and hands it back unchanged. It is separate from insider-trigger (which starts the scanner) and never
// touches GitHub.
//
// What it will and won't do:
//   - Only the fixed endpoints listed in ROUTES below. It is not an open proxy: every parameter is checked against a
//     strict pattern and the upstream addresses are written here, not supplied by the caller.
//   - Only answers the Insider app (the GitHub Pages address) and a page running on this computer (localhost, for
//     testing). /health is open so it can be checked in a browser.
//   - Passes bodies through without parsing them, so it stays inside the free plan's 10 ms of processing per request.
//     All the maths (averages, RSI, observations) happens on the phone.
//
// Setup (Cloudflare dashboard → Workers & Pages → insider-data → Settings → Variables and Secrets):
//   SEC_CONTACT     Secret, required. The contact email the SEC asks automated readers to give. Same value as the
//                   GitHub secret of the same name. Never written in code.
//   COINGECKO_KEY   Secret, optional. A free CoinGecko "Demo" key, only needed if /health shows CoinGecko refusing.
//   ALLOWED_ORIGIN  Text, optional. One extra address allowed to use the Worker (e.g. a custom domain for the app).

const PAGES_ORIGIN = "https://blingblingboyy3.github.io";
const YAHOO_UA = "Mozilla/5.0 (Insider alerts)";            // same client name the scanner uses
const BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Insider research";
const MIN = 60, HOUR = 3600, DAY = 86400;
const TIMEOUT_MS = 9000;

class Bad extends Error {}                                   // a parameter failed its check → 400
const need = (v, re, what) => { if (v == null || !re.test(v)) throw new Bad(`bad or missing ${what}`); return v; };
const SYM = /^[A-Z0-9][A-Z0-9.\-]{0,11}$/;
const DATE = /^20\d\d-[01]\d-[0-3]\d$/;
const NAME = /^[\w .,&'\-]{1,60}$/;
const enc = encodeURIComponent;
const ymd = d => d.toISOString().slice(0, 10);
const shift = (iso, days) => ymd(new Date(Date.parse(iso + "T12:00:00Z") + days * 864e5));

const yahoo = url => ({ name: "yahoo", url, headers: { "User-Agent": YAHOO_UA } });
// Nasdaq answers 200 with "data":null for a ticker it doesn't know, so its answers are read and checked before use.
const nasdaq = url => ({ name: "nasdaq", url, headers: { "User-Agent": BROWSER_UA, Accept: "application/json, text/plain, */*" }, empty: /^\s*\{\s*"data"\s*:\s*null/ });
const google = q => ({ name: "google-news", url: `https://news.google.com/rss/search?q=${enc(q)}&hl=en-US&gl=US&ceid=US:en`, headers: { "User-Agent": BROWSER_UA } });
const bing = q => ({ name: "bing-news", url: `https://www.bing.com/news/search?q=${enc(q)}&format=rss`, headers: { "User-Agent": BROWSER_UA } });
const gdelt = (q, from, to) => ({ name: "gdelt", url: `https://api.gdeltproject.org/api/v2/doc/doc?query=${enc(`"${q}" sourcelang:english`)}&mode=artlist&maxrecords=25&format=json&sort=hybridrel&startdatetime=${from.replace(/-/g, "")}000000&enddatetime=${to.replace(/-/g, "")}235959`, headers: { "User-Agent": "insider-data" } });
const plain = (name, url) => ({ name, url, headers: { "User-Agent": "insider-data", Accept: "application/json" } });
function sec(env, url) {
  if (!env.SEC_CONTACT) throw new Bad("SEC_CONTACT is not set on this Worker, so SEC data is off");
  return { name: "sec", url, headers: { "User-Agent": `Insider personal research app ${env.SEC_CONTACT}`, "Accept-Encoding": "gzip, deflate" } };
}
function gecko(env, path) {
  const t = plain("coingecko", "https://api.coingecko.com/api/v3" + path);
  if (env.COINGECKO_KEY) t.headers["x-cg-demo-api-key"] = env.COINGECKO_KEY;
  return t;
}
const krakenPair = s => (s === "BTC" ? "XBT" : s) + "USD";

// Chart ranges the app uses. One 5-year daily download covers the 1M/6M/1Y/5Y views and every average.
const RANGES = {
  "1d": { yahoo: "range=1d&interval=5m", coinbase: 300, kraken: 5, ttl: MIN },
  "5d": { yahoo: "range=5d&interval=15m", coinbase: 900, kraken: 15, ttl: 2 * MIN },
  "5y": { yahoo: "range=5y&interval=1d", coinbase: 86400, kraken: 1440, ttl: 5 * MIN },
};

// Each route returns { ttl (seconds to cache), tries: [sources in order; the first to answer 200 wins] }.
const ROUTES = {
  // Price history. k = stock | etf | crypto. For crypto, s is the coin symbol (BTC), priced in US dollars.
  "/chart"(p, env) {
    const s = need(p.get("s"), SYM, "s (symbol)"), r = RANGES[p.get("r") || "5y"], k = p.get("k") || "stock";
    if (!r) throw new Bad("r must be 1d, 5d or 5y");
    if (k === "crypto") return { ttl: r.ttl, tries: [
      yahoo(`https://query2.finance.yahoo.com/v8/finance/chart/${s}-USD?${r.yahoo}`),
      plain("coinbase", `https://api.exchange.coinbase.com/products/${s}-USD/candles?granularity=${r.coinbase}`),
      plain("kraken", `https://api.kraken.com/0/public/OHLC?pair=${krakenPair(s)}&interval=${r.kraken}`),
    ] };
    const tries = [yahoo(`https://query2.finance.yahoo.com/v8/finance/chart/${enc(s)}?${r.yahoo}`),
                   yahoo(`https://query1.finance.yahoo.com/v8/finance/chart/${enc(s)}?${r.yahoo}`)];
    tries[1].name = "yahoo-2";
    const cls = k === "etf" ? "etf" : "stocks", today = ymd(new Date());
    if (r === RANGES["5y"]) tries.push(nasdaq(`https://api.nasdaq.com/api/quote/${enc(s)}/historical?assetclass=${cls}&fromdate=${shift(today, -1826)}&todate=${today}&limit=2000`));
    if (r === RANGES["1d"]) tries.push(nasdaq(`https://api.nasdaq.com/api/quote/${enc(s)}/chart?assetclass=${cls}`));
    return { ttl: r.ttl, tries };
  },
  // Ticker/name lookup for anything not in the saved list.
  "/search"(p) {
    const q = need(p.get("q"), /^[\w .&\-]{1,40}$/, "q");
    return { ttl: HOUR, tries: [yahoo(`https://query2.finance.yahoo.com/v1/finance/search?q=${enc(q)}&quotesCount=10&newsCount=0&listsCount=0`)] };
  },
  // The search list: every SEC-registered ticker with its name and exchange…
  "/symbols/stocks"(p, env) {
    return { ttl: DAY, tries: [sec(env, "https://www.sec.gov/files/company_tickers_exchange.json")] };
  },
  // …and the top 250 coins by market value.
  "/symbols/crypto"(p, env) {
    return { ttl: 6 * HOUR, tries: [gecko(env, "/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=250&page=1"),
                                    plain("coinpaprika", "https://api.coinpaprika.com/v1/tickers?limit=250")] };
  },
  // Recent headlines. s is the Yahoo symbol (AAPL, BTC-USD); n is the name, used only if Yahoo fails.
  "/news"(p) {
    const s = need(p.get("s"), SYM, "s (symbol)"), n = p.get("n");
    const tries = [yahoo(`https://feeds.finance.yahoo.com/rss/2.0/headline?s=${enc(s)}&region=US&lang=en-US`)];
    if (n) tries.push(google(need(n, NAME, "n (name)")), bing(n));
    return { ttl: 10 * MIN, tries };
  },
  // Headlines around one past day, for matching a big price move to its news.
  "/news/day"(p) {
    const n = need(p.get("n"), NAME, "n (name)"), d = need(p.get("d"), DATE, "d (date)");
    return { ttl: DAY, tries: [google(`${n} after:${shift(d, -1)} before:${shift(d, 2)}`), gdelt(n, shift(d, -1), shift(d, 1))] };
  },
  // A company's SEC filing list (8-Ks with item codes, Form 4s, offerings) and basic facts.
  "/sec/company"(p, env) {
    const cik = need(p.get("cik"), /^\d{1,10}$/, "cik");
    return { ttl: 10 * MIN, tries: [sec(env, `https://data.sec.gov/submissions/CIK${cik.padStart(10, "0")}.json`)] };
  },
  // Older pages of that list (the SEC splits long histories into extra files).
  "/sec/older"(p, env) {
    const f = need(p.get("f"), /^CIK\d{10}-submissions-\d{3}\.json$/, "f (file name)");
    return { ttl: DAY, tries: [sec(env, `https://data.sec.gov/submissions/${f}`)] };
  },
  // One filing document as XML (a Form 4). Filings never change once filed, so these cache for a month.
  "/sec/doc"(p, env) {
    const cik = need(p.get("cik"), /^\d{1,10}$/, "cik"), adsh = need(p.get("adsh"), /^\d{10}-\d{2}-\d{6}$/, "adsh"),
          doc = need(p.get("doc"), /^[\w.\-]{1,80}\.xml$/, "doc");
    return { ttl: 30 * DAY, tries: [sec(env, `https://www.sec.gov/Archives/edgar/data/${Number(cik)}/${adsh.replace(/-/g, "")}/${doc}`)] };
  },
  // SEC full-text search, e.g. 8-Ks that mention buying bitcoin.
  "/sec/search"(p, env) {
    const q = need(p.get("q"), /^[\w "\-]{2,80}$/, "q"), forms = need(p.get("forms") || "8-K", /^[\w\-\/,]{1,40}$/, "forms"),
          to = need(p.get("to") || ymd(new Date()), DATE, "to"), from = need(p.get("from") || shift(to, -90), DATE, "from");
    return { ttl: HOUR, tries: [sec(env, `https://efts.sec.gov/LATEST/search-index?q=${enc(q)}&forms=${enc(forms)}&dateRange=custom&startdt=${from}&enddt=${to}`)] };
  },
  // Companies reporting earnings on one day.
  "/earnings"(p) {
    const d = need(p.get("d"), DATE, "d (date)");
    return { ttl: 6 * HOUR, tries: [nasdaq(`https://api.nasdaq.com/api/calendar/earnings?date=${d}`)] };
  },
  // Public companies that hold bitcoin or ether, with how much.
  "/crypto/treasury"(p, env) {
    const coin = need(p.get("coin"), /^(bitcoin|ethereum)$/, "coin (bitcoin or ethereum)");
    return { ttl: 6 * HOUR, tries: [gecko(env, `/companies/public_treasury/${coin}`)] };
  },
  // The most recent trades at one exchange (a snapshot of the last few minutes, not a history).
  "/crypto/trades"(p) {
    const s = need(p.get("s"), /^[A-Z0-9]{2,8}$/, "s (coin symbol)"), x = p.get("x") || "coinbase";
    if (x === "coinbase") return { ttl: 15, tries: [plain("coinbase", `https://api.exchange.coinbase.com/products/${s}-USD/trades?limit=1000`)] };
    if (x === "kraken") return { ttl: 15, tries: [plain("kraken", `https://api.kraken.com/0/public/Trades?pair=${krakenPair(s)}&count=1000`)] };
    throw new Bad("x must be coinbase or kraken");
  },
};

// What /health asks each source, one line per source so a failing one is obvious.
// (A function, not a list: a Worker's clock isn't running while it starts up, so today's date must be read per request.)
const HEALTH = () => [
  ["Stock prices", "/chart?s=AAPL&r=5y"], ["Stock prices today", "/chart?s=AAPL&r=1d"], ["ETF prices", "/chart?s=SPY&r=5y&k=etf"],
  ["Crypto prices", "/chart?s=BTC&r=5y&k=crypto"], ["Search", "/search?q=nvidia"], ["Headlines", "/news?s=AAPL&n=Apple"],
  ["Headlines for a past day", "/news/day?n=Apple&d=" + shift(ymd(new Date()), -30)], ["Search list: stocks", "/symbols/stocks"],
  ["Search list: coins", "/symbols/crypto"], ["SEC filing list", "/sec/company?cik=320193"], ["SEC text search", "/sec/search?q=bitcoin"],
  ["Earnings calendar", "/earnings?d=" + ymd(new Date())], ["Company crypto holdings", "/crypto/treasury?coin=bitcoin"],
  ["Large trades: Coinbase", "/crypto/trades?s=BTC&x=coinbase"], ["Large trades: Kraken", "/crypto/trades?s=BTC&x=kraken"],
];

function allowed(origin, env) {
  return origin === PAGES_ORIGIN || (env.ALLOWED_ORIGIN && origin === env.ALLOWED_ORIGIN) || /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin);
}
function caller(request, env) {                               // the allowed address this request came from, or null
  const o = request.headers.get("Origin");
  if (o) return allowed(o, env) ? o : null;
  const ref = request.headers.get("Referer");
  if (!ref) return null;
  try { const ro = new URL(ref).origin; return allowed(ro, env) ? ro : null; } catch (e) { return null; }
}
function json(obj, status = 200, extra = {}) {
  return new Response(JSON.stringify(obj, null, 2), { status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store", ...extra } });
}
function cors(res, origin) {
  const h = new Headers(res.headers);
  if (origin) { h.set("Access-Control-Allow-Origin", origin); h.set("Access-Control-Expose-Headers", "x-source, x-cache"); }
  h.set("Vary", "Origin"); h.set("X-Content-Type-Options", "nosniff");
  return new Response(res.body, { status: res.status, headers: h });
}
async function ask(t, env) {                                  // one upstream request, with a time limit
  const f = env.FETCH || fetch;
  return f(t.url, { headers: t.headers, redirect: "follow", signal: AbortSignal.timeout(TIMEOUT_MS) });
}
async function firstAnswer(spec, env) {                       // try each source in order; report what each one said
  const tried = [];
  for (const t of spec.tries) {
    try {
      const r = await ask(t, env);
      if (r.status === 200 && t.empty) {
        const text = await r.text();
        if (!t.empty.test(text)) return { r: new Response(text, { headers: { "content-type": r.headers.get("content-type") || "application/json" } }), source: t.name, tried };
        tried.push({ source: t.name, status: 200, note: "knows nothing about this symbol" });
        continue;
      }
      if (r.status === 200) return { r, source: t.name, tried };
      tried.push({ source: t.name, status: r.status });
      if (r.body) await r.body.cancel();
    } catch (e) { tried.push({ source: t.name, status: 0, note: e.name === "TimeoutError" ? "timed out" : "no answer" }); }
  }
  return { r: null, tried };
}
function cacheOf(env) { return env.CACHE || (typeof caches !== "undefined" && caches.default) || null; }
function keyFor(path, params) {
  const q = [...params.entries()].filter(([k]) => k !== "t").sort(([a], [b]) => a.localeCompare(b)).map(([k, v]) => `${enc(k)}=${enc(v)}`).join("&");
  return `https://insider-data.cache${path}${q ? "?" + q : ""}`;
}

async function data(path, params, env, ctx) {
  const spec = ROUTES[path](params, env);                     // throws Bad on a bad parameter
  const cache = cacheOf(env), key = keyFor(path, params);
  if (cache) { const hit = await cache.match(key); if (hit) { const h = new Headers(hit.headers); h.set("x-cache", "hit"); return new Response(hit.body, { status: 200, headers: h }); } }
  const { r, source, tried } = await firstAnswer(spec, env);
  if (!r) return json({ error: "No source answered", tried }, 502);
  const res = new Response(r.body, { status: 200, headers: {
    "content-type": r.headers.get("content-type") || "application/octet-stream", "cache-control": `public, max-age=${spec.ttl}`, "x-source": source, "x-cache": "miss" } });
  if (cache) { const copy = res.clone(); const put = cache.put(key, copy).catch(() => {}); ctx && ctx.waitUntil ? ctx.waitUntil(put) : await put; }
  return res;
}

async function health(env, wantsHtml) {
  const cache = cacheOf(env); let cacheWorks = false;
  if (cache) { try { const k = "https://insider-data.cache/__probe"; await cache.put(k, new Response("ok", { headers: { "cache-control": "public, max-age=60" } })); cacheWorks = Boolean(await cache.match(k)); } catch (e) {} }
  const jobs = [];
  for (const [label, target] of HEALTH()) {
    const u = new URL("https://x" + target); let spec;
    try { spec = ROUTES[u.pathname](u.searchParams, env); } catch (e) { jobs.push(Promise.resolve({ check: label, source: "worker", ok: false, status: 0, note: e.message })); continue; }
    spec.tries.forEach((t, i) => jobs.push((async () => {
      const t0 = Date.now(), role = i === 0 ? "main" : "fallback";
      try { const r = await ask(t, env); if (r.body) await r.body.cancel(); return { check: label, source: t.name, role, ok: r.status === 200, status: r.status, ms: Date.now() - t0 }; }
      catch (e) { return { check: label, source: t.name, role, ok: false, status: 0, ms: Date.now() - t0, note: e.name === "TimeoutError" ? "timed out" : "no answer" }; }
    })()));
  }
  const checks = await Promise.all(jobs);
  const body = { worker: "insider-data", at: new Date().toISOString(), sec_contact_set: Boolean(env.SEC_CONTACT), coingecko_key_set: Boolean(env.COINGECKO_KEY),
                 cache_working: cacheWorks, all_ok: checks.every(c => c.ok), checks };
  if (!wantsHtml) return json(body);
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const rows = checks.map(c => `<tr><td>${c.ok ? "✅" : "❌"}</td><td>${esc(c.check)}</td><td>${esc(c.source)} <small>${esc(c.role || "")}</small></td><td>${c.status || esc(c.note)}</td><td>${c.ms ?? ""}${c.ms != null ? " ms" : ""}</td></tr>`).join("");
  const html = `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>insider-data health</title>
<style>body{font:15px/1.5 -apple-system,system-ui,sans-serif;background:#0b0d10;color:#e8ecf1;padding:18px;max-width:760px;margin:auto}td{padding:7px 10px 7px 0;border-bottom:1px solid #222a33;vertical-align:top}table{border-collapse:collapse;width:100%}small{color:#5f6b79}h1{font-size:19px}p{color:#9aa6b4}</style>
<h1>insider-data · ${body.all_ok ? "every source answered" : "some sources did not answer"}</h1>
<p>SEC contact set: <b>${body.sec_contact_set ? "yes" : "NO — add the SEC_CONTACT secret"}</b> · Cache: <b>${cacheWorks ? "working" : "not working here"}</b> · ${esc(body.at)}</p>
<table>${rows}</table><p>A failing fallback is fine while its main source answers. A failing main source means the app uses the fallback, or shows "couldn't load" for that section only.</p>`;
  return new Response(html, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" } });
}

export default {
  async fetch(request, env, ctx) {
    env = env || {};
    const url = new URL(request.url), path = url.pathname.replace(/\/+$/, "") || "/";
    const origin = caller(request, env);
    if (request.method === "OPTIONS") return cors(new Response(null, { status: 204, headers: { "Access-Control-Allow-Methods": "GET", "Access-Control-Max-Age": "86400" } }), origin);
    if (request.method !== "GET") return cors(json({ error: "Read-only: GET requests only" }, 405), origin);
    try {
      if (path === "/") return json({ worker: "insider-data", what: "Read-only market data for the Insider app", health: "/health", endpoints: Object.keys(ROUTES) });
      if (path === "/health") {
        const cache = cacheOf(env), key = "https://insider-data.cache/__health", html = (request.headers.get("Accept") || "").includes("text/html");
        if (!html && cache) { const hit = await cache.match(key); if (hit) return cors(hit, origin); }
        const res = await health(env, html);
        if (!html && cache) { const copy = new Response(await res.clone().text(), { headers: { "content-type": "application/json; charset=utf-8", "cache-control": "public, max-age=60" } }); await cache.put(key, copy).catch(() => {}); }
        return cors(res, origin);
      }
      if (!ROUTES[path]) return cors(json({ error: "No such endpoint" }, 404), origin);
      if (!origin) return json({ error: "This Worker only answers the Insider app." }, 403);
      return cors(await data(path, url.searchParams, env, ctx), origin);
    } catch (e) {
      if (e instanceof Bad) return cors(json({ error: e.message }, 400), origin);
      return cors(json({ error: "Something went wrong inside the Worker" }, 500), origin);
    }
  },
};
