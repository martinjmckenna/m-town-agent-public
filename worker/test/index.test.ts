// The cron handler end to end, with fetch (Telegram, GitHub, the Sprite) and KV faked.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import worker from "../src/index.ts";

const utc = (s: string) => Date.parse(s + "Z");
const WAKE_URL = "https://sprite.example/wake";

let kv: Map<string, string>;
let calls: { url: string; headers: Record<string, string>; body?: string }[];
let wakeStatus: number;
let pending: unknown[];
let scheduleYaml: string | null; // null = GitHub answers 404
let githubStatus: number;
let githubCalls: { url: string; headers: Record<string, string> }[];
const HEARTBEAT = `
- name: heartbeat
  daily: "08:30"
  prompt: Daily heartbeat. Delegate to a sub-agent and report the result.
`;

const env = () => ({
  TELEGRAM_BOT_TOKEN: "t",
  ALLOWED_USER_ID: "7",
  WAKE_URL,
  WAKE_SECRET: "s",
  SCHEDULE_URL: "https://api.github.com/repos/o/r/contents/schedule.yaml?ref=main",
  GITHUB_TOKEN: "gh",
  STATE: {
    get: async (k: string) => kv.get(k) ?? null,
    put: async (k: string, v: string) => void kv.set(k, v),
  },
});

async function tick(at: string) {
  Date.now = () => utc(at);
  await (worker as any).scheduled({}, env());
}

beforeEach(() => {
  kv = new Map();
  calls = [];
  wakeStatus = 202;
  pending = [];
  scheduleYaml = HEARTBEAT;
  githubStatus = 200;
  githubCalls = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (url.startsWith("https://api.github.com/")) {
      githubCalls.push({ url, headers: init?.headers as Record<string, string> });
      if (githubStatus !== 200) return new Response("err", { status: githubStatus });
      return scheduleYaml === null ? new Response("nf", { status: 404 }) : new Response(scheduleYaml);
    }
    if (url.includes("api.telegram.org")) {
      return new Response(JSON.stringify({ ok: true, result: pending }));
    }
    calls.push({ url, headers: init?.headers as Record<string, string>, body: init?.body as string });
    return new Response(JSON.stringify({ resume_at: Math.floor(Date.now() / 1000) + 7200 }), { status: wakeStatus });
  }) as typeof fetch;
});

test("a due entry wakes once with task and prompt, then not again", async () => {
  await tick("2026-11-24T08:30:10");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].headers["X-Wake-Secret"], "s");
  const body = JSON.parse(calls[0].body!);
  assert.equal(body.task, "heartbeat");
  assert.match(body.prompt, /sub-agent/);
  assert.equal(kv.get("fired:heartbeat"), "2026-11-24T08:30");
  await tick("2026-11-24T08:31:10");
  assert.equal(calls.length, 1);
  await tick("2026-11-25T08:30:10"); // next day fires again
  assert.equal(calls.length, 2);
});

test("5xx is retried next minute; 403 is not", async () => {
  wakeStatus = 503;
  await tick("2026-11-24T08:30:10");
  await tick("2026-11-24T08:31:10");
  assert.equal(calls.filter((c) => c.body).length, 2);
  assert.equal(kv.has("fired:heartbeat"), false);
  wakeStatus = 403;
  await tick("2026-11-24T08:32:10");
  await tick("2026-11-24T08:33:10");
  assert.equal(calls.filter((c) => c.body).length, 3);
});

test("429 pauses the Worker, and nothing is called while paused", async () => {
  wakeStatus = 429;
  await tick("2026-11-24T08:30:10");
  assert.ok(kv.has("paused"));
  pending = [{ update_id: 1, message: { from: { id: 7 } } }];
  await tick("2026-11-24T08:31:10");
  assert.equal(calls.length, 1);
});

test("a pending message still gets a plain wake (no body) when nothing is due", async () => {
  pending = [{ update_id: 1, message: { from: { id: 7 } } }];
  await tick("2026-11-24T12:00:00");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body, undefined);
  pending = [{ update_id: 2, message: { from: { id: 99 } } }]; // someone else: ignored
  await tick("2026-11-24T12:01:00");
  assert.equal(calls.length, 1);
});

test("a fired task covers a pending message in the same minute (one wake)", async () => {
  pending = [{ update_id: 1, message: { from: { id: 7 } } }];
  await tick("2026-11-24T08:30:10");
  assert.equal(calls.length, 1);
  assert.ok(calls[0].body);
});

test("the schedule is fetched with the token and the raw media type", async () => {
  await tick("2026-11-24T12:00:00");
  assert.equal(githubCalls.length, 1);
  assert.equal(githubCalls[0].headers.Authorization, "Bearer gh");
  assert.match(githubCalls[0].headers.Accept, /raw/);
  assert.ok(githubCalls[0].headers["User-Agent"]);
});

test("GitHub down or no file: no task wakes, but a pending message still wakes", async () => {
  githubStatus = 500;
  await tick("2026-11-24T08:30:10");
  assert.equal(calls.length, 0);
  scheduleYaml = null;
  githubStatus = 200;
  pending = [{ update_id: 1, message: { from: { id: 7 } } }];
  await tick("2026-11-24T08:31:10");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body, undefined);
});

test("a late fetch still fires the entry (grace window)", async () => {
  githubStatus = 503;
  await tick("2026-11-24T08:30:10");
  githubStatus = 200;
  await tick("2026-11-24T08:45:10");
  assert.equal(calls.length, 1);
  assert.equal(JSON.parse(calls[0].body!).task, "heartbeat");
});

test("a one-off fires once at its time; a broken entry does not stop the others", async () => {
  scheduleYaml = `
- name: bins-check
  at: "2026-11-26 18:00"
  prompt: Check the bins.
- name: broken
  daily: "8:30"
  prompt: x
`;
  await tick("2026-11-26T18:00:20");
  await tick("2026-11-26T18:01:20");
  assert.equal(calls.length, 1);
  assert.equal(JSON.parse(calls[0].body!).task, "bins-check");
});
