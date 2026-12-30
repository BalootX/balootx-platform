import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import path from "node:path";
import {fileURLToPath} from "node:url";
import {bundle} from "@remotion/bundler";
import {openBrowser, renderStill, selectComposition} from "@remotion/renderer";
import {canonical, checkLayoutGeometry, layoutFrames, loadLayoutTable, pngHash, propsSha256, sha256} from "../scripts/layout-gate.mjs";
import {parseValidatedRenderBundle} from "../scripts/render-options.mjs";
import {createRenderOutput, writeRenderEvidence} from "../scripts/render-output.mjs";
import {playbackMotionTiming} from "../src/playback-timing.mjs";

const [inputPath, output, noticeFitPath, r8Path, r8NorthPath, projectBundlesPath] = process.argv.slice(2);
const repository = fileURLToPath(new URL("../../../../../", import.meta.url));
const bytes = await readFile(inputPath);
const bundleData = parseValidatedRenderBundle(bytes);
const noticeFit = JSON.parse(await readFile(noticeFitPath, "utf8"));
const table = await loadLayoutTable();
const {fps} = bundleData.render;
const {decisionKind, selectedAction} = bundleData.scenes.find(({stage}) => stage === "reveal")
  .layers.find(({id}) => id === "analysis").content;
assert.equal(bundleData.exportPreset, "decision_clip");
assert.equal(decisionKind, "play");
assert.ok(selectedAction, "fixture requires a proved reveal action");

const steady = layoutFrames(bundleData);
const checkpoints = new Map(steady.map(row => [row.frame, {...row, samples: ["steady"]}]));
function addFrame(phase, frame, sample, expectedCountdown) {
  if (!checkpoints.has(frame)) checkpoints.set(frame, {phase, frame, samples: []});
  const checkpoint = checkpoints.get(frame);
  checkpoint.samples.push(sample);
  if (expectedCountdown !== undefined) checkpoint.expectedCountdown = String(expectedCountdown);
}
let overlapFrame;
for (const {phase} of steady) {
  const {startFrame, durationFrames} = bundleData.timeline.segments.find(({stage}) => stage === phase);
  addFrame(phase, startFrame, "phase-entry");
  addFrame(phase, startFrame + durationFrames - 1, "phase-exit");
  if (phase !== "question") continue;
  const endFrame = startFrame + durationFrames;
  for (let frame = startFrame + (durationFrames % fps || fps); frame < endFrame; frame += fps) {
    const secondsLeft = (endFrame - frame) / fps;
    addFrame(phase, frame - 1, "before-countdown-change", secondsLeft + 1);
    addFrame(phase, frame, "countdown-change", secondsLeft);
    overlapFrame ??= frame;
  }
}
assert.ok(overlapFrame !== undefined, "fixture requires a question countdown change");
assert.ok(steady.every(({frame}) => Math.abs(frame - overlapFrame) >= fps / 2),
  "steady samples must fall outside the fixture's motion");

await createRenderOutput(output, "synthetic-transition");
await writeRenderEvidence(path.join(output, "bundle.json"), bytes);
await writeRenderEvidence(path.join(output, "layout-table.json"), table.bytes);
const serveUrl = await bundle({
  entryPoint: fileURLToPath(new URL("./transition-layout.fixture.tsx", import.meta.url)),
  publicDir: path.join(repository, "assets"),
  onProgress: () => undefined,
});
const chromiumOptions = {enableMultiProcessOnLinux: true};
const browser = await openBrowser("chrome", {chromiumOptions});

const gap = (a, b) => Math.max(b.left - a.right, a.left - b.right, b.top - a.bottom, a.top - b.bottom);
const contains = (outer, inner) => outer && inner && outer.left <= inner.left && outer.top <= inner.top
  && outer.right >= inner.right && outer.bottom >= inner.bottom;
const visible = ({items}) => items.filter(item => item.visible);
const layer = (fixture, stage, id) => fixture.scenes.find(scene => scene.stage === stage)
  .layers.find(item => item.id === id).content;
const seatRing = ["north", "west", "south", "east"];

function assertSafeArea(geometry, {bounds, essential}, fixture, {phase, fourthToPlay}) {
  const {width, height} = fixture.render;
  const {top_px, right_px, bottom_px, left_px} = fixture.presentation.safe_areas;
  const [notice] = geometry.roles.researchNotice.items;
  assert.deepEqual([notice.left, notice.top, notice.right, notice.bottom],
    [left_px, top_px, width - right_px, top_px + table.noticeHeightPx]);
  const hud = geometry.roles.broadcastHud.items[0];
  assert.ok(hud.top > notice.bottom, "the score plaque clears the notice");
  assert.equal(bounds.table.length, 1, "the table is measured");
  assert.ok(bounds.table[0].top > bounds.namePills[0].bottom, "the north pill clears the table");
  assert.equal(bounds.reveal.length, Number(phase === "reveal"), "the answer panel is measured on reveal");
  const boxes = [...Object.values(geometry.roles).flatMap(({items}) => items),
    ...Object.values(essential).flat(), ...Object.values(bounds).flat()].filter(box => box.visible);
  for (const {left, top, right, bottom} of boxes) {
    assert.ok(right > left && bottom > top
      && left >= left_px && top >= top_px && right <= width - right_px && bottom <= height - bottom_px,
      `content outside configured insets: ${JSON.stringify({left, top, right, bottom})}`);
  }
  const [panel] = bounds.reveal;
  if (fourthToPlay) {
    assert.equal(bounds.played.length, 3, "the viewer's three opponents have visible played cards at reveal");
    assert.equal(bounds.viewerPill.length, 1, "the viewer pill is measured during answer-only reveal");
  }
  const [viewerPill] = bounds.viewerPill;
  if (viewerPill) assert.equal(viewerPill.bottom, panel.bottom, "rendered pill and answer panel share the lane bottom");
  if (panel) {
    for (const pill of bounds.namePills) assert.ok(gap(panel, pill) >= 12, "answer badge clears each name pill by 12 px");
    for (const item of [...bounds.played, ...bounds.seatElements]) {
      assert.ok(gap(panel, item) > 0, `answer panel touches a played card or seat element: ${JSON.stringify(item)}`);
    }
  }
  for (const card of bounds.eastPurchaseCard) {
    assert.ok(card.top > bounds.eastPill[0].bottom, "rendered east purchase card clears the east pill");
  }
  for (const card of bounds.hand) {
    for (const item of [...bounds.prompt, ...bounds.reveal, ...bounds.namePills]) {
      assert.ok(gap(card, item) >= 0, "hand cards clear the visible text and viewer controls");
    }
  }
  return {
    top: Math.min(...boxes.map(box => box.top - top_px)),
    right: Math.min(...boxes.map(box => width - right_px - box.right)),
    bottom: Math.min(...boxes.map(box => height - bottom_px - box.bottom)),
    left: Math.min(...boxes.map(box => box.left - left_px)),
  };
}

