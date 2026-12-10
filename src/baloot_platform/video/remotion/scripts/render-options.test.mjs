import assert from "node:assert/strict";
import {mkdtempSync, rmSync, writeFileSync} from "node:fs";
import test from "node:test";
import {availableParallelism, tmpdir} from "node:os";
import {join} from "node:path";
import {RenderInternals} from "@remotion/renderer";
import {cgroupCpuLimit, governedH264Options, hostSafeConcurrency, verifiedTypeScriptOverride} from "./render-options.mjs";

test("hosted bundling uses the verified config with a separate runtime root", t => {
  const root = mkdtempSync(join(tmpdir(), "remotion-tsconfig-"));
  t.after(() => rmSync(root, {recursive: true, force: true}));
  const tsconfigPath = join(root, "tsconfig.json");
  const tsconfigRaw = '{"compilerOptions":{"jsx":"react-jsx"}}';
  writeFileSync(tsconfigPath, tsconfigRaw);
  const makeLoader = () => ({
    loader: join("dependencies", "esbuild-loader", "index.js"),
    options: {remotionRoot: join(root, "runtime"), target: "chrome85"},
  });
  const typescript = {test: /\.tsx?$/, use: [makeLoader()]};
  const javascript = {test: /\.jsx?$/, use: [makeLoader()]};
  const config = {module: {rules: [typescript, javascript]}};
  const override = verifiedTypeScriptOverride(root);
  assert.equal(override(config), config);
  for (const rule of [typescript, javascript]) {
    assert.equal(rule.use[0].options.tsconfigRaw, tsconfigRaw);
    assert.equal(rule.use[0].options.target, "chrome85");
  }
  assert.throws(() => override({module: {rules: [javascript]}}), /TS\/TSX esbuild loader is missing/);
  const replacement = {...typescript, use: [{loader: "another-loader"}]};
  assert.throws(() => override({module: {rules: [replacement, javascript]}}), /TS\/TSX esbuild loader is missing/);
  rmSync(tsconfigPath);
  assert.throws(() => verifiedTypeScriptOverride(root), {code: "ENOENT"});
});

test("all render entrypoints respect process CPU availability", () => {
  const render = {codec: "libx264", pixel_format: "yuv420p", preset: "fast", concurrency: 32, crf: 18, audio_rate: 48000};
  assert.equal(governedH264Options(render).concurrency, Math.min(32, availableParallelism(), RenderInternals.getMaxConcurrency(), cgroupCpuLimit()));
  assert.equal(render.concurrency, 32);
});

test("renderer admission can be narrower than Node CPU availability", () => {
  const original = RenderInternals.getMaxConcurrency;
  try {
    RenderInternals.getMaxConcurrency = () => 1;
    const render = {codec: "libx264", pixel_format: "yuv420p", preset: "fast", concurrency: 4, crf: 18, audio_rate: 48000};
    assert.equal(governedH264Options(render).concurrency, 1);
    assert.equal(render.concurrency, 4);
  } finally {
    RenderInternals.getMaxConcurrency = original;
  }
});

test("renderer caps concurrency at idle and under sustained pressure", () => {
  assert.equal(hostSafeConcurrency(6, 24, 0.1), 4);
  assert.equal(hostSafeConcurrency(6, 24, 0.3), 2);
  assert.equal(hostSafeConcurrency(6, 24, 0.6), 1);
  assert.equal(hostSafeConcurrency(6, 24, 0.9), 1);
  assert.equal(hostSafeConcurrency(2, 24, 0.1), 2);
  assert.equal(hostSafeConcurrency(6, 9, 0.1), 1);
});

test("small and quota-bound renderers reserve headroom and honor pressure", () => {
  for (const [busy, expected] of [[0.1, 3], [0.5, 2], [0.9, 1]]) {
    assert.equal(hostSafeConcurrency(6, 40, busy, 4), expected);
    assert.equal(hostSafeConcurrency(6, 4, busy), expected);
  }
  assert.equal(hostSafeConcurrency(6, 8, 0.1), 6);
  assert.equal(hostSafeConcurrency(6, 40, 0.1, 8), 6);
  assert.equal(hostSafeConcurrency(6, 40, 0.9, 8), 1);
  assert.equal(hostSafeConcurrency(6, 1, 0.1), 1);
  assert.equal(hostSafeConcurrency(2, 40, 0.1, 4), 2);
});
