# Deploying Odoo with cron_wake on a serverless database

This guide sets up the three pieces a deployment needs:

| Piece | Role | Covered here | Other options |
|---|---|---|---|
| Database | Serverless PostgreSQL that stops billing compute when idle | Neon | Aurora Serverless v2 (notes only) |
| Odoo server | Runs Odoo and keeps the files (filestore) | Any VM or container with a disk | Scale-to-zero app hosts (caveats below) |
| Scheduler | Keeps one timer per database and wakes Odoo when a job is due | Cloudflare Workers (code provided) | AWS, Google Cloud, Upstash (adapter not provided) |

Only the database scales to zero here. Odoo itself keeps running on an
ordinary server, and that server is billed as usual.

**What has been tested, and what has not.** The module and the Cloudflare
scheduler were tested end to end with a local PostgreSQL 16, Odoo in prefork
mode and the scheduler running under `wrangler dev`. They have not yet been
run against a live Neon project or a deployed Worker, and none of the "other
options" have been tried. Treat the first deployment as a staging test and go
through the checklist in step 4 before relying on it.

Provider facts below were checked against the providers' documentation in
December 2026. Plans and limits change: check the linked pages.

## Step 1: the database on Neon

1. **Create a project** in the region closest to the Odoo server. Odoo makes
   many small queries per page, so the distance between the two shows on
   every click.
2. **Create a role and a database** for Odoo, for instance a database `odoo`
   owned by a role `odoo` (Console, Databases). Odoo can also create the
   database itself if the role may create databases.