function checkNonDecisionLayout(geometry, expected, {bounds}) {
  assert.equal(geometry.measurementMethod, "DOM.getBoundingClientRect");
  assert.equal(geometry.coordinateSpace, "composition_pixels");
  for (const key of ["phase", "frame", "width", "height", "binding"]) assert.deepEqual(geometry[key], expected[key]);
  const counts = {promptPill: Number(Boolean(expected.openingPrompt)), namePills: expected.openingPrompt ? 3 : 4,
    buyerBadge: Number(expected.buyerVisible),
    dealerBadge: 1, choiceBox: 0, researchNotice: 1, broadcastHud: 1};
  const items = Object.entries(counts).flatMap(([role, count]) => {
    const group = geometry.roles[role];
    assert.equal(group.matchedCount, group.items.length, `${role} measurements are complete`);
    const rows = visible(group);
    assert.equal(rows.length, count, `${role} is measured during ${geometry.phase}`);
    return rows;
  });
  if (expected.phase === "setup") {
    assert.ok(!expected.bidding || bounds.setupCallouts.length > 0, "setup measures a visible bid");
    items.push(...bounds.setupCallouts.map((box, index) => ({...box, id: `setupCallouts:${index}`})));
  }
  const intersections = items.flatMap((first, index) => items.slice(index + 1)
    .filter(second => gap(first, second) < 0)
    .map(second => ({first: first.id, second: second.id})));
  return {status: "passed", measuredVisibleCount: items.length, intersections};
}

function assertCardFlight({bounds, trickState}, {cardId, seat, progress}) {
  assert.equal(trickState.clipOverflow, "hidden", "the table clip edge is measured");
  assert.equal(trickState.collectionProgress, 0, "entry is sampled before trick collection");
  assert.equal(trickState.playProgress, progress, `${seat} renders the intended flight progress`);
  assert.equal(trickState.cardIds.at(-1), String(cardId), `${seat} entry card identity`);
  assert.equal(bounds.played.length, trickState.cardIds.length, `${seat} entering card is visible and measured`);
  const card = bounds.played.at(-1);
  const [clip] = bounds.table;
  const margins = {top: card.top - clip.top, right: clip.right - card.right,
    bottom: clip.bottom - card.bottom, left: card.left - clip.left};
  const minimum = Math.min(...Object.values(margins));
  assert.ok(minimum >= 33, `${seat} at ${progress}: full card clears the clip by 33 px, measured ${JSON.stringify(margins)}`);
  return {seat, progress, margins, minimum};
}

// Match the clearance between the answer badge and the name pills.
const minimumSeatClearancePx = 12;

function assertSeatClearance({bounds, trickState, seatElements, sideNameLines}, checkpoint) {
  const {roundSample} = checkpoint;
  if (roundSample) {
    const {trick, cardIds, nameLines, motion, westSiri} = roundSample;
    assert.equal(trickState.completedPlayCount, trick * 4, `trick ${trick} has all four plays`);
    assert.deepEqual(trickState.cardIds, cardIds, `trick ${trick} measures the recorded cards`);
    assert.equal(bounds.played.length, cardIds.length, `trick ${trick} has four visible cards`);
    assert.deepEqual(sideNameLines, [nameLines, nameLines], "both side names use the intended number of lines");
    const {playProgress, collectionProgress} = trickState;
    if (motion === "collection") assert.ok(collectionProgress > 0 && collectionProgress < 1);
    else {
      assert.equal(collectionProgress, 0, `trick ${trick} is measured before collection`);
      if (motion === "entry") assert.ok(playProgress > 0 && playProgress < 1);
      else assert.equal(playProgress, 1, `trick ${trick} is settled`);
    }
    if (westSiri) {
      const west = seatElements.filter(({seat}) => seat === "west");
      assert.equal(west.filter(({role}) => role === "projectTray").length, 1, "west's Siri tray is visible");
      assert.equal(west.filter(({role}) => role === "projectLabel").length, 1, "west's Siri label is visible");
      assert.equal(west.filter(({role}) => role === "roleBadge").length, 0, "west has neither role badge");
      assert.equal(trickState.cardCodes.at(-1), "D9", "west's recorded card is on the table");
    }
  }
  if (!bounds.played.length) return;
  assert.ok(seatElements.some(({role}) => role === "namePill"), "visible seat elements are measured");
  const pairs = bounds.played.flatMap((card, index) => seatElements.map(element => ({
    card: trickState.cardCodes[index], role: element.role, seat: element.seat, classes: element.classes,
    gapPx: gap(card, element),
  })));
  const closest = pairs.reduce((first, second) => first.gapPx <= second.gapPx ? first : second);
  assert.ok(closest.gapPx >= minimumSeatClearancePx,
    `seat elements clear every played card by ${minimumSeatClearancePx} px: ${JSON.stringify(closest)}`);
  return closest;
}

