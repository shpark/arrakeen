// Run with: node --test tests/core.test.mjs
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const block = page.match(/<script id="core"[^>]*>([\s\S]*?)<\/script>/)[1];
vm.runInThisContext(block);  // no document or window here: the block must do without
const core = globalThis.ArrakeenCore;

const NOW = new Date(2026, 5, 15, 14, 30, 0).getTime();
const S = 1000, M = 60 * S, H = 60 * M;
const session = (id, status, more = {}) =>
  ({id, status, name: id, cwd: null, model: null, statusSince: null, ...more});
const ids = sessions => sessions.map(s => s.id);

test("retry delay doubles, spreads and stops at 30 s", () => {
  assert.equal(core.retryDelay(0, 1), 1000);
  assert.equal(core.retryDelay(0, 0), 500);
  assert.equal(core.retryDelay(3, 1), 8000);
  assert.equal(core.retryDelay(5, 1), 30000);
  assert.equal(core.retryDelay(5000, 1), 30000);
  assert.equal(core.retryDelay(5000, 0), 15000);
});

test("events are split, also when a piece ends in the middle", () => {
  const text = 'event: heartbeat\ndata: {"at":1}\n\nevent: snap';
  assert.deepEqual(core.splitEvents(text), {events: [{name: "heartbeat", data: {at: 1}}], rest: "event: snap"});
  assert.deepEqual(core.splitEvents("event: heartbeat\ndata: {}\n"), {events: [], rest: "event: heartbeat\ndata: {}\n"});
});

const conn = more => ({phase: "open", failures: 0, collectedAt: NOW - S, problem: null, retryAt: 0,
                       openedAt: NOW - H, hasData: true, ...more});
const view = more => core.connectionView(conn(more), NOW);

test("fresh data on an open connection", () => {
  assert.equal(view({}).level, "ok");
  assert.equal(view({}).stale, false);
  assert.equal(view({}).banner, null);
  assert.equal(view({collectedAt: NOW - 15 * S}).stale, false);
  assert.equal(view({collectedAt: NOW + 5 * S}).stale, false);
});

test("old data on an open connection is named with its age", () => {
  const old = view({collectedAt: NOW - 16 * S});
  assert.equal(old.stale, true);
  assert.match(old.banner, /14:29:44, 16s old/);
  const catching = view({collectedAt: NOW - H, openedAt: NOW - S});
  assert.equal(catching.stale, true);
  assert.equal(catching.banner, null);
  assert.equal(view({collectedAt: null, hasData: false}).stale, false);
  assert.match(view({problem: "collecting failed (OSError)"}).banner, /OSError/);
});

test("a lost connection marks the data and counts down", () => {
  const lost = view({phase: "waiting", failures: 1, retryAt: NOW + 3200});
  assert.equal(lost.stale, true);
  assert.equal(lost.canRetry, true);
  assert.match(lost.banner, /1s old.*Next try in 4s/);
  assert.match(view({phase: "waiting", retryAt: NOW - S}).banner, /in 0s/);
  assert.doesNotMatch(view({phase: "waiting", hasData: false, collectedAt: null}).banner, /old/);
  assert.match(view({phase: "connecting", failures: 2}).banner, /Trying now/);
  assert.equal(view({phase: "connecting", failures: 2}).canRetry, true);  // the button must not vanish under the focus
  assert.equal(view({phase: "connecting", hasData: false}).banner, null);
});

test("refused and missing access ask for a new address", () => {
  for (const phase of ["refused", "missing"]) {
    assert.equal(view({phase}).needsAccess, true);
    assert.equal(view({phase}).canRetry, false);
    assert.equal(view({phase}).stale, true);
  }
  assert.equal(view({phase: "demo"}).stale, false);
});

test("model names", () => {
  assert.equal(core.modelLabel("claude-opus-5-6"), "Opus 5.6");
  assert.equal(core.modelLabel("claude-sonnet-5-20260801"), "Sonnet 5");
  assert.equal(core.modelLabel("claude-haiku-4-5-20251001"), "Haiku 4.5");
  assert.equal(core.modelLabel("claude-opus-5-6[1m]"), "Opus 5.6");
  assert.equal(core.modelLabel("my-model"), "my-model");
  assert.equal(core.modelLabel(null), "–");
});

