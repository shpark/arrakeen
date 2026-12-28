// Run with: node --test tests/notices.test.mjs
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
vm.runInThisContext(page.match(/<script id="core"[^>]*>([\s\S]*?)<\/script>/)[1]);
const core = globalThis.ArrakeenCore;

const S = 1000, M = 60 * S, H = 60 * M;
const NOW = new Date(2026, 5, 10, 14, 30).getTime();  // a Wednesday
const notice = (key, more = {}) => ({
  key, kind: "todo", title: key, body: "", priority: "normal", links: [], source: "", createdAt: NOW - H,
  updatedAt: NOW - H, count: 1, status: "open", doneAt: null, snoozedUntil: null, ...more});
const keys = notices => notices.map(n => n.key);
/** Node takes a new TZ at once. */
function inZone(zone, run) {
  const before = process.env.TZ;
  process.env.TZ = zone;
  try { return run(); } finally { if (before === undefined) delete process.env.TZ; else process.env.TZ = before; }
}
/** The choices at a local time as {id: "month-day hour:minute"}. */
const choices = (...local) => Object.fromEntries(core.snoozeChoices(new Date(...local).getTime()).map(({id, until}) => {
  const d = new Date(until);
  return [id, `${d.getMonth() + 1}-${d.getDate()} ${d.getHours()}:${String(d.getMinutes()).padStart(2, "0")}`];
}));

// ---------- views and order ----------

test("a notice is open, snoozed or done, and an ended snooze is open", () => {
  assert.equal(core.noticeView(notice("a"), NOW), "open");
  assert.equal(core.noticeView(notice("a", {snoozedUntil: NOW + 1}), NOW), "snoozed");
  assert.equal(core.noticeView(notice("a", {snoozedUntil: NOW}), NOW), "open");
  assert.equal(core.noticeView(notice("a", {status: "done", doneAt: NOW}), NOW), "done");
});

test("open notices: high priority first, then the newest; the input stays as it is", () => {
  const all = [notice("low", {priority: "low", updatedAt: NOW}), notice("old", {updatedAt: NOW - 9 * H}), notice("new"),
               notice("high-old", {priority: "high", updatedAt: NOW - 99 * H}), notice("high-new", {priority: "high"}),
               notice("b-same"), notice("done", {status: "done", doneAt: NOW}), notice("later", {snoozedUntil: NOW + H})];
  const before = keys(all);
  assert.deepEqual(keys(core.listNotices(all, "open", NOW)), ["high-new", "high-old", "b-same", "new", "old", "low"]);
  assert.deepEqual(keys(all), before);
});

test("snoozed ones come by their time, done ones the latest first", () => {
  const all = [notice("s2", {snoozedUntil: NOW + 2 * H}), notice("s1", {snoozedUntil: NOW + H}),
               notice("d1", {status: "done", doneAt: NOW - H}), notice("d2", {status: "done", doneAt: NOW})];
  assert.deepEqual(keys(core.listNotices(all, "snoozed", NOW)), ["s1", "s2"]);
  assert.deepEqual(keys(core.listNotices(all, "done", NOW)), ["d2", "d1"]);
});

// ---------- the dot ----------

test("the dot counts what was not seen: new, changed and woken notices", () => {
  const unseen = (all, seen, now = NOW) => keys(core.unseenNotices(all, seen, now));
  const all = [notice("a"), notice("b", {snoozedUntil: NOW + H}), notice("c", {status: "done", doneAt: NOW})];
  assert.deepEqual(unseen(all, {}), ["a"]);
  const seen = core.markSeen(all, {}, NOW);
  assert.deepEqual(unseen(all, seen), []);
  assert.deepEqual(unseen([{...all[0], count: 5}], seen), [], "an identical repeat is not new");
  assert.deepEqual(unseen([{...all[0], updatedAt: NOW - 2 * H}], seen), ["a"], "also when the clock went back");
  assert.deepEqual(unseen(all, seen, NOW + H), ["b"], "a snooze that ends is a reminder");
  assert.deepEqual(unseen(all, core.markSeen(all, seen, NOW + H), NOW + H), []);
});

