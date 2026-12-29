// Run with: node --test tests/graph.test.mjs
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {performance} from "node:perf_hooks";
import {test} from "node:test";
import vm from "node:vm";

const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const block = page.match(/<script id="core"[^>]*>([\s\S]*?)<\/script>/)[1];
vm.runInThisContext(block);
const core = globalThis.ArrakeenCore;
const FORCES = core.DEFAULT_FORCES;

// ---------- synthetic data ----------

function randomFrom(seed) {  // mulberry32
  return () => {
    seed = seed + 0x6D2B79F5 | 0;
    let t = Math.imul(seed ^ seed >>> 15, 1 | seed);
    t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
    return ((t ^ t >>> 14) >>> 0) / 4294967296;
  };
}

const WORDS = ["orders", "invoice export", "docs", "flaky login test", "search index", "release notes",
               "a long session name about moving the checkout into one page", "결제 오류 조사", "ci", "load test plan"];

function synthetic(count, {linked = false, agents = 0, seed = 1} = {}) {
  const random = randomFrom(seed * 1000 + count), pick = n => Math.floor(random() * n);
  const statuses = ["working", "waiting", "idle", "idle", "ended", "ended"];
  const sessions = Array.from({length: count}, (_, i) => ({
    id: `s${i}`, name: `${WORDS[pick(WORDS.length)]} ${i}`, status: statuses[pick(statuses.length)],
    contextTokens: pick(900000), outputTokens60m: pick(200000)}));
  const messages = !linked ? [] : Array.from({length: count * 3}, (_, i) => {
    const from = pick(count);  // most sessions write to a few partners, some to anyone
    return {id: `m${i}`, from: `s${from}`, to: `s${random() < 0.7 ? Math.floor(from / 5) : pick(count)}`};
  });
  const subagents = Array.from({length: agents}, (_, i) =>
    ({id: `a${i}`, sessionId: `s${pick(count)}`, name: `Look at part ${i}`, status: ["running", "done"][pick(2)]}));
  return {sessions, messages, subagents};
}

const measure = text => {  // about the widths of a 12 px bold sans-serif font
  let width = 0;
  for (const letter of text) width += letter > "\u1100" ? 12 : 7;
  return width;
};

function settled(data, {seed = 1, forces = FORCES, api = core} = {}) {
  const graph = api.createGraph(seed);
  api.syncGraph(graph, data);
  api.heatAll(graph, 1);
  const steps = api.settleGraph(graph, forces);
  api.stepFades(graph, true);
  return {graph, steps};
}

// ---------- the audit: it computes everything again and does not trust the placement ----------

const apart = (a, b) => a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top;
const touches = (label, node) => Math.hypot(Math.max(label.left, Math.min(node.x, label.right)) - node.x,
  Math.max(label.top, Math.min(node.y, label.bottom)) - node.y) < node.r;

const covers = (label, node) => node.badge && touches({...label, left: label.left + 1, right: label.right - 1, top: label.top + 3},  // the letters in the box
  {x: node.x + node.badge.dx, y: node.y + node.badge.dy, r: node.badge.r});

function auditScene(scene, width, height, marks = true) {
  const labels = [...scene.labels.values()];
  let overlaps = 0;
  labels.forEach((label, i) => {
    overlaps += labels.slice(0, i).filter(other => !apart(label, other)).length;
    overlaps += scene.nodes.filter(node => touches(label, node) || (marks && covers(label, node))).length;
    assert.ok(label.left >= 0 && label.top >= 0 && label.right <= width && label.bottom <= height, "label outside");
    assert.ok(label.right - label.left >= measure(label.name), "label narrower than its text");
  });
  return overlaps;
}

const LEGIBLE = 0.5;  // a default view below this zoom would hide a layout that sprawls
function audit(graph, width, height, api = core, legible = LEGIBLE) {
  const fit = api.fitView([...graph.nodes.values()], width, height);
  const view = fit.k >= legible ? fit : {x: width / 2, y: height / 2, k: legible};
  const scene = api.graphScene(graph, view, width, height, measure);
  const atEdge = scene.nodes.filter(node => Math.min(node.x, node.y, width - node.x, height - node.y) < 24).length;
  let collisions = 0;
  scene.nodes.forEach((a, i) => {
    for (const b of scene.nodes.slice(0, i)) collisions += Math.hypot(a.x - b.x, a.y - b.y) < a.r + b.r;
  });
  const sessions = new Set(graph.sessions.map(node => node.key));
  return {atEdge, overlaps: auditScene(scene, width, height), collisions, zoom: fit.k,
          hidden: scene.hidden.filter(key => sessions.has(key)).length};
}

const SIZES = [[750, 600], [1100, 700]];
const KINDS = [["plain", {}], ["links", {linked: true}], ["subagents", {agents: 2}], ["links and subagents", {linked: true, agents: 2}]];
const SEEDS = [1, 2, 3, 4];

