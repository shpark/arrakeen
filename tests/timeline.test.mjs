// Run with: node --test tests/timeline.test.mjs
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
vm.runInThisContext(page.match(/<script id="core"[^>]*>([\s\S]*?)<\/script>/)[1]);
const core = globalThis.ArrakeenCore;
const {DAY, MIN_SPAN} = core;
const S = 1000, MIN = 60 * S, H = 60 * MIN;
const NOW = Date.UTC(2026, 5, 10, 15, 30);
const WIDTH = 700;

function randomFrom(seed) {  // mulberry32
  return () => {
    seed = seed + 0x6D2B79F5 | 0;
    let t = Math.imul(seed ^ seed >>> 15, 1 | seed);
    t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
    return ((t ^ t >>> 14) >>> 0) / 4294967296;
  };
}
/** Node takes a new TZ at once. */
function inZone(zone, run) {
  const before = process.env.TZ;
  process.env.TZ = zone;
  try { return run(); } finally { if (before === undefined) delete process.env.TZ; else process.env.TZ = before; }
}
const near = (a, b, slack, text) => assert.ok(Math.abs(a - b) <= slack, `${text ?? ""} ${a} is not ${b} (within ${slack})`);
const inData = (view, now) => {
  assert.ok(view.span >= MIN_SPAN && view.span <= DAY, `span ${view.span}`);
  assert.ok(view.end <= now, `end ${view.end - now} after now`);
  near(Math.min(view.end - view.span, now - DAY), now - DAY, 0.01, "start");
};
const measure = text => text.length * 6.6;
const view = (end, span, follow = false) => ({end, span, follow});

// ---------- zoom and move ----------

test("time and x are inverse", () => {
  const v = view(NOW, 3 * H);
  assert.equal(core.timeAt(v, WIDTH, WIDTH), NOW);
  assert.equal(core.timeAt(v, 0, WIDTH), NOW - 3 * H);
  for (const x of [0, 1, 333.3, 700]) near(core.xOfTime(v, core.timeAt(v, x, WIDTH), WIDTH), x, 1e-6);
});

test("the time under the cursor stays fixed over long random zoom sequences", t => {
  const random = randomFrom(7);
  let worst = 0, worstPixels = 0, drift = 0, free = 0, atBorder = 0, zoomed = 0;
  for (let run = 0; run < 200; run++) {
    const x = 30 + random() * 600, x0 = x;
    let v = view(NOW - 12 * H, 10 * MIN);
    const first = core.timeAt(v, x, WIDTH);
    let whole = true;
    for (let i = 0; i < 1000; i++) {
      const at = core.timeAt(v, x, WIDTH), next = core.zoomTime(v, x, WIDTH, Math.exp((random() - 0.5) * 0.9), NOW);
      inData(next, NOW);
      const start = next.end - next.span;
      if (next.end === NOW || start <= NOW - DAY + 1) { atBorder++; whole = false; }
      else {
        free++;
        if (next.span !== v.span && next.end !== v.end) zoomed++;
        const error = Math.abs(core.timeAt(next, x, WIDTH) - at);
        worst = Math.max(worst, error);
        worstPixels = Math.max(worstPixels, Math.abs(core.xOfTime(next, at, WIDTH) - x));  // the other way round
      }
      v = next;
    }
    if (whole) drift = Math.max(drift, Math.abs(core.timeAt(v, x0, WIDTH) - first));
  }
  t.diagnostic(`largest error of one step: ${worst} ms, ${worstPixels.toExponential(1)} px; drift after 1000 steps: ${drift} ms (${free} free steps, ${zoomed} of them changed the zoom, ${atBorder} at a border)`);
  assert.ok(zoomed > 50000 && atBorder > 100);
  assert.ok(worst < 0.01 && worstPixels < 1e-4 && drift < 0.1);
});

