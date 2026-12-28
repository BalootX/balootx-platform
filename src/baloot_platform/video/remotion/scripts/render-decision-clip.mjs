import {readFile} from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import {bundle} from "@remotion/bundler";
import {openBrowser, renderMedia, renderStill, selectComposition} from "@remotion/renderer";
import {bt709FfmpegOverride} from "./ffmpeg-profile.mjs";
import {governedH264Options, readDecisionClipCheckpoints} from "./render-options.mjs";
import {createRenderOutput, writeRenderEvidence} from "./render-output.mjs";
import {checkLayoutGeometry, fileSha256, layoutMeasurementMarker, loadLayoutTable, pngHash, propsSha256, sha256} from "./layout-gate.mjs";

const rendererRoot = process.cwd();
const repositoryRoot = path.resolve(rendererRoot, "../../../..");
const assetsRoot = process.env.BALOOTX_ASSETS_ROOT ?? path.join(repositoryRoot, "assets");
const args = process.argv.slice(2);
const measure = args[0] === "--measure-layout";
const hookOnly = args[0] === "--check-hook";
const layoutOnly = measure || hookOnly;
if ((layoutOnly && args.length !== 3) || (!layoutOnly && (args.length > 2 || args.some(arg => arg.startsWith("--"))))) {
  throw new Error("usage: render-decision-clip.mjs [--measure-layout | --check-hook] [bundle output]");
}
const inputPath = layoutOnly ? args[1] : process.env.BALOOTX_RENDER_BUNDLE ?? args[0] ?? path.join(repositoryRoot, "outputs/professional-video-prototypes/render-bundle-decision.json");
const outputDir = layoutOnly ? args[2] : process.env.BALOOTX_RENDER_OUTPUT ?? args[1] ?? path.join(repositoryRoot, "outputs/professional-video-decision");
const outputBase = measure ? "NEVER_POST-layout-measurement" : process.env.BALOOTX_RENDER_BASENAME ?? "balootx-decision-clip";
const outputPath = path.join(outputDir, `${outputBase}.mp4`);
const stillsOnly = process.env.BALOOTX_STILLS_ONLY === "1";
const playbackEvidence = !layoutOnly && process.env.BALOOTX_PLAYBACK_EVIDENCE === "1";
const chromiumOptions = process.platform === "linux" ? {enableMultiProcessOnLinux: true} : undefined;
const inputBytes = await readFile(inputPath);
const plan = readDecisionClipCheckpoints(inputBytes, layoutOnly ? "layout" : playbackEvidence ? "playback" : "full");
const bundleData = JSON.parse(inputBytes.toString("utf8"));
const qualifyLayout = bundleData.presentation?.majlis?.research_notice === true;
if (measure && (!qualifyLayout || stillsOnly)) throw new Error("layout measurement requires a red notice MP4");
if (hookOnly && (!qualifyLayout || bundleData.exportPreset !== "decision_clip")) {
  throw new Error("hook layout check requires a research-notice decision clip");
}
const table = qualifyLayout ? await loadLayoutTable({
  measure,
  file: process.env.BALOOTX_LAYOUT_TABLE,
  expectedSha256: process.env.BALOOTX_LAYOUT_TABLE_SHA256,
}) : null;
const geometryFrames = table ? plan.canonical.filter(({phase}) => !hookOnly || phase === "hook") : [];
const layoutBinding = table && {
  mode: measure ? "measurement" : "qualification",
  bundleFileSha256: sha256(inputBytes),
  bundleSha256: bundleData.bundleSha256,
  tableSha256: table.tableSha256,
};
const layoutEvidence = table && {
  schemaVersion: layoutOnly ? 1 : plan.layoutReceiptVersion,
  status: "running", binding: {...layoutBinding, propsSha256: propsSha256(bundleData)}, items: [],
  ...(!layoutOnly ? {additionalCheckpoints: []} : {}),
  ...(measure ? {disposition: "NEVER_POST", postingAuthorized: false} : {}),
  ...(hookOnly ? {scope: "hook", postingAuthorized: false} : {}),
};
const layoutPath = path.join(outputDir, hookOnly ? "hook-layout-evidence.json" : measure ? "layout-measurement.json" : "layout-evidence.json");
const saveLayout = () => writeRenderEvidence(layoutPath, `${JSON.stringify(layoutEvidence, null, 2)}\n`);
const mediaRenderOptions = hookOnly ? null : governedH264Options(bundleData.render);
const inputProps = {
  bundle: bundleData,
  reducedMotion: false,
};
const timeline = bundleData.timeline;
const segment = stage => {
  const value = timeline.segments.find(item => item.stage === stage);
  if (!value) throw new Error(`missing governed timeline segment: ${stage}`);
  return value;
};
const timestamp = frames => {
  const milliseconds = Math.round((frames * 1000) / bundleData.render.fps);
  const hours = Math.floor(milliseconds / 3600000);
  const minutes = Math.floor((milliseconds % 3600000) / 60000);
  const seconds = Math.floor((milliseconds % 60000) / 1000);
  const millis = milliseconds % 1000;
  return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${String(millis).padStart(3, "0")}`;
};

await createRenderOutput(outputDir, outputBase);
if (table) {
  await writeRenderEvidence(path.join(outputDir, "layout-table.json"), table.bytes);
  await saveLayout();
}
const revealScene = bundleData.scenes.find((scene) => scene.stage === "reveal");
const analysisLayer = revealScene?.layers.find((layer) => layer.id === "analysis");
if (!hookOnly) {
  const showJustification = bundleData.presentation?.presentation?.show_justification_text !== false;
  const captionSegment = segment("reveal");
  const captionText = showJustification
    ? bundleData.localizations[analysisLayer?.content?.reasonKey ?? "video.analysis.expert_reason"]
    : "";
  if (showJustification && !captionText) throw new Error("Missing governed reveal localization");
  await writeRenderEvidence(
    path.join(outputDir, `${outputBase}.ar.vtt`),
    showJustification
      ? `WEBVTT\n\n${timestamp(captionSegment.startFrame)} --> ${timestamp(captionSegment.startFrame + Math.min(240, captionSegment.durationFrames))}\n${captionText}\n`
      : "WEBVTT\n\n",
  );
}
const serveUrl = await bundle({
  entryPoint: path.join(rendererRoot, "src/index.ts"),
  publicDir: assetsRoot,
  enableCaching: process.env.BALOOTX_DISABLE_BUNDLE_CACHE !== "1",
  onProgress: () => undefined,
});
const browser = await openBrowser("chrome", {chromiumOptions});
try {
const composition = await selectComposition({serveUrl, id: "ProfessionalDecisionClip", inputProps, chromiumOptions, puppeteerInstance: browser});
const layoutStills = geometryFrames.map(({phase, frame}) => [`layout-${phase}`, frame, phase]);
const checkpoints = layoutOnly ? layoutStills : plan.stills;
const evidence = [];
for (const [name, frame, phase, completedPlayCount] of checkpoints) {
  let renderedDom;
  let geometry;
  const geometryFrame = table && {
    frame,
    phase: timeline.segments.find(segment => frame >= segment.startFrame
      && frame < segment.startFrame + segment.durationFrames)?.stage,
  };
  if (geometryFrame && !geometryFrame.phase) throw new Error(`layout gate frame ${frame}: missing timeline phase`);
  const capturePlayback = playbackEvidence && phase && Number.isInteger(completedPlayCount);
  const stillProps = {
    ...inputProps,
    ...(capturePlayback || geometryFrame ? {capturePlaybackDom: true} : {}),
    ...(geometryFrame ? {layoutBinding} : {}),
  };
  const stillPath = path.join(outputDir, `${name}.png`);
  await renderStill({
    composition: {...composition, props: {...composition.props, ...stillProps}},
    serveUrl,
    output: stillPath,
    inputProps: stillProps,
    onArtifact: artifact => {
      if (artifact.filename === "playback-dom.json") renderedDom = JSON.parse(String(artifact.content));
      if (artifact.filename === "layout-geometry.json") geometry = JSON.parse(String(artifact.content));
    },
    imageFormat: "png",
    frame,
    overwrite: true,
    chromiumOptions,
    puppeteerInstance: browser,
  });
  if (geometryFrame) {
    const {width, height} = bundleData.render;
    const row = {...geometry, source: `${name}.png`, pngSha256: pngHash(await readFile(stillPath), width, height)};
    const canonicalCheckpoint = geometryFrames.some(expected => expected.frame === frame && expected.phase === geometryFrame.phase);
    (canonicalCheckpoint ? layoutEvidence.items : layoutEvidence.additionalCheckpoints).push(row);
    try {
      row.validation = checkLayoutGeometry(geometry, {...geometryFrame, width, height,
        binding: layoutEvidence.binding, presentation: bundleData.presentation}, table);
    } catch (error) {
      row.validation = error.validation ?? {status: "failed", error: String(error)};
      layoutEvidence.status = "failed";
      await saveLayout();
      throw error;
    }
  }
  if (capturePlayback) {
    if (!renderedDom || renderedDom.frame !== frame || renderedDom.completedPlayCount !== completedPlayCount) {
      throw new Error(`Decision-clip DOM checkpoint mismatch: ${JSON.stringify({phase, frame, completedPlayCount, renderedDom})}`);
    }
    evidence.push({phase, completedPlayCount, frame, source: `${name}.png`, renderedDom});
  }
}
if (table) {
  if (layoutEvidence.items.length !== geometryFrames.length
      || (!layoutOnly && layoutEvidence.items.length + layoutEvidence.additionalCheckpoints.length !== checkpoints.length)) {
    throw new Error("layout checkpoints missing");
  }
  layoutEvidence.items = geometryFrames.map(({phase}) => layoutEvidence.items.find(row => row.phase === phase));
  layoutEvidence.status = "stills_passed";
  await saveLayout();
}
if (playbackEvidence) await writeRenderEvidence(path.join(outputDir, "playback-evidence.json"),
  `${JSON.stringify({schemaVersion: 1, items: evidence}, null, 2)}\n`);
if (hookOnly) {
  process.stdout.write(`${layoutPath}\n`);
} else if (!stillsOnly) {
  await renderMedia({
    composition,
    serveUrl,
    outputLocation: outputPath,
    inputProps,
    ...mediaRenderOptions,
    colorSpace: "bt709",
    ffmpegOverride: measure ? ({args}) => {
      const governed = bt709FfmpegOverride({args});
      return [...governed.slice(0, -1), "-metadata", `comment=${layoutMeasurementMarker}`, governed.at(-1)];
    } : bt709FfmpegOverride,
    disallowParallelEncoding: true,
    audioCodec: "aac",
    audioBitrate: "192k",
    overwrite: true,
    chromiumOptions,
    puppeteerInstance: browser,
  });
  if (table) {
    const videoSha256 = await fileSha256(outputPath);
    if (!measure && table.forbidden.includes(videoSha256)) throw new Error("layout measurement MP4 is permanently NEVER_POST");
    Object.assign(layoutEvidence, {status: measure ? "measured" : "passed", videoSha256});
    await saveLayout();
  }
  process.stdout.write(`${outputPath}\n`);
}
} finally {
  await browser.close({silent: true});
}