const LIST = [
  session("a", "idle", {name: "Orders", cwd: "/work/shop", model: "claude-opus-5-6", statusSince: 5}),
  session("b", "waiting", {name: "Notes", cwd: "/work/site", statusSince: 1}),
  session("c", "working", {name: "결제 조사", cwd: "/work/shop", statusSince: 1}),
  session("d", "working", {name: null, statusSince: 9}),
  session("e", "ended"),
];
const find = (query, ...statuses) => core.filterSessions(LIST, query, new Set(statuses));

test("search by name, folder, model and status", () => {
  assert.deepEqual(ids(find("ORDERS").visible), ["a"]);
  assert.deepEqual(ids(find("shop").visible), ["c", "a"]);
  assert.deepEqual(ids(find("opus 5.6").visible), ["a"]);
  assert.deepEqual(ids(find("claude-opus").visible), ["a"]);
  assert.deepEqual(ids(find("waiting").visible), ["b"]);
  assert.deepEqual(ids(find("shop  working ").visible), ["c"]);
  assert.deepEqual(ids(find("결제".normalize("NFD")).visible), ["c"]);
  assert.deepEqual(ids(find("null").visible), []);
  assert.equal(find("  ").visible.length, 5);
});

test("status filters, with counts that ignore them", () => {
  const {visible, counts} = find("", "working", "ended");
  assert.deepEqual(ids(visible), ["d", "c", "e"]);
  assert.deepEqual(counts, {waiting: 1, working: 2, idle: 1, ended: 1});
  assert.deepEqual(find("shop", "ended").counts, {waiting: 0, working: 1, idle: 1, ended: 0});
});

const MIXED = [
  session("a", "idle", {name: "code", cwd: "/work/code"}),  // from a server that knows only Claude Code
  session("b", "working", {program: "claude", model: "claude-opus-5-6"}),
  session("c", "waiting", {program: "codex", statusSince: 3}),
  session("d", "ended", {program: "codex"}),
  session("e", "waiting", {program: "agy", statusSince: 2}),
];
const choose = (programs, query = "", ...statuses) => core.filterSessions(MIXED, query, new Set(statuses), programs);

test("the program of a session: a missing or strange one is Claude Code", () => {
  assert.equal(core.programOf({program: "codex"}), "codex");
  for (const program of [undefined, null, "", "toString", "other"]) assert.equal(core.programOf({program}), "claude");
  assert.deepEqual(core.programsIn(MIXED), ["claude", "codex", "agy"]);
  assert.deepEqual(core.programsIn([]), []);
  const {name, logo} = Object.fromEntries(["name", "logo"].map(key => [key, Object.values(core.PROGRAMS).map(p => p[key])]));
  assert.equal(new Set(name).size, 3);
  assert.equal(new Set(logo).size, 3);
});

test("search finds a program by its whole name only", () => {
  assert.deepEqual(ids(choose([], "codex").visible), ["c", "d"]);
  assert.deepEqual(ids(choose([], "Codex waiting").visible), ["c"]);
  assert.deepEqual(ids(choose([], "agy").visible), ["e"]);
  assert.deepEqual(ids(choose([], "antigravity").visible), ["e"]);
  assert.deepEqual(ids(choose([], "claude").visible), ["b", "a"]);
  assert.deepEqual(ids(choose([], " Claude  Code ").visible), ["b", "a"]);
  assert.deepEqual(ids(choose([], "working claude code").visible), ["b"]);
  assert.deepEqual(ids(choose([], "claude codex").visible), []);
  assert.deepEqual(ids(choose([], "code").visible), ["a"]);  // the folder, not all sessions of Codex or Claude Code
});

