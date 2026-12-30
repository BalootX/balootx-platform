import assert from "node:assert/strict";
import {readdirSync} from "node:fs";
import {spawnSync} from "node:child_process";
import path from "node:path";
import {fileURLToPath} from "node:url";

const remotionRoot = fileURLToPath(new URL("..", import.meta.url));
const scriptDirectories = ["scripts", "tests"];
const moduleFiles = scriptDirectories.flatMap(directory => readdirSync(path.join(remotionRoot, directory))
  .filter(file => file.endsWith(".mjs"))
  .map(file => path.join(remotionRoot, directory, file)));

for (const file of moduleFiles) {
  const result = spawnSync(process.execPath, ["--check", file], {encoding: "utf8"});
  assert.equal(result.status, 0, `${path.relative(remotionRoot, file)} failed syntax check\n${result.stderr}`);
}