for (const count of [5, 35, 100]) {
  test(`${count} sessions: nothing at the edges, no overlapping labels`, () => {
    for (const [kind, options] of KINDS) {
      for (const [width, height] of SIZES) {
        const total = {atEdge: 0, overlaps: 0, collisions: 0}, hidden = [], zooms = [], times = [];
        for (const seed of SEEDS) {
          const data = synthetic(count, {...options, agents: (options.agents ?? 0) * count, seed});
          const from = performance.now();
          const {graph, steps} = settled(data, {seed});
          times.push(performance.now() - from);
          const result = audit(graph, width, height);
          for (const key of Object.keys(total)) total[key] += result[key];
          hidden.push(result.hidden);
          zooms.push(result.zoom);
          assert.ok(steps < 300, `${steps} steps`);
        }
        console.log(`${count} ${kind}, ${width}x${height}: at edge ${total.atEdge}, overlaps ${total.overlaps}, `
          + `node collisions ${total.collisions}, hidden names ${hidden}, zoom ${zooms.map(z => z.toFixed(2))}, `
          + `slowest layout ${Math.round(Math.max(...times))} ms`);
        assert.deepEqual(total, {atEdge: 0, overlaps: 0, collisions: 0});
        assert.ok(Math.min(...zooms) >= LEGIBLE);
        if (count <= 35) assert.deepEqual(hidden, SEEDS.map(() => 0));
      }
    }
  });
}

// The panel with default sizes in a laptop window. Many sessions do not fit there with all their names.
test("a small panel: nothing at the edges, and the known limits of names and zoom", () => {
  for (const [count, minZoom, maxHidden] of [[5, 1, 0], [35, 0.5, 14], [100, 0.33, 85]]) {
    for (const [kind, options] of KINDS) {
      for (const seed of SEEDS) {
        const {graph} = settled(synthetic(count, {...options, agents: (options.agents ?? 0) * count, seed}), {seed});
        const {zoom, hidden, ...rest} = audit(graph, 750, 420, core, minZoom);
        assert.deepEqual(rest, {atEdge: 0, overlaps: 0, collisions: 0}, `${count} ${kind}, seed ${seed}`);
        assert.ok(zoom >= minZoom && hidden <= maxHidden, `${count} ${kind}, seed ${seed}: zoom ${zoom}, ${hidden} hidden`);
      }
    }
  }
});

test("35 sessions keep all names, for many more seeds", () => {
  for (let seed = 10; seed < 40; seed++) {
    const {graph} = settled(synthetic(35, {linked: seed % 2 === 0, agents: seed % 3 * 35, seed}), {seed});
    assert.deepEqual({...audit(graph, 750, 600), zoom: 0}, {atEdge: 0, overlaps: 0, collisions: 0, zoom: 0, hidden: 0}, `seed ${seed}`);
  }
});

test("without the repulsion cutoff the audit fails", () => {
  const cutoff = "const near = 1 - distance / forces.distance;", grid = "Math.max(forces.distance, ROOM_X";
  assert.ok(block.includes(cutoff) && block.includes(grid));
  const endless = vm.runInNewContext(block.replace(cutoff, "const near = Math.sqrt(40 / (distance + 40));").replace(grid, "Math.max(1e6, ROOM_X")
    + "\nglobalThis.ArrakeenCore");
  for (const count of [35, 100]) {
    const {graph} = settled(synthetic(count), {api: endless});
    const result = audit(graph, 750, 600, endless);
    console.log(`${count} without cutoff: at edge or outside ${result.atEdge}, zoom ${result.zoom.toFixed(2)}`);
    if (count === 100) assert.ok(result.atEdge > 0, "the audit did not notice the missing cutoff");
  }
});

test("repulsion ends at the cutoff with zero force and zero slope", () => {
  const {distance} = FORCES;
  assert.equal(distance, 250);
  assert.equal(core.repulsion(distance, FORCES), 0);
  assert.equal(core.repulsion(distance * 3, FORCES), 0);
  assert.ok(core.repulsion(0, FORCES) > core.repulsion(100, FORCES) && core.repulsion(100, FORCES) > 0);
  const slope = h => (core.repulsion(distance, FORCES) - core.repulsion(distance - h, FORCES)) / h;
  assert.ok(Math.abs(slope(1)) < 1e-3 && Math.abs(slope(0.01)) < 1e-5);
  assert.ok(Math.abs(slope(0.01)) < Math.abs(slope(1)) / 50, "the slope goes to zero");
});

const places = graph => new Map(graph.sessions.map(node => [node.key, [node.x, node.y]]));
const moves = (before, graph) => graph.sessions.filter(node => before.has(node.key))
  .map(node => Math.hypot(node.x - before.get(node.key)[0], node.y - before.get(node.key)[1])).sort((a, b) => a - b);

