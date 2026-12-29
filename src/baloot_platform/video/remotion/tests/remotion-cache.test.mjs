import assert from "node:assert/strict";
import {mkdtemp, readFile, rm, writeFile} from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {cacheStill, copyCachedStill} from "../scripts/remotion-bundle-cache.mjs";

test("still cache is content-addressed and copies only complete files", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "balootx-remotion-cache-"));
  const previous = process.env.BALOOT_REMOTION_STILL_CACHE_DIR;
  process.env.BALOOT_REMOTION_STILL_CACHE_DIR = path.join(root, "cache");
  try {
    const source = path.join(root, "source.png");
    const destination = path.join(root, "destination.png");
    await writeFile(source, "synthetic-png");
    await cacheStill({bundleHash: "bundle-a", frame: 12, source});
    assert.equal(await copyCachedStill({bundleHash: "bundle-a", frame: 12, destination}), true);
    assert.equal((await readFile(destination, "utf8")), "synthetic-png");
    assert.equal(await copyCachedStill({bundleHash: "bundle-b", frame: 12, destination}), false);
  } finally {
    if (previous === undefined) delete process.env.BALOOT_REMOTION_STILL_CACHE_DIR;
    else process.env.BALOOT_REMOTION_STILL_CACHE_DIR = previous;
    await rm(root, {recursive: true, force: true});
  }
});