test("zoom stops at one minute and at 24 hours", () => {
  let v = core.viewAtNow(NOW);
  assert.equal(v.span, DAY);
  assert.equal(core.zoomTime(v, 100, WIDTH, 1.3, NOW), v, "nothing to do at 24 hours");
  for (let i = 0; i < 100; i++) v = core.zoomTime(v, 200, WIDTH, 0.8, NOW);
  assert.equal(v.span, MIN_SPAN);
  assert.equal(core.zoomTime(v, 200, WIDTH, 0.8, NOW), v, "nothing to do at one minute");
  for (let i = 0; i < 100; i++) v = core.zoomTime(v, 200, WIDTH, 1.25, NOW);
  assert.deepEqual(v, core.viewAtNow(NOW));
  assert.equal(core.viewAtNow(NOW, 1).span, MIN_SPAN);
  assert.equal(core.viewAtNow(NOW, 9 * DAY).span, DAY);
});

test("zooming out beside the old border keeps the view inside the data", () => {
  let v = view(NOW - DAY + 5 * MIN, 5 * MIN);
  for (let i = 0; i < 40; i++) inData(v = core.zoomTime(v, 650, WIDTH, 1.2, NOW), NOW);
  assert.ok(v.follow);
});

test("moving is limited to the data and to now", () => {
  const v = view(NOW - 5 * H, H);
  near(core.panTime(v, 70, WIDTH, NOW).end, v.end + 6 * MIN, 0.01);
  near(core.panTime(v, -70, WIDTH, NOW).end, v.end - 6 * MIN, 0.01);
  assert.equal(core.panTime(v, -1e7, WIDTH, NOW).end, NOW - DAY + H);
  assert.deepEqual(core.panTime(v, 1e7, WIDTH, NOW), core.viewAtNow(NOW, H));
  assert.equal(core.panTime(v, 0, WIDTH, NOW), v);
  const all = core.viewAtNow(NOW);
  assert.deepEqual(core.panTime(all, -100, WIDTH, NOW), all, "24 hours have nowhere to go");
});

// ---------- following ----------

test("follow and release", () => {
  const v = core.viewAtNow(NOW, H);
  let back = v;  // a slow trackpad must be able to leave
  for (let i = 0; i < 5; i++) back = core.panTime(back, -0.5, WIDTH, NOW);
  assert.equal(back.follow, false);
  near(core.xOfTime(back, NOW, WIDTH), WIDTH + 2.5, 1e-6);
  assert.ok(core.panTime(back, 0.5, WIDTH, NOW).follow, "forward and close to now: snaps");
  assert.equal(core.panTime(view(NOW - 30 * MIN, H), 5, WIDTH, NOW).follow, false);
  assert.ok(core.panTime(v, -6, WIDTH, NOW, 8).follow, "a drag of a few pixels stays");
  assert.equal(core.panTime(v, -9, WIDTH, NOW, 8).follow, false);

  assert.deepEqual(core.zoomTime(v, WIDTH - 20, WIDTH, 0.5, NOW), core.viewAtNow(NOW, H / 2), "beside now");
  let slow = v;
  for (let i = 0; i < 40; i++) slow = core.zoomTime(slow, 350, WIDTH, 0.999, NOW);
  assert.equal(slow.follow, false);
  near(core.timeAt(slow, 350, WIDTH), core.timeAt(v, 350, WIDTH), 0.01, "slow zoom");
  assert.equal(core.zoomTime(view(NOW - H, H), WIDTH - 5, WIDTH, 0.5, NOW).follow, false, "only a view that follows stays attached");
});

test("following moves by whole pixels and only then", () => {
  let v = core.viewAtNow(NOW, H), changes = 0;  // 5.14 s for each pixel
  for (let s = 1; s <= 600; s++) {
    const next = core.followClock(v, NOW + s * S, WIDTH);
    if (next !== v) {
      changes++;
      const pixels = (next.end - v.end) / (H / WIDTH);
      near(pixels, Math.round(pixels), 1e-6);
    }
    v = next;
    assert.ok(NOW + s * S - v.end < H / WIDTH + 0.01 && v.end <= NOW + s * S + 0.01);
  }
  assert.equal(changes, 116);
  const sharp = core.followClock(core.viewAtNow(NOW, H), NOW + 3 * S, WIDTH, 0.5);
  near(sharp.end, NOW + H / WIDTH / 2, 0.01, "half a pixel at double density");
});

