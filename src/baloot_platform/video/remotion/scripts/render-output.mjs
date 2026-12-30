import fs from "node:fs/promises";
import {randomUUID} from "node:crypto";
import path from "node:path";

export async function createRenderOutput(directory, basename) {
  if (!basename || /[\\/:*?"<>|]/.test(basename)) {
    throw new Error("render basename is invalid");
  }
  const output = path.resolve(directory);
  await fs.mkdir(path.dirname(output), {recursive: true});
  await fs.mkdir(output, {mode: 0o700});
}

export async function writeRenderEvidence(file, data) {
  const temporary = path.join(path.dirname(file), `.${path.basename(file)}.tmp-${randomUUID()}`);
  try {
    await fs.writeFile(temporary, data, {flag: "wx"});
    await fs.rename(temporary, file);
  } finally {
    await fs.rm(temporary, {force: true});
  }
}