function measureRoleClearance({pairedRoles, bounds, trickState, sideNameLines}, fixture, checkpoint) {
  assert.ok(pairedRoles.some(({role}) => role === "notice") && pairedRoles.some(({role}) => role === "hud"),
    "pairwise geometry includes the notice and score plaque");
  assert.equal(pairedRoles.filter(({role}) => role === "answer").length, bounds.reveal.length,
    "the clipped measurement includes the visible answer panel");
  assert.equal(pairedRoles.filter(({role}) => role === "outcomeLedger").length, Number(checkpoint.phase === "outcome"),
    "the outcome ledger is visible and measured on the outcome");
  if (checkpoint.expectedSideNameLines) {
    assert.deepEqual(sideNameLines, checkpoint.expectedSideNameLines, "the two-word name wraps in both side pills");
  }
  if (checkpoint.viewerSetupCall) {
    for (const role of ["announcement", "namePill"]) {
      assert.equal(pairedRoles.filter(box => box.seat === "south" && box.role === role).length, 1,
        `the opening bid checkpoint measures the viewer's ${role}`);
    }
  }
  for (const {id, callBody, callTail, ...box} of pairedRoles.filter(({role}) => role === "announcement")) {
    assert.ok(callTail && contains(box, callTail), `${id} includes its visible painted tail`);
    assert.ok(!contains(callBody, callTail), `${id} tail extends past its bubble body`);
  }
  const westTray = pairedRoles.filter(box => box.seat === "west" && box.role === "projectTray");
  const southBuyer = pairedRoles.filter(box => box.seat === "south" && box.role === "roleBadge" && box.classes?.includes("buyer"));
  if (westTray.length && southBuyer.length) {
    assert.ok(gap(westTray[0], southBuyer[0]) >= minimumSeatClearancePx,
      "a west project tray clears the south buyer lane by 12 px");
  }
  const northBuyer = pairedRoles.find(box => box.seat === "north" && box.role === "roleBadge" && box.classes?.includes("buyer"));
  const westReplayCall = pairedRoles.find(box => box.seat === "west" && box.role === "announcement");
  if (northBuyer && westReplayCall?.callTail) {
    assert.ok(gap(northBuyer, westReplayCall.callTail) >= minimumSeatClearancePx,
      "the north buyer card clears the west replay-call tail by 12 px");
  }
  const southPill = pairedRoles.find(box => box.seat === "south" && box.role === "namePill");
  for (const badge of pairedRoles.filter(box => box.seat === "south" && box.role === "roleBadge")) {
    assert.ok(badge.left >= 290, "south role badges stay out of the west column");
    if (southPill) assert.ok(gap(badge, southPill) >= minimumSeatClearancePx,
      "south role badges clear the viewer pill by 12 px");
  }
  if (checkpoint.projectSample) {
    const {seat, nameLines, badges, simultaneous} = checkpoint.projectSample;
    assert.deepEqual(sideNameLines, [nameLines, nameLines]);
    assert.equal(pairedRoles.filter(box => box.seat === seat && box.role === "roleBadge").length, badges);
    assert.equal(pairedRoles.some(box => box.seat === seat && box.projectAnnouncement), simultaneous,
      `${seat} project announcement matches the sampled window`);
    assert.ok(pairedRoles.some(box => box.seat === seat && box.role === "projectTray"), `${seat} revealed its project cards`);
  }
  let lane;
  if (checkpoint.laneSample) {
    const {seat, announcement, baloot, tray, phaseRole, badges, setup = false, concurrentCalls = false} = checkpoint.laneSample;
    const seatRoles = pairedRoles.filter(box => box.seat === seat);
    assert.equal(seatRoles.filter(box => box.projectAnnouncement).length, Number(announcement), `${seat} project call`);
    assert.equal(seatRoles.filter(box => box.balootCall).length, Number(baloot), `${seat} Baloot call`);
    assert.equal(seatRoles.filter(box => box.setupCall).length, Number(setup), `${seat} setup call`);
    assert.equal(seatRoles.filter(box => box.role === "projectTray").length, Number(tray), `${seat} project tray`);
    assert.equal(seatRoles.filter(box => box.role === "projectBadge").length, 0, "the governed presets disable persistent badges");
    if (badges !== undefined) assert.equal(seatRoles.filter(box => box.role === "roleBadge").length, badges, `${seat} buyer and dealer badges`);
    if (phaseRole) assert.equal(pairedRoles.filter(box => box.role === phaseRole).length, 1, `the ${phaseRole} is visible`);
    if (concurrentCalls) {
      const calls = seatRoles.filter(box => box.projectAnnouncement || box.balootCall);
      assert.ok(calls.length >= 2, `${seat} exposes both replay calls during the concurrent checkpoint`);
      const railWidth = seat === "north" ? 391 : 363;
      const edges = calls.flatMap(box => [box.left, box.right, box.callTail?.left, box.callTail?.right].filter(Number.isFinite));
      const span = Math.max(...edges) - Math.min(...edges);
      assert.ok(span <= railWidth, `${seat} concurrent replay calls fit within ${railWidth}px: ${span}px`);
      const gaps = [];
      for (let index = 0; index < calls.length; index += 1) {
        const firstPainted = [calls[index].callBody, calls[index].callTail].filter(Boolean);
        for (const secondCall of calls.slice(index + 1)) {
          const secondPainted = [secondCall.callBody, secondCall.callTail].filter(Boolean);
          for (const first of firstPainted) for (const second of secondPainted) gaps.push(gap(first, second));
        }
      }
      assert.ok(gaps.every(value => value >= minimumSeatClearancePx),
        `${seat} concurrent call bodies and tails clear by 12 px: ${JSON.stringify(gaps)}`);
      console.log(`Chromium ${seat} concurrent call painted gaps: ${gaps.map(value => value.toFixed(2)).join(", ")} px`);
    }
    const bottomOf = roles => roles.length ? Math.max(...roles.map(box => box.bottom)) : null;
    lane = {seat, callsBottomPx: bottomOf(seatRoles.filter(box => box.role === "announcement")),
      trayBottomPx: bottomOf(seatRoles.filter(box => box.role === "projectTray")), pairs: []};
  }

  const {width, height} = fixture.render;
  const {left_px, top_px, right_px, bottom_px} = fixture.presentation.safe_areas;
  const minima = {};
  const violations = [];
  const laneRoles = new Set(["announcement", "namePill", "roleBadge", "projectTray", "projectBadge"]);
  const inLane = box => lane && box.seat === lane.seat && laneRoles.has(box.role);
  for (const [index, first] of pairedRoles.entries()) {
    assert.ok(first.left >= left_px && first.top >= top_px
      && first.right <= width - right_px && first.bottom <= height - bottom_px,
    `${first.id} is outside the content area: ${JSON.stringify(first)}`);
    for (const second of pairedRoles.slice(index + 1)) {
      // Faces within a fan, deal stack or trick have intentional occlusion.
      // Their individual rectangles still have to clear every other role.
      if (first.stack && first.stack === second.stack) continue;
      const gapPx = gap(first, second);
      const pair = {first: first.id, second: second.id, seats: [first.seat, second.seat], gapPx};
      const key = [first.role, second.role].sort().join("/");
      if (!minima[key] || gapPx < minima[key].gapPx) minima[key] = pair;
      if (gapPx < minimumSeatClearancePx) violations.push(pair);
      if (lane) {
        const phaseRole = checkpoint.laneSample.phaseRole;
        if ((inLane(first) && (inLane(second) || second.role === phaseRole)) ||
            (inLane(second) && first.role === phaseRole)) lane.pairs.push(pair);
      }
    }
  }
  if (trickState.playProgress < 1 && bounds.played.length) {
    const card = bounds.played.at(-1);
    const [clip] = bounds.table;
    const gapPx = Math.min(card.top - clip.top, clip.right - card.right, clip.bottom - card.bottom, card.left - clip.left);
    const pair = {first: "entering card", second: "rug clip edge", gapPx};
    minima.cardFlight = pair;
    if (gapPx < 33) violations.push(pair);
  }
  return {minima, violations, lane};
}

function assertGroupedTray({projectTrays}, {seat, cardGroups}, fixture) {
  const trays = projectTrays.filter(tray => tray.seat === seat && tray.visible);
  assert.equal(trays.length, 1, `${seat} reveals all projects in one tray`);
  const [tray] = trays;
  const bottomClearancePx = fixture.render.height - fixture.presentation.safe_areas.bottom_px - tray.bottom;
  assert.ok(bottomClearancePx >= 0, `${seat} tray bottom clears the safe-area boundary`);
  assert.deepEqual(tray.groups.map(group => group.cards.map(({code}) => code).sort()).sort(), cardGroups);
  const groups = [...tray.groups].sort((first, second) => first.top - second.top || first.left - second.left);
  const rows = [...new Set(groups.map(group => group.top))];
  const {preferredCardWidth, preferredCardHeight, groupGap, cardGap, availableWidth} = tray;
  const minimumStep = preferredCardWidth / 2;
  const widthAtFloor = group => preferredCardWidth + (group.cards.length - 1) * minimumStep;
  const singleRowWidth = groups.reduce((width, group) => width + widthAtFloor(group), (groups.length - 1) * groupGap);
  assert.equal(rows.length, singleRowWidth <= tray.availableWidth ? 1 : 2,
    "wrap whole projects when a row cannot expose half of every card");
  if (groups.length > 1) assert.ok(gap(...groups) >= minimumSeatClearancePx, "project groups clear one another by 12 px");
  const cardsByRow = rows.map(top => {
    const row = groups.filter(group => group.top === top);
    const intervals = row.reduce((count, group) => count + group.cards.length - 1, 0);
    const step = Math.min(preferredCardWidth + cardGap,
      (availableWidth - row.length * preferredCardWidth - (row.length - 1) * groupGap) / intervals);
    return row.map(group => {
      assert.ok(contains(tray, group), "the tray contains the entire project group");
      assert.ok(group.label?.trim() && contains(group, group.labelBounds), "each project has a visible label");
      return group.cards.map((card, index) => {
        const width = card.right - card.left;
        const height = card.bottom - card.top;
        assert.ok(contains(group, card) && width >= preferredCardWidth && height >= preferredCardHeight,
          `${card.code} has at least the preferred size inside its group: ${width} × ${height}`);
        assert.ok(contains(card.visibleBox, card.corner), `${card.code} has an unclipped corner index`);
        const covers = group.cards.filter(sibling => sibling.paintRank > card.paintRank);
        for (const sibling of covers) {
          assert.ok(gap(card.corner, sibling) >= 0, `${sibling.code} covers the corner of ${card.code}`);
        }
        const next = group.cards[index + 1];
        const stepPx = next ? next.left - card.left : null;
        // Chromium rounds flex positions to 1/64 px. Compare the step with the
        // row's budget while holding the actual exposed width to the exact floor.
        if (next) assert.ok(Math.abs(stepPx - step) <= 1 / 32, `${card.code} uses the largest step of its row`);
        else {
          assert.equal(covers.length, 0, `${card.code} is painted last`);
          assert.ok(contains(card.visibleBox, card), `${card.code} is fully visible`);
        }
        const exposedPx = Math.min(width, ...covers
          .filter(sibling => gap(card, sibling) < 0)
          .map(sibling => sibling.left - card.left));
        assert.ok(exposedPx >= minimumStep, `${card.code} exposes at least half its width: ${exposedPx} px`);
        return {card: card.code, stepPx, exposedPx};
      });
    });
  });
  const cards = groups.flatMap(group => group.cards);
  return {seat, bottomPx: tray.bottom, bottomClearancePx, cardsByRow,
    minimumCardWidthPx: Math.min(...cards.map(card => card.right - card.left)),
    minimumCardHeightPx: Math.min(...cards.map(card => card.bottom - card.top))};
}

