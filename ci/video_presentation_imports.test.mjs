import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { test } from "node:test";

const root = new URL("../", import.meta.url);
const require = createRequire(new URL("src/baloot_platform/video/remotion/package.json", root));
const ts = require("typescript");

function checkImports(path, source, allowed) {
  const file = ts.createSourceFile(path, source, ts.ScriptTarget.Latest);
  if (file.parseDiagnostics.length) {
    const errors = file.parseDiagnostics.map(({messageText}) => ts.flattenDiagnosticMessageText(messageText, "\n"));
    throw new Error(path + " has invalid source\n" + errors.join("\n"));
  }

  const imports = new Set(
    [...file.referencedFiles, ...file.typeReferenceDirectives, ...file.libReferenceDirectives]
      .map(({fileName}) => fileName),
  );
  function add(specifier) {
    if (!specifier || !ts.isStringLiteralLike(specifier)) {
      throw new Error(path + " has a module reference without a literal specifier");
    }
    imports.add(specifier.text);
  }
  function visit(node) {
    if (ts.isImportDeclaration(node) || (ts.isExportDeclaration(node) && node.moduleSpecifier)) {
      add(node.moduleSpecifier);
    } else if (ts.isExternalModuleReference(node)) {
      add(node.expression);
    } else if (ts.isImportTypeNode(node)) {
      add(ts.isLiteralTypeNode(node.argument) ? node.argument.literal : undefined);
    } else if (ts.isCallExpression(node) && (
      node.expression.kind === ts.SyntaxKind.ImportKeyword ||
      (ts.isIdentifier(node.expression) && node.expression.text === "require")
    )) {
      add(node.arguments[0]);
    }
    ts.forEachChild(node, visit);
  }
  visit(file);
  const unlisted = [...imports].filter((specifier) => !allowed.includes(specifier)).sort();
  assert.deepEqual(unlisted, [], path + " imports unlisted modules: " + unlisted.join(", "));
}

test("presentation files use only reviewed JavaScript and TypeScript imports", () => {
  const git = (...args) => execFileSync("git", args, {cwd: root, encoding: "utf8", timeout: 10000});
  const commit = git("rev-parse", "--verify", "HEAD").trim();
  const policy = JSON.parse(git("cat-file", "blob", commit + ":ci/critical-paths.json"));
  for (const [path, {imports}] of Object.entries(policy.videoPresentationExclusions)) {
    if (!path.endsWith(".py")) {
      checkImports(path, git("cat-file", "blob", commit + ":" + path), imports);
    }
  }
});

test("the compiler decodes escaped import specifiers before the allowlist check", () => {
  const source = "export * from './render-\\\noptions.mjs';";
  assert.throws(() => checkImports("art.mjs", source, []), /unlisted modules: \.\/render-options\.mjs/);
  checkImports("art.mjs", source, ["./render-options.mjs"]);
});

test("a TypeScript type import must use a listed specifier", () => {
  const source = "import type {Card} from './model';";
  assert.throws(() => checkImports("art.ts", source, []), /unlisted modules: \.\/model/);
  checkImports("art.ts", source, ["./model"]);
});

test("a URL qualifier does not inherit approval for the unqualified import", () => {
  const source = "import './render-options.mjs?variant#clip';";
  assert.throws(
    () => checkImports("art.mjs", source, ["./render-options.mjs"]),
    /unlisted modules: \.\/render-options\.mjs\?variant#clip/,
  );
});
