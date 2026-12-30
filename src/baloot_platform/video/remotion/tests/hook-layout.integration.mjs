import assert from "node:assert/strict";
import {spawnSync} from "node:child_process";
import {copyFileSync, cpSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import path from "node:path";
import {canonical, layoutFrames, loadLayoutTable, sha256} from "../scripts/layout-gate.mjs";

// The hosted media job supplies the generated public prototype. The cases are
// synthetic display states using its assets, Arabic copy and house typography.
const prototype = JSON.parse(readFileSync(process.argv[2], "utf8"));
const framesDir = process.argv[3];
const table = await loadLayoutTable();
const work = mkdtempSync(path.join(tmpdir(), "baloot-hook-layout-"));
const seats = ["north", "west", "south", "east"];
const layer = (bundle, stage, id) => bundle.scenes.find(scene => scene.stage === stage)
  .layers.find(item => item.id === id).content;
const cards = layer(prototype, "context", "public-lifecycle").plays.map(play => play.card);

const cases = [
  {name: "viewer-dealer", observer: "west", buyer: "east", dealer: "west", contract: "sun", pause: 27},
  {name: "viewer-dealer-east-buyer", observer: "west", buyer: "south", dealer: "west", contract: "ashkal", pause: 27},
  {name: "east-dealer-and-buyer", observer: "north", buyer: "west", dealer: "west", contract: "sun", pause: 27},
  {name: "west-buyer", observer: "south", buyer: "west", dealer: "east", contract: "sun", pause: 26},
  // The viewer's own lane carries the tilted purchase card above the play prompt.
  {name: "viewer-buyer", observer: "south", buyer: "south", dealer: "east", contract: "sun", pause: 26},
  {name: "west-long-name", observer: "south", buyer: "west", dealer: "east", contract: "sun", pause: 26, longName: true},
  {name: "uncalibrated-west-contact", observer: "south", buyer: "west", dealer: "east", contract: "sun", pause: 26, reject: true},
];

try {
  if (framesDir) mkdirSync(framesDir);
  const renderer = process.cwd();
  const planted = path.join(work, "planted");
  cpSync(path.join(renderer, "src"), path.join(planted, "src"), {recursive: true});
  copyFileSync(path.join(renderer, "tsconfig.json"), path.join(planted, "tsconfig.json"));
  symlinkSync(path.join(renderer, "node_modules"), path.join(planted, "node_modules"), "junction");
  const style = path.join(planted, "src/style.css");
  writeFileSync(style, `${readFileSync(style, "utf8")}\n.row-west .tag.buyer { transform: translateY(-36px); }\n`);

  for (const {name, observer, buyer, dealer, contract, pause, longName, reject} of cases) {
    const {bundleSha256: _, ...fixture} = structuredClone(prototype);
    fixture.observerSeat = observer;
    fixture.identity.players = {north: "Zayd", west: longName ? "Alexandria Example" : "Khalid", south: "Omar", east: "Salem"};
    fixture.presentation.majlis.research_notice = true;
    fixture.presentation.presentation.show_justification_text = false;
    fixture.audioCues = [];
    fixture.scenes.forEach(scene => { scene.observer = observer; });
    const turnOrder = seats.map((_, index) => seats[(seats.indexOf(observer) + index + 1) % seats.length]);
    const trickPlays = turnOrder.slice(0, pause % 4).map((seat, index) => ({seat, card: cards[index]}));
    const hands = Object.fromEntries(turnOrder.map((seat, index) => [seat, 2 - Number(index < trickPlays.length)]));
    Object.assign(layer(fixture, "context", "public-lifecycle"), {
      buyer, dealer, contract, purchaseCard: cards[4], bidHistory: [{seat: buyer, action: contract, round: 1}],
      pauseBeforePlayIndex: pause,
    });
    Object.assign(layer(fixture, "question", "table"), {buyer, dealer, contract, currentPlayer: observer, currentTrick: {plays: trickPlays}});
    Object.assign(layer(fixture, "question", "observer-hand"), {seat: observer, cards: cards.slice(5, 7)});
    layer(fixture, "question", "seats").handCounts = hands;
    layer(fixture, "question", "decision-prompt").actingSeat = observer;

    const input = path.join(work, `${name}.json`);
    const output = path.join(work, name);
    writeFileSync(input, JSON.stringify({...fixture, bundleSha256: sha256(JSON.stringify(canonical(fixture)))}));
    const result = spawnSync(process.execPath, [path.join(renderer, "scripts/render-decision-clip.mjs"), "--check-hook", input, output], {
      cwd: reject ? planted : renderer,
      env: {...process.env, BALOOTX_ASSETS_ROOT: process.env.BALOOTX_ASSETS_ROOT ?? path.resolve(renderer, "../../../../assets")},
      encoding: "utf8", timeout: 120_000,
    });
    assert.equal(result.status, reject ? 1 : 0, result.error?.message ?? result.stderr);
    const expectedFiles = ["hook-layout-evidence.json", "layout-hook.png", "layout-table.json"];
    if (!reject) expectedFiles.push("render-timings.json");
    assert.deepEqual(readdirSync(output).sort(), expectedFiles.sort());
    const report = JSON.parse(readFileSync(path.join(output, "hook-layout-evidence.json"), "utf8"));
    assert.equal(report.scope, "hook");
    assert.equal(report.postingAuthorized, false);
    assert.equal(report.status, reject ? "failed" : "stills_passed");
    assert.equal(report.binding.tableSha256, table.tableSha256);
    assert.equal(report.binding.bundleFileSha256, sha256(readFileSync(input)));
    assert.equal(report.items.length, 1);
    const [item] = report.items;
    assert.equal(item.phase, "hook");
    assert.equal(item.frame, layoutFrames(fixture)[0].frame);
    const frame = path.join(output, "layout-hook.png");
    assert.equal(item.pngSha256, sha256(readFileSync(frame)));
    assert.equal(item.validation.status, reject ? "failed" : "passed");
    assert.deepEqual(item.validation.disallowedIntersections.map(({first, second}) => [first, second]),
      reject ? [["namePills:1", "buyerBadge:0"]] : []);
    process.stdout.write(`${name}: ${JSON.stringify(item)}\n`);
    if (reject) continue;
    assert.deepEqual(item.validation.intersections, []);
    const {top_px, right_px, bottom_px, left_px} = fixture.presentation.safe_areas;
    const {width, height} = fixture.render;
    for (const role of ["researchNotice", "broadcastHud", "promptPill", "namePills", "buyerBadge", "dealerBadge"]) {
      for (const rect of item.roles[role].items.filter(({visible}) => visible)) {
        assert.ok(rect.left >= left_px && rect.right <= width - right_px
          && rect.top >= top_px && rect.bottom <= height - bottom_px,
        `${name}: ${rect.id} outside the content area: ${JSON.stringify(rect)}`);
      }
    }
    const [band] = item.roles.researchNotice.items;
    assert.deepEqual([band.left, band.top, band.right, band.bottom],
      [left_px, top_px, width - right_px, top_px + table.noticeHeightPx]);
    if (framesDir) copyFileSync(frame, path.join(framesDir, `${name}.png`));
    process.stdout.write(`${name}: ${item.validation.status}\n`);
  }
} finally {
  rmSync(work, {recursive: true, force: true});
}
