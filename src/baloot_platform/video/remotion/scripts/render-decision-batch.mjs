import {readFile, mkdir} from "node:fs/promises";
import path from "node:path";
import {openBrowser, renderStill, selectComposition} from "@remotion/renderer";
import {cachedRemotionBundle} from "./remotion-bundle-cache.mjs";
import {parseValidatedRenderBundle} from "./render-options.mjs";
import {writeRenderEvidence} from "./render-output.mjs";

const chromiumOptions = process.platform === "linux" ? {enableMultiProcessOnLinux: true} : undefined;
const forbiddenBasenameCharacters = /[\\/:*?"<>|]/;

function requirePath(value, field, index) {
  if (typeof value !== "string" || !value.trim()) throw new Error(`batch manifest item ${index} requires a non-empty ${field} path`);
  return value;
}

function validateBasename(value, index) {
  if (typeof value !== "string" || !value.trim() || value === "." || value === ".." || forbiddenBasenameCharacters.test(value)) {
    throw new Error(`batch manifest item ${index} has an unsafe basename`);
  }
}

/** Render a manifest of observer-safe bundles using one bundle and Chromium process. */
export async function renderDecisionBatch({manifestPath, rendererRoot, assetsRoot}) {
  const manifest = JSON.parse(await readFile(manifestPath, "utf8"));
  if (!Array.isArray(manifest) || manifest.length === 0) throw new Error("batch manifest must be a non-empty JSON array");

  // Read and validate every item before creating output directories or launching Chromium.
  const items = [];
  const outputPaths = new Set();
  for (const [index, item] of manifest.entries()) {
    if (!item || typeof item !== "object" || Array.isArray(item)) throw new Error(`batch manifest item ${index} must be an object`);
    const bundlePath = path.resolve(requirePath(item.bundle, "bundle", index));
    const bundleData = parseValidatedRenderBundle(await readFile(bundlePath));
    if (bundleData.exportPreset !== "decision_clip") throw new Error(`batch manifest item ${index} requires a decision_clip bundle`);
    const totalFrames = bundleData.timeline?.totalFrames;
    if (!Number.isSafeInteger(totalFrames) || totalFrames <= 0) throw new Error(`batch manifest item ${index} has an invalid timeline totalFrames`);
    const questionSegment = item.frame === undefined ? segment(bundleData, "question") : undefined;
    const defaultFrame = questionSegment === undefined
      ? undefined
      : questionSegment.startFrame + Math.floor(questionSegment.durationFrames / 2);
    if (item.outputDir === undefined && item.output === undefined) throw new Error(`batch manifest item ${index} requires outputDir or output`);
    const outputDir = path.resolve(item.outputDir === undefined ? path.dirname(requirePath(item.output, "output", index)) : requirePath(item.outputDir, "outputDir", index));
    if (item.output !== undefined) requirePath(item.output, "output", index);
    if (item.basename !== undefined && typeof item.basename !== "string") throw new Error(`batch manifest item ${index} basename must be a string`);
    const basename = item.basename ?? (item.output === undefined ? `decision-${index + 1}` : path.basename(item.output, path.extname(item.output)));
    validateBasename(basename, index);
    const frame = item.frame ?? defaultFrame;
    if (!Number.isSafeInteger(frame) || frame < 0 || frame >= totalFrames) {
      throw new Error(`batch manifest item ${index} frame must be an integer in [0, totalFrames)`);
    }
    if (item.media !== undefined && typeof item.media !== "boolean") throw new Error(`batch manifest item ${index} media must be a boolean`);
    if (item.media === true) throw new Error("render-decision-batch is still-only; media production requires governed render-decision-clip qualification");
    const output = path.resolve(outputDir, `${basename}.png`);
    if (outputPaths.has(output)) throw new Error(`batch manifest has duplicate output path: ${output}`);
    outputPaths.add(output);
    items.push({bundlePath, bundleData, outputDir, basename, frame});
  }
  const renderShape = JSON.stringify(items[0].bundleData.render);
  if (items.some((item) => JSON.stringify(item.bundleData.render) !== renderShape)) throw new Error("batch manifest bundles must share one governed render profile");
  for (const item of items) await mkdir(item.outputDir, {recursive: true});

  const timings = {bundleMs: 0, browserMs: 0, selectCompositionMs: 0, stillMs: 0, mediaMs: 0, stillCount: 0, mediaCount: 0, itemCount: items.length};
  const bundleStarted = performance.now();
  const cached = await cachedRemotionBundle({rendererRoot, entryPoint: path.join(rendererRoot, "src/index.ts"), publicDir: assetsRoot});
  timings.bundleMs = Math.round(performance.now() - bundleStarted);
  timings.bundleCacheHit = cached.cached;
  const browserStarted = performance.now();
  let browser;
  try {
    browser = await openBrowser("chrome", {chromiumOptions});
    timings.browserMs = Math.round(performance.now() - browserStarted);
    const firstProps = {bundle: items[0].bundleData, reducedMotion: false};
    const selectStarted = performance.now();
    const composition = await selectComposition({serveUrl: cached.serveUrl, id: "ProfessionalDecisionClip", inputProps: firstProps, chromiumOptions, puppeteerInstance: browser});
    timings.selectCompositionMs = Math.round(performance.now() - selectStarted);
    for (const item of items) {
      const inputProps = {bundle: item.bundleData, reducedMotion: false};
      const itemComposition = {...composition, durationInFrames: item.bundleData.timeline.totalFrames, props: {...composition.props, ...inputProps}};
      const output = path.join(item.outputDir, `${item.basename}.png`);
      const started = performance.now();
      await renderStill({composition: itemComposition, serveUrl: cached.serveUrl, output, inputProps, imageFormat: "png", frame, overwrite: true, chromiumOptions, puppeteerInstance: browser});
      timings.stillMs += Math.round(performance.now() - started);
      timings.stillCount += 1;
    }
  } finally {
    await browser?.close({silent: true});
    await cached.cleanup?.();
  }
  const report = {...timings, totalMs: Math.round(timings.bundleMs + timings.browserMs + timings.selectCompositionMs + timings.stillMs + timings.mediaMs)};
  await writeRenderEvidence(path.join(items[0].outputDir, "batch-render-timings.json"), `${JSON.stringify(report, null, 2)}\n`);
  return report;
}

function segment(bundle, stage) {
  const found = bundle.timeline?.segments?.find((item) => item.stage === stage);
  if (!found) throw new Error(`missing governed timeline segment: ${stage}`);
  return found;
}