test("nodes in the same place part without NaN, always in the same way", () => {
  const run = () => {
    const {graph} = settled(synthetic(20, {linked: true, agents: 20}));
    for (const node of graph.sessions) node.x = node.y = 0;
    core.heatAll(graph, 1);
    core.settleGraph(graph, FORCES);
    return graph;
  };
  const graph = run();
  assert.ok([...graph.nodes.values()].every(node => Number.isFinite(node.x) && Number.isFinite(node.y)));
  assert.ok(graph.sessions.every((a, i) => graph.sessions.slice(0, i).every(b => Math.hypot(a.x - b.x, a.y - b.y) > a.r + b.r)));
  assert.deepEqual(places(run()), places(graph));
});

test("the same data gives the same layout in any order; another seed gives another one", () => {
  const data = synthetic(35, {linked: true, agents: 70});
  const mixed = Object.fromEntries(Object.entries(data).map(([key, items]) => [key, [...items].reverse()]));
  const {graph} = settled(data);
  assert.deepEqual(places(settled(mixed).graph), places(graph));
  assert.deepEqual([...settled(mixed).graph.agents].map(a => a.slot), graph.agents.map(a => a.slot));
  assert.notDeepEqual(places(settled(data, {seed: 2}).graph), places(graph));
  assert.doesNotMatch(block.slice(block.indexOf("session graph: forces"), block.indexOf("----- demo")), /Math\.random|document|window/);
});

test("a new session hardly moves the others", () => {
  let worst = 0, steps = 0;
  for (const seed of [1, 2, 3, 4, 5, 6]) {
    const data = synthetic(35, {linked: seed % 2 === 0, agents: 35, seed}), {graph} = settled(data, {seed});
    const before = places(graph);
    data.sessions.push({id: "new", name: "a new one", status: "working", contextTokens: 1000, outputTokens60m: 0});
    if (seed % 2 === 0) data.messages.push({from: "new", to: "s3"});
    assert.equal(core.syncGraph(graph, data), true);
    assert.deepEqual(moves(before, graph).at(-1), 0, "others jump at once");
    steps = Math.max(steps, core.settleGraph(graph, FORCES));
    const moved = moves(before, graph);
    assert.ok(moved[17] < 2, `median ${moved[17]}`);
    worst = Math.max(worst, moved.at(-1));
    const added = graph.nodes.get("new");
    const others = graph.sessions.filter(node => node !== added);
    assert.ok(Math.hypot(added.x, added.y) <= Math.max(...others.map(node => Math.hypot(node.x, node.y))) + 60, "not near the center");
    const result = audit(graph, 750, 600);
    assert.deepEqual([result.atEdge, result.overlaps, result.collisions], [0, 0, 0]);
  }
  console.log(`one more session: the others move at most ${worst.toFixed(1)} px, rest after ${steps} steps`);
  assert.ok(worst < 25);
});

test("other sizes, statuses, messages and subagents leave the layout cold", () => {
  const data = synthetic(35, {linked: true, agents: 35}), {graph} = settled(data), before = places(graph);
  for (const session of data.sessions) Object.assign(session, {status: "waiting", contextTokens: 900000});
  data.messages.push({from: "s1", to: "s30"}, {from: "s30", to: "s1"});
  data.subagents.push({id: "late", sessionId: "s1", name: "late", status: "running"});
  core.syncGraph(graph, data);
  assert.equal(core.isWarm(graph), false);
  assert.deepEqual(places(graph), before);
  const {atEdge, overlaps, collisions} = audit(graph, 750, 600);
  assert.deepEqual([atEdge, overlaps, collisions], [0, 0, 0]);
});

test("a missing session fades, then goes; one that returns stays where it was", () => {
  const data = synthetic(5, {agents: 5}), {graph} = settled(data), node = graph.nodes.get("s0"), {x} = node;
  const less = {...data, sessions: data.sessions.slice(1)};
  core.syncGraph(graph, less);
  core.stepFades(graph);
  assert.ok(node.fade > 0 && node.fade < 1 && core.isFading(graph) && !core.isWarm(graph));
  core.syncGraph(graph, data);
  core.stepFades(graph);
  assert.equal(graph.nodes.get("s0"), node);
  assert.equal(node.x, x);
  core.syncGraph(graph, less);
  for (let i = 0; i < 50; i++) core.stepFades(graph);
  assert.ok(graph.nodes.has("s0"), "blowing away takes its time");
  for (let i = 0; i < 60; i++) core.stepFades(graph);
  assert.ok(!graph.nodes.has("s0") && !core.isFading(graph));
});

test("single sessions come and go with a show, a new set of data does not", () => {
  const data = synthetic(12, {agents: 12}), {graph} = settled(data);
  const shown = () => [...graph.nodes.values()].filter(node => node.show && node.agent === null).map(node => node.key);
  assert.deepEqual(shown(), []);
  core.syncGraph(graph, {...data, sessions: data.sessions.slice(1)});
  assert.deepEqual(shown(), ["s0"]);
  for (const node of graph.nodes.values()) if (node.agent !== null && node.leaving) assert.ok(node.session !== "s0" || node.show);
  core.stepFades(graph, true);
  core.syncGraph(graph, data);
  assert.deepEqual(shown(), ["s0"]);
  for (let i = 0; i < 101; i++) core.stepFades(graph);
  assert.deepEqual(shown(), []);
  core.syncGraph(graph, {...data, sessions: data.sessions.slice(6)});
  assert.deepEqual(shown(), []);
});