test("program filter: both kinds of counts say what a filter would show", () => {
  const all = choose([]);
  assert.equal(all.visible.length, 5);
  assert.deepEqual(all.programCounts, {claude: 2, codex: 2, agy: 1});
  const {visible, counts, programCounts} = choose(["codex"], "", "waiting");
  assert.deepEqual(ids(visible), ["c"]);
  assert.deepEqual(counts, {waiting: 1, working: 0, idle: 0, ended: 1});
  assert.deepEqual(programCounts, {claude: 0, codex: 1, agy: 1});
});

test("waiting sessions of hidden programs are counted, whatever the search and the status filter say", () => {
  assert.equal(choose([]).elsewhere, 0);
  assert.equal(choose(["claude"]).elsewhere, 2);
  assert.equal(choose(["codex"]).elsewhere, 1);
  assert.equal(choose(["codex", "agy"]).elsewhere, 0);
  assert.equal(choose(["claude"], "nothing", "ended").elsewhere, 2);
});

test("the saved choice of programs", () => {
  assert.deepEqual(core.parsePrograms('["agy","codex","other","agy"]'), ["codex", "agy"]);
  for (const text of [null, "", "{", "null", '"codex"', "{}", "3", "[null]"]) assert.deepEqual(core.parsePrograms(text), []);
});

test("a choice never empties the page, and all programs are the same as none chosen", () => {
  const claude = MIXED.slice(0, 2), two = MIXED.slice(0, 4);
  assert.deepEqual(core.activePrograms(MIXED, ["codex"]), ["codex"]);
  assert.deepEqual(core.activePrograms(claude, ["codex"]), []);
  assert.deepEqual(core.activePrograms(claude, ["claude"]), []);  // no buttons then, so also no filter
  assert.deepEqual(core.activePrograms(two, ["codex", "agy"]), ["codex"]);
  assert.deepEqual(core.activePrograms([], ["codex"]), []);
  assert.deepEqual(core.toggleProgram(MIXED, [], "codex"), ["codex"]);
  assert.deepEqual(core.toggleProgram(MIXED, ["codex"], "codex"), []);
  assert.deepEqual(core.toggleProgram(MIXED, ["codex"], "agy"), ["codex", "agy"]);
  assert.deepEqual(core.toggleProgram(MIXED, ["codex", "agy"], "claude"), []);  // so that a new program shows up
  assert.deepEqual(core.toggleProgram(two, ["agy"], "claude"), ["claude"]);  // what does not show is not kept
});

test("the snapshot with some programs only", () => {
  const snapshot = {v: 1, sessions: MIXED, subagents: [{id: "x", sessionId: "a"}, {id: "y", sessionId: "c"}],
    messages: [{id: 1, from: "a", to: "b"}, {id: 2, from: "a", to: "c"}, {id: 3, from: null, to: "c"}, {id: 4, from: null, to: null}]};
  assert.equal(core.onlyPrograms(snapshot, []), snapshot);
  const codex = core.onlyPrograms(snapshot, ["codex"]);
  assert.deepEqual(ids(codex.sessions), ["c", "d"]);
  assert.deepEqual(ids(codex.subagents), ["y"]);
  assert.deepEqual(ids(codex.messages), [2, 3]);
  assert.equal(codex.v, 1);
  assert.equal(snapshot.sessions.length, 5);
});

test("versions of each program", () => {
  const claudeVersions = ["2.1.9", "2.1.10"], versions = {claude: claudeVersions, codex: ["0.1"], agy: []};
  assert.deepEqual(core.versionLines({sessions: MIXED, versions, claudeVersions}), ["Claude Code 2.1.9, 2.1.10", "Codex 0.1", "Antigravity –"]);
  assert.deepEqual(core.versionLines({sessions: MIXED.slice(0, 2), claudeVersions}), ["Claude Code 2.1.9, 2.1.10"]);
  assert.deepEqual(core.versionLines({sessions: [], versions: {}, claudeVersions: []}), []);
});

test("order: waiting first, then the latest change, then the id", () => {
  assert.deepEqual(ids(core.sortSessions(LIST)), ["b", "d", "c", "a", "e"]);
  assert.deepEqual(ids(core.sortSessions([session("y", "idle"), session("x", "idle")])), ["x", "y"]);
});

