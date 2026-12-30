import {createHash, randomUUID} from "node:crypto";
import {copyFile, lstat, mkdir, mkdtemp, readdir, readFile, rename, rm} from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import {bundle} from "@remotion/bundler";

const CACHE_VERSION = "v1";
const SHA256 = /^[a-f0-9]{64}$/;

function assertHash(value, name) {
  if (typeof value !== "string" || !SHA256.test(value)) throw new Error(`${name} must be a lowercase sha256 hash`);
}

function assertFrame(frame) {
  if (!Number.isSafeInteger(frame) || frame < 0) throw new Error("frame must be a non-negative safe integer");
}

function assertWithin(root, target) {
  const resolvedRoot = path.resolve(root);
  const resolvedTarget = path.resolve(target);
  if (!resolvedTarget.startsWith(`${resolvedRoot}${path.sep}`)) throw new Error(`cache path escapes cache root: ${target}`);
}

async function lstatWithoutSymlink(file, description) {
  const info = await lstat(file);
  if (info.isSymbolicLink()) throw new Error(`symlink is not allowed in ${description}: ${file}`);
  return info;
}

async function filesUnder(root) {
  const entries = [];
  let rootInfo;
  try {
    rootInfo = await lstatWithoutSymlink(root, "filesUnder root");
  } catch (error) {
    if (error.code === "ENOENT") return entries;
    throw error;
  }
  if (!rootInfo.isDirectory()) throw new Error(`filesUnder root is not a directory: ${root}`);
  async function walk(directory) {
    for (const entry of await readdir(directory, {withFileTypes: true})) {
      const file = path.join(directory, entry.name);
      const info = await lstatWithoutSymlink(file, "filesUnder");
      if (info.isDirectory()) await walk(file);
      else if (info.isFile()) entries.push(file);
      else throw new Error(`unsupported cache tree entry: ${file}`);
    }
  }
  await walk(root);
  return entries.sort();
}

function frameRecord(hash, label, name, bytes) {
  const nameBytes = Buffer.from(name, "utf8");
  const content = bytes ?? Buffer.alloc(0);
  hash.update(`${label.length}\0${label}\0${nameBytes.length}\0`);
  hash.update(nameBytes);
  hash.update(`${content.length}\0`);
  hash.update(content);
  hash.update("\0");
}