test("the clock after a pause, a step back, and a view that does not follow", () => {
  const v = core.viewAtNow(NOW, H);
  assert.equal(core.followClock(v, NOW + 9 * H, WIDTH).end, NOW + 9 * H);
  assert.equal(core.followClock(v, NOW - 12 * S, WIDTH).end, NOW - 12 * S);
  assert.deepEqual(core.followClock(v, NOW + H, 0), core.viewAtNow(NOW + H, H));
  const away = view(NOW - 5 * H, H);
  assert.equal(core.followClock(away, NOW + H, WIDTH), away);
  const old = view(NOW - DAY + H, H);
  near(core.followClock(old, NOW + H, WIDTH).end, NOW - DAY + 2 * H, H / WIDTH + 0.01, "its data is too old");
  assert.equal(core.followClock(view(NOW, H), NOW - H, WIDTH).end, NOW - H, "never after now");
});

test("the button says what the timeline does", () => {
  const on = {follow: true}, off = {follow: false};
  assert.deepEqual([core.nowLabel(on, false, false), core.nowLabel(off, false, false), core.nowLabel(on, true, false),
                    core.nowLabel(on, false, true), core.nowLabel(off, false, true)],
    ["Following now", "Back to now", "Paused, show now", "At the last data", "Back to last data"]);
});

// ---------- wheel and keys ----------

test("wheel units, trackpads and Shift", () => {
  const wheel = (more, last) => core.wheelMove({deltaX: 0, deltaY: 0, deltaMode: 0, timeStamp: 1000, ...more}, WIDTH, last);
  const notch = wheel({deltaY: 100});
  assert.equal(notch.kind, "zoom");
  assert.ok(notch.factor > 1, "down shows more time");
  near(wheel({deltaY: 3, deltaMode: 1}).factor, notch.factor, 0.01, "three lines are one notch");
  near(wheel({deltaY: 6, deltaMode: 1}).factor, notch.factor, 0.01, "some browsers double the lines");
  assert.equal(core.wheelUnit({deltaY: -1, deltaMode: 1}, 400), 33);
  assert.equal(core.wheelUnit({deltaY: 1, deltaMode: 2}, 400), 400);
  near(wheel({deltaY: 100}).factor * wheel({deltaY: -100}).factor, 1, 1e-9);
  assert.ok(wheel({deltaY: 1, deltaMode: 2}).factor < 2.1, "a page is not a jump to the limit");
  assert.deepEqual(wheel({deltaY: 100, shiftKey: true}), {kind: "pan", px: 100});
  assert.deepEqual(wheel({deltaX: 100, shiftKey: true}), {kind: "pan", px: 100});
  assert.deepEqual(wheel({deltaX: 3, deltaMode: 1, shiftKey: true}), {kind: "pan", px: 99});
  assert.deepEqual(wheel({deltaX: 1, deltaMode: 2}), {kind: "pan", px: 630});
  assert.deepEqual(wheel({deltaX: -12, deltaY: 3}), {kind: "pan", px: -12});
  assert.equal(wheel({deltaX: -12, deltaY: 3, ctrlKey: true}).kind, "zoom", "a pinch");
  assert.equal(wheel({deltaX: 5, deltaY: 6}, {kind: "pan", at: 950}).kind, "pan", "an oblique gesture goes on");
  assert.equal(wheel({deltaX: 5, deltaY: 6}, {kind: "pan", at: 500}).kind, "zoom");
  assert.equal(wheel({deltaX: 1, deltaY: 60}, {kind: "pan", at: 950}).kind, "zoom");
});

test("keys of the timeline", () => {
  const key = (name, more = {}) => core.timelineKey({key: name, ...more});
  assert.deepEqual(key("ArrowLeft"), {pan: -0.1});
  assert.deepEqual(key("ArrowRight", {shiftKey: true}), {pan: 0.5});
  assert.ok(key("+").zoom < 1 && key("=").zoom < 1 && key("-").zoom > 1);
  assert.deepEqual([key("0"), key("End")], [{now: true}, {now: true}]);
  assert.equal(key("+", {ctrlKey: true}), null, "the browser zoom");
  assert.equal(key("j"), null);
  assert.ok(core.TIMELINE_KEYS.every(([keys, text]) => keys && text));
});

