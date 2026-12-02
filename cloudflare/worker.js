// insider-trigger — a Cloudflare Worker that starts the Insider scan on GitHub every 10 minutes.
// GitHub's own schedule is best-effort and was firing only every 6–12 hours; Cloudflare's cron triggers fire on time.
// The scanner, data and alerts all stay on GitHub. This only says "run now".
//
// Setup (Cloudflare dashboard → Workers & Pages → insider-trigger):
//   Settings → Variables and Secrets → add Secret  GITHUB_TOKEN  = a fine-grained token, repo `insider` only, Actions: Read and write
//   Settings → Triggers → Cron Triggers → add  */10 * * * *
// The page at the Worker's URL shows only whether the last trigger worked — never the token.

const REPO = "blingblingboyy3/insider";
const WORKFLOW = "insider-scan.yml";

async function dispatch(env) {
  if (!env.GITHUB_TOKEN) return { ok: false, status: 0, note: "GITHUB_TOKEN secret is not set" };
  const r = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "insider-trigger",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  const note = r.status === 204 ? "scan started" : (await r.text()).slice(0, 200);
  return { ok: r.status === 204, status: r.status, note };
}

let last = null;   // in-memory only: resets when Cloudflare recycles the Worker; GitHub's run list is the real record

export default {
  async scheduled(event, env, ctx) {
    const res = await dispatch(env);
    last = { at: new Date().toISOString(), ...res };
    if (!res.ok) console.log("dispatch failed", res.status, res.note);
  },
  async fetch(request, env) {
    const body = { worker: "insider-trigger", repo: REPO, every: "10 minutes", token_set: Boolean(env.GITHUB_TOKEN), last_trigger: last,
                   runs: `https://github.com/${REPO}/actions/workflows/${WORKFLOW}` };
    return new Response(JSON.stringify(body, null, 2), { headers: { "content-type": "application/json" } });
  },
};
