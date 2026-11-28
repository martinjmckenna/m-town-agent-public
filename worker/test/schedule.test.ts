// Run: npm test (node --test; Node 22.18+ runs TypeScript directly).
import assert from "node:assert/strict";
import { test } from "node:test";
import { type Entry, dueEntries, entryError, localParts, parseSchedule } from "../src/schedule.ts";

const utc = (s: string) => Date.parse(s + "Z");
const names = (entries: Entry[], at: string) => dueEntries(entries, utc(at)).map((d) => d.slot);

const daily: Entry = { name: "d", kind: "daily", time: "08:30", prompt: "p" };
const thu: Entry = { name: "w", kind: "weekly", days: ["thu"], time: "18:00", prompt: "p" };
const once: Entry = { name: "o", kind: "once", at: "2026-11-26T18:00", prompt: "p" };

test("parseSchedule reads all three kinds, as strings", () => {
  const { entries, errors } = parseSchedule(`
# comment
- name: bins-check
  at: 2026-11-26 18:00
  prompt: Check the bins.
- name: heartbeat
  daily: 08:30
  prompt: |
    Line one.
    Line two.
- name: brief
  weekly: Mon, thu 18:00
  prompt: Weekly brief nudge.
`);
  assert.deepEqual(errors, []);
  assert.deepEqual(entries, [
    { name: "bins-check", kind: "once", at: "2026-11-26T18:00", prompt: "Check the bins." },
    { name: "heartbeat", kind: "daily", time: "08:30", prompt: "Line one.\nLine two." },
    { name: "brief", kind: "weekly", days: ["mon", "thu"], time: "18:00", prompt: "Weekly brief nudge." },
  ]);
});

test("unquoted 18:00 stays a string (YAML 1.1 would read it as 1080)", () => {
  const { entries } = parseSchedule("- name: x\n  daily: 18:00\n  prompt: p\n");
  assert.equal((entries[0] as { time: string }).time, "18:00");
});

test("parseSchedule: empty file, and bad entries reported but others kept", () => {
  assert.deepEqual(parseSchedule(""), { entries: [], errors: [] });
  assert.deepEqual(parseSchedule("# nothing yet\n[]\n"), { entries: [], errors: [] });
  assert.equal(parseSchedule("name: x").errors.length, 1);
  assert.equal(parseSchedule("- [unclosed").errors.length, 1);
  const { entries, errors } = parseSchedule(`
- {name: ok, daily: "08:30", prompt: p}
- {name: ok, daily: "09:30", prompt: p}
- {name: two, daily: "08:30", at: "2026-11-26 18:00", prompt: p}
- {name: none, prompt: p}
- {name: typo, daily: "08:30", promt: p}
- {name: days, weekly: "fun 08:30", prompt: p}
- {name: "bad name", daily: "08:30", prompt: p}
`);
  assert.deepEqual(entries.map((e) => e.name), ["ok"]);
  assert.equal(errors.length, 6);
  assert.match(errors[0], /duplicate/);
});

test("Dublin local time: GMT in winter, IST in summer", () => {
  assert.deepEqual(localParts(utc("2026-11-26T18:00:00")), { date: "2026-11-26", time: "18:00", day: "thu" });
  assert.equal(localParts(utc("2026-07-01T07:30:00")).time, "08:30");
});

test("daily fires from its minute until the grace window ends", () => {
  assert.deepEqual(names([daily], "2026-11-24T08:29:59"), []);
  assert.deepEqual(names([daily], "2026-11-24T08:30:05"), ["2026-11-24T08:30"]);
  assert.deepEqual(names([daily], "2026-11-24T08:59:00"), ["2026-11-24T08:30"]);
  assert.deepEqual(names([daily], "2026-11-24T09:00:00"), []);
  assert.deepEqual(names([daily], "2026-07-01T07:30:00"), ["2026-07-01T08:30"]); // 08:30 IST
});

test("weekly only on its days", () => {
  assert.deepEqual(names([thu], "2026-11-26T18:10:00"), ["2026-11-26T18:00"]);
  assert.deepEqual(names([thu], "2026-11-25T18:10:00"), []);
});

test("one-off only at its date", () => {
  assert.deepEqual(names([once], "2026-11-26T18:00:00"), ["2026-11-26T18:00"]);
  assert.deepEqual(names([once], "2026-11-27T18:00:00"), []);
});

test("an entry that crosses midnight keeps its own date", () => {
  const late: Entry = { name: "l", kind: "daily", time: "23:50", prompt: "p" };
  assert.deepEqual(names([late], "2026-11-25T00:05:00"), ["2026-11-24T23:50"]);
});

test("malformed entries are skipped", () => {
  const bad: Entry[] = [
    { name: "bad name", kind: "daily", time: "08:30", prompt: "p" },
    { name: "t", kind: "daily", time: "8:30", prompt: "p" },
    { name: "e", kind: "daily", time: "08:30", prompt: "" },
    { name: "o", kind: "once", at: "2026-11-26 18:00", prompt: "p" },
  ];
  for (const e of bad) assert.notEqual(entryError(e), null, e.name);
  assert.deepEqual(names(bad, "2026-11-26T18:00:00"), []);
});