test("seen notices are remembered while they are snoozed or done, and forgotten when they are gone", () => {
  const seen = core.markSeen([notice("a"), notice("b")], {}, NOW);
  const later = core.markSeen([notice("a", {status: "done", doneAt: NOW})], seen, NOW);
  assert.deepEqual(Object.keys(later), ["a"]);
  assert.deepEqual(core.unseenNotices([notice("a")], later, NOW), [], "undo does not make it new");
});

test("unusable saved marks are ignored", () => {
  for (const text of [null, "", "{", "null", "3", "[1]", '"x"']) assert.deepEqual(core.parseSeen(text), {});
  assert.deepEqual(core.parseSeen('{"a":"1"}'), {a: "1"});
});

// ---------- the open list waits ----------

test("held back: new, changed, gone, moved and woken notices", () => {
  const held = (shown, all, view = "open", now = NOW, handled = new Set()) => {
    const {added, changed} = core.heldBack(shown, all, view, now, handled);
    return [added, changed];
  };
  const a = notice("a"), b = notice("b"), sleeping = notice("s", {snoozedUntil: NOW + H});
  assert.deepEqual(held([a, b], [{...b}, {...a}]), [0, 0]);
  assert.deepEqual(held([a], [{...a, count: 9}]), [0, 0], "a repeat changes nothing on screen");
  assert.deepEqual(held([a], [a, b]), [1, 0]);
  assert.deepEqual(held([a, b], [{...a, updatedAt: NOW}]), [0, 2]);
  assert.deepEqual(held([a], [{...a, status: "done", doneAt: NOW}]), [0, 1]);
  assert.deepEqual(held([a], [a, sleeping]), [0, 0]);
  assert.deepEqual(held([a], [a, sleeping], "open", NOW + H), [1, 0]);
  assert.deepEqual(held([sleeping], [sleeping], "snoozed", NOW + H), [0, 1]);
});

test("what the user did in the list is not reported as a change, until its snooze ends", () => {
  const done = notice("a", {status: "done", doneAt: NOW}), snoozed = notice("b", {snoozedUntil: NOW + H});
  const handled = new Set(["a", "b"]);
  assert.deepEqual(core.heldBack([done, snoozed], [done, snoozed], "open", NOW, handled), {added: 0, changed: 0});
  assert.deepEqual(core.heldBack([done, snoozed], [done, snoozed], "open", NOW + H, handled), {added: 0, changed: 1});
  assert.deepEqual(core.heldBack([done], [notice("a", {updatedAt: NOW})], "open", NOW, handled), {added: 0, changed: 1});
});

// ---------- snooze times ----------

test("snooze times on a normal afternoon", () => {
  assert.deepEqual(choices(2026, 5, 10, 14, 30), {hour: "6-10 15:30", evening: "6-10 18:00", tomorrow: "6-11 8:00", week: "6-15 8:00"});
});

test("this evening is offered only while it is more than an hour away", () => {
  assert.equal(choices(2026, 5, 10, 16, 59).evening, "6-10 18:00");
  for (const time of [[17, 0], [18, 0], [23, 30]]) assert.ok(!("evening" in choices(2026, 5, 10, ...time)), String(time));
  assert.equal(choices(2026, 5, 10, 0, 5).evening, "6-10 18:00");
  assert.equal(choices(2026, 5, 10, 23, 30).hour, "6-11 0:30");
});

test("next week is the next Monday, over months and years", () => {
  for (let day = 8; day <= 14; day++) assert.equal(choices(2026, 5, day, 9).week, "6-15 8:00", `from 6-${day}`);
  assert.equal(choices(2026, 5, 15, 7).week, "6-22 8:00");
  const end = choices(2026, 11, 31, 12);  // a Thursday
  assert.deepEqual([end.tomorrow, end.week], ["1-1 8:00", "1-4 8:00"]);
});