test("moving in the list", () => {
  assert.equal(core.neighbour([], null, 1), null);
  assert.equal(core.neighbour(["a", "b"], null, 1), "a");
  assert.equal(core.neighbour(["a", "b"], "gone", -1), "b");
  assert.equal(core.neighbour(["a", "b"], "a", 1), "b");
  assert.equal(core.neighbour(["a", "b"], "b", 1), "b");
  assert.equal(core.neighbour(["a", "b"], "b", -Infinity), "a");
});

test("subagent keys need session and id", () => {
  assert.notEqual(core.agentKey({sessionId: "a", id: "x"}), core.agentKey({sessionId: "b", id: "x"}));
});

test("unknown values are an en dash, zero is zero", () => {
  for (const f of [core.duration, core.tokens, core.bytes, core.percent, core.clock]) {
    assert.equal(f(null), "–");
    assert.equal(f(undefined), "–");
  }
  assert.equal(core.shortAge(null, NOW), "–");
  assert.equal(core.shortenLeft(null, () => true), "–");
  assert.equal(core.share(null, 5), null);
  assert.equal(core.share(1, 0), null);
  assert.deepEqual([core.duration(0), core.tokens(0), core.bytes(0), core.percent(0)], ["0s", "0", "0 B", "0%"]);
});

test("numbers and times", () => {
  assert.equal(core.duration(-5), "0s");
  assert.equal(core.duration(185 * S), "3m 5s");
  assert.equal(core.duration(2 * H + 14 * M), "2h 14m");
  assert.equal(core.duration(50 * H), "2d 2h");
  assert.equal(core.shortAge(NOW - 135 * M, NOW), "2h");
  assert.equal(core.tokens(999), "999");
  assert.equal(core.tokens(1250), "1.3k");
  assert.equal(core.tokens(99950), "100k");
  assert.equal(core.tokens(999500), "1.00M");
  assert.equal(core.bytes(1.5 * 1024 ** 3), "1.5 GB");
  assert.equal(core.bytes(1023 * 1024 ** 2), "1.0 GB");
  assert.equal(core.percent(0.4), "<1%");
  assert.equal(core.percent(168.2), "168%");
  assert.equal(core.clock(NOW, NOW), "14:30");
  assert.equal(core.clock(NOW - 24 * H, NOW), "14 Jun 14:30");
});

test("folders are cut from the left", () => {
  const max = n => text => Array.from(text).length <= n;
  assert.equal(core.shortenLeft("/work/shop", max(20)), "/work/shop");
  assert.equal(core.shortenLeft("/work/shop/web/src", max(10)), "…/web/src");
  assert.equal(core.shortenLeft("/work/averylongname", max(6)), "…gname");
  assert.equal(core.shortenLeft("/work/데모결제서비스", max(4)), "…서비스");
  assert.equal(core.shortenLeft("/work/x", () => false), "…x");
});

test("only https links", () => {
  assert.equal(core.safeUrl("https://example.com/a"), "https://example.com/a");
  for (const bad of ["http://example.com", "javascript:alert(1)", " JaVaScript:alert(1)", "data:text/html,x", "/a", "", null]) {
    assert.equal(core.safeUrl(bad), null);
  }
});

test("shortcuts stay quiet while typing, with modifiers and on controls", () => {
  const press = (key, place = "page", more = {}) => core.shortcut({key, ...more}, place);
  const actions = {"/": "search", j: "next", k: "previous", Enter: "select", Escape: "clear", " ": "motion", n: "notices", "?": "help"};
  for (const [key, action] of Object.entries(actions)) assert.equal(press(key), action, key);
  assert.equal(press("?", "page", {shiftKey: true}), "help");
  assert.equal(press("x"), null);
  assert.equal(press("j", "field"), null);
  assert.equal(press("Escape", "field"), "clear");
  assert.equal(press("Escape", "field", {isComposing: true}), null);
  for (const key of ["ctrlKey", "altKey", "metaKey"]) assert.equal(press("k", "page", {[key]: true}), null);
  assert.equal(press(" ", "control"), null);
  assert.equal(press("Enter", "control"), null);
  assert.equal(press("j", "control"), "next");
});

