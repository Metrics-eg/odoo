# cron_wake

Run Odoo on a serverless PostgreSQL that scales to zero (Neon and the like)
by touching the database only when there is real work to do.

Out of the box, Odoo does not work well with a serverless database:

- the cron threads poll the database for due jobs at least once a minute,
  which is more often than any suspend delay, so the database never
  suspends;
- the connection pool keeps idle connections open forever (they are only
  closed when another connection is borrowed, see `ODOO_DB_MAX_IDLE_TIMEOUT`
  in `odoo/sql_db.py`). Depending on the provider, an open connection either
  keeps the database awake, or is killed when the database suspends, and the
  first request that borrows it afterwards fails.

This module lets a deployment turn both off. Everything is opt-in through the
configuration: without the options below, the server behaves as before.

## How it works

1. The cron threads are disabled (`max_cron_threads = 0`).
2. Whenever the time at which a job becomes due can move earlier (a job is
   created, activated or rescheduled, a trigger is added or moved, a batch
   job is only partially done, the registry is loaded), Odoo pushes that
   time to an external scheduler, after the transaction commits and from a
   background thread.
3. At that time, the scheduler calls `POST /cron_wake/run`. Odoo runs the due
   jobs, exactly as a cron worker would, and answers with the time the next
   job becomes due. The scheduler re-arms itself from that answer.
4. Optionally, a timer closes pooled connections that stay idle longer than a
   grace period, so the database can suspend between two bursts of activity.

The scheduler only keeps the earliest due time it is told about. A push that
is lost (scheduler unreachable after the retries, worker recycled while a push
was queued) heals at the next wake, which re-arms from the database, at the
next change, or at the latest at the next heartbeat (the scheduler wakes Odoo
at least every `MAX_SLEEP`, 24 hours by default). A wake with nothing due is
harmless: it answers with the next due time.

A reference scheduler for Cloudflare Workers is provided in
[contrib/cloudflare_scheduler](contrib/cloudflare_scheduler/README.md). Any
HTTP scheduler that implements the protocol below works.

Step-by-step instructions for Neon, Cloudflare and other providers, with a
cost estimate and a checklist, are in the
[deployment guide](doc/deploy.md).

## Installation

- Install the module in the database (`-i cron_wake`): the `ir.cron`
  extension only exists in databases where it is installed, and the
  endpoint answers 404 in the others.
- Add it to `server_wide_modules`, so the idle connection closer is set up
  when the server starts. In prefork mode the master runs no thread of its
  own (it forks the workers): each worker starts its own closer, and the
  next due time the master finds when it loads the registry is sent by the
  next worker it forks.

## Configuration

Options are read from the environment variable `ODOO_<OPTION>` (upper case)
first, then from the configuration file. Odoo warns about each of them at
startup ("unknown option ... stored as-is"): that is expected.

| Option | Default | Meaning |
|---|---|---|
| `cron_wake_url` | empty: pushes off | URL of the scheduler that receives the next due time |
| `cron_wake_secret` | empty: pushes off, endpoint answers 404 | HMAC key shared with the scheduler |
| `cron_wake_tolerance` | `300` | Accepted clock skew on signed requests, in seconds |
| `cron_wake_timeout` | `5` | Timeout of a push, in seconds |
| `cron_wake_min_delay` | `60` | Shortest delay before the scheduler calls back after a wake, or before the next batch of an unfinished job, in seconds |
| `db_idle_close` | `0`: off | Close pooled connections idle for this many seconds |

Recommended deployment:

```ini
[options]
db_name = <one database>
dbfilter =
list_db = False
workers = 2
max_cron_threads = 0
; required: the gevent process keeps its own connections open
gevent_workers = 0
server_wide_modules = base,rpc,web,cron_wake
db_idle_close = 60
cron_wake_url = https://<scheduler>/schedule
cron_wake_secret = <long random string>
; due jobs run inside an HTTP worker, see "Long jobs"
limit_time_real = 600
limit_time_cpu = 600
```

Do not set the `ODOO_NOTIFY_CRON_CHANGES` environment variable: this module
does not need it, and it opens a connection to `db_system` on every change.

## Operational notes