test("another choice of programs fades without a show, and hidden sessions come back to their places", () => {
  const all = synthetic(20, {linked: true, agents: 20}), {graph} = settled(all), ids = all.sessions.map(s => s.id);
  const choose = count => {  // the first ones stay
    core.syncGraph(graph, {...all, sessions: all.sessions.slice(0, count)}, new Set(ids.slice(count)));
    assert.ok([...graph.nodes.values()].every(node => !node.show));
    for (let i = 0; i < 25; i++) core.stepFades(graph);
    assert.equal(graph.sessions.length, count);
  };
  core.pinNode(graph.nodes.get("s9"));
  const everything = () => [...graph.nodes.values()].map(({key, x, y, pinned, slot}) => [key, x, y, pinned, slot]).sort();
  const before = everything();
  choose(5);
  assert.equal(graph.nodes.size, 5 + graph.agents.length);
  choose(3);  // a new snapshot or another choice, while others are hidden
  choose(20);
  assert.deepEqual(everything(), before);
  assert.equal(core.isWarm(graph), false);
  assert.equal(graph.parked.size, 0);

  choose(5);
  const {x, y} = graph.parked.get("s9"), place = graph.parked.get("s12");
  Object.assign(graph.nodes.get("s2"), {x: place.x, y: place.y});  // dragged into the place of a hidden one
  choose(20);
  core.settleGraph(graph, FORCES);
  assert.deepEqual([graph.nodes.get("s9").x, graph.nodes.get("s9").y], [x, y], "a pinned one stays");
  assert.equal(audit(graph, 750, 600).collisions, 0);

  choose(5);
  all.sessions.splice(12, 1);  // it ends while it is hidden
  ids.splice(12, 1);
  choose(5);
  assert.ok(!graph.parked.has("s12"));
  all.sessions.push({id: "late", name: "late", status: "idle"});
  ids.push("late");
  choose(5);
  choose(20);  // also without a show: it is new only here
});

test("the mark of a program touches its node and leaves its sign and its name free, at every zoom", () => {
  for (let r = 3.5; r < 80; r += 0.5) {
    const {dx, dy, r: size} = core.badgePlace(r), away = Math.hypot(dx, dy);
    assert.ok(away < r + size && away - size > 0.4 * r, `radius ${r}`);
    assert.ok(dx + size < r + 4.5, `radius ${r}`);  // with its line; the letters of a name beside the node start at r + 5 or later
    const node = {key: "a", x: 300, y: 300, r, reach: r, name: "orders", word: "Idle", rank: 1, badge: core.badgePlace(r)};
    const {labels} = core.placeLabels([node], 600, 600, measure);
    assert.ok(!covers(labels.get("a"), node), `radius ${r}`);
  }
});

test("a pinned node stays until it is freed", () => {
  const {graph} = settled(synthetic(35)), node = graph.nodes.get("s3");
  core.dragNode(graph, node, 400, 300);
  core.pinNode(node);
  core.heatAll(graph, 1);
  core.settleGraph(graph, FORCES);
  assert.deepEqual([node.x, node.y], [400, 300]);
  core.freeNode(graph, node);
  core.settleGraph(graph, FORCES);
  assert.ok(Math.hypot(node.x, node.y) < 480);
  const agent = settled(synthetic(5, {agents: 5})).graph;
  const [small] = agent.agents, parent = agent.nodes.get(small.session);
  core.dragNode(agent, small, parent.x + 90, parent.y);
  core.pinNode(small);
  core.dragNode(agent, parent, 10, 20);
  assert.deepEqual([small.x, small.y], [100, 20]);
});

test("sessions float around their places and never wander off", () => {
  const {graph} = settled(synthetic(35, {linked: true, agents: 35})), home = places(graph), view = core.fitView([...graph.nodes.values()], 750, 600);
  let farthest = 0, fastest = 0, last = home;
  for (let i = 1; i <= 60 * 600; i++) {  // ten minutes
    core.floatGraph(graph, i / 60, 1);
    if (i % 60 === 0) {
      core.trailAgents(graph);
      farthest = Math.max(farthest, moves(home, graph).at(-1));
      fastest = Math.max(fastest, moves(last, graph).at(-1));
      last = places(graph);
    }
  }
  assert.ok(farthest > 3 && farthest < 7.2, `${farthest} px`);
  assert.ok(fastest < 8, `${fastest} px in a second`);
  const memory = new Map(), beside = () => {
    const {nodes, labels} = core.graphScene(graph, view, 750, 600, measure, {}, memory), at = new Map(nodes.map(node => [node.key, node]));
    return [...labels].map(([key, l]) => [key, l.name, l.left - at.get(key).x, l.top - at.get(key).y]);
  };
  beside();
  const names = beside();
  for (let i = 0; i < 600; i++) {
    core.floatGraph(graph, 700 + i / 10, 1);
    core.trailAgents(graph);
    beside().forEach(([key, name, dx, dy], j) => {
      const [oldKey, oldName, oldX, oldY] = names[j];
      assert.deepEqual([key, name], [oldKey, oldName]);
      assert.ok(Math.abs(dx - oldX) + Math.abs(dy - oldY) < 1e-6, "a caption floats with its node");
    });
  }
  for (let i = 0; i < 5; i++) core.floatGraph(graph, 700, 0);  // the slider at zero
  assert.ok(moves(home, graph).at(-1) < 1e-6, "back at the places");
});

