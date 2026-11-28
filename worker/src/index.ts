// Cron waker: every minute, peek at the Telegram bot's pending updates (getUpdates without an
// offset acknowledges nothing). If a message from the allowed user is waiting and nobody is
// polling, poke the Sprite's wake endpoint so the agent comes up and picks it up.
//
// Scheduled wakes: entries in schedule.yaml (agent-home repo, fetched every minute
// with a read-only GitHub token) wake the Sprite at a set time with {"task", "prompt"} in the
// body; the Sprite pastes the prompt into the Claude session. Each occurrence fires once: its
// slot is stored in KV ("fired:<name>") after the Sprite accepts it.
//
// Every request to the Sprite URL wakes the Sprite, even one it refuses. So when the Sprite
// answers 429 (daily awake budget used up) we store a pause in KV until the time it gives and
// stop calling; otherwise a pending message would wake it every minute all day.

import { type Entry, dueEntries, parseSchedule } from "./schedule.ts";

interface Env {
  TELEGRAM_BOT_TOKEN: string; // secret
  ALLOWED_USER_ID: string; // secret (Telegram numeric user id)
  WAKE_URL: string; // var: https://<sprite>.sprites.app/wake
  WAKE_SECRET: string; // secret: sent as X-Wake-Secret
  STATE: KVNamespace; // "paused" until the Sprite's budget resets; "fired:<name>" per entry
  SCHEDULE_URL: string; // var: GitHub contents API URL of schedule.yaml
  GITHUB_TOKEN: string; // secret: fine-grained, read-only Contents on agent-home
}

interface Update {
  update_id: number;
  message?: { from?: { id: number } };
}

const PAUSE_KEY = "paused";
const FIRED_TTL_S = 8 * 86400; // longer than any repeat interval (weekly)

async function wake(env: Env, body?: object): Promise<Response> {
  const headers: Record<string, string> = { "X-Wake-Secret": env.WAKE_SECRET };
  if (body) headers["Content-Type"] = "application/json";
  return fetch(env.WAKE_URL, { method: "POST", headers, body: body ? JSON.stringify(body) : undefined });
}

async function pauseFrom(env: Env, res: Response): Promise<void> {
  const now = Math.floor(Date.now() / 1000);
  let resumeAt = now + 3600;
  try {
    const body = (await res.json()) as { resume_at?: number };
    if (typeof body.resume_at === "number") resumeAt = body.resume_at;
  } catch {
    // keep the one-hour default
  }
  // KV needs an expiration at least 60 s in the future.
  const expiration = Math.max(resumeAt, now + 60);
  await env.STATE.put(PAUSE_KEY, String(expiration), { expiration });
  console.log(`budget used up; paused until ${new Date(expiration * 1000).toISOString()}`);
}

/** The schedule, or [] if GitHub can't be reached (the grace window covers a short outage). */
export async function loadSchedule(env: Env): Promise<Entry[]> {
  let text: string;
  try {
    const res = await fetch(env.SCHEDULE_URL, {
      headers: {
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        Accept: "application/vnd.github.raw+json",
        "User-Agent": "m-town-agent-waker",
        "X-GitHub-Api-Version": "2022-11-28",
      },
    });
    if (!res.ok) {
      // 404 also covers a token that can't see the private repo, so it is logged too.
      const why = res.status === 404 ? " (no schedule.yaml, or the token can't see agent-home)"
        : res.status === 401 ? " (GITHUB_TOKEN missing, wrong or expired)" : "";
      console.log(`schedule fetch: HTTP ${res.status}${why}`);
      return [];
    }
    text = await res.text();
  } catch (e) {
    console.log(`schedule fetch failed: ${e}`);
    return [];
  }
  const { entries, errors } = parseSchedule(text);
  for (const err of errors) console.log(`schedule.yaml: ${err}; skipped`);
  return entries;
}

/** Fire due schedule entries. Returns true if the Sprite accepted at least one (it is waking, so
 * it will also pick up any pending Telegram message), or if we paused on a 429. */
async function runSchedule(env: Env, schedule: Entry[], nowMs: number): Promise<boolean> {
  let woke = false;
  for (const { entry, slot } of dueEntries(schedule, nowMs)) {
    const key = `fired:${entry.name}`;
    if ((await env.STATE.get(key)) === slot) continue;
    let res: Response;
    try {
      res = await wake(env, { task: entry.name, prompt: entry.prompt });
    } catch (e) {
      console.log(`task ${entry.name} ${slot}: wake failed (${e}); will retry`);
      continue;
    }
    console.log(`task ${entry.name} ${slot} -> wake ${res.status}`);
    if (res.status === 429) {
      await pauseFrom(env, res);
      return true; // the occurrence is skipped unless the pause ends within the grace window
    }
    if (res.status >= 500) continue; // not marked: the next tick retries within the grace window
    // Accepted, or refused for good (403 wrong secret, 400/413 bad payload): retrying would only
    // wake the Sprite every minute for nothing, so mark it fired either way.
    await env.STATE.put(key, slot, { expirationTtl: FIRED_TTL_S });
    if (res.ok) woke = true;
  }
  return woke;
}

export default {
  async scheduled(_event: ScheduledController, env: Env): Promise<void> {
    if (await env.STATE.get(PAUSE_KEY)) return; // expires on its own at resume time

    const now = Date.now();
    if (await runSchedule(env, await loadSchedule(env), now)) return;

    const res = await fetch(
      `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/getUpdates?limit=100&timeout=0`,
    );
    const data = (await res.json()) as { ok: boolean; error_code?: number; result?: Update[] };

    if (!data.ok) {
      // 409 = another getUpdates caller (the agent's plugin) is polling, i.e. it is awake. Skip.
      if (data.error_code !== 409) console.log(`telegram error ${data.error_code}`);
      return;
    }

    const mine = (data.result ?? []).filter((u) => String(u.message?.from?.id) === env.ALLOWED_USER_ID);
    if (mine.length === 0) return;

    const w = await wake(env);
    console.log(`pending=${mine.length} -> wake ${w.status}`);
    if (w.status === 429) await pauseFrom(env, w);
  },
} satisfies ExportedHandler<Env>;