async function measure(name, frames, {motionFrame, tailOverlapFrame, fixture = bundleData, fixtureBytes = bytes} = {}) {
  const {width, height} = fixture.render;
  const layoutBinding = {
    mode: "qualification", bundleFileSha256: sha256(fixtureBytes),
    bundleSha256: fixture.bundleSha256, tableSha256: table.tableSha256,
  };
  const binding = {...layoutBinding, propsSha256: propsSha256(fixture)};
  const fixtureProps = {...(motionFrame === undefined ? {} : {overlapFrame: motionFrame}),
    ...(tailOverlapFrame === undefined ? {} : {tailOverlapFrame})};
  const inputProps = {bundle: fixture, reducedMotion: false, capturePlaybackDom: true, layoutBinding, ...fixtureProps};
  const composition = await selectComposition({
    serveUrl, id: "SyntheticDecisionClip", inputProps, chromiumOptions, puppeteerInstance: browser,
  });
  const report = {schemaVersion: 1, scope: "synthetic-transition", postingAuthorized: false, binding, fixtureProps, items: []};
  try {
    for (const checkpoint of frames) {
      const {phase, frame} = checkpoint;
      const source = `${name}-${phase}-${frame}.png`;
      const stillPath = path.join(output, source);
      const row = {...checkpoint, source, validation: {status: "failed"}};
      report.items.push(row);
      let geometry;
      try {
        await renderStill({
          composition, serveUrl, frame, inputProps, output: stillPath, imageFormat: "png",
          chromiumOptions, puppeteerInstance: browser,
          onArtifact: ({filename, content}) => {
            if (filename === "layout-geometry.json") geometry = JSON.parse(String(content));
            if (filename === "countdown.txt") row.countdownText = String(content);
            if (filename === "safe-area-geometry.json") row.safeAreaGeometry = JSON.parse(String(content));
            if (filename === "notice-text.json") row.noticeText = JSON.parse(String(content));
          },
        });
        Object.assign(row, {geometry, pngSha256: pngHash(await readFile(stillPath), width, height)});
        if (checkpoint.phoneCapture) {
          const phoneWidth = 360;
          const scale = phoneWidth / width;
          const phoneSource = source.replace(".png", "-360w.png");
          const phonePath = path.join(output, phoneSource);
          await renderStill({
            composition, serveUrl, frame, inputProps, output: phonePath, imageFormat: "png", scale,
            chromiumOptions, puppeteerInstance: browser, onArtifact: () => undefined,
          });
          row.phoneCapture = {source: phoneSource, sha256: pngHash(await readFile(phonePath), phoneWidth, Math.round(height * scale))};
        }
        if (checkpoint.expectedCountdown !== undefined) {
          assert.equal(row.countdownText, checkpoint.expectedCountdown, `rendered countdown at frame ${frame}`);
        }
        row.roleClearance = measureRoleClearance(row.safeAreaGeometry, fixture, checkpoint);
        if (checkpoint.groupedProject) {
          row.groupedTray = assertGroupedTray(row.safeAreaGeometry, checkpoint.groupedProject, fixture);
        }
        const expected = {...checkpoint, width, height, playDecision: decisionKind === "play", binding};
        row.validation = checkpoint.buyerVisible === undefined
          ? checkLayoutGeometry(geometry, expected, table)
          : checkNonDecisionLayout(geometry, expected, row.safeAreaGeometry);
        if (motionFrame === undefined) {
          assert.deepEqual(row.validation.intersections, [], "the layout uses no overlap allowances");
          row.minimumInsetsClearancePx = assertSafeArea(geometry, row.safeAreaGeometry, fixture, checkpoint);
          const {played, reveal} = row.safeAreaGeometry.bounds;
          if (reveal.length && played.length) row.minimumPanelToPlayedGapPx = Math.min(...played.map(card => gap(reveal[0], card)));
          if (checkpoint.flight) row.cardFlightClearancePx = assertCardFlight(row.safeAreaGeometry, checkpoint.flight);
          row.closestSeatToPlayed = assertSeatClearance(row.safeAreaGeometry, checkpoint);
        }
        assert.deepEqual(row.roleClearance.violations, [], "essential roles clear one another by 12 px and the entering card clears the rug edge by 33 px");
        row.validation = {...row.validation, status: "passed"};
      } catch (error) {
        row.validation = error.validation ?? {...row.validation, status: "failed", error: String(error)};
      }
      console.log(`${name} ${phase} frame ${frame} (${checkpoint.samples.join(", ")}): ${row.validation.status}`);
    }
  } finally {
    await writeRenderEvidence(path.join(output, `${name}-layout-evidence.json`), `${JSON.stringify(report, null, 2)}\n`);
  }
  return report.items;
}

const playsFrom = fixture => {
  const lifecycle = layer(fixture, "continuation", "public-lifecycle");
  return lifecycle.plays ?? lifecycle.completedTricks.flatMap(trick => trick.plays);
};

function flightReplay(fixture) {
  const replay = fixture.timeline.segments.find(segment => segment.stage === "replay");
  const pause = layer(fixture, "context", "public-lifecycle").pauseBeforePlayIndex;
  const replayCount = pause - Number(fixture.timeline.segments.some(segment => segment.stage === "context"));
  assert.ok(replayCount >= 4, "the replay samples four different seats");
  return {replay, replayCount};
}

function flightCheckpoints(fixture) {
  const {replay, replayCount} = flightReplay(fixture);
  const interval = replay.durationFrames / replayCount;
  assert.ok(Number.isInteger(interval), "each entry must start on a renderable frame at progress 0");
  const {flightFrames, collectionStart} = playbackMotionTiming(interval, fixture.presentation.motion);
  const plays = playsFrom(fixture).slice(0, 4);
  assert.equal(new Set(plays.map(({seat}) => seat)).size, 4, "one flight per seat");
  const visualSeat = seat => seatRing[(seatRing.indexOf(seat) - seatRing.indexOf(fixture.observerSeat) + 6) % 4];
  return plays.flatMap(({seat, card}, index) => {
    const start = replay.startFrame + index * interval;
    const checkpoints = [0, 0.5, 0.9, 1].map(target => {
      // Round intermediate samples toward the start so 90% stays in flight.
      const elapsed = Math.floor(flightFrames * target);
      const frame = start + elapsed;
      const progress = elapsed / flightFrames;
      assert.ok(frame <= start + collectionStart, "entry ends before trick collection");
      return {phase: "replay", frame, samples: [`flight-${target * 100}%`], buyerVisible: true,
        flight: {seat: visualSeat(seat), cardId: card.id, progress}};
    });
    assert.equal(new Set(checkpoints.map(({frame}) => frame)).size, checkpoints.length, "four distinct flight samples per seat");
    return checkpoints;
  });
}