test("partners follow a dragged node, and it comes back when it is let go", () => {
  const sessions = ["a", "b", "c", "d"].map(id => ({id, name: id, status: "idle", contextTokens: 0, outputTokens60m: 0}));
  const {graph} = settled({sessions, messages: [{from: "a", to: "b"}], subagents: [{id: "x", sessionId: "a", name: "x", status: "running"}]});
  const node = graph.nodes.get("a"), partner = graph.nodes.get("b"), agent = graph.agents[0], from = {x: node.x, y: node.y};
  const gap = () => Math.hypot(node.x - partner.x, node.y - partner.y);
  core.trailAgents(graph);
  for (let i = 1; i <= 60; i++) {
    core.dragNode(graph, node, from.x + 8 * i, from.y);
    core.stepGraph(graph, FORCES);
    core.trailAgents(graph);
    if (i === 30) assert.ok(core.isTrailing(graph) && agent.x < node.x + agent.dx - 5, "the subagent trails");
  }
  for (let i = 0; i < 60; i++) { core.dragNode(graph, node, from.x + 480, from.y); core.stepGraph(graph, FORCES); }
  assert.ok(gap() < 330, `the partner is ${gap()} px behind`);
  core.freeNode(graph, node);
  core.settleGraph(graph, FORCES);
  for (let i = 0; i < 200; i++) core.trailAgents(graph);
  assert.ok(!node.pinned && Math.hypot(node.x, node.y) < 250, "it came back");
  assert.ok(!core.isTrailing(graph) && Math.abs(agent.x - node.x - agent.dx) < 0.1, "the subagent caught up");
});

test("every position of the sliders gives a finite layout that comes to rest", () => {
  const extremes = Object.entries(core.FORCES).flatMap(([key, {min, max}]) => [min, max].map(value => ({...FORCES, [key]: value})));
  const all = pick => Object.fromEntries(Object.entries(core.FORCES).map(([key, force]) => [key, force[pick]]));
  for (const forces of [...extremes, all("min"), all("max")]) {
    const {graph, steps} = settled(synthetic(35, {linked: true, agents: 35}), {forces});
    assert.ok(steps < 300);
    assert.ok(graph.sessions.every(node => Math.hypot(node.x, node.y) < 3000), JSON.stringify(forces));
  }
  assert.deepEqual(core.parseForces("{broken"), FORCES);
  assert.deepEqual(core.parseForces('{"repulsion":1e9,"center":"x"}'), {...FORCES, repulsion: 20});
});

test("sizes grow slowly and have a limit", () => {
  const steps = [0, 1, 5, 50, 1000].map(n => core.nodeRadius(n, n * 1e5, n * 1e5));
  steps.forEach((r, i) => assert.ok(r >= 11 && r < 20 && (!i || r > steps[i - 1])));
  assert.equal(core.nodeRadius(0, null, null), 11);
});

test("links count per direction and leave out unknown sessions", () => {
  const sessions = [{id: "a"}, {id: "b"}];
  const messages = [["a", "b"], ["a", "b"], ["b", "a"], ["a", "a"], [null, "a"], ["x", "a"]].map(([from, to]) => ({from, to}));
  assert.deepEqual(core.graphLinks(sessions, messages).map(l => [l.from, l.to, l.count]), [["a", "b", 2], ["b", "a", 1]]);
  const there = core.linkCurve({x: 0, y: 0, r: 5}, {x: 100, y: 0, r: 5}), back = core.linkCurve({x: 100, y: 0, r: 5}, {x: 0, y: 0, r: 5});
  assert.ok(there.at(0.5).y * back.at(0.5).y < 0, "both directions can be seen");
});

test("an arrow ends before the mark of the program", () => {
  let near = 0;
  for (const r of [4, 11, 20, 60]) {
    for (let angle = 0; angle < 2 * Math.PI; angle += 0.05) {
      const badge = core.badgePlace(r), a = {x: 500 * Math.cos(angle), y: 500 * Math.sin(angle), r}, b = {x: 0, y: 0, r, badge};
      const {end: {x, y, ux, uy}} = core.linkCurve(a, b), plain = core.linkCurve(a, {...b, badge: null}).end;
      for (const [along, aside] of [[-2, 0], [6, 3.2], [6, -3.2]]) {  // the corners of its head
        const away = Math.hypot(x + along * ux - aside * uy - badge.dx, y + along * uy + aside * ux - badge.dy);
        assert.ok(away > badge.r + 0.5, `radius ${r}, angle ${angle}`);
      }
      assert.ok(Math.hypot(x, y) >= r + 4 - 1e-9 && Math.hypot(x, y) < Math.hypot(badge.dx, badge.dy) + badge.r + 5);
      if (Math.hypot(x - plain.x, y - plain.y) > 1e-9) near++;
    }
  }
  assert.ok(near > 20 && near < 200, `${near} of 504 arrows are shorter`);
});