test("panel sizes: saved, broken and too large", () => {
  assert.deepEqual(core.parseSizes(null), core.DEFAULT_SIZES);
  assert.deepEqual(core.parseSizes("{broken"), core.DEFAULT_SIZES);
  assert.deepEqual(core.parseSizes('{"list":250,"details":"x"}'), {...core.DEFAULT_SIZES, list: 250});
  const roomy = core.fitSizes(core.DEFAULT_SIZES, 1440, 840);
  assert.deepEqual(roomy, {...core.DEFAULT_SIZES, timeline: 864});
  assert.equal(core.fitSizes(core.DEFAULT_SIZES, 2560, 1300).timeline, 1536);  // a share of the window
  assert.equal(core.parseSizes('{"timeline":560}').timeline, null);  // the default of older versions
  assert.equal(core.parseSizes('{"timeline":700}').timeline, 700);
  for (const [width, height] of [[1024, 640], [760, 390], [800, 2000]]) {
    const fit = core.fitSizes({list: 5000, details: 5000, bottom: 5000, timeline: 5000}, width, height);
    assert.ok(fit.list + fit.details + 250 + 14 <= width);
    assert.ok(fit.bottom + 7 + 200 <= height);
    assert.ok(fit.timeline + 7 + 260 <= width);
    assert.ok(fit.list >= 200 && fit.details >= 240 && fit.bottom >= 110 && fit.timeline >= 220);
  }
  assert.equal(core.fitSizes({list: 1, details: 1, bottom: 1, timeline: 1}, 1440, 840).list, 200);
  assert.deepEqual(core.sizeLimits("list", roomy, 1440, 840), [200, 1440 - 14 - 250 - 372]);
});

test("moving a divider in a small window keeps the other wishes", () => {
  const wanted = {list: 380, details: 400, bottom: 290, timeline: 640};
  const small = core.fitSizes(wanted, 1024, 640);
  assert.ok(small.details < 400);
  assert.deepEqual(core.movedSizes(wanted, small, "timeline", 300), {...wanted, timeline: 300});
  assert.deepEqual(core.movedSizes(wanted, small, "bottom", 200), {...wanted, bottom: 200});
  assert.deepEqual(core.movedSizes(wanted, small, "list", 250), {...wanted, list: 250, details: small.details});
});

test("the list scrolls with most rows, not with the one that moved", () => {
  assert.equal(core.middle([]), 0);
  assert.equal(core.middle([4000, -72, -72, -72]), -72);
  assert.equal(core.middle([72, 72, -300]), 72);
});

test("demo data follows the contract and changes", () => {
  const doc = readFileSync(new URL("../docs/DATA.md", import.meta.url), "utf8");
  const at = NOW, shot = core.demoSnapshot(at);
  const keys = (start, end) => {  // field names of one part of the contract
    let text = doc.slice(doc.indexOf(start) + start.length);
    text = text.slice(0, text.indexOf(end)).replace(/"[^"]*"/g, "").replace(/:\{[^}]*\}|:\[\{[^}]*\}\]/g, "");
    return text.split(",").map(k => k.trim().split(/[:|]/)[0].replace(/\W/g, "")).filter(Boolean).sort();
  };
  const contract = [["sessions", keys("sessions:[{", "}],\n")], ["subagents", keys("subagents:[{", "}],\n")],
                    ["messages", keys("messages:[{", "}],\n")]];
  for (const [name, fields] of contract) {
    for (const item of shot[name]) assert.deepEqual(Object.keys(item).sort(), fields, name);
  }
  for (let i = 0; i < 300; i += 7) {
    const {sessions, messages} = core.demoSnapshot(at + i * S);
    assert.deepEqual(new Set(sessions.map(s => s.status)), new Set(core.STATUSES));
    assert.ok(sessions.every(s => s.statusSince === null || s.statusSince <= at + i * S));
    assert.ok(messages.every((m, n) => m.at <= at + i * S && (!n || messages[n - 1].at < m.at)));
  }
  assert.notDeepEqual(core.demoSnapshot(at + 60 * S).sessions.map(s => s.status), shot.sessions.map(s => s.status));
  assert.equal(new Set(shot.subagents.map(core.agentKey)).size, shot.subagents.length);
  assert.ok(new Set(shot.subagents.map(a => a.id)).size < shot.subagents.length);
  assert.deepEqual(core.programsIn(shot.sessions), Object.keys(core.PROGRAMS));
  assert.equal(core.versionLines(shot).length, 3);
});