// ---------- axis ----------

const STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 14400, 21600, 43200, 86400].map(s => s * S);
const localTime = at => at - new Date(at).getTimezoneOffset() * MIN;

/** Labels never touch, every tick has a round local time, and dates mark each new day. */
function checkTicks(v, width) {
  const ticks = core.timeTicks(v, width, measure), where = `${new Date(v.end)} span ${v.span / S}s width ${width}`;
  const labels = ticks.filter(tick => tick.label !== null).sort((a, b) => a.left - b.left);
  labels.forEach((tick, i) => {
    assert.ok(tick.left >= 0 && tick.right <= width + 1e-9, `${where}: ${tick.label} is cut`);
    if (i) assert.ok(tick.left >= labels[i - 1].right + 5.9, `${where}: ${labels[i - 1].label} touches ${tick.label}`);
  });
  const step = STEPS.findLast(step => ticks.every(tick => localTime(tick.at) % step === 0));
  if (ticks.length > 1) {
    assert.ok(Math.min(...ticks.slice(1).map((tick, i) => tick.at - ticks[i].at)) >= Math.min(step, H), where);
  }
  let day = new Date(v.end - v.span).toDateString();
  for (const tick of ticks) {
    const date = new Date(tick.at), text = `${date.getHours()}`.padStart(2, "0") + ":" + `${date.getMinutes()}`.padStart(2, "0");
    assert.ok(tick.at >= v.end - v.span && tick.at <= v.end, where);
    assert.equal(tick.major, date.toDateString() !== day, where);
    day = date.toDateString();
    if (tick.label && tick.major) assert.ok(tick.label.startsWith(core.dayText(date)), where);
    else if (tick.label) assert.ok(tick.label.startsWith(text), where);
  }
  return ticks;
}

const ZONES = {  // each with a time around its clock change
  "Europe/Berlin": [Date.UTC(2026, 2, 29, 1), Date.UTC(2026, 9, 25, 1)],
  "America/New_York": [Date.UTC(2026, 2, 8, 7), Date.UTC(2026, 10, 1, 6)],
  "Australia/Lord_Howe": [Date.UTC(2026, 9, 3, 15, 30), Date.UTC(2026, 3, 4, 15)],  // by half an hour
  "America/Havana": [Date.UTC(2026, 2, 8, 5), Date.UTC(2026, 10, 1, 5)],  // at midnight
  "Asia/Kathmandu": [NOW], "Asia/Seoul": [NOW], UTC: [NOW],
};

test("ticks at every zoom level, across midnight and clock changes", t => {
  let views = 0;
  for (const [zone, times] of Object.entries(ZONES)) {
    inZone(zone, () => {
      if (times.length > 1) {
        for (const at of times) assert.notEqual(new Date(at - MIN).getTimezoneOffset(), new Date(at).getTimezoneOffset(), zone);
      }
      for (const time of times) {
        for (const width of [60, 130, 384, 1300, 3000]) {
          for (let span = MIN_SPAN; span < DAY * 1.12; span *= 1.13) {
            const v = Math.min(span, DAY);
            for (const part of [0.02, 0.35, 0.8]) { checkTicks(view(time + v * part, v), width); views++; }
          }
        }
        for (let end = time - H; end < time + 26 * H; end += 7 * MIN) { checkTicks(view(end, DAY), 384); checkTicks(view(end, 3 * H), 384); views += 2; }
      }
    });
  }
  t.diagnostic(`${views} views checked`);
});

