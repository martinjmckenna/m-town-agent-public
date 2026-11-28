// Scheduled wakes. At an entry's time the Worker wakes the Sprite with
// {"task", "prompt"}; wake.py pastes the prompt into the Claude session, which does the work and
// reports on Telegram. All times are Europe/Dublin wall-clock time.
//
// The schedule is schedule.yaml in the agent-home repo, fetched every minute (see index.ts).
// The agent edits it with ~/agent/schedule.py (this repo's sprite/schedule.py), the owner can
// read or edit it on GitHub. One entry looks like:
//
//   - name: water-plants             # unique; A-Z a-z 0-9 _ . - (KV is keyed by it)
//     at: "2026-11-26 18:00"            # one-off; or  daily: "08:30"  or  weekly: "mon,thu 18:00"
//     prompt: Remind the owner to water the plants.
//
// Every value is read as a plain string (YAML failsafe schema), so 18:00 is never a number.
// Keep the format in step with sprite/schedule.py.
//
// Each awake minute counts against the Sprite's daily budget (480 min), so prompts should ask for
// short work, and should ask Claude to delegate to a sub-agent so the chat's context stays small.

import { parse } from "yaml";

export type Day = "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun";

export type Entry =
  | { name: string; kind: "daily"; time: string; prompt: string } // time "HH:MM"
  | { name: string; kind: "weekly"; days: Day[]; time: string; prompt: string }
  | { name: string; kind: "once"; at: string; prompt: string }; // at "YYYY-MM-DDTHH:MM"

/** Parse schedule.yaml. Bad entries are reported in `errors` and left out; the rest still run. */
export function parseSchedule(text: string): { entries: Entry[]; errors: string[] } {
  const entries: Entry[] = [];
  const errors: string[] = [];
  let doc: unknown;
  try {
    doc = parse(text, { schema: "failsafe" });
  } catch (e) {
    return { entries, errors: [`not valid YAML: ${(e as Error).message.split("\n")[0]}`] };
  }
  if (doc === null || doc === undefined || doc === "" || doc === "[]") return { entries, errors };
  if (!Array.isArray(doc)) return { entries, errors: ["the file must be a list of entries"] };
  const seen = new Set<string>();
  doc.forEach((raw, i) => {
    const label = `entry ${i + 1}`;
    if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
      errors.push(`${label}: not a mapping`);
      return;
    }
    const r = raw as Record<string, unknown>;
    const str = (k: string) => (typeof r[k] === "string" ? (r[k] as string).trim() : undefined);
    const name = str("name") ?? "";
    const prompt = str("prompt") ?? "";
    const when = (["at", "daily", "weekly"] as const).filter((k) => r[k] !== undefined);
    const unknown = Object.keys(r).filter((k) => !["name", "prompt", "at", "daily", "weekly"].includes(k));
    let e: Entry | null = null;
    if (unknown.length) {
      errors.push(`${label} (${name}): unknown key ${unknown.join(", ")}`);
      return;
    }
    if (when.length !== 1) {
      errors.push(`${label} (${name}): needs exactly one of at, daily, weekly`);
      return;
    }
    const v = str(when[0]) ?? "";
    if (when[0] === "at") e = { name, kind: "once", at: v.replace(" ", "T"), prompt };
    else if (when[0] === "daily") e = { name, kind: "daily", time: v, prompt };
    else {
      const m = /^([a-z,\s]+?)\s+(\S+)$/i.exec(v);
      const days = (m?.[1] ?? "").split(",").map((d) => d.trim().toLowerCase()).filter(Boolean) as Day[];
      e = { name, kind: "weekly", days, time: m?.[2] ?? "", prompt };
    }
    const err = entryError(e) ?? (seen.has(name) ? "duplicate name" : null);
    if (err) {
      errors.push(`${label} (${name}): ${err}`);
      return;
    }
    seen.add(name);
    entries.push(e);
  });
  return { entries, errors };
}

export const TIME_ZONE = "Europe/Dublin";
// How long after its time an entry may still fire (a missed cron tick, a Sprite that answered
// 5xx). Past this it is skipped until its next occurrence.
export const GRACE_MINUTES = 30;
export const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
export const MAX_PROMPT = 2000; // the Sprite rejects longer prompts

const TIME_RE = /^([01]\d|2[0-3]):[0-5]\d$/;
const AT_RE = /^\d{4}-\d{2}-\d{2}T([01]\d|2[0-3]):[0-5]\d$/;
const DAYS: Day[] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];

/** Why an entry is malformed, or null if it is fine. */
export function entryError(e: Entry): string | null {
  if (!NAME_RE.test(e.name)) return "bad name";
  if (typeof e.prompt !== "string" || e.prompt.length === 0 || e.prompt.length > MAX_PROMPT) {
    return "prompt empty or too long";
  }
  if (e.kind === "once") return AT_RE.test(e.at) ? null : "bad at (want \"YYYY-MM-DD HH:MM\")";
  if (!TIME_RE.test(e.time)) return "bad time (want HH:MM)";
  if (e.kind === "weekly" && (e.days.length === 0 || e.days.some((d) => !DAYS.includes(d)))) {
    return "bad days";
  }
  return null;
}

interface Local {
  date: string; // YYYY-MM-DD
  time: string; // HH:MM
  day: Day;
}

const fmt = new Intl.DateTimeFormat("en-GB", {
  timeZone: TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  weekday: "short",
  hourCycle: "h23",
});

export function localParts(ms: number): Local {
  const p: Record<string, string> = {};
  for (const { type, value } of fmt.formatToParts(new Date(ms))) p[type] = value;
  return {
    date: `${p.year}-${p.month}-${p.day}`,
    time: `${p.hour}:${p.minute}`,
    day: p.weekday.slice(0, 3).toLowerCase() as Day,
  };
}

function matches(e: Entry, l: Local): boolean {
  if (e.kind === "once") return e.at === `${l.date}T${l.time}`;
  if (e.time !== l.time) return false;
  return e.kind === "daily" || e.days.includes(l.day);
}

export interface Due {
  entry: Entry;
  slot: string; // local "YYYY-MM-DDTHH:MM" of the occurrence; stored in KV once fired
  at: string; // "HH:MM" for the prompt header
}

/** Entries whose most recent occurrence is within the last GRACE_MINUTES (including this
 * minute). Walks back minute by minute in local time, so DST changes need no special case: a
 * time skipped by the spring change does not fire that day, and one repeated in autumn fires
 * once (the slot is the same local string both times). */
export function dueEntries(entries: Entry[], nowMs: number, grace = GRACE_MINUTES): Due[] {
  const start = Math.floor(nowMs / 60000) * 60000;
  const out: Due[] = [];
  const left = new Set(entries.filter((e) => entryError(e) === null));
  for (let k = 0; k < grace && left.size > 0; k++) {
    const l = localParts(start - k * 60000);
    for (const e of left) {
      if (matches(e, l)) {
        out.push({ entry: e, slot: `${l.date}T${l.time}`, at: l.time });
        left.delete(e);
      }
    }
  }
  return out;
}
