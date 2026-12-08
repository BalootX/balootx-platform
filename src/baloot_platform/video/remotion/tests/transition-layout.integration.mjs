import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import path from "node:path";
import {fileURLToPath} from "node:url";
import {bundle} from "@remotion/bundler";
import {openBrowser, renderStill, selectComposition} from "@remotion/renderer";
import {canonical, checkLayoutGeometry, layoutFrames, loadLayoutTable, pngHash, propsSha256, sha256} from "../scripts/layout-gate.mjs";
import {parseValidatedRenderBundle} from "../scripts/render-options.mjs";
import {createRenderOutput, writeRenderEvidence} from "../scripts/render-output.mjs";

const [inputPath, output] = process.argv.slice(2);
const repository = fileURLToPath(new URL("../../../../../", import.meta.url));
const bytes = await readFile(inputPath);
const bundleData = parseValidatedRenderBundle(bytes);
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

function assertSafeArea(geometry, {bounds, essential}, fixture) {
  const {width, height} = fixture.render;
  const {top_px, right_px, bottom_px, left_px} = fixture.presentation.safe_areas;
  const [notice] = geometry.roles.researchNotice.items;
  assert.deepEqual([notice.left, notice.top, notice.right, notice.bottom],
    [left_px, top_px, width - right_px, top_px + table.noticeHeightPx]);
  const hud = geometry.roles.broadcastHud.items[0];
  assert.ok(hud.top > notice.bottom, "the score plaque clears the notice");
  assert.ok(bounds.table[0].top > bounds.namePills[0].bottom, "the north pill clears the table");
  const boxes = [...Object.values(geometry.roles).flatMap(({items}) => items),
    ...Object.values(essential).flat()].filter(({visible}) => visible);
  for (const {left, top, right, bottom} of boxes) {
    assert.ok(left >= left_px && top >= top_px && right <= width - right_px && bottom <= height - bottom_px,
      `content outside configured insets: ${JSON.stringify({left, top, right, bottom})}`);
  }
  const gap = (a, b) => Math.max(b.left - a.right, a.left - b.right, b.top - a.bottom, a.top - b.bottom);
  for (const badge of bounds.reveal) {
    for (const pill of bounds.namePills) assert.ok(gap(badge, pill) >= 12, "answer badge clears each name pill by 12 px");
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

async function measure(name, frames, {motionFrame, fixture = bundleData, fixtureBytes = bytes} = {}) {
  const {width, height} = fixture.render;
  const layoutBinding = {
    mode: "qualification", bundleFileSha256: sha256(fixtureBytes),
    bundleSha256: fixture.bundleSha256, tableSha256: table.tableSha256,
  };
  const binding = {...layoutBinding, propsSha256: propsSha256(fixture)};
  const fixtureProps = motionFrame === undefined ? {} : {overlapFrame: motionFrame};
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
          },
        });
        Object.assign(row, {geometry, pngSha256: pngHash(await readFile(stillPath), width, height)});
        if (checkpoint.expectedCountdown !== undefined) {
          assert.equal(row.countdownText, checkpoint.expectedCountdown, `rendered countdown at frame ${frame}`);
        }
        if (fixture.exportPreset === "decision_clip" || phase === "question" || phase === "reveal") {
          row.validation = checkLayoutGeometry(geometry, {...checkpoint, width, height, playDecision: decisionKind === "play", binding}, table);
        }
        if (motionFrame === undefined) {
          assert.deepEqual(row.validation.intersections ?? [], [], "the layout uses no overlap allowances");
          row.minimumInsetsClearancePx = assertSafeArea(geometry, row.safeAreaGeometry, fixture);
        }
        row.validation = {...row.validation, status: "passed"};
      } catch (error) {
        row.validation = error.validation ?? {status: "failed", error: String(error)};
      }
      console.log(`${name} ${phase} frame ${frame} (${checkpoint.samples.join(", ")}): ${row.validation.status}`);
    }
  } finally {
    await writeRenderEvidence(path.join(output, `${name}-layout-evidence.json`), `${JSON.stringify(report, null, 2)}\n`);
  }
  return report.items;
}

try {
  const decisionFrames = [...checkpoints.values()].sort((first, second) => first.frame - second.frame);
  const decisionRows = await measure("decision-clip", decisionFrames);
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
  console.log(`Moving overlap: transition sampling rejected frame ${transition.frame} for prompt/notice contact.`);

  assert.deepEqual(decisionRows.filter(({validation}) => validation.status !== "passed"), [],
    "decision-clip geometry failed; see decision-clip-layout-evidence.json");

  const prototype = await readFile(path.join(repository, "outputs/professional-video-prototypes/render-bundle-hooked_flagship.json"));
  const {bundleSha256: _, ...flagship} = parseValidatedRenderBundle(prototype);
  flagship.presentation.majlis.research_notice = true;
  const serialized = JSON.stringify({...flagship, bundleSha256: sha256(JSON.stringify(canonical(flagship)))});
  await writeRenderEvidence(path.join(output, "flagship-bundle.json"), serialized);
  const flagshipFrames = layoutFrames(flagship).map(checkpoint => ({...checkpoint, samples: ["steady"]}));
  const setup = flagship.timeline.segments.find(({stage}) => stage === "setup");
  if (setup) flagshipFrames.push({phase: "setup", frame: setup.startFrame + setup.durationFrames - 1, samples: ["after-purchase"]});
  const flagshipRows = await measure("hooked-flagship", flagshipFrames, {
    fixture: parseValidatedRenderBundle(Buffer.from(serialized)), fixtureBytes: serialized,
  });
  assert.deepEqual(flagshipRows.filter(({validation}) => validation.status !== "passed"), [],
    "flagship geometry failed; see hooked-flagship-layout-evidence.json");
  assert.ok(flagshipRows.some(row => row.safeAreaGeometry.bounds.hand.length === 8), "flagship exercises the full hand");
} finally {
  await browser.close({silent: true});
}