function alignFlagshipFlightFrames(fixture) {
  const {replay, replayCount} = flightReplay(fixture);
  const question = fixture.timeline.segments.find(({stage}) => stage === "question");
  // Move only the replay/question boundary in this fixture so every card starts at progress 0.
  const replayFrames = Math.round(replay.durationFrames / replayCount) * replayCount;
  const shift = replayFrames - replay.durationFrames;
  replay.durationFrames = replayFrames;
  replay.durationTime.numerator = replayFrames;
  question.startFrame += shift;
  question.startTime.numerator = question.startFrame;
  question.durationFrames -= shift;
  question.durationTime.numerator = question.durationFrames;
  const {timelineSha256: _, ...timeline} = fixture.timeline;
  fixture.timeline.timelineSha256 = sha256(JSON.stringify(canonical(timeline)));
}

function roundSeatCheckpoints(fixture, nameLines, {r8 = false, collection = false} = {}) {
  const {replay, replayCount} = flightReplay(fixture);
  const continuation = fixture.timeline.segments.find(({stage}) => stage === "continuation");
  const {completedTricks, pauseBeforePlayIndex} = layer(fixture, "continuation", "public-lifecycle");
  const plays = playsFrom(fixture);
  assert.equal(replayCount, pauseBeforePlayIndex, "these full-round fixtures have no separate context playback");
  assert.equal(completedTricks.length, 8, "the fixture contains a complete round");
  assert.equal(plays.length, completedTricks.length * 4);
  const collectionWinners = new Set();
  return completedTricks.flatMap(({plays: trickPlays, winner}, index) => {
    const trick = index + 1;
    const lastIndex = trick * 4 - 1;
    const beforePause = lastIndex < replayCount;
    const segment = beforePause ? replay : continuation;
    const interval = segment.durationFrames / (beforePause ? replayCount : plays.length - replayCount);
    const start = segment.startFrame + (beforePause ? lastIndex : lastIndex - replayCount) * interval;
    const {flightFrames, collectionStart, collectionFrames} = playbackMotionTiming(interval, fixture.presentation.motion);
    const cardIds = trickPlays.map(({card}) => String(card.id));
    assert.equal(cardIds.length, 4);
    const westSiri = r8 && trick === 2;
    const frame = Math.ceil(start + flightFrames);
    assert.ok(frame <= start + collectionStart, `trick ${trick} has a settled frame before collection`);
    const sample = (motion, frame) => ({phase: segment.stage, frame, samples: [`trick-${trick}-${motion}`],
      buyerVisible: true, roundSample: {trick, cardIds, nameLines, motion, westSiri}});
    const frames = [sample("settled", frame)];
    if (westSiri) frames.push(sample("entry", Math.floor(start + flightFrames / 2)));
    if (collection && !collectionWinners.has(winner)) {
      collectionWinners.add(winner);
      frames.push(sample("collection", Math.floor(start + collectionStart + collectionFrames / 2)));
    }
    return frames;
  });
}

async function measureRoundSeatClearance(name, template, {r8 = false} = {}) {
  for (const [nameLines, playerName] of [[1, "A"], [2, "Example Player"]]) {
    const {bundleSha256: _, ...fixture} = structuredClone(template);
    fixture.identity.players = Object.fromEntries(seatRing.map(seat => [seat, playerName]));
    const serialized = JSON.stringify({...fixture, bundleSha256: sha256(JSON.stringify(canonical(fixture)))});
    const label = `${name}-${nameLines}-line`;
    await writeRenderEvidence(path.join(output, `${label}-bundle.json`), serialized);
    const rows = await measure(label, roundSeatCheckpoints(fixture, nameLines, {r8, collection: nameLines === 1}), {
      fixture: parseValidatedRenderBundle(Buffer.from(serialized)), fixtureBytes: serialized,
    });
    assert.deepEqual(rows.filter(({validation}) => validation.status !== "passed")
      .map(({frame, validation}) => ({frame, validation})), [], `see ${label}-layout-evidence.json`);
    const closest = rows.map(({frame, closestSeatToPlayed}) => ({frame, ...closestSeatToPlayed}))
      .reduce((first, second) => first.gapPx <= second.gapPx ? first : second);
    console.log(`${label} minimum seat-to-card clearance: ${JSON.stringify(closest)}`);
  }
}

function projectTiming(fixture, owner) {
  const {replay, replayCount} = flightReplay(fixture);
  const plays = playsFrom(fixture);
  const {layout, timeline} = fixture.presentation;
  const turn = trick => plays.findIndex(play => play.seat === owner && play.trickIndex === trick - 1);
  const announced = turn(layout.project_announcement_trick);
  const revealed = turn(layout.project_reveal_trick);
  assert.ok(announced >= 0 && revealed > announced && revealed < replayCount, "fixture replays both project turns");
  const interval = replay.durationFrames / replayCount;
  const announcedAt = replay.startFrame + announced * interval;
  const deadline = announcedAt + timeline.project_call_seconds * fixture.render.fps;
  const start = replay.startFrame + revealed * interval;
  return {interval, start, deadline, announcedAt};
}

function assertEnginePause(fixture) {
  const {observerSeat: observer} = fixture;
  const {pauseBeforePlayIndex} = layer(fixture, "context", "public-lifecycle");
  assert.equal(layer(fixture, "continuation", "public-lifecycle").pauseBeforePlayIndex, pauseBeforePlayIndex);
  const plays = playsFrom(fixture);
  const {seat, card} = plays[pauseBeforePlayIndex];
  assert.equal(observer, seat, "the viewer is the engine's next actor");
  assert.equal(layer(fixture, "question", "decision-prompt").actingSeat, seat);
  const {selectedAction, recommendedAction} = layer(fixture, "reveal", "analysis");
  assert.equal(selectedAction, card.code);
  assert.equal(recommendedAction.card.id, card.id);
  const spent = new Set(plays.slice(0, pauseBeforePlayIndex).filter(play => play.seat === seat).map(play => play.card.id));
  const remaining = layer(fixture, "context", "observer-lifecycle").initialHandCards
    .map(card => card.id).filter(id => !spent.has(id)).sort();
  assert.ok(remaining.includes(card.id), "the answer belongs to the next actor's remaining hand");
  for (const stage of ["question", "reveal"]) {
    assert.equal(layer(fixture, stage, "table").currentPlayer, seat);
    assert.deepEqual(layer(fixture, stage, "observer-hand").cards.map(card => card.id).sort(), remaining);
  }
  return {actor: seat, pauseBeforePlayIndex, answer: card.code};
}