test("labels hold still when asked again, and while nodes move a little", () => {
  const {graph} = settled(synthetic(100, {linked: true, agents: 200})), memory = new Map();
  const view = core.fitView([...graph.nodes.values()], 750, 600);
  const scene = (v = view, focus = {}) => core.graphScene(graph, v, 750, 600, measure, focus, memory);
  const first = scene(), summary = s => [...s.labels].map(([key, l]) => [key, l.name, l.place]).sort();
  assert.deepEqual(summary(scene()), summary(first));
  let changes = 0;
  for (let i = 0; i < 60; i++) {  // tremble by up to half a pixel
    const before = new Set(scene().labels.keys());
    for (const node of graph.sessions) { node.x += Math.sin(i * 7 + node.r * 100) / 2; node.y += Math.cos(i * 5 + node.r * 90) / 2; }
    const after = scene();
    assert.equal(auditScene(after, 750, 600), 0);
    changes += [...after.labels.keys()].filter(key => !before.has(key)).length;
  }
  console.log(`names that came back in 60 trembling frames: ${changes}`);
  assert.ok(changes <= 30);
});

test("hover and selection reveal hidden names; a look leaves the others in place", () => {
  const {graph} = settled(synthetic(100, {linked: true, agents: 200})), memory = new Map();
  const view = core.fitView([...graph.nodes.values()], 750, 600);
  const scene = focus => core.graphScene(graph, view, 750, 600, measure, focus, memory);
  const before = scene({}), hidden = before.hidden.filter(key => graph.sessions.some(node => node.key === key));
  const gaps = [];
  assert.ok(hidden.length > 0);
  for (const key of hidden) {
    for (const focus of [{hovered: key}, {hovered: key, selected: key === "s1" ? "s2" : "s1"}]) {
      const now = scene(focus);
      assert.ok(now.labels.has(key), key);
      const label = now.labels.get(key), node = now.nodes.find(node => node.key === key);
      gaps.push(Math.hypot(Math.max(label.left - node.x, node.x - label.right, 0),
        Math.max(label.top - node.y, node.y - label.bottom, 0)) - node.r);
      assert.equal(auditScene(now, 750, 600, false), 0);  // without free space it may cover the mark of a program
    }
  }
  gaps.sort((a, b) => a - b);  // a name that lands far away gets a line to its node
  console.log(`revealed names: ${Math.round(gaps[gaps.length >> 1])} px from the node in the median, ${Math.round(gaps.at(-1))} at most`);
  assert.ok(gaps[gaps.length >> 1] < 160 && gaps.at(-1) < 280);  // nothing makes room for them
  assert.deepEqual([...scene({}).labels.keys()].sort(), [...before.labels.keys()].sort());
  const close = core.zoomAt(view, 375, 300, 3.5 / view.k), zoomed = core.graphScene(graph, close, 750, 600, measure);
  assert.ok(zoomed.labels.size > 0);
  assert.deepEqual(zoomed.hidden.filter(key => graph.sessions.some(node => node.key === key)), []);
});

test("hovering or selecting moves no caption that is shown", () => {
  for (const [count, agents] of [[10, 7], [20, 4], [100, 200]]) {
    const {graph} = settled(synthetic(count, {linked: true, agents})), view = core.fitView([...graph.nodes.values()], 750, 600), memory = new Map();
    const scene = focus => core.graphScene(graph, view, 750, 600, measure, focus, memory);
    scene({});
    const before = scene({});
    for (const node of graph.sessions) {
      for (const focus of [{hovered: node.key}, {selected: node.key}, {}]) {
        const now = scene(focus);
        for (const [key, old] of before.labels) {
          const {left, top, name, word} = now.labels.get(key) ?? {};
          assert.deepEqual({left, top, name, word}, {left: old.left, top: old.top, name: old.name, word: old.word}, `${key} for ${JSON.stringify(focus)}`);
        }
      }
    }
  }
});