test("local hours stay right when the clocks change", () => {
  inZone("Europe/Berlin", () => {
    // 29 March 2026 has 23 hours, 25 October 2026 has 25.
    assert.deepEqual(choices(2026, 2, 28, 12), {hour: "3-28 13:00", evening: "3-28 18:00", tomorrow: "3-29 8:00", week: "3-30 8:00"});
    assert.equal(choices(2026, 2, 29, 1, 30).hour, "3-29 3:30");
    assert.deepEqual(choices(2026, 9, 24, 12), {hour: "10-24 13:00", evening: "10-24 18:00", tomorrow: "10-25 8:00", week: "10-26 8:00"});
  });
  inZone("America/New_York", () => assert.equal(choices(2026, 2, 7, 20).tomorrow, "3-8 8:00"));
  inZone("Asia/Seoul", () => assert.equal(choices(2026, 5, 10, 9).tomorrow, "6-11 8:00"));
});

test("snooze times are whole numbers in the future, in order, at every hour of a year", () => {
  inZone("Europe/Berlin", () => {
    for (let at = new Date(2026, 0, 1).getTime(), i = 0; i < 366 * 24; i++, at += H) {
      const all = core.snoozeChoices(at + 17);
      assert.ok(all.every(({until}) => Number.isInteger(until) && until > at + 17 && until < at + 8 * 24 * H), new Date(at).toString());
      assert.ok(all.at(-1).until >= all.at(-2).until, new Date(at).toString());
    }
  });
});

test("the wake time names the day only when it is another one", () => {
  assert.equal(core.wakeText(new Date(2026, 5, 10, 18).getTime(), NOW), "18:00");
  assert.equal(core.wakeText(new Date(2026, 5, 15, 8).getTime(), NOW), "Mon 15 Jun 08:00");
});

// ---------- keyboard ----------

test("n opens the notices, but not while typing", () => {
  assert.equal(core.shortcut({key: "n"}, "page"), "notices");
  assert.equal(core.shortcut({key: "n"}, "control"), "notices");
  assert.equal(core.shortcut({key: "n"}, "field"), null);
  assert.equal(core.shortcut({key: "n", ctrlKey: true}, "page"), null);
  assert.equal(core.shortcut({key: "Escape"}, "field"), "clear");
  assert.ok(core.SHORTCUTS.some(([key, , text]) => key === "n" && text));
});

// ---------- demo ----------

test("the demo has every kind of notice, in the format of the server", () => {
  const all = core.demoNotices(NOW).list();
  assert.equal(new Set(keys(all)).size, all.length);
  for (const n of all) {
    assert.deepEqual(Object.keys(n).sort(), Object.keys(notice("x")).sort(), n.key);
    assert.ok(n.title.length <= 200 && n.body.length <= 4000 && n.updatedAt >= n.createdAt);
    assert.ok(n.links.every(link => new URL(link).hostname === "example.com" && core.safeUrl(link)));
  }
  for (const view of ["open", "snoozed", "done"]) assert.ok(core.listNotices(all, view, NOW).length, view);
  assert.deepEqual([...new Set(all.map(n => n.priority))].sort(), ["high", "low", "normal"]);
  assert.ok(all.some(n => n.count > 1) && all.some(n => n.kind === "read") && all.some(n => n.kind === "todo"));
});

test("the actions of the demo work, and each can be undone once", () => {
  const demo = core.demoNotices(NOW);
  const find = key => demo.list().find(n => n.key === key);
  const cases = [["registry-login", "done", "done"], ["registry-login", "snooze", "snoozed"],
                 ["certificate", "unsnooze", "open"], ["certificate", "done", "done"], ["invoice-address", "reopen", "open"]];
  for (const [key, action, view] of cases) {
    const before = find(key);
    const {notice: after, undoToken} = demo.act({key, action, until: NOW + H}, NOW);
    assert.equal(core.noticeView(after, NOW), view, action);
    assert.deepEqual(find(key), after);
    demo.act({key, action: "undo", undoToken}, NOW);
    assert.deepEqual(find(key), before, `undo ${action}`);
    assert.throws(() => demo.act({key, action: "undo", undoToken}, NOW), /can no longer be undone/);
  }
});

// ---------- the page as a file ----------

test("the page puts text in as text only, and has no inline styles", () => {
  assert.doesNotMatch(page, /innerHTML|outerHTML|insertAdjacentHTML|document\.write/);
  assert.doesNotMatch(page, /<[a-z][^>]*\sstyle=/);
  assert.doesNotMatch(page, /new Notification|\.vibrate\(|new Audio/);
});