test("there are enough ticks, from seconds to hours", () => {
  const texts = (span, width = WIDTH) => core.timeTicks(view(NOW, span), width, measure).map(tick => tick.label);
  inZone("UTC", () => {
    for (let span = MIN_SPAN; span <= DAY; span *= 1.1) assert.ok(texts(span).length >= 4, `${span}`);
    assert.deepEqual(texts(MIN).slice(1, 3), ["15:29:10", "15:29:20"]);
    assert.deepEqual(texts(5 * H, 384), ["11:00", "12:00", "13:00", "14:00", "15:00"]);
    assert.ok(texts(DAY).includes("10 Jun"));
    assert.deepEqual(core.timeTicks(view(NOW, H), 0, measure), []);
  });
});

test("the hour that is skipped, and the hour that comes twice", () => {
  const hours = (zone, end, span) => inZone(zone, () => core.timeTicks(view(end, span), 384, measure).map(tick => tick.label));
  // At both borders there is no room for a label.
  assert.deepEqual(hours("Europe/Berlin", Date.UTC(2026, 2, 29, 4), 6 * H), [null, "29 Mar", "01:00", "03:00", "04:00", "05:00", null]);
  assert.deepEqual(hours("Europe/Berlin", Date.UTC(2026, 9, 25, 3), 5 * H), [null, "01:00", "02:00", "02:00", "03:00", null]);
  assert.ok(hours("America/Havana", Date.UTC(2026, 2, 8, 9), 8 * H).includes("8 Mar 01:00"), "a day without midnight");
});

// ---------- bars ----------

const V = view(NOW, 10 * MIN);           // 100 px are one minute at this width:
const W = 1000, px = x => V.end - V.span + x / W * V.span;
const period = (x0, x1, more = {}) => ({start: px(x0), end: px(x1), open: false, name: "Bash", ...more});
const lane = (bars, tools = [], status = "working", generatedAt = NOW) => core.timelineLanes(
  {sessions: [{id: "a", status, statusSince: null}], activity: {a: {bars, tools}}, generatedAt})[0];

test("bars are clipped to the view and to now", () => {
  const [run, ...more] = core.timeRuns([period(-500, 300)], V, W, NOW);
  assert.equal(more.length, 0);
  near(run.x0, 0, 1e-6);
  near(run.x1, 300, 1e-3);
  assert.equal(run.items[0].start, px(-500), "the true start is kept");
  const [long] = core.timeRuns([period(-500, 5000)], V, W, NOW);
  near(long.x1, W, 1e-6);
  assert.deepEqual(core.timeRuns([period(-500, -10)], V, W, NOW), []);
  assert.deepEqual(core.timeRuns([period(1100, 1200)], V, W, NOW), []);
  near(core.timeRuns([period(100, 900)], V, W, px(400))[0].x1, 400, 1e-3, "nothing goes beyond now");
});

test("short bars stay visible, also at both borders", () => {
  for (const x of [0, 0.4, 500.2, 999.5, 1000]) {
    const [run] = core.timeRuns([period(x, x)], V, W, NOW);
    assert.ok(run.x1 - run.x0 >= 2 - 1e-6, `${x}`);
    assert.ok(run.x0 >= -1e-6 && run.x1 <= W + 1e-6, `${x}`);
  }
});

test("periods less than a pixel apart become one run; others keep their gap", () => {
  const runs = core.timeRuns([period(10, 20), period(20.5, 30), period(32, 32.1), period(34.2, 40)], V, W, NOW);
  assert.deepEqual(runs.map(run => run.items.length), [2, 1, 1]);
  const random = randomFrom(3);
  for (let round = 0; round < 300; round++) {
    const scale = 10 ** (random() * 3 - 1), items = [];
    for (let x = -20 * random(); x < W;) { const to = x + random() * scale; items.push(period(x, to)); x = to + random() * scale; }
    const all = core.timeRuns(items, V, W, NOW);
    all.forEach((run, i) => {
      assert.ok(run.x1 - run.x0 >= 1 - 1e-6 && run.x0 >= -1e-6 && run.x1 <= W + 1e-6);
      if (i) assert.ok(run.x0 - all[i - 1].x1 >= 1 - 1e-3, `gap ${run.x0 - all[i - 1].x1}`);
      if (i) assert.ok(Math.round(run.x0) > Math.round(all[i - 1].x1), "also on whole pixels");
    });
    assert.ok(all.length <= W / 2 + 1);
    const shown = items.filter(item => item.end >= px(0) && item.start <= NOW);
    assert.deepEqual(all.flatMap(run => run.items), shown, "nothing is lost");
  }
});