async function measureProjectCases(label, template, owner, presets, {reveal = false} = {}) {
  const timing = projectTiming(template, owner);
  const {projects, buyer, dealer} = layer(template, "continuation", "public-lifecycle");
  assert.ok(projects.some(project => project.owner === owner && project.revealed && project.cards.length),
    "fixture has a recorded scoring project for the rotated seat");
  for (const exportPreset of presets) {
    for (const observer of seatRing) {
      for (const [nameLines, playerName] of [[1, "A"], [2, "Example Player"]]) {
        const {bundleSha256: _, ...fixture} = structuredClone(template);
        fixture.exportPreset = exportPreset;
        fixture.observerSeat = observer;
        fixture.audioCues = [];
        fixture.identity.players = Object.fromEntries(seatRing.map(seat =>
          [seat, seat === observer && nameLines === 2 ? "Alexandria Example" : playerName]));
        const hand = playsFrom(fixture).filter(play => play.seat === observer).map(play => play.card);
        for (const scene of fixture.scenes) {
          scene.observer = observer;
          const observerLifecycle = scene.layers.find(({id}) => id === "observer-lifecycle");
          if (observerLifecycle) observerLifecycle.content.initialHandCards = hand;
        }
        const seat = seatRing[(seatRing.indexOf(owner) - seatRing.indexOf(observer) + 6) % 4];
        const frame = Math.ceil(timing.start + playbackMotionTiming(timing.interval, fixture.presentation.motion).flightFrames);
        const simultaneous = frame < timing.deadline;
        assert.equal(simultaneous, reveal, "the fixture covers the expected overlap window");
        const projectSample = {seat, nameLines, badges: Number(buyer === owner) + Number(dealer === owner), simultaneous};
        const frames = [{phase: "replay", frame, buyerVisible: true, projectSample,
          samples: [simultaneous ? "simultaneous-project-announcement-and-tray" : "project-tray-after-announcement"]}];
        const name = `${label}-${exportPreset}-${observer}-${nameLines}-line`;
        const run = async (fixture, frames, name) => {
          const serialized = JSON.stringify({...fixture, bundleSha256: sha256(JSON.stringify(canonical(fixture)))});
          await writeRenderEvidence(path.join(output, `${name}-bundle.json`), serialized);
          return measure(name, frames, {fixture: parseValidatedRenderBundle(Buffer.from(serialized)), fixtureBytes: serialized});
        };
        const rows = await run(fixture, frames, name);
        const failures = rows.filter(({validation}) => validation.status !== "passed");
        assert.deepEqual(failures.map(({phase, frame, validation, roleClearance}) => ({
          phase, frame, validation, violations: roleClearance?.violations,
        })), [], `see ${name} layout evidence`);
      }
    }
  }
}

function setupCheckpoints(fixture) {
  const setup = fixture.timeline.segments.find(({stage}) => stage === "setup");
  assert.ok(setup, "the fixture includes recorded setup");
  const {bidHistory, escalationHistory = []} = layer(fixture, "context", "public-lifecycle");
  assert.ok(bidHistory.length, "the setup includes a recorded bid");
  const dealerCalls = fixture.exportPreset === "decision_clip";
  const roundCalls = dealerCalls ? new Set(bidHistory.map(({round = 1}) => round)).size : 0;
  const actionFrames = setup.durationFrames / (roundCalls + bidHistory.length + 1 + escalationHistory.length);
  // Sample the middle of the first bid, after the opening dealer call if present.
  return [
    {phase: "setup", frame: setup.startFrame + Math.floor((dealerCalls ? 1.5 : 0.5) * actionFrames),
      samples: ["before-purchase"], buyerVisible: false, bidding: true},
    {phase: "setup", frame: setup.startFrame + setup.durationFrames - 1,
      samples: ["after-purchase"], buyerVisible: true},
  ];
}

function rewindAndOutcomeCheckpoints(fixture) {
  const flagship = fixture.exportPreset === "hooked_flagship";
  const openingSetup = flagship && fixture.timeline.segments.some(({stage}) => stage === "setup");
  return ["rewind", "outcome"].flatMap(phase => {
    const segment = fixture.timeline.segments.find(({stage}) => stage === phase);
    assert.ok(segment, `${fixture.exportPreset} includes ${phase}`);
    const {startFrame, durationFrames} = segment;
    const samples = [[0, "phase-entry"], [Math.floor(durationFrames / 2), "steady"], [durationFrames - 1, "phase-exit"]];
    return samples.map(([offset, sample]) => ({
      phase, frame: startFrame + offset, samples: [sample],
      buyerVisible: phase === "outcome" || !openingSetup,
      openingPrompt: phase === "rewind" && !flagship,
    }));
  });
}

async function measureProjectPause(name, fixture, seat, expected) {
  const decision = assertEnginePause(fixture);
  const {deadline, start, announcedAt} = projectTiming(fixture, "west");
  const trayEnd = start + fixture.presentation.timeline.project_reveal_seconds * fixture.render.fps;
  const sample = (phase, phaseRole, frame, boundary) => {
    const announcement = frame < deadline;
    const tray = frame < trayEnd;
    return {phase, frame, samples: [`engine-pause-${phase}-${boundary}`], decision,
      laneSample: {seat, announcement, baloot: false, tray, phaseRole, badges: expected.badges},
      groupedProject: tray ? {seat, cardGroups: expected.cardGroups} : undefined};
  };
  const entries = [["question", "prompt"], ["reveal", "answer"]].flatMap(([phase, phaseRole]) => {
    const {startFrame, durationFrames} = fixture.timeline.segments.find(({stage}) => stage === phase);
    const first = sample(phase, phaseRole, startFrame, "entry");
    return expected.reviewCase ? [first, sample(phase, phaseRole, startFrame + durationFrames - 1, "exit")] : [first];
  });
  if (expected.reviewCase) {
    assert.equal(decision.pauseBeforePlayIndex, 5);
    if (fixture.exportPreset === "decision_clip") {
      assert.equal(entries[2].frame - announcedAt, 129, "the reported announcement is 129 frames old at answer entry");
      assert.ok(entries.every(({laneSample}) => laneSample.tray), "the reported deal keeps its 5+3 tray through both phases");
      assert.deepEqual(entries.map(({laneSample}) => laneSample.announcement), [true, true, true, false],
        "the announcement survives into the answer and expires on schedule");
    }
  }
  const serialized = JSON.stringify(fixture);
  await writeRenderEvidence(path.join(output, `${name}-bundle.json`), serialized);
  const rows = await measure(name, entries, {
    fixture: parseValidatedRenderBundle(Buffer.from(serialized)), fixtureBytes: serialized,
  });
  assert.deepEqual(rows.filter(({validation}) => validation.status !== "passed")
    .map(({phase, frame, validation}) => ({phase, frame, validation})), [], `see ${name}-layout-evidence.json`);
  console.log(`${name} lane clearance: ${JSON.stringify(rows.map(({phase, roleClearance}) => [phase, roleClearance.lane]))}`);
}

function withPlayerNames(template, playerName) {
  const {bundleSha256: _, ...fixture} = structuredClone(template);
  fixture.identity.players = Object.fromEntries(seatRing.map(seat => [seat, playerName]));
  return JSON.stringify({...fixture, bundleSha256: sha256(JSON.stringify(canonical(fixture)))});
}

async function measureSetupNames(name, fixture, checkpoints, displayNameLimit, {plantCollision}) {
  for (const [label, playerName] of [["two-word", "Example Player"], ["max-length", "W".repeat(displayNameLimit)]]) {
    const serialized = withPlayerNames(fixture, playerName);
    const named = parseValidatedRenderBundle(Buffer.from(serialized));
    const samples = checkpoints.map(checkpoint =>
      ({...checkpoint, expectedSideNameLines: label === "two-word" ? [2, 2] : undefined}));
    const rows = await measure(`${name}-${label}`, samples, {fixture: named, fixtureBytes: serialized});
    assert.deepEqual(rows.filter(({validation}) => validation.status !== "passed")
      .map(({frame, validation}) => ({frame, validation})), [], `see ${name}-${label}-layout-evidence.json`);
    console.log(`${name}-${label} setup clearance: ${JSON.stringify(rows.map(row => row.roleClearance.lane.pairs))}`);
    if (label === "two-word" && plantCollision) {
      const [sample] = samples;
      const [planted] = await measure(`${name}-tail-overlap`, [sample], {
        fixture: named, fixtureBytes: serialized, tailOverlapFrame: sample.frame,
      });
      const roles = planted.safeAreaGeometry.pairedRoles;
      const call = roles.find(box => box.seat === "north" && box.setupCall);
      const pill = roles.find(box => box.seat === "north" && box.role === "namePill");
      assert.ok(gap(call.callBody, pill) >= 12 && gap(call.callTail, pill) < 0,
        "the planted tail touches the pill while the bubble body still clears it");
      assert.equal(planted.validation.status, "failed");
      assert.ok(planted.roleClearance.violations.some(({first, second, gapPx}) =>
        first === pill.id && second === call.id && gapPx < 0), "the pairwise gate detects the tail-only contact");
    }
  }
}

