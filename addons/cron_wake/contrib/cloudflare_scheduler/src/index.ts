// Reference scheduler for the Odoo cron_wake module, on Cloudflare Workers.
//
// POST /schedule {db, due}: Odoo pushes the next due time of a database.
// One Durable Object per database keeps a single alarm at the earliest
// due time it has been told about. When the alarm fires, it calls
// ODOO_URL/cron_wake/run, which runs the due jobs and answers with the
// next due time, and re-arms itself from that answer.
//
// Every message is signed with HMAC-SHA256 over "<purpose>.<timestamp>.<body>",
// with the secret shared with Odoo. The purpose ("push", "wake" or "answer")
// keeps a captured message of one kind from being accepted as another.

export interface Env {
  SCHEDULER: DurableObjectNamespace;
  CRON_WAKE_SECRET: string;
  ODOO_URL: string;
  MAX_SLEEP?: string; // seconds between two wakes at most (heartbeat), default 86400
  MIN_DELAY?: string; // seconds between two wakes at least, unless Odoo pushes, default 60
  TOLERANCE?: string; // accepted clock skew in seconds, default 300
  WAKE_TIMEOUT?: string; // seconds to wait for /cron_wake/run, default 300, at most 840
}

type Purpose = "push" | "wake" | "answer";

const TS_HEADER = "X-Cron-Wake-Timestamp";
const SIG_HEADER = "X-Cron-Wake-Signature";
const MAX_BACKOFF_MS = 15 * 60 * 1000;
// An alarm handler may run 15 minutes at most: leave time to re-arm.
const MAX_WAKE_TIMEOUT_S = 840;
const encoder = new TextEncoder();

// A positive number of seconds from a variable, or the default.
function seconds(value: string | undefined, fallback: number): number {
  const parsed = Number(value);
  return value && Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

async function sign(secret: string, purpose: Purpose, ts: string, body: Uint8Array): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const prefix = encoder.encode(`${purpose}.${ts}.`);
  const message = new Uint8Array(prefix.length + body.length);
  message.set(prefix);
  message.set(body, prefix.length);
  const digest = new Uint8Array(await crypto.subtle.sign("HMAC", key, message));
  return [...digest].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function safeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

async function verify(env: Env, purpose: Purpose, headers: Headers, body: Uint8Array): Promise<boolean> {
  const ts = headers.get(TS_HEADER);
  const sig = headers.get(SIG_HEADER);
  if (!ts || !sig || !/^\d+$/.test(ts)) return false;
  const tolerance = seconds(env.TOLERANCE, 300);
  if (Math.abs(Date.now() / 1000 - Number(ts)) > tolerance) return false;
  return safeEqual(await sign(env.CRON_WAKE_SECRET, purpose, ts, body), sig);
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    if (request.method !== "POST" || url.pathname !== "/schedule") {
      return new Response("not found", { status: 404 });
    }
    const body = new Uint8Array(await request.arrayBuffer());
    if (!(await verify(env, "push", request.headers, body))) {
      return new Response("forbidden", { status: 403 });
    }
    let payload: { db?: string; due?: string };
    try {
      payload = JSON.parse(new TextDecoder().decode(body));
    } catch {
      return new Response("bad request", { status: 400 });
    }
    const due = Date.parse(payload.due ?? "");
    if (!payload.db || Number.isNaN(due)) {
      return new Response("bad request", { status: 400 });
    }
    const stub = env.SCHEDULER.get(env.SCHEDULER.idFromName(payload.db));
    return stub.fetch("https://scheduler/schedule", {
      method: "POST",
      body: JSON.stringify({ db: payload.db, due }),
    });
  },
};

export class CronWakeScheduler implements DurableObject {
  constructor(private state: DurableObjectState, private env: Env) {}

  // Keep the earliest due time: an alarm is only ever moved earlier here.
  async fetch(request: Request): Promise<Response> {
    const { db, due } = (await request.json()) as { db: string; due: number };
    await this.state.storage.put("db", db);
    await this.armAt(Math.max(due, Date.now()));
    return new Response(null, { status: 204 });
  }

  async alarm(): Promise<void> {
    const db = await this.state.storage.get<string>("db");
    if (!db) return;
    const maxSleep = seconds(this.env.MAX_SLEEP, 86400) * 1000;
    // Odoo already answers no earlier than its own minimum delay; this one
    // also covers a clock that runs ahead of Odoo's. Pushes are not delayed.
    const minDelay = seconds(this.env.MIN_DELAY, 60) * 1000;
    try {
      const nextDue = await this.wake(db);
      await this.state.storage.put("attempt", 0);
      const now = Date.now();
      let next = now + maxSleep;
      if (nextDue !== null) next = Math.min(next, Math.max(nextDue, now + minDelay));
      // a push received while the wake ran may already have set an earlier alarm
      await this.armAt(next);
    } catch (error) {
      const attempt = ((await this.state.storage.get<number>("attempt")) ?? 0) + 1;
      await this.state.storage.put("attempt", attempt);
      const backoff = Math.min(1000 * 2 ** attempt, MAX_BACKOFF_MS);
      console.error(`cron_wake: wake of ${db} failed (attempt ${attempt}), retrying in ${backoff} ms: ${error}`);
      await this.armAt(Date.now() + backoff);
    }
  }

  // Run the due jobs of `db` and return the next due time (ms), or null.
  private async wake(db: string): Promise<number | null> {
    const body = encoder.encode(JSON.stringify({ db }));
    const ts = String(Math.floor(Date.now() / 1000));
    const response = await fetch(`${this.env.ODOO_URL.replace(/\/+$/, "")}/cron_wake/run`, {
      method: "POST",
      body,
      headers: {
        "Content-Type": "application/json",
        [TS_HEADER]: ts,
        [SIG_HEADER]: await sign(this.env.CRON_WAKE_SECRET, "wake", ts, body),
      },
      signal: AbortSignal.timeout(Math.min(seconds(this.env.WAKE_TIMEOUT, 300), MAX_WAKE_TIMEOUT_S) * 1000),
    });
    const responseBody = new Uint8Array(await response.arrayBuffer());
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    if (!(await verify(this.env, "answer", response.headers, responseBody))) {
      throw new Error("invalid response signature");
    }
    const { next_due } = JSON.parse(new TextDecoder().decode(responseBody)) as { next_due: string | null };
    if (!next_due) return null;
    const nextDue = Date.parse(next_due);
    return Number.isNaN(nextDue) ? null : nextDue;
  }

  private async armAt(time: number): Promise<void> {
    const current = await this.state.storage.getAlarm();
    if (current === null || time < current) {
      await this.state.storage.setAlarm(time);
    }
  }
}