test("zooming in shows the gaps that were merged", () => {
  const items = Array.from({length: 40}, (_, i) => ({start: NOW - H + i * 90 * S, end: NOW - H + i * 90 * S + 60 * S, open: false}));
  assert.equal(core.timeRuns(items, view(NOW, DAY), 400, NOW).length, 1);
  assert.equal(core.timeRuns(items, view(NOW, H), 400, NOW).length, 40);
});

test("only an unfinished turn of a working session is open, and it grows with the clock", () => {
  const bars = [[NOW - 9 * MIN, NOW - 8 * MIN], [NOW - 4 * MIN, NOW]];
  const working = lane(bars).bars;
  assert.deepEqual(working.map(bar => bar.open), [false, true]);
  for (const status of ["waiting", "idle", "ended"]) assert.ok(lane(bars, [], status).bars.every(bar => !bar.open), status);
  const later = NOW + 5 * S, run = core.timeRuns(working, view(later, 10 * MIN, true), W, later, true).at(-1);
  assert.ok(run.open);
  near(run.x1, W, 1e-6);
  near(core.timeRuns(working, view(later, 10 * MIN), W, NOW, true).at(-1).x1, W - 5 * S / (10 * MIN) * W, 1e-3, "old data: the clock stands");
  const tool = [{name: "Bash", start: NOW - 2 * MIN, end: NOW}];
  assert.ok(lane([], tool, "waiting").tools[0].open, "a call that waits for permission");
  assert.ok(!lane([], tool, "idle").tools[0].open);
});

test("a turn that starts within the current second is visible at once", () => {
  const [run] = core.timeRuns(lane([[NOW + 400, NOW + 700]], [], "working", NOW + 700).bars, core.viewAtNow(NOW), W, NOW, true);
  assert.ok(run.open && run.x1 === W && run.x1 - run.x0 >= 2);
});

test("a turn that began behind the border of a view that follows is visible", () => {  // the view moves on by whole pixels
  const items = [period(980, 1000.2), {...period(1000.4, 1000.7), end: null, open: true}];
  const runs = core.timeRuns(items, {...V, follow: true}, W, px(1000.7), true);
  assert.deepEqual(runs.map(run => run.open), [false, true]);
  assert.ok(runs.every(run => run.x1 > run.x0 && run.x1 <= W));
});

test("an open bar stays apart from the bar before it", () => {
  const items = [period(980, 999.6), {...period(999.8, 1000), end: null, open: true}];
  assert.deepEqual(core.timeRuns(items, V, W, NOW, true).map(run => run.open), [false, true]);
  assert.equal(core.timeRuns(items, V, W, NOW).length, 1);
});

test("empty and strange data", () => {
  assert.deepEqual(core.timelineLanes({sessions: [], activity: {}, generatedAt: NOW}), []);
  for (const activity of [undefined, null, {}, {a: {}}, {a: {bars: null, tools: "x"}}]) {
    const [only] = core.timelineLanes({sessions: [{id: "a", status: "idle"}], activity, generatedAt: NOW});
    assert.deepEqual([only.bars, only.tools], [[], []]);
  }
  const odd = lane([[NOW - 5, NOW - 50], [null, NOW], [NOW - H, NaN], [Infinity, NOW], null, [], "x", [NOW - 2 * H, NOW - H]], [null, {name: null, start: NOW - H, end: NOW - 50 * MIN}], "idle");
  assert.deepEqual(odd.bars.map(bar => bar.start), [NOW - 2 * H]);
  assert.equal(core.periodText(odd.tools, "tool", NOW).split(",")[0], core.DASH);
  assert.ok(lane([[NOW - H, null]]).bars[0].open, "no end while working");
  assert.equal(lane([[NOW - H, null]], [], "idle").bars.length, 0);
  const future = lane([[NOW + H, NOW + 2 * H], [NOW - H, NOW + H]], [], "idle").bars;
  const runs = core.timeRuns(future, core.viewAtNow(NOW), W, NOW);
  assert.equal(runs.length, 1);
  assert.ok(runs[0].x1 <= W && core.coveredTime(future, NOW - DAY, NOW) === H);
  assert.deepEqual(core.timeRuns([], V, W, NOW), []);
  assert.equal(core.hitRun([], 5, V, W, NOW), null);
  assert.equal(core.timelineSummary([], V, NOW), "No sessions in the last 24 hours.");
});

