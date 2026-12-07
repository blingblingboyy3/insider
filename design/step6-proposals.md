# Step 6 proposals (2026-12-07) — nothing here is built

Prices were read from each vendor's own pricing page on 2026-12-07.

## How it works today, and why it limits both ideas

The phone can only *read*. To send anything back (register for alerts, add a ticker to the watch list) it opens a
pre-filled GitHub issue. That means:

- the person needs a GitHub account and has to leave the app;
- a new phone only gets alerts after Christian adds the `device` label by hand;
- phone push addresses sit in public issues (harmless without the private key, but untidy);
- there is no way to change anything else from the phone.

Both proposals below are solved by the same small piece: a private "inbox" the phone can write to.

## 1. Two-way phone controls

**What you could do from the phone, without leaving the app**

1. Turn alerts on or off for this phone (one tap, no GitHub).
2. Add or remove a watch-list ticker.
3. Pause alerts for a set time (for example overnight or a holiday).
4. Mute one company.

Items 3 and 4 only ever *hold back* a push for that one phone. The alert rules themselves (Strong only, 5 per run,
one per company per 30 days unless +15) stay exactly as they are. Even so, they change what reaches your phone,
so they need your separate OK.

**Route A (recommended): a fourth Cloudflare Worker, `insider-inbox`, with Cloudflare's key-value storage — free**

- The phone sends its choices to the Worker. The scanner asks the Worker for the current list at the start of each scan.
- `insider-trigger` and its token are not touched. The scanner gains one read-only secret for the inbox.
- If the inbox is down, the scanner uses the last list it saved, and the app says "couldn't save, try again".
- Free plan limits: 100,000 requests a day, 100,000 storage reads and 1,000 storage writes a day, 1 GB stored.
  Our use: 144 scanner reads a day plus a handful of taps. Far inside the limits.
- Cost: **$0**. Only you can do: create the Worker in Cloudflare and paste two secrets (about 10 minutes, I'd write the steps).

**Route B: stay on GitHub issues — free**

- More pre-filled issue forms (pause, mute). No new parts, but every action still leaves the app, needs a GitHub
  account, and stays public. Fine for you alone; poor for friends.

**Paid route, for comparison**

- Cloudflare Workers Paid: **$5 a month** minimum. Adds 10 million requests a month and removes the daily storage
  limits. We would use well under 1% of the free limits, so it adds nothing for us now.
- OneSignal (a push service that would replace our own sending): free up to 10,000 web-push subscribers per send;
  paid plan starts at **$19 a month**. Adds a dashboard and delivery stats, but hands your subscriber list to a
  third party and would mean replacing push code that works. Not recommended.

## 2. Friend-invite flow

**Route A (recommended): invite link, built on the same inbox — free**

1. In Settings you tap "Invite a friend". The app makes a one-time link (valid 7 days) for you to send any way you like.
2. Your friend opens it on their iPhone in Safari, adds Insider to the home screen, opens it and taps "Turn on alerts".
3. Their phone registers itself privately through the inbox. No GitHub account, no label to add, nothing public.
4. Settings shows you the list of phones ("Christian's iPhone", "Friend 1") with a Remove button each.

- A cap on the number of phones (I suggest 10) so a leaked link can't be abused.
- Friends get the same alerts by the same rules. Their watch list and mutes are their own.
- Every screen keeps the "information, not advice" label. No sign-up, no payment, nothing for sale.
- Limits to know: iPhone needs iOS 16.4 or later and the app must be added to the home screen, or alerts can't arrive.
- Cost: **$0**.

**Route B: what exists today — free**

- Friend needs a GitHub account, submits the pre-filled issue, and you add the `device` label by hand each time.
  Works for one or two technical friends.

**Paid route, for comparison**

- A real iPhone app shared through Apple's TestFlight: Apple Developer Program, **$99 a year**. Adds an App Store
  style install and more reliable notifications, but it means building and maintaining a separate native app and
  Apple reviews it. Not worth it unless Insider grows well beyond a few friends.

## Suggested order, if you want any of it

1. `insider-inbox` + one-tap alerts on/off + in-app watch list (moves you off public issues).
2. Invite link + phone list in Settings.
3. Pause and mute, only if you still want them after living with 1 and 2.

Existing phones keep working throughout: the scanner would read both the old `device` issues and the inbox until
you choose to retire the issues.