/** Fingerprint every source and public asset that can affect a Remotion bundle. */
export async function sourceFingerprint({rendererRoot, entryPoint, publicDir}) {
  const files = await filesUnder(path.join(rendererRoot, "src"));
  for (const name of ["package-lock.json", "package.json", "tsconfig.json"]) {
    const file = path.join(rendererRoot, name);
    try {
      const info = await lstatWithoutSymlink(file, "renderer source");
      if (info.isFile()) files.push(file);
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
  }
  for (const entry of await readdir(rendererRoot, {withFileTypes: true})) {
    if (entry.isFile() && /^remotion\.config\.[cm]?[jt]s$/.test(entry.name)) {
      const file = path.join(rendererRoot, entry.name);
      await lstatWithoutSymlink(file, "renderer source");
      files.push(file);
    }
  }
  const hash = createHash("sha256");
  const relativeEntryPoint = path.relative(rendererRoot, entryPoint).split(path.sep).join("/");
  frameRecord(hash, "entryPoint", relativeEntryPoint, Buffer.from(relativeEntryPoint));
  for (const file of [...new Set(files)].sort()) {
    frameRecord(hash, "source", path.relative(rendererRoot, file).split(path.sep).join("/"), await readFile(file));
  }
  const publicFiles = await filesUnder(publicDir);
  frameRecord(hash, "publicDir", "", Buffer.from(path.resolve(publicDir)));
  for (const file of publicFiles) {
    frameRecord(hash, "public", path.relative(publicDir, file).split(path.sep).join("/"), await readFile(file));
  }
  return hash.digest("hex");
}

async function validBundle(directory) {
  try {
    const directoryInfo = await lstatWithoutSymlink(directory, "bundle cache");
    if (!directoryInfo.isDirectory()) return false;
    const index = await lstatWithoutSymlink(path.join(directory, "index.html"), "bundle cache");
    const files = await filesUnder(directory);
    return index.isFile() && files.some((file) => /\.js$/.test(file));
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}

function cacheRoot() {
  return process.env.BALOOT_REMOTION_BUNDLE_CACHE_DIR || path.join(os.homedir(), ".cache", "balootx", "remotion-bundles");
}

function stillCacheRoot() {
  return process.env.BALOOT_REMOTION_STILL_CACHE_DIR || path.join(os.homedir(), ".cache", "balootx", "remotion-stills");
}

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  return JSON.stringify(value);
}

function stillKey({sourceHash, bundleInputSha256, frame, stillProps}) {
  assertHash(sourceHash, "sourceHash");
  assertHash(bundleInputSha256, "bundleInputSha256");
  assertFrame(frame);
  const hash = createHash("sha256");
  for (const value of [CACHE_VERSION, sourceHash, bundleInputSha256, String(frame), canonical(stillProps)]) {
    const bytes = Buffer.from(value, "utf8");
    hash.update(`${bytes.length}\0`);
    hash.update(bytes);
    hash.update("\0");
  }
  return hash.digest("hex");
}

async function ensureRoot(root) {
  try {
    await lstatWithoutSymlink(root, "cache root");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  await mkdir(root, {recursive: true});
}

export async function copyCachedStill({sourceHash, bundleInputSha256, frame, stillProps, destination}) {
  if (process.env.BALOOT_REMOTION_DISABLE_STILL_CACHE === "1") return false;
  const root = stillCacheRoot();
  const key = stillKey({sourceHash, bundleInputSha256, frame, stillProps});
  const source = path.join(root, `${key}.png`);
  assertWithin(root, source);
  try {
    const info = await lstatWithoutSymlink(source, "still cache");
    if (!info.isFile() || info.size <= 0) return false;
    await copyFile(source, destination);
    return true;
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}

export async function cacheStill({sourceHash, bundleInputSha256, frame, stillProps, source}) {
  if (process.env.BALOOT_REMOTION_DISABLE_STILL_CACHE === "1") return;
  const root = stillCacheRoot();
  await ensureRoot(root);
  const key = stillKey({sourceHash, bundleInputSha256, frame, stillProps});
  const destination = path.join(root, `${key}.png`);
  assertWithin(root, destination);
  try {
    const info = await lstatWithoutSymlink(destination, "still cache");
    if (info.isFile()) return;
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  const temporary = `${destination}.tmp-${randomUUID()}`;
  assertWithin(root, temporary);
  try {
    await copyFile(source, temporary);
    await rename(temporary, destination);
  } finally {
    await rm(temporary, {force: true});
  }
}

export async function waitForLock(lock, timeoutMs = 120_000) {
  const started = Date.now();
  while (true) {
    try {
      await mkdir(lock);
      return;
    } catch (error) {
      if (error.code !== "EEXIST" || Date.now() - started >= timeoutMs) throw error;
      let info;
      try {
        info = await lstatWithoutSymlink(lock, "bundle cache lock");
      } catch (error) {
        if (error?.code === "ENOENT") continue;
        throw error;
      }
      const age = Date.now() - info.mtimeMs;
      if (age > 30 * 60 * 1000) await rm(lock, {recursive: true, force: true});
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
}

/** Build a content-addressed, process-safe Remotion bundle once per source tree. */
export async function cachedRemotionBundle({rendererRoot, entryPoint, publicDir, sourceHash, rootDir, webpackOverride, onProgress, disableCache = false}) {
  sourceHash ??= await sourceFingerprint({rendererRoot, entryPoint, publicDir});
  assertHash(sourceHash, "sourceHash");
  const bundleOptions = {entryPoint, publicDir, rootDir, webpackOverride, onProgress: onProgress || (() => undefined)};
  if (disableCache || process.env.BALOOTX_DISABLE_BUNDLE_CACHE === "1") {
    const temporary = await mkdtemp(path.join(os.tmpdir(), `balootx-remotion-bundle-${randomUUID()}-`));
    try {
      await bundle({...bundleOptions, outDir: temporary, enableCaching: process.env.BALOOTX_DISABLE_BUNDLE_CACHE !== "1"});
      await bundle({entryPoint, publicDir, outDir: temporary, enableCaching: process.env.BALOOTX_DISABLE_BUNDLE_CACHE !== "1", onProgress: onProgress || (() => undefined)});
      if (!(await validBundle(temporary))) throw new Error("Remotion bundle failed validation");
    } catch (error) {
      await rm(temporary, {recursive: true, force: true});
      throw error;
    }
    return {serveUrl: temporary, sourceHash, cached: false, cleanup: () => rm(temporary, {recursive: true, force: true})};
  }
  const root = cacheRoot();
  const destination = path.join(root, `${CACHE_VERSION}-${sourceHash}`);
  assertWithin(root, destination);
  if (await validBundle(destination)) return {serveUrl: destination, sourceHash, cached: true};
  await ensureRoot(root);
  const lock = `${destination}.lock`;
  assertWithin(root, lock);
  await waitForLock(lock);
  try {
    if (await validBundle(destination)) return {serveUrl: destination, sourceHash, cached: true};
    const staging = `${destination}.tmp-${randomUUID()}`;
    assertWithin(root, staging);
    await rm(staging, {recursive: true, force: true});
    try {
      await bundle({...bundleOptions, outDir: staging, enableCaching: true});
      if (!(await validBundle(staging))) throw new Error("Remotion bundle failed validation");
      if (await validBundle(destination)) return {serveUrl: destination, sourceHash, cached: true};
      const existing = await lstat(destination).catch((error) => {
        if (error.code === "ENOENT") return null;
        throw error;
      });
      if (existing?.isSymbolicLink()) throw new Error(`symlink is not allowed in bundle cache: ${destination}`);
      await rm(destination, {recursive: true, force: true});
      await rename(staging, destination);
    } finally {
      await rm(staging, {recursive: true, force: true});
    }
  } finally {
    await rm(lock, {recursive: true, force: true});
  }
  return {serveUrl: destination, sourceHash, cached: false};
}