test("time that overlaps counts once", () => {
  const items = [[0, 10], [5, 8], [9, 20], [30, 40]].map(([start, end]) => ({start, end, open: false}));
  assert.equal(core.coveredTime(items, 0, 100), 30);
  assert.equal(core.coveredTime(items, 15, 100), 15);
  assert.equal(core.coveredTime(items, 0, 35), 25);
});

// ---------- pointer ----------

test("hit testing finds what is under the pointer", () => {
  const items = [period(100, 200), period(200.2, 200.4), period(200.6, 300), period(500, 500)];
  const runs = core.timeRuns(items, V, W, NOW), hit = x => core.hitRun(runs, x, V, W, NOW);
  assert.deepEqual(hit(150), [items[0]]);
  assert.deepEqual(hit(280), [items[2]], "a merged run still knows its parts");
  assert.equal(hit(200.3).length, 3);
  assert.deepEqual(hit(498), [items[3]], "a little beside a short bar");
  assert.deepEqual(hit(503), [items[3]]);
  assert.equal(hit(400), null);
  assert.equal(hit(95), null);
});

test("lanes, their height and the readout", () => {
  assert.equal(core.laneAt(0, 0, 20, 3), 0);
  assert.equal(core.laneAt(59.9, 0, 20, 3), 2);
  assert.equal(core.laneAt(60, 0, 20, 3), null);
  assert.equal(core.laneAt(5, 30, 20, 3), 1);
  assert.equal(core.laneAt(-1, 30, 20, 3), null, "the axis");
  assert.deepEqual([core.laneHeight(500, 3), core.laneHeight(200, 9), core.laneHeight(30, 50), core.laneHeight(100, 0)], [22, 22, 17, 22]);
  assert.ok(core.nameColumn(220) >= 84 && core.nameColumn(3000) <= 200);
  const random = randomFrom(5);
  for (let i = 0; i < 2000; i++) {
    const x = random() * 1000, y = random() * 700, w = 40 + random() * 300, h = 20 + random() * 70;
    const {left, top} = core.readoutPlace(x, y, w, h, 1000);
    assert.ok(left >= 4 && left + w <= 1000);
    assert.ok(y < top || y > top + h, "covers the pointer");
  }
});

test("the readout and the summary in words", () => inZone("UTC", () => {
  const turn = (from, to) => ({start: NOW - from, end: NOW - to, open: false, name: "Bash"});
  assert.equal(core.periodText([turn(20 * MIN, 5 * MIN)], "turn", NOW), "Turn, 15m 0s, 15:10 to 15:25");
  assert.equal(core.periodText([{...turn(5 * MIN, 0), end: null, open: true}], "tool", NOW), "Bash, 5m 0s so far, since 15:25");
  assert.equal(core.periodText([turn(20 * MIN, 15 * MIN), turn(10 * MIN, 5 * MIN)], "turn", NOW), "2 turns, 10m 0s of work, 15:10 to 15:25");
  assert.match(core.periodText([turn(20 * H, 5 * MIN)], "turn", NOW), /^Turn, 19h 55m, 9 Jun 19:30 to 15:25$/);
  const lanes = [{session: {name: "orders", status: "working"}, bars: [turn(3 * H, H)]}, {session: {name: null, status: "ended"}, bars: []}];
  assert.equal(core.timelineSummary(lanes, core.viewAtNow(NOW, H), NOW),
    "2 sessions, 1 working now. Shown: 14:30 to now. Most work in the last 24 hours: orders, 2h 0m.");
}));

