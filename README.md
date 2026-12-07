# Insider

Insider buying that matters: open-market purchases by executives and large new stakes, read straight from SEC
filings, scored, explained in plain words and pushed to your phone. Information, not advice.

## How it fits together

| Piece | Where | What it does |
|---|---|---|
| Trigger | Cloudflare Worker `insider-trigger` (`cloudflare/worker.js`) | Starts a scan on GitHub every 10 minutes. GitHub's own schedule was too unreliable. |
| Scanner | `scanner/`, run by `.github/workflows/insider-scan.yml` | Reads new SEC filings, scores them, saves `docs/data/*.json`, then sends pushes. |
| App | `docs/` on GitHub Pages | The phone app: one page (`index.html`), installed to the home screen, receives Web Push. |
| Watchdog | Cloudflare Worker `insider-watchdog` (`cloudflare/insider-watchdog.js`) | If no scan has finished for 45 minutes it starts `insider-down.yml`, which pushes "Insider is down". Repeats every 6 hours. Own token, shares nothing with the trigger. |
| Research data | Cloudflare Worker `insider-data` (`cloudflare/insider-data.js`) | Read-only fetcher for the Research tab's public market data. Never touches GitHub. |

## What the scanner reads

- **Form 4**: insider trades. Open-market buys are grouped per company and scored; very large sales and option
  trades are listed in the Watch tab.
- **Schedule 13D**: a holder crossing 5% with intent to influence the company ("Big money").
- Prices for the "since alert" figures and the track record against the S&P 500.

Labels: insider signals are Strong at 65+ and Notable at 40+; 13D signals are Strong at 70+ and Notable at 45+.
Every point is explained on the signal's own page; the rules are in `scanner/score.py`.

## Alert rules

Strong signals only, at most 5 pushes per run, one per company per 30 days unless the score rises by 15 or more.
Results are saved first and pushes sent after, so a failed save never sends an alert for data the app can't show.

## The app

Tabs: Home, Insiders, Big money, Watch, Research, Settings. It opens from the small `docs/data/home.json`
(summary plus one slim line per signal) and fetches each larger file the first time a screen needs it.
The watch list and push subscriptions are stored as GitHub issues (labels `watch` and `device`); close a
`device` issue to stop alerts to that phone.

## Setup (once)

1. GitHub → Settings → Pages: deploy from branch `main`, folder `/docs`.
2. GitHub → Settings → Secrets and variables → Actions: `VAPID_PRIVATE_KEY`, `VAPID_PUBLIC_KEY`, `VAPID_SUBJECT`
   and `SEC_CONTACT` (a real email the SEC can reach; it refuses automated requests without one).
   Make a key pair with `python scanner/keys.py`.
3. Cloudflare: create the three Workers from `cloudflare/`. Each file's header lists its secrets and cron setting.
   The trigger and the watchdog each need their own fine-grained GitHub token (this repo only, Actions: read and write).
4. Phone: open the Pages address in Safari → Share → Add to Home Screen → open it → Settings → Turn on notifications.

Secret values live only in GitHub, Cloudflare and a password manager. None are in this repository.

## Checking it

- `python tests/test_scanner.py` runs the scanner tests against saved real filings.
- A dry scan on a branch: `gh workflow run insider-scan.yml --ref <branch> -f flags="--dry"` (saves to that branch, sends nothing).
- `gh workflow run test-push.yml -f replay=0` sends "Insider is connected" to the registered phones.
- `python3 tests/dev_server.py 8765` serves the app locally at `http://localhost:8765/docs/index.html`;
  `tests/worker.html` and `tests/watchdog.html` test the Workers' code in a browser.
