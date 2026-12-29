import {readFile, mkdir, writeFile} from "node:fs/promises";
import path from "node:path";
import {openBrowser, renderMedia, renderStill, selectComposition} from "@remotion/renderer";
import {cachedRemotionBundle} from "./remotion-bundle-cache.mjs";
import {governedH264Options, parseValidatedRenderBundle} from "./render-options.mjs";
import {bt709FfmpegOverride} from "./ffmpeg-profile.mjs";

const chromiumOptions = process.platform === "linux" ? {enableMultiProcessOnLinux: true} : undefined;

const segment = (bundle, stage) => {
  const found = bundle.timeline?.segments?.find((item) => item.stage === stage);
  if (!found) throw new Error(`missing governed timeline segment: ${stage}`);
  return found;
};

/** Render a manifest of observer-safe bundles using one bundle and Chromium process. */
export async function renderDecisionBatch({manifestPath, rendererRoot, assetsRoot}) {
  const manifest = JSON.parse(await readFile(manifestPath, "utf8"));
  if (!Array.isArray(manifest) || manifest.length === 0) {
    throw new Error("batch manifest must be a non-empty JSON array");
  }
  const items = [];
  for (const [index, item] of manifest.entries()) {
    if (!item || typeof item !== "object" || typeof item.bundle !== "string") {
      throw new Error(`batch manifest item ${index} requires a bundle path`);
    }
    const bundlePath = path.resolve(item.bundle);
    const bundleData = parseValidatedRenderBundle(await readFile(bundlePath));
    if (bundleData.exportPreset !== "decision_clip") {
      throw new Error(`batch manifest item ${index} requires a decision_clip bundle`);
    }
    if (typeof item.outputDir !== "string" && typeof item.output !== "string") {
      throw new Error(`batch manifest item ${index} requires outputDir or output`);
    }
    const outputDir = path.resolve(item.outputDir || path.dirname(item.output));
    const basename = item.basename || (item.output ? path.basename(item.output, path.extname(item.output)) : `decision-${index + 1}`);
    await mkdir(outputDir, {recursive: true});
    items.push({bundlePath, bundleData, outputDir, basename, frame: item.frame, media: item.media === true});
  }
  const renderShape = JSON.stringify(items[0].bundleData.render);
  if (items.some((item) => JSON.stringify(item.bundleData.render) !== renderShape)) {
    throw new Error("batch manifest bundles must share one governed render profile");
  }
  const timings = {bundleMs: 0, browserMs: 0, selectCompositionMs: 0, stillMs: 0, mediaMs: 0, stillCount: 0, mediaCount: 0, itemCount: items.length};
  const bundleStarted = performance.now();
  const cached = await cachedRemotionBundle({
    rendererRoot,
    entryPoint: path.join(rendererRoot, "src/index.ts"),
    publicDir: assetsRoot,
  });
  timings.bundleMs = Math.round(performance.now() - bundleStarted);
  timings.bundleCacheHit = cached.cached;
  const browserStarted = performance.now();
  const browser = await openBrowser("chrome", {chromiumOptions});
  timings.browserMs = Math.round(performance.now() - browserStarted);
  try {
    const firstProps = {bundle: items[0].bundleData, reducedMotion: false};
    const selectStarted = performance.now();
    const composition = await selectComposition({serveUrl: cached.serveUrl, id: "ProfessionalDecisionClip", inputProps: firstProps, chromiumOptions, puppeteerInstance: browser});
    timings.selectCompositionMs = Math.round(performance.now() - selectStarted);
    for (const item of items) {
      const inputProps = {bundle: item.bundleData, reducedMotion: false};
      const frame = Number.isInteger(item.frame) ? item.frame : segment(item.bundleData, "question").startFrame + Math.floor(segment(item.bundleData, "question").durationFrames / 2);
      const output = path.join(item.outputDir, `${item.basename}.png`);
      const started = performance.now();
      await renderStill({
        composition: {...composition, props: {...composition.props, ...inputProps}},
        serveUrl: cached.serveUrl,
        output,
        inputProps,
        imageFormat: "png",
        frame,
        overwrite: true,
        chromiumOptions,
        puppeteerInstance: browser,
      });
      timings.stillMs += Math.round(performance.now() - started);
      timings.stillCount += 1;
      if (item.media) {
        const mediaStarted = performance.now();
        const mediaOptions = governedH264Options(item.bundleData.render);
        await renderMedia({
          composition: {...composition, props: {...composition.props, ...inputProps}},
          serveUrl: cached.serveUrl,
          outputLocation: path.join(item.outputDir, `${item.basename}.mp4`),
          inputProps,
          ...mediaOptions,
          colorSpace: "bt709",
          ffmpegOverride: bt709FfmpegOverride,
          disallowParallelEncoding: true,
          audioCodec: "aac",
          audioBitrate: "192k",
          overwrite: true,
          chromiumOptions,
          puppeteerInstance: browser,
        });
        timings.mediaMs += Math.round(performance.now() - mediaStarted);
        timings.mediaCount += 1;
      }
    }
  } finally {
    await browser.close({silent: true});
  }
  const report = {...timings, totalMs: Math.round(timings.bundleMs + timings.browserMs + timings.selectCompositionMs + timings.stillMs + timings.mediaMs)};
  await writeFile(path.join(items[0].outputDir, "batch-render-timings.json"), `${JSON.stringify(report, null, 2)}\n`);
  return report;
}