**Grace period.** A connection the server closed on its side (for instance
when the database suspends) still looks open to Odoo: the first request that
borrows it fails with one "500 Internal Server Error", and the next one works.
Closing idle connections on Odoo's side first avoids that. The closer checks
every `db_idle_close / 2` seconds, so a connection is closed after 1 to 1.5
times `db_idle_close`: keep it at most a third of the provider's suspend
delay, for instance 60 for Neon's default 5 minutes, 20 for a 1-minute delay.

**Long jobs.** A wake runs every due job inside one HTTP request, so
`limit_time_real` and `limit_time_cpu` apply to it (120 and 60 seconds by
default) and kill the worker when exceeded. Raise both above the longest job,
and set the scheduler's own timeout (`WAKE_TIMEOUT`) above it too: a wake that
times out on the scheduler side keeps running in Odoo, and the next wake skips
the jobs it holds. Jobs that process their work in batches
(`_commit_progress`) and are not done come back after `cron_wake_min_delay`,
as they do at the next poll of a cron thread. Each wake occupies one HTTP worker: plan one more worker than
the users alone need. The Cloudflare scheduler adds its own limits (15
minutes per wake, 125 seconds behind the Cloudflare proxy), see its README.

**Jobs run inside an HTTP request.** As with the "Run Manually" button of a
scheduled action, `odoo.http.request` is set while the jobs run.

**Live notifications.** The gevent process (websockets) keeps its own
connections open and is not covered by the idle connection closer, and the
bus keeps a `LISTEN` connection open on `db_system` as soon as a websocket
subscribes. Use prefork mode with `gevent_workers = 0`, and make the reverse
proxy reject `/websocket`; users then see new messages and notifications when
they reload a page. In threaded mode the listener starts on the first
websocket subscription and then stays.

**Immediate triggers.** A trigger at "now" still sends a `NOTIFY` on
`db_system` (core behaviour). Nobody listens with `max_cron_threads = 0`; the
pooled connection it uses is closed after the grace period.

**What still wakes the database.** Any HTTP request (it checks the registry
signaling), each wake, and the scheduler heartbeat. Health checks and uptime
monitors count: point them at a static file such as
`/web/static/img/favicon.ico`, which is served without the database
(`/web/health` is not). Only fully idle periods
let the database suspend. Each wake keeps the database up for the job time
plus the provider's suspend delay, so the most frequent job sets the floor of
the bill: give jobs with the same interval the same `nextcall` minute, so one
wake runs them all.

**One database.** The endpoint only runs the jobs of the database the request
is routed to (`request.db`): use a single `db_name` and no `dbfilter`.

## Protocol

Every message is signed: `X-Cron-Wake-Timestamp` holds the UNIX time in
seconds, `X-Cron-Wake-Signature` holds the lowercase hex HMAC-SHA256 of
`<purpose>.<timestamp>.<raw body>` with the shared secret, where the purpose
is `push`, `wake` or `answer`. A receiver rejects a message whose timestamp is
more than `cron_wake_tolerance` seconds away from its clock, and a message
signed for another purpose.

- Push (`push`), Odoo to scheduler: `POST <cron_wake_url>` with
  `{"db": "<name>", "due": "2026-12-21T10:00:00Z"}`. Any 2xx is a success;
  otherwise Odoo retries after 1, 4 and 16 seconds, then logs a warning. The
  scheduler keeps the earliest due time; it must not move an alarm later.
- Wake (`wake`), scheduler to Odoo: `POST /cron_wake/run` with
  `{"db": "<name>"}`. Answers 404 when no secret is configured, 413 when the
  body exceeds 64 KB, 403 on a bad signature, 400 when `db` is not the
  database of the request, 404 when the module is not installed in it, and
  otherwise 200 with a signed (`answer`)
  `{"db": "<name>", "next_due": "2026-12-21T11:00:00Z"}`, where `next_due` is
  `null` when no job is active. `next_due` is never earlier than
  `cron_wake_min_delay` seconds from now (the polling interval of the cron
  threads), so that jobs that cannot run (locked by a concurrent wake,
  database waiting for an upgrade) do not make the scheduler call back in a
  loop.