test("the layout takes the shape of the panel, and each name stands nearest to its own session", () => {
  const NOW = Date.UTC(2026, 11, 29, 14), ratio = [];
  for (const [width, height] of [[844, 228], [750, 587], [590, 407], [410, 387], [390, 475]]) {
    let cut = 0;
    for (let i = 0; i < 20; i++) {
      const graph = core.createGraph(), snapshot = core.demoSnapshot(NOW + i * 37000);
      graph.shape = core.panelShape(width, height);
      core.syncGraph(graph, snapshot);
      core.settleGraph(graph, FORCES);
      core.stepFades(graph, true);
      const view = core.fitView([...graph.nodes.values()], width, height);
      const {nodes, labels} = core.graphScene(graph, view, width, height, text => 0.85 * measure(text));
      const gap = (label, node) => Math.hypot(Math.max(label.left - node.x, node.x - label.right, 0), Math.max(label.top - node.y, node.y - label.bottom, 0)) - node.r;
      for (const node of nodes) {
        const label = labels.get(node.key);
        if (!label) { assert.ok(node.extra, `${node.name} has no name at ${width}x${height}`); continue; }
        if (!node.extra && label.name !== node.name) cut++;
        for (const other of nodes) if (!other.extra && other.session !== node.session) assert.ok(gap(label, node) <= gap(label, other) + 1e-6, `${node.name} at ${other.name}`);
        for (const [key, name] of node.extra ? labels : []) {  // the line under a name is for its state
          if (graph.nodes.get(key).agent === null && key !== node.session) assert.ok(apart(label, {...name, bottom: name.top + 29}), `${node.name} under ${name.name}`);
        }
        if (node.badge && label.align === "left" && label.left > node.x + node.r) assert.ok(label.left - node.x >= node.badge.dx + node.badge.r + 3 - 1e-6, "room beside the mark");
      }
      if (!i) {
        const all = axis => graph.sessions.map(node => node[axis]), size = values => Math.max(...values) - Math.min(...values);
        ratio.push(size(all("x")) / size(all("y")));
      }
    }
    assert.ok(cut / 20 < 4, `${cut / 20} names cut at ${width}x${height}`);
  }
  assert.ok(ratio[0] > 1.8 * ratio[1] && ratio.at(-1) < 0.8 * ratio[1], ratio.join());
  assert.equal(core.panelShape(750, 587), 1);
  assert.equal(core.panelShape(0, 0), 1);  // not laid out yet
});

test("where only one name fits, the waiting session has it, also when the other was there first", () => {
  const node = (key, y, rank) => ({key, x: 10, y, r: 8, reach: 8, name: "name " + key, word: null, rank});
  const memory = new Map(), place = nodes => [...core.placeLabels(nodes, 72, 48, measure, memory).labels.keys()];
  assert.deepEqual(place([node("a", 20, 5)]), ["a"]);
  assert.deepEqual(place([node("a", 20, 5), node("b", 28, 2)]), ["b"]);
});

test("zoom keeps the point under the cursor; fit and reveal", () => {
  const view = {x: 40, y: 30, k: 0.8}, next = core.zoomAt(view, 200, 100, 1.5);
  const a = core.toWorld(view, 200, 100), b = core.toWorld(next, 200, 100);
  assert.ok(Math.abs(a.x - b.x) < 1e-9 && Math.abs(a.y - b.y) < 1e-9);
  assert.equal(core.zoomAt(view, 0, 0, 1e9).k, 4);
  const node = {x: 1000, y: 0, r: 10};
  const shown = core.revealView(view, node, 750, 600);
  assert.equal(shown.k, view.k);
  assert.ok(node.x * shown.k + shown.x <= 690 && node.y * shown.k + shown.y >= 60);
  assert.equal(core.revealView(shown, node, 750, 600), shown);
  for (const nodes of [[], [node], [node, {...node, x: -1000}]]) {
    const fit = core.fitView(nodes, 250, 150);
    assert.ok(Object.values(fit).every(Number.isFinite));
    for (const n of nodes) assert.ok(n.x * fit.k + fit.x > 24 && n.x * fit.k + fit.x < 226);
  }
});

test("hit test finds the closest node, also a little beside it", () => {
  const nodes = [{key: "a", x: 0, y: 0, r: 15}, {key: "b", x: 40, y: 0, r: 6}];
  assert.equal(core.hitNode(nodes, 3, 3, 1).key, "a");
  assert.equal(core.hitNode(nodes, 32, 0, 1).key, "b");
  assert.equal(core.hitNode(nodes, 0, 30, 1), null);
});

test("the mark of the program belongs to its session, at every zoom", () => {
  const session = {key: "a", agent: null, x: 0, y: 0, r: 15}, other = {key: "b", agent: "x", x: 26, y: 26, r: 6};
  for (const k of [0.3, 0.9, 1.2, 1.9, 4]) {
    const {dx, dy, r} = core.badgePlace(session.r * k), edge = share => (dx + r * share * Math.SQRT1_2) / k;
    assert.equal(core.hitNode([session], edge(0.95), edge(0.95), k)?.key, "a", `zoom ${k}`);
    assert.equal(dx, dy);
  }
  assert.equal(core.hitNode([session], 40, 40, 1), null);
  assert.equal(core.hitNode([session, other], 24, 24, 1).key, "b");
});