test("the demo shows every program in every state, and soon a change", () => {
  const programs = Object.keys(core.PROGRAMS), events = {arrival: [], departure: [], codex: [], agy: []};
  const seen = Object.fromEntries(programs.map(program => [program, new Set()]));
  let before = null;
  for (let i = 0; i < 1800; i++) {
    const {sessions} = core.demoSnapshot(NOW + i * S), states = new Map(sessions.map(s => [s.id, s.status]));
    for (const program of programs) {
      const own = sessions.filter(s => s.program === program).map(s => s.status);
      for (const status of own) seen[program].add(status);
      assert.ok(["waiting", "working", "ended"].every(status => own.includes(status)), `${program} at ${i} s`);
    }
    if (before) {
      if ([...states.keys()].some(id => !before.has(id))) events.arrival.push(i);
      if ([...before.keys()].some(id => !states.has(id))) events.departure.push(i);
      for (const s of sessions) if (before.has(s.id) && before.get(s.id) !== s.status) events[s.program]?.push(i);
    }
    before = states;
  }
  for (const program of programs) assert.equal(seen[program].size, core.STATUSES.length, program);
  const longest = times => Math.max(...times.map((at, n) => at - (times[n - 1] ?? 0)));
  assert.ok(longest(events.arrival) <= 24 && longest(events.departure) <= 24);
  assert.ok(longest([...events.codex, ...events.agy].sort((a, b) => a - b)) <= 40);
});

test("the demo tells no more than each program does", () => {
  for (let i = 0; i < 3600; i += 7) {
    const {sessions, subagents, messages, versions} = core.demoSnapshot(NOW + i * S);
    const program = Object.fromEntries(sessions.map(s => [s.id, s.program]));
    for (const s of sessions) {
      const running = s.status !== "ended";
      if (!running) assert.deepEqual([s.pid, s.cpuPct, s.memBytes, s.tool, s.statusDetail], [null, null, null, null, null], s.id);
      if (s.status === "idle") assert.equal(s.tool, null, s.id);
      if (s.pid === null) assert.deepEqual([s.cpuPct, s.memBytes], [null, null], s.id);
      if (s.program !== "claude") assert.deepEqual(s.prs, [], s.id);
      assert.equal(s.version, s.program === "agy" && !running ? null : versions[s.program][0], s.id);
      if (s.tool) assert.ok(s.tool.startedAt >= s.statusSince && s.tool.startedAt <= NOW + i * S, `${s.id} tool at ${i} s`);
    }
    for (const {from, to} of messages) assert.deepEqual([program[from], program[to]], ["claude", "claude"]);
    assert.equal(new Set(messages.map(m => m.text)).size, messages.length);
    for (const a of subagents) {
      assert.ok(a.workflow === null || program[a.sessionId] !== "codex", a.id);
      if (a.status === "running") assert.ok(a.startedAt >= sessions.find(s => s.id === a.sessionId).statusSince, `${a.id} at ${i} s`);
    }
  }
});

test("the page keeps the security rules", () => {
  assert.doesNotMatch(page, /innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function/);
  const markup = page.replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/g, "");
  assert.doesNotMatch(markup, /\sstyle=|\son\w+=/);
  for (const tag of page.match(/<(script|style)\b[^>]*>/g)) {
    assert.match(tag, /nonce="__NONCE__"/);
  }
  assert.doesNotMatch(markup, /(src|href)="(?!data:)/);
});