async function measureGroupedProjects(profile, fixtures, displayNameLimit) {
  const siri = [["C7", "C8", "C9"], ["H7", "H8", "H9"]];
  const cardGroups = {
    "dealer-buyer-baloot": siri,
    "eight-cards": [["CA", "DA", "HA", "SA"], ["CK", "DK", "HK", "SK"]],
    "five-card-sequence": [["H10", "H7", "H8", "H9", "HJ"], ["SA", "SK", "SQ"]],
    "hokum-baloot": siri,
    "hokum-fifty-baloot": [["H10", "H7", "H8", "H9"]],
    "hokum-five-card": [["C10", "C7", "C8", "C9", "CJ"]],
    "trump-siri-pause": [["H10", "H7", "H8", "H9", "HJ"], ["SA", "SK", "SQ"]],
    "two-siri": siri,
  };
  assert.deepEqual(Object.keys(fixtures).sort(), Object.keys(cardGroups));
  for (const [caseName, bundles] of Object.entries(fixtures)) {
    const combinations = new Set();
    for (const {bundle: fixture, label} of bundles) {
      const {observerSeat: observer, exportPreset} = fixture;
      const name = `${profile}-${caseName}-${exportPreset}-${label}`;
      if (label === "fourth-to-play") {
        await measureFourthToPlay(`${name}-short-name`, fixture, false);
        await measureFourthToPlay(`${name}-long-name`, fixture, true);
        continue;
      }
      if (label === observer) combinations.add(`${exportPreset}-${observer}`);
      const {buyer, dealer, projects} = layer(fixture, "context", "public-lifecycle");
      const trumpSiri = caseName === "trump-siri-pause";
      const dealerBuys = trumpSiri || caseName === "dealer-buyer-baloot";
      assert.deepEqual([buyer, dealer], dealerBuys ? ["west", "west"] : ["north", "east"]);
      const hokum = dealerBuys || caseName.startsWith("hokum-");
      const plays = playsFrom(fixture);
      const opening = dealerBuys ? ["S7", "SJ", "S9", "SK"] : ["S7", hokum ? "SK" : "SA", "D7", "SJ"];
      const prefix = trumpSiri ? ["S7", "S8", "D7", "SK", "SQ"] : hokum ? [...opening, "S8", "SA", "SQ"] : opening;
      assert.deepEqual(plays.slice(0, prefix.length).map(({card}) => card.code), prefix);
      const revealPlay = plays[hokum && !trumpSiri ? 6 : 4];
      assert.equal(revealPlay.seat, "west", "West reveals on their second turn");
      if (hokum) assert.equal(Boolean(revealPlay.baloot), !trumpSiri, "the engine distinguishes separate and included Baloot");
      const expected = cardGroups[caseName];
      assert.deepEqual(projects.filter(({owner, revealed}) => owner === "west" && revealed)
        .map(({cards}) => cards.map(({code}) => code).sort()).sort(), expected, "the groups come from the legal replay");
      const seat = seatRing[(seatRing.indexOf("west") - seatRing.indexOf(observer) + 6) % 4];
      if (trumpSiri || label === "after-baloot") {
        await measureProjectPause(name, fixture, seat,
          {badges: dealerBuys ? 2 : 0, cardGroups: expected, reviewCase: trumpSiri && observer === "south"});
        continue;
      }
      const {start, interval, deadline} = projectTiming(fixture, "west");
      const flightFrames = playbackMotionTiming(interval, fixture.presentation.motion).flightFrames;
      // Sample the whole reported triple while both calls have positive opacity.
      const frame = Math.ceil(hokum ? Math.min(start + flightFrames, deadline - 1) : start + flightFrames);
      if (hokum) {
        assert.ok(frame > start && frame < deadline, "the legal replay overlaps Baloot and the project call");
        if (exportPreset === "decision_clip") assert.equal(frame, 423);
      }
      const frames = [{phase: "replay", frame, buyerVisible: true, samples: ["grouped-project-turn"],
        groupedProject: {seat, cardGroups: expected},
        laneSample: {seat, announcement: frame < deadline, baloot: hokum, tray: true, badges: dealerBuys ? 2 : 0,
          concurrentCalls: hokum && frame < deadline},
        phoneCapture: ["eight-cards", "hokum-baloot"].includes(caseName) && seat === "south"}];
      if (caseName === "eight-cards") {
        const [openingBid, afterPurchase] = setupCheckpoints(fixture);
        const buyerSeat = seatRing[(seatRing.indexOf(buyer) - seatRing.indexOf(observer) + 6) % 4];
        const laneSample = {seat: buyerSeat, announcement: false, baloot: false, tray: false, setup: true};
        const bid = {...openingBid, viewerSetupCall: observer === buyer, laneSample};
        const setup = [bid, {...afterPurchase, laneSample}];
        frames.push(...setup);
        await measureSetupNames(`${name}-bid`, fixture, setup, displayNameLimit, {
          plantCollision: buyerSeat === "north" && exportPreset === "decision_clip" && profile === "saudi_common_v1",
        });
        const replay = fixture.timeline.segments.find(({stage}) => stage === "replay");
        frames.push({phase: "replay", frame: replay.startFrame, buyerVisible: true, samples: ["replay-entry"]});
      }
      if (dealerBuys) {
        const [, afterPurchase] = setupCheckpoints(fixture);
        const purchase = {...afterPurchase, laneSample: {seat, announcement: false, baloot: false, tray: false, setup: true, badges: 2}};
        frames.push(purchase);
        await measureSetupNames(`${name}-purchase`, fixture, [purchase], displayNameLimit, {plantCollision: false});
      }
      if (exportPreset === "hooked_flagship" && observer === "west" && caseName === "two-siri") {
        assert.deepEqual(fixture.timeline.segments.map(({stage}) => stage),
          ["hook", "rewind", "setup", "replay", "question", "reveal", "continuation", "outcome"]);
        frames.push({phase: "hook", frame: layoutFrames(fixture)[0].frame, buyerVisible: false, samples: ["pre-purchase-hook"]});
        frames.push(...rewindAndOutcomeCheckpoints(fixture), ...setupCheckpoints(fixture));
      }
      const serialized = JSON.stringify(fixture);
      await writeRenderEvidence(path.join(output, `${name}-bundle.json`), serialized);
      const rows = await measure(name, frames, {
        fixture: parseValidatedRenderBundle(Buffer.from(serialized)), fixtureBytes: serialized,
      });
      assert.deepEqual(rows.filter(({validation}) => validation.status !== "passed")
        .map(({phase, frame, validation}) => ({phase, frame, validation})), [], `see ${name}-layout-evidence.json`);
      console.log(`${name} lane clearance: ${JSON.stringify(rows[0].roleClearance.lane)}`);
      console.log(`${name} tray clearance: ${JSON.stringify(rows[0].groupedTray)}`);
    }
    assert.deepEqual([...combinations].sort(),
      ["decision_clip", "hooked_flagship"].flatMap(preset => seatRing.map(seat => `${preset}-${seat}`)).sort());
  }
}