test("lanes have the order of the list, ended sessions last", () => {
  const shot = core.demoSnapshot(NOW), lanes = core.timelineLanes(shot);
  assert.deepEqual(lanes.map(({session}) => session.id), core.filterSessions(shot.sessions, "", new Set()).visible.map(s => s.id));
  assert.deepEqual(lanes.slice(-2).map(({session}) => session.status), ["ended", "ended"]);
});

test("demo activity follows the contract, stays at its time and has open turns", () => {
  const first = core.demoSnapshot(NOW);
  for (let i = 0; i < 400; i += 13) {
    const now = NOW + i * S, {sessions, activity} = core.demoSnapshot(now);
    for (const s of sessions) {
      const {bars, tools} = activity[s.id] ?? {bars: [], tools: []};
      bars.forEach(([start, end], n) => assert.ok(start <= end && end <= now && (!n || bars[n - 1][1] <= start), `${s.id} ${n}`));
      for (const tool of tools) assert.ok(tool.end - tool.start >= 30 * S && tool.end <= now, `${s.id} tool`);
      if (s.status === "working") assert.equal(bars.at(-1)[1], now);
    }
  }
  const later = core.demoSnapshot(NOW + 20 * S).activity["demo-6"].bars;
  assert.ok(first.activity["demo-6"].bars.slice(1, -1).every(bar => later.some(other => other[0] === bar[0])));
});

test("each demo session with a past shows it, and only those with subagents show some", () => {
  const {sessions, subagents, activity} = core.demoSnapshot(NOW);
  for (const s of sessions) {
    if (NOW - s.startedAt > 10 * MIN) assert.ok(activity[s.id].bars.length, s.name);
    if (activity[s.id].agents.length) assert.ok(subagents.some(a => a.sessionId === s.id), s.name);
    assert.ok(activity[s.id].agents.filter(([start]) => start > NOW - 40 * MIN).length < 3, `${s.name} has no row of short ones`);
  }
});

test("100 lanes with many bars are cheap", t => {
  const random = randomFrom(9), items = [];
  for (let at = NOW - DAY; at < NOW;) { const to = at + random() * 4 * MIN; items.push({start: at, end: Math.min(to, NOW), open: false}); at = to + random() * 4 * MIN; }
  const start = performance.now();
  for (let i = 0; i < 100; i++) core.timeRuns(items, core.viewAtNow(NOW), WIDTH, NOW);
  const took = performance.now() - start;
  t.diagnostic(`${took.toFixed(1)} ms for 100 lanes of ${items.length} bars`);
  assert.ok(took < 100);
});

test("a tool name cannot turn the times around", () => inZone("UTC", () => {
  const item = name => ({start: NOW - 5 * MIN, end: NOW, open: false, name});
  assert.equal(core.periodText([item("\u202Ename")], "tool", NOW), "\u2068name\u2069, 5m 0s, 15:25 to 15:30");
  assert.equal(core.periodText([item("a\u2069\u202Eb")], "tool", NOW), "\u2068ab\u2069, 5m 0s, 15:25 to 15:30");
  assert.match(core.periodText([item("Bash"), item("\u0623\u062F\u0627\u0629")], "tool", NOW), /\(Bash, \u2068\u0623\u062F\u0627\u0629\u2069\)/);
}));

test("periods of subagents: open while the session works, and named in the readout", () => {
  const activity = {a: {bars: [], tools: [], agents: [[NOW - 3 * H, NOW - 2 * H], [NOW - H, NOW]]}};
  const lane = status => core.timelineLanes({sessions: [{id: "a", name: "a", status}], activity, generatedAt: NOW})[0].agents;
  assert.deepEqual(lane("working").map(item => item.open), [false, true]);
  assert.deepEqual(lane("idle").map(item => item.open), [false, false]);
  assert.match(core.periodText([lane("idle")[0]], "agents", NOW), /^Subagents, 1h/);
  assert.match(core.periodText(lane("idle"), "agents", NOW), /^Subagents, 2 periods, 2h/);
});