3. **Use the direct connection, not the pooled one.** The pooled host name
   ends in `-pooler`; do not use it. Neon's pooler runs PgBouncer in
   transaction mode, which does not support `LISTEN`/`NOTIFY` or session
   settings (`SET`), and Odoo relies on both. Odoo keeps its own pool anyway.
   ([Neon: connection pooling](https://neon.com/docs/connect/connection-pooling))
4. **Choose the suspend delay.** Neon suspends a compute after a period with
   no active queries. ([Neon: scale to zero](https://neon.com/docs/introduction/scale-to-zero))

   | Plan | Suspend after | Can be changed |
   |---|---|---|
   | Free | 5 minutes | No |
   | Launch | 5 minutes | Can only be disabled |
   | Scale | 1 minute to 1 week | Yes, through the API |

   On the Scale plan, a shorter delay saves more; lower `db_idle_close`
   with it (step 3). The first change goes through the API:

   ```sh
   curl --request PATCH \
     --url https://console.neon.tech/api/v2/projects/<project-id>/endpoints/<endpoint-id> \
     --header "authorization: Bearer $NEON_API_KEY" \
     --header 'content-type: application/json' \
     --data '{"endpoint": {"suspend_timeout_seconds": 60}}'
   ```

   ([Neon: configuring scale to zero](https://neon.com/docs/guides/scale-to-zero-guide))
5. **Check the client library.** Neon routes connections by the TLS server
   name (SNI), which libpq supports from PostgreSQL 14. With an older libpq,
   connections fail with "Endpoint ID is not specified". The
   `psycopg2-binary` wheels bundle a recent libpq; a `psycopg2` built against
   an old system libpq does not.
   ([Neon: connection errors](https://neon.com/docs/connect/connection-errors))

A suspended compute starts again on the next connection. The first request
after a suspend is slower, by a fraction of a second to a few seconds.

## Step 2: the scheduler on Cloudflare

Deploy the scheduler first, so that the first push from Odoo reaches it. It
does nothing until Odoo pushes a due time. You need the address Odoo will
answer on (`ODOO_URL`) and a shared secret: generate one with
`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.

```sh
cd addons/cron_wake/contrib/cloudflare_scheduler
cp wrangler.toml.example wrangler.toml
npx wrangler secret put CRON_WAKE_SECRET   # the same value as cron_wake_secret
npx wrangler secret put ODOO_URL           # https://<your Odoo>
npx wrangler deploy
```

`wrangler deploy` prints the Worker's address: `<address>/schedule` is the
`cron_wake_url` of step 3.

The Workers Free plan is enough: it includes SQLite-backed Durable Objects,
which the scheduler uses, and a database wakes a few dozen times a day.
([Cloudflare: Durable Objects pricing](https://developers.cloudflare.com/durable-objects/platform/pricing/))

**Long jobs.** Two Cloudflare limits bound how long a wake can take.
([Cloudflare: Workers limits](https://developers.cloudflare.com/workers/platform/limits/),
[Cloudflare: error 524](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/))

- A Durable Object alarm may run for 15 minutes at most. The scheduler caps
  `WAKE_TIMEOUT` at 840 seconds.
- If your Odoo host name is proxied by Cloudflare (orange cloud), Cloudflare
  answers 524 when the origin has not answered within 125 seconds, unless the
  zone is on the Enterprise plan. If a wake can take longer, point
  `ODOO_URL` to a DNS-only host name.

When the scheduler gives up on a wake, Odoo keeps running the jobs, and the
retry skips the jobs still running. Nothing runs twice, but the retry holds
another HTTP worker.

## Step 3: the Odoo server

Any host that keeps a process running and has a persistent disk works: a
small VM or a container with a volume. The filestore (`data_dir`) holds the
attachments and must survive restarts.

Install Odoo 20.0 with this module in the `addons_path`, then use a
configuration like this one:

```ini
[options]
addons_path = /opt/odoo/odoo/addons,/opt/odoo/addons
data_dir = /var/lib/odoo
proxy_mode = True

; Neon, direct connection (no "-pooler" in the host name)
db_host = ep-example-123456.eu-central-1.aws.neon.tech
db_port = 5432
db_user = odoo
db_password = <password>
db_sslmode = require
db_name = odoo
; Odoo opens short connections to db_system for live notifications and
; database creation; pointing it to your own database avoids depending on
; the provider's "postgres" database
db_system = odoo
list_db = False

workers = 2
max_cron_threads = 0
; required: the gevent process keeps its own connections open
gevent_workers = 0
; due jobs run inside an HTTP worker: raise both above the longest job
limit_time_real = 600
limit_time_cpu = 600

server_wide_modules = base,rpc,web,cron_wake
; connections close after 1 to 1.5 times this: at most a third of the
; suspend delay of step 1 (60 for 5 minutes, 20 for 1 minute)
db_idle_close = 60
; from step 2
cron_wake_url = https://odoo-cron-wake.<account>.workers.dev/schedule
cron_wake_secret = <the secret of step 2>
```

To keep the secret out of the file, set the environment variable
`ODOO_CRON_WAKE_SECRET` instead.

Initialize the database once, with the applications you need:

```sh
odoo-bin -c odoo.conf -d odoo -i base,cron_wake --stop-after-init
```

Then start Odoo as a service: it pushes the next due time to the scheduler
when it starts. Put it behind a reverse proxy with HTTPS:
the scheduler calls `https://<your Odoo>/cron_wake/run` from the internet,
and that route only accepts requests signed with the shared secret.

**In containers.** Odoo listens on 127.0.0.1 by default. When the reverse
proxy runs in another container, set `http_interface = 0.0.0.0`, or the proxy
gets "connection refused" and answers 502; publish no Odoo port on the host.
Point the container's health check at a static file, for instance
`/web/static/img/favicon.ico`, which Odoo serves without the database. With a
single database every other route opens a cursor, `/web/health` included, so
a check every 30 seconds keeps the database from ever suspending. The same
goes for uptime monitors.

Without the gevent process, Odoo has no live notifications: users see new
messages when they reload or change page. See the module README for this
and the other trade-offs.

## Step 4: check that it works

1. **Odoo log at startup**: `cron_wake: closing database connections idle
   for more than 60.0s`, and no `cron_wake_url is set but cron_wake_secret is
   not`.
2. **Scheduler log** (`npx wrangler tail`): a `POST /schedule` answered 204
   shortly after Odoo started.
3. **A test job**: in Odoo, Settings, Technical, Scheduled Actions, set the
   next execution date of a harmless job a few minutes ahead and save. At
   that time the Odoo log shows `cron_wake: processed the due jobs of odoo`,
   and the job's last execution date moves.
4. **The database suspends**: leave Odoo alone for 1.5 times
   `db_idle_close` plus the suspend delay. The Neon Console, Branches page, shows the compute as Idle.
   Do not check with a query: a query is activity, and wakes the compute.
   If it never goes idle, something still sends requests to Odoo, such as a
   health check or an uptime monitor (see "In containers" in step 3).
5. **After a suspend**: open Odoo in the browser. The first page is a little
   slower and must not fail. If it fails with a closed connection, lower
   `db_idle_close`.
6. **After a week**: compare the compute hours on the Neon usage page with
   the hours your team actually works. The gap is what the remaining
   scheduled jobs cost; see "What still wakes the database" in the README.

## What it costs

On Neon, compute is billed per CU-hour, and nothing while the compute is
suspended; storage is billed separately and does not change. In December
2026: $0.106 per CU-hour on Launch, $0.222 on Scale, $0.35 per GB-month of
storage. ([Neon pricing](https://neon.com/pricing))

For one compute of 1 CU, with about 220 working hours a month:

| Setup | Compute hours a month | Launch | Scale |
|---|---|---|---|
| Always on (stock Odoo) | 730 | about $77 | about $162 |
| This module, jobs as installed | about 360 | about $38 | about $80 |
| This module, daily jobs grouped in one window | about 270 | about $29 | about $60 |
| Same, Scale plan with a 1-minute suspend and `db_idle_close = 20` | about 235 | | about $52 |

These are estimates from a model, not measurements: each wake was counted as
about 5.5 minutes of compute (the work plus the suspend delay), and the
inventory came from a CRM, Sales, Website, Email Marketing, Calendar and
Employees install, which has two hourly jobs. Your numbers depend on your
applications and on how your team uses Odoo. Step 4 tells you the real ones.

## Other providers

### Databases

**Aurora Serverless v2 (PostgreSQL), untested.** Setting the minimum capacity
to 0 ACU turns on auto-pause after `SecondsUntilAutoPause` of idleness, and
paused capacity is not billed. Two differences with Neon matter:

- Aurora does not pause while user connections are open, so `db_idle_close`
  is what lets it pause at all. Keep it well below `SecondsUntilAutoPause`.
- A paused instance can take up to about 15 seconds to resume, so the first
  request after a pause is clearly slower.

RDS Proxy, logical replication, and monitoring that opens connections to the
database port all keep it awake.
([AWS: scaling to zero with auto-pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html),
[AWS blog: scaling to 0 capacity](https://aws.amazon.com/blogs/database/introducing-scaling-to-0-capacity-with-amazon-aurora-serverless-v2))

**Any other provider.** Before trying one, find out:

1. Whether it suspends when there are no queries, or only when there are no
   connections.
2. Its shortest suspend delay.
3. How long it takes to resume.
4. Whether it offers a direct connection, not only a transaction-mode pooler.
5. What else keeps it awake: proxies, replication, health checks.

A database billed by its provisioned size, busy or idle, gains nothing from
this module.

### Schedulers

Any service works if it can do five things:

1. Receive the signed push from Odoo.
2. Keep one time per database, moved only earlier.
3. Call `/cron_wake/run` at that time with a signed request.
4. Verify the signed answer and re-arm from it, at least `MIN_DELAY` ahead.
5. Wake Odoo at least once a day even with nothing due.

The protocol is described in the module README. Only the Cloudflare scheduler
is provided. These services have the timer it needs; each needs a small
function, not provided, for the signing and the re-arm:

- **AWS EventBridge Scheduler** one-time schedules (`at(...)`), with
  60-second precision, calling a Lambda function. Delete them after they
  run: completed one-time schedules count against the quota.
  ([AWS: schedule types](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html))
- **Google Cloud Tasks** HTTP tasks with a `scheduleTime` up to 30 days
  ahead and a dispatch deadline up to 30 minutes, calling a Cloud Run
  function. ([Google: Cloud Tasks quotas and limits](https://docs.cloud.google.com/tasks/docs/quotas))
- **Upstash QStash** messages with an `Upstash-Not-Before` time. The longest
  delay is 7 days on the free plan.
  ([Upstash: delay](https://upstash.com/docs/qstash/features/delay))

The scheduler never touches the database, so a small process on the Odoo
server itself could also do the job. None is provided yet.

### Odoo hosts

**A VM or a container with a volume** is what the module was built and
tested for.

**Scale-to-zero app hosts, untested.** Cloud Run, Fly Machines with
auto-stop, and the like can stop Odoo itself when idle. They bring their own
problems:

- The filestore needs persistent storage.
- A cold start of Odoo takes seconds, and the scheduler's wake pays it.
- The push sender and the idle connection closer are background threads.
  Some platforms throttle CPU outside requests, Cloud Run with
  request-based billing for one. A throttled push arrives late or not at
  all, and then heals only at the next wake or heartbeat.

Test these carefully before relying on them.
