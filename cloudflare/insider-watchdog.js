// insider-watchdog — a second, separate Cloudflare Worker that notices when Insider's scans have stopped.
//
// Every 10 minutes it reads the time of the last finished scan from the app's own public data. If no scan has
// finished for 45 minutes it starts the small GitHub workflow `insider-down`, which pushes "Insider is down" to
// the registered phones. It repeats every 6 hours while scans stay down, and says nothing while they are healthy.
//
// It shares nothing with insider-trigger: its own Worker, its own cron, its own GitHub token. So when the
// trigger's token expires or its cron stops, this still works. (It cannot help if GitHub Actions itself is down:
// then neither scans nor pushes can run, and the app's header shows "no scan for ...".)
//
// Setup (Cloudflare dashboard → Workers & Pages → insider-watchdog):
//   Settings → Variables and Secrets → add Secret  GITHUB_TOKEN  = a NEW fine-grained token, repo `insider` only,
//                                                  Actions: Read and write. Not the trigger's token.
//   Settings → Triggers → Cron Triggers → add  */10 * * * *
// The page at the Worker's URL shows the last scan time and whether the token still works — never the token.

const REPO = "blingblingboyy3/insider";
const SUMMARY = "https://blingblingboyy3.github.io/insider/data/summary.json";
const WORKFLOW = "insider-down.yml";
const APP_ORIGIN = "https://blingblingboyy3.github.io";
const DOWN_AFTER_MIN = 45;        // scans run every 10 minutes: four missed in a row is not a blip
const REPEAT_EVERY_MIN = 360;     // while it stays down, say so again every 6 hours
const TICK_MIN = 10;              // how often this Worker runs

const gh = (env, path, init = {}) => (env.FETCH || fetch)(`https://api.github.com${path}`, {
  ...init,
  headers: { Authorization: `Bearer ${env.GITHUB_TOKEN}`, Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
             "User-Agent": "insider-watchdog", "Content-Type": "application/json" },
});

// Minutes since the last finished scan, from the app's public summary file (null if it cannot be read).
export async function minutesSinceScan(env) {
  try {
    const r = await (env.FETCH || fetch)(`${SUMMARY}?t=${Date.now()}`, { cf: { cacheTtl: 0 }, headers: { "cache-control": "no-cache" } });
    if (!r.ok) return null;
    const at = Date.parse((await r.json()).updated);
    return Number.isFinite(at) ? ((env.NOW || Date.now()) - at) / 60000 : null;
  } catch (e) { return null; }
}

// Should this tick send the alert? Once when the 45-minute line is crossed, then once every 6 hours. The Worker
// keeps no memory, so each alert is tied to a 10-minute window of "how long it has been down" instead.
export function due(minutes) {
  if (minutes == null || minutes < DOWN_AFTER_MIN) return false;
  return (minutes - DOWN_AFTER_MIN) % REPEAT_EVERY_MIN < TICK_MIN;
}

export async function check(env) {
  const minutes = await minutesSinceScan(env);
  const out = { at: new Date(env.NOW || Date.now()).toISOString(), minutes_since_scan: minutes == null ? null : Math.round(minutes), down: minutes != null && minutes >= DOWN_AFTER_MIN, alerted: false };
  if (!due(minutes)) return out;
  if (!env.GITHUB_TOKEN) return { ...out, note: "GITHUB_TOKEN secret is not set" };
  const r = await gh(env, `/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, { method: "POST", body: JSON.stringify({ ref: "main", inputs: { minutes: String(Math.round(minutes)) } }) });
  out.alerted = r.status === 204;
  if (!out.alerted) out.note = `could not start ${WORKFLOW}: ${r.status} ${(await r.text()).slice(0, 160)}`;
  return out;
}

let last = null;   // in memory only; resets when Cloudflare recycles the Worker

export default {
  async scheduled(event, env, ctx) {
    last = await check(env);
    if (last.note) console.log(last.note);
  },
  // Status for a person or the app's Settings page: read-only, sends nothing.
  async fetch(request, env) {
    const minutes = await minutesSinceScan(env);
    let token_ok = null;
    if (env.GITHUB_TOKEN) {
      try { token_ok = (await gh(env, `/repos/${REPO}/actions/workflows/${WORKFLOW}`)).status === 200; } catch (e) { token_ok = false; }
    }
    const body = { worker: "insider-watchdog", checks: "every 10 minutes", alerts_after_minutes: DOWN_AFTER_MIN, repeats_every_hours: REPEAT_EVERY_MIN / 60,
                   minutes_since_scan: minutes == null ? null : Math.round(minutes), down: minutes != null && minutes >= DOWN_AFTER_MIN,
                   token_set: Boolean(env.GITHUB_TOKEN), token_ok, last_check: last };
    return new Response(JSON.stringify(body, null, 2), { headers: { "content-type": "application/json", "access-control-allow-origin": APP_ORIGIN, "cache-control": "no-store" } });
  },
};
