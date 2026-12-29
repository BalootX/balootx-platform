import {createHash} from "node:crypto";
import {existsSync} from "node:fs";
import {copyFile, mkdir, readdir, readFile, rename, rm, stat} from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import {bundle} from "@remotion/bundler";

const CACHE_VERSION = "v1";

async function filesUnder(root) {
  const entries = [];
  async function walk(directory) {
    for (const entry of await readdir(directory, {withFileTypes: true})) {
      const file = path.join(directory, entry.name);
      if (entry.isDirectory()) await walk(file);
      else entries.push(file);
    }
  }
  if (existsSync(root)) await walk(root);
  return entries.sort();
}

async function sourceFingerprint(rendererRoot) {
  const files = await filesUnder(path.join(rendererRoot, "src"));
  for (const name of ["package-lock.json", "package.json"]) {
    const file = path.join(rendererRoot, name);
    if (existsSync(file)) files.push(file);
  }
  for (const entry of await readdir(rendererRoot, {withFileTypes: true})) {
    if (entry.isFile() && /^remotion\.config\.[cm]?[jt]s$/.test(entry.name)) {
      files.push(path.join(rendererRoot, entry.name));
    }
  }
  const hash = createHash("sha256");
  for (const file of [...new Set(files)].sort()) {
    hash.update(path.relative(rendererRoot, file));
    hash.update(await readFile(file));
  }
  return hash.digest("hex");
}

async function validBundle(directory) {
  try {
    const index = await stat(path.join(directory, "index.html"));
    const files = await filesUnder(directory);
    return index.isFile() && files.some((file) => /\.js$/.test(file));
  } catch {
    return false;
  }
}

function cacheRoot(rendererRoot) {
  return process.env.BALOOT_REMOTION_BUNDLE_CACHE_DIR ||
    path.join(os.homedir(), ".cache", "balootx", "remotion-bundles");
}

function stillCacheRoot() {
  return process.env.BALOOT_REMOTION_STILL_CACHE_DIR ||
    path.join(os.homedir(), ".cache", "balootx", "remotion-stills");
}

export async function copyCachedStill({bundleHash, frame, destination}) {
  if (process.env.BALOOT_REMOTION_DISABLE_STILL_CACHE === "1") return false;
  const source = path.join(stillCacheRoot(), `${bundleHash}-${frame}.png`);
  try {
    if ((await stat(source)).size <= 0) return false;
    await copyFile(source, destination);
    return true;
  } catch {
    return false;
  }
}

export async function cacheStill({bundleHash, frame, source}) {
  if (process.env.BALOOT_REMOTION_DISABLE_STILL_CACHE === "1") return;
  const root = stillCacheRoot();
  await mkdir(root, {recursive: true});
  const destination = path.join(root, `${bundleHash}-${frame}.png`);
  if (existsSync(destination)) return;
  const temporary = `${destination}.tmp-${process.pid}-${Date.now()}`;
  try {
    await copyFile(source, temporary);
    await rename(temporary, destination);
  } finally {
    await rm(temporary, {force: true});
  }
}

async function waitForLock(lock, timeoutMs = 120_000) {
  const started = Date.now();
  while (true) {
    try {
      await mkdir(lock);
      return;
    } catch (error) {
      if (error.code !== "EEXIST" || Date.now() - started >= timeoutMs) throw error;
      try {
        const age = Date.now() - (await stat(lock)).mtimeMs;
        if (age > 30 * 60 * 1000) await rm(lock, {recursive: true, force: true});
      } catch {
        // A concurrent renderer may have completed and removed the lock.
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
}

/** Build a content-addressed, process-safe Remotion bundle once per source tree. */
export async function cachedRemotionBundle({rendererRoot, entryPoint, publicDir, rootDir, webpackOverride, onProgress}) {
  const sourceHash = await sourceFingerprint(rendererRoot);
  const root = cacheRoot(rendererRoot);
  const destination = path.join(root, `${CACHE_VERSION}-${sourceHash}`);
  if (await validBundle(destination)) return {serveUrl: destination, sourceHash, cached: true};
  await mkdir(root, {recursive: true});
  const lock = `${destination}.lock`;
  await waitForLock(lock);
  try {
    if (await validBundle(destination)) return {serveUrl: destination, sourceHash, cached: true};
    const staging = `${destination}.tmp-${process.pid}-${Date.now()}`;
    await rm(staging, {recursive: true, force: true});
    try {
      await bundle({
        entryPoint,
        publicDir,
        outDir: staging,
        enableCaching: true,
        onProgress: onProgress || (() => undefined),
      });
      if (!(await validBundle(staging))) throw new Error("Remotion bundle failed validation");
      await rename(staging, destination);
    } finally {
      await rm(staging, {recursive: true, force: true});
    }
  } finally {
    await rm(lock, {recursive: true, force: true});
  }
  return {serveUrl: destination, sourceHash, cached: false};
}