test("100 sessions with 200 subagents stay cheap", () => {
  const {graph} = settled(synthetic(100, {linked: true, agents: 200}));
  core.heatAll(graph, 1);
  let from = performance.now();
  for (let i = 0; i < 100; i++) core.stepGraph(graph, FORCES);
  const step = (performance.now() - from) / 100, memory = new Map();
  const view = core.fitView([...graph.nodes.values()], 750, 600);
  from = performance.now();
  for (let i = 0; i < 20; i++) core.graphScene(graph, view, 750, 600, measure, {}, memory);
  const scene = (performance.now() - from) / 20;
  console.log(`one step ${step.toFixed(2)} ms, labels ${scene.toFixed(2)} ms`);
  assert.ok(step < 8 && scene < 30);  // far above the usual values, for slow machines
});

test("the graph in words", () => {
  assert.match(core.graphSummary(core.demoSnapshot(Date.now())), /^1[67] sessions: .*waiting.*\. [89] Claude Code, 4 Codex, 4 Antigravity\. 9 subagents.*Most messages: /);
  assert.doesNotMatch(core.graphSummary({sessions: [{id: "a", name: "a", status: "idle"}], subagents: [], messages: []}), /Claude/);
  assert.match(core.graphSummary({sessions: [], subagents: [], messages: []}), /No sessions/);
});

test("zooming in brings back hidden and shortened names, close to their nodes", () => {
  const {graph} = settled(synthetic(100, {linked: true, agents: 200})), memory = new Map();
  let view = core.fitView([...graph.nodes.values()], 750, 600);
  const scene = memory => core.graphScene(graph, view, 750, 600, measure, {}, memory);
  const before = scene(memory), ids = new Set(graph.sessions.map(node => node.key));
  while (view.k < 3) {
    view = core.zoomAt(view, 375, 300, 1.1);
    assert.equal(auditScene(scene(memory), 750, 600), 0);
  }
  const after = scene(memory), wide = 170;
  assert.deepEqual(after.hidden.filter(key => ids.has(key)), []);
  let checked = 0;
  for (const node of after.nodes) {  // those with a lot of room must have their long name beside or below them
    if (!ids.has(node.key) || node.x < 260 || node.x > 490 || node.y < 100 || node.y > 500) continue;
    const label = after.labels.get(node.key), gap = Math.max(label.left - node.x, node.x - label.right, label.top - node.y, node.y - label.bottom);
    assert.ok(gap < node.r + 10, `${label.name} is ${gap - node.r} px away`);
    assert.ok(measure(node.name) > wide || label.name === node.name, `${label.name} is still short`);
    checked++;
  }
  assert.ok(checked > 0 && before.hidden.some(key => ids.has(key)));
});

test("a small tremble does not make a name flicker where it only just fits", () => {
  const memory = new Map(), node = (key, x, y, rank) => ({key, x, y, r: 8, reach: 8, name: "name " + key, word: null, rank});
  let changes = 0, last = null;
  for (let i = 0; i < 60; i++) {
    const {labels} = core.placeLabels([node("a", 40, 20, 2), node("b", 40, 46 + (i % 2) * 0.8, 5)], 80, 66, measure, memory);
    const now = [...labels].map(([key, l]) => key + l.name + l.place).join();
    if (last !== null && now !== last) changes++;
    last = now;
  }
  assert.ok(changes <= 1, `${changes} changes`);
});

test("large fans of subagents keep clear of other sessions", () => {
  let overlap = 0;
  for (const seed of SEEDS) {
    const data = synthetic(100, {linked: true, agents: 200, seed});
    data.subagents.forEach((agent, i) => { if (i % 3 === 0) agent.sessionId = `s${i % 2}`; });
    const nodes = [...settled(data, {seed}).graph.nodes.values()];
    nodes.forEach((a, i) => nodes.slice(0, i).forEach(b => {
      overlap = Math.max(overlap, a.r + b.r - Math.hypot(a.x - b.x, a.y - b.y));
    }));
  }
  console.log(`fans of more than 30: deepest overlap ${Math.max(0, overlap).toFixed(1)} px`);
  assert.ok(overlap < 2);
});

test("a visible node near the border does not move the view", () => {
  const view = {x: 0, y: 0, k: 1};
  assert.equal(core.revealView(view, {x: 30, y: 575, r: 12}, 750, 600), view);
  assert.notEqual(core.revealView(view, {x: 10, y: 300, r: 12}, 750, 600), view);
});

test("hostile and right-to-left names", () => {
  assert.equal(core.lineName(" a\n\t b "), "a b");
  assert.equal(core.lineName("  "), core.DASH);
  assert.equal(core.lineName(null), core.DASH);
  assert.equal(core.lineName("x" + "\u0301".repeat(500)).length, 3);
  assert.equal(core.shortenRight("abcdefghij", 47, measure), "abcde\u2026");
  assert.ok(core.shortenRight("\u05d0".repeat(30), 100, measure).endsWith("\u2026\u200f"), "the dots belong to the left end");
  assert.ok(measure(core.shortenRight("\u{1f600}".repeat(300), 100, measure)) <= 100);
});
