import assert from "node:assert/strict";
import {mkdir, mkdtemp, readFile, rm, writeFile} from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {cacheStill, copyCachedStill, sourceFingerprint, waitForLock} from "../scripts/remotion-bundle-cache.mjs";
import {canUseFastStill} from "../scripts/render-decision-clip-policy.mjs";

test("still cache is content-addressed and copies only complete files", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "balootx-remotion-cache-"));
  const previous = process.env.BALOOT_REMOTION_STILL_CACHE_DIR;
  process.env.BALOOT_REMOTION_STILL_CACHE_DIR = path.join(root, "cache");
  try {
    const source = path.join(root, "source.png");
    const destination = path.join(root, "destination.png");
    await writeFile(source, "synthetic-png");
    const sourceHash = "a".repeat(64);
    const bundleInputSha256 = "b".repeat(64);
    const stillProps = {bundle: {id: "fixture"}, reducedMotion: false};
    await cacheStill({sourceHash, bundleInputSha256, frame: 12, stillProps, source});
    assert.equal(await copyCachedStill({sourceHash, bundleInputSha256, frame: 12, stillProps, destination}), true);
    assert.equal((await readFile(destination, "utf8")), "synthetic-png");
    assert.equal(await copyCachedStill({sourceHash: "c".repeat(64), bundleInputSha256, frame: 12, stillProps, destination}), false);
  } finally {
    if (previous === undefined) delete process.env.BALOOT_REMOTION_STILL_CACHE_DIR;
    else process.env.BALOOT_REMOTION_STILL_CACHE_DIR = previous;
    await rm(root, {recursive: true, force: true});
  }
});

test("source fingerprint changes for CSS, TSX, and public assets", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "balootx-remotion-fingerprint-"));
  try {
    await mkdir(path.join(root, "src"), {recursive: true});
    await mkdir(path.join(root, "public"), {recursive: true});
    const entryPoint = path.join(root, "src/index.tsx");
    const css = path.join(root, "src/style.css");
    const asset = path.join(root, "public/card.svg");
    await writeFile(entryPoint, "export const value = 1;");
    await writeFile(css, ".card { color: red; }");
    await writeFile(asset, "<svg>red</svg>");
    const initial = await sourceFingerprint({rendererRoot: root, entryPoint, publicDir: path.join(root, "public")});
    for (const [file, content] of [[css, ".card { color: blue; }"], [entryPoint, "export const value = 2;"], [asset, "<svg>blue</svg>"]]) {
      await writeFile(file, content);
      const changed = await sourceFingerprint({rendererRoot: root, entryPoint, publicDir: path.join(root, "public")});
      assert.notEqual(changed, initial);
      await writeFile(file, file === css ? ".card { color: red; }" : file === entryPoint ? "export const value = 1;" : "<svg>red</svg>");
    }
  } finally {
    await rm(root, {recursive: true, force: true});
  }
});

test("layout-qualified bundles cannot use the single-still fast path", () => {
  assert.equal(canUseFastStill({table: {}, singleStill: true, stillsOnly: true, layoutOnly: false, playbackEvidence: false}), false);
  assert.equal(canUseFastStill({table: null, singleStill: true, stillsOnly: true, layoutOnly: false, playbackEvidence: false}), true);
});

test("waitForLock tolerates a concurrent lock release", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "balootx-remotion-lock-"));
  const lock = path.join(root, "bundle.lock");
  await mkdir(lock);
  try {
    const release = new Promise((resolve, reject) => {
      setImmediate(async () => {
        try {
          await rm(lock, {recursive: true, force: true});
          resolve();
        } catch (error) {
          reject(error);
        }
      });
    });
    await Promise.all([waitForLock(lock, 2_000), release]);
    await rm(lock, {recursive: true, force: true});
  } finally {
    await rm(root, {recursive: true, force: true});
  }
});