async function measureFourthToPlay(name, template, longName) {
  assert.equal(assertEnginePause(template).pauseBeforePlayIndex, 3, "the real fourth actor sees all three opponent cards");
  const {bundleSha256: _, ...fixture} = structuredClone(template);
  fixture.identity.players = Object.fromEntries(seatRing.map((key, index) =>
    [key, longName ? ["Alexandria Example", "Constantine Example", "Maximilian Example", "Elizabeth Example"][index] : "A"]));
  const serialized = JSON.stringify({...fixture, bundleSha256: sha256(JSON.stringify(canonical(fixture)))});
  await writeRenderEvidence(path.join(output, `${name}-bundle.json`), serialized);
  const reveal = layoutFrames(fixture).find(({phase}) => phase === "reveal");
  const rows = await measure(name, [{...reveal, samples: ["fourth-to-play"], fourthToPlay: true}], {
    fixture: parseValidatedRenderBundle(Buffer.from(serialized)), fixtureBytes: serialized,
  });
  assert.equal(rows[0].validation.status, "passed", `${name} geometry failed; see ${name}-layout-evidence.json`);
}

try {
  const decisionFrames = [...checkpoints.values()].sort((first, second) => first.frame - second.frame);
  const decisionRows = await measure("decision-clip",
    [...decisionFrames, ...rewindAndOutcomeCheckpoints(bundleData), ...setupCheckpoints(bundleData), ...flightCheckpoints(bundleData)]);
  const oldFrames = steady.map(({frame}) => checkpoints.get(frame));
  const measured = await measure(
    "moving-overlap", [...oldFrames, checkpoints.get(overlapFrame)], {motionFrame: overlapFrame},
  );
  const baseline = measured.slice(0, -1);
  const transition = measured.at(-1);
  assert.ok(baseline.every(row => row.validation.status === "passed"), JSON.stringify(baseline));
  console.log(`Moving overlap: steady sampling passed at frames ${baseline.map(({frame}) => frame).join(", ")}.`);
  assert.equal(transition.validation.status, "failed");
  assert.deepEqual(transition.validation.disallowedIntersections?.map(({first, second}) => [first, second]),
    [["promptPill:0", "researchNotice:0"]]);
  assert.ok(transition.roleClearance.violations.some(({first, second}) => first === "notice:0" && second === "prompt:0"),
    "the pairwise measurement records the planted notice and prompt collision");
  console.log(`Moving overlap: transition sampling rejected frame ${transition.frame} for prompt/notice contact.`);

  assert.deepEqual(decisionRows.filter(({validation}) => validation.status !== "passed"), [],
    "decision-clip geometry failed; see decision-clip-layout-evidence.json");
  const noticeText = decisionRows.find(({phase, samples}) => phase === "hook" && samples.includes("steady")).noticeText;
  assert.ok(noticeText, "the notice text column is measured in the composition");
  assert.equal(noticeText.availablePx, noticeFit.availablePx, "notice validator budget matches the rendered text column");
  assert.equal(noticeText.fontPx, noticeFit.fontPx, "notice validator uses the rendered font size");
  assert.equal(noticeText.whiteSpace, "nowrap", "the composed notice stays on one line");
  assert.ok(noticeText.widthPx > 0 && noticeText.widthPx <= noticeText.availablePx,
    `the rendered notice must fit its text column: ${JSON.stringify(noticeText)}`);
  console.log(`Notice fit: validator ${JSON.stringify(noticeFit)}, composition ${JSON.stringify(noticeText)}`);

  const prototype = await readFile(path.join(repository, "outputs/professional-video-prototypes/render-bundle-hooked_flagship.json"));
  const {bundleSha256: _, ...flagship} = parseValidatedRenderBundle(prototype);
  assert.equal(flagship.exportPreset, "hooked_flagship");
  assert.deepEqual(flagship.timeline.segments.map(({stage}) => stage),
    ["hook", "rewind", "replay", "question", "reveal", "continuation", "outcome"]);
  flagship.presentation.majlis.research_notice = true;
  alignFlagshipFlightFrames(flagship);
  const serialized = JSON.stringify({...flagship, bundleSha256: sha256(JSON.stringify(canonical(flagship)))});
  await writeRenderEvidence(path.join(output, "flagship-bundle.json"), serialized);
  const flagshipFrames = layoutFrames(flagship).map(checkpoint => ({...checkpoint, samples: ["steady"]}));
  // The production-shaped input opens on the full deal after purchase.
  flagshipFrames.find(({phase}) => phase === "hook").buyerVisible = true;
  const flagshipRows = await measure("hooked-flagship",
    [...flagshipFrames, ...rewindAndOutcomeCheckpoints(flagship), ...flightCheckpoints(flagship)], {
    fixture: parseValidatedRenderBundle(Buffer.from(serialized)), fixtureBytes: serialized,
  });
  assert.deepEqual(flagshipRows.filter(({validation}) => validation.status !== "passed"), [],
    "flagship geometry failed; see hooked-flagship-layout-evidence.json");
  assert.ok(flagshipRows.some(row => row.safeAreaGeometry.bounds.hand.length === 8), "flagship exercises the full hand");
  for (const [preset, fixture] of [["decision-clip", bundleData], ["hooked-flagship", flagship]]) {
    await measureRoundSeatClearance(`${preset}-round`, fixture);
  }
  const r8 = parseValidatedRenderBundle(await readFile(r8Path));
  const r8Lifecycle = layer(r8, "context", "public-lifecycle");
  assert.deepEqual([r8.observerSeat, r8Lifecycle.buyer, r8Lifecycle.dealer], ["south", "north", "north"]);
  assert.ok(r8Lifecycle.projects.some(({owner, kind, cards, revealed}) =>
    owner === "west" && kind === "siri" && cards.length === 3 && revealed), "fixture includes west's revealed Siri");
  await measureRoundSeatClearance("r8-siri-round", r8, {r8: true});
  const r8North = parseValidatedRenderBundle(await readFile(r8NorthPath));
  const r8NorthLifecycle = layer(r8North, "context", "public-lifecycle");
  assert.equal(r8North.observerSeat, "north");
  assert.ok(r8NorthLifecycle.projects.some(({owner, kind, cards, revealed}) =>
    owner === "south" && kind === "siri" && cards.length === 3 && revealed), "fixture includes south's revealed Siri");
  const presets = ["decision_clip", "hooked_flagship"];
  await measureProjectCases("r8-north-siri", r8North, "south", presets, {reveal: true});
  // At the recorded cadence, the west Siri's second turn follows its call window.
  await measureProjectCases("r8-west-siri", r8, "west", presets);
  const decisionLifecycle = layer(bundleData, "continuation", "public-lifecycle");
  await measureProjectCases("buyer-project", bundleData, decisionLifecycle.buyer, presets, {reveal: true});
  const {displayNameLimit, profiles: groupedProjects} = JSON.parse(await readFile(projectBundlesPath, "utf8"));
  assert.ok(Number.isInteger(displayNameLimit) && displayNameLimit >= "Example Player".length);
  assert.deepEqual(Object.keys(groupedProjects).sort(), ["saudi_common_v1", "saudi_federation_2023_v8"]);
  for (const [profile, fixtures] of Object.entries(groupedProjects)) await measureGroupedProjects(profile, fixtures, displayNameLimit);
} finally {
  await browser.close({silent: true});
}
