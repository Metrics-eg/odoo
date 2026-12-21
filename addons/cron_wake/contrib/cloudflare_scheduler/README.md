# Cloudflare Workers scheduler for cron_wake

A reference scheduler for the `cron_wake` module: a Worker that receives the
next due time from Odoo and a Durable Object per database that keeps one alarm
at the earliest due time. When the alarm fires, it calls
`ODOO_URL/cron_wake/run` and re-arms itself from the answer.

- `POST /schedule`: verifies the signature, then moves the database's alarm
  earlier if the pushed time is earlier. A later time never moves it.
- Alarm: signed call to Odoo, verification of the signed answer, re-arm at
  `min(max(next_due, now + MIN_DELAY), now + MAX_SLEEP)`. `MAX_SLEEP` is a
  heartbeat that heals a lost push; `MIN_DELAY` keeps a clock that runs ahead
  of Odoo's from turning into a wake loop. On error, re-arm with an
  exponential backoff capped at 15 minutes.

Every message is signed with HMAC-SHA256 over
`<purpose>.<timestamp>.<raw body>`, where the purpose is `push` (Odoo to the
scheduler), `wake` (the scheduler to Odoo) or `answer` (Odoo's reply). A
signed message of one kind is never accepted as another.

## Deploy

```sh
cp wrangler.toml.example wrangler.toml
npx wrangler secret put CRON_WAKE_SECRET   # same value as cron_wake_secret
npx wrangler secret put ODOO_URL           # e.g. https://erp.example.com
npx wrangler deploy
```

Then set `cron_wake_url = https://<worker>.<account>.workers.dev/schedule` in
the Odoo configuration and restart Odoo: the first registry load pushes the
next due time.

The Workers Free plan is enough: it can create SQLite-backed Durable Objects,
which this scheduler uses, and a database wakes a few dozen times a day at
most. See [the full deployment guide](../../doc/deploy.md) for the database
side and for the Odoo configuration.

## Variables

| Variable | Default | Meaning |
|---|---|---|
| `CRON_WAKE_SECRET` | (secret) | HMAC key shared with Odoo |
| `ODOO_URL` | (secret) | Base URL of the Odoo server |
| `MAX_SLEEP` | `86400` | Longest sleep between two wakes, in seconds |
| `MIN_DELAY` | `60` | Shortest sleep after a wake, in seconds; pushes from Odoo are never delayed |
| `TOLERANCE` | `300` | Accepted clock skew, in seconds; match `cron_wake_tolerance` |
| `WAKE_TIMEOUT` | `300` (`660` in the example file) | Timeout of a wake, in seconds; capped at 840 |

## Long jobs

A wake waits for every due job to finish. Two Cloudflare limits apply:

- An alarm handler may run for 15 minutes at most, so `WAKE_TIMEOUT` is
  capped at 840 seconds, which leaves time to re-arm.
- If the Odoo hostname is proxied by Cloudflare (orange cloud), Cloudflare
  answers 524 after 125 seconds without a response from the origin, unless
  the zone is on the Enterprise plan. Point `ODOO_URL` to a DNS-only
  hostname if a wake can take longer.

When the scheduler gives up on a wake, Odoo keeps running the jobs. The
scheduler retries with its backoff, and the retry skips the jobs that are
still running, so nothing runs twice. Set `WAKE_TIMEOUT` a little above
Odoo's `limit_time_real`, which is the real bound on a wake.

## Local test

```sh
npx wrangler dev --var ODOO_URL:http://127.0.0.1:8069 --var CRON_WAKE_SECRET:<secret>
```

and point `cron_wake_url` to `http://127.0.0.1:8787/schedule`.
