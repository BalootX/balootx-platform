import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { createInterface } from "node:readline";
import { gunzipSync } from "node:zlib";

async function loadParser() {
  const [major, minor] = process.versions.node.split(".").map(Number);
  if (!((major === 22 && minor >= 18) || (major === 24 && minor >= 11) || major > 24)) {
    throw new Error("Unsupported Node version.");
  }
  const packed = readFileSync(new URL("./vendor/babel-parser-8.1.3.mjs.gz.b64", import.meta.url), "utf8");
  const parser = gunzipSync(Buffer.from(packed, "base64"), { maxOutputLength: 507912 });
  if (createHash("sha256").update(parser).digest("hex") !==
      "89f8791c98786ef68ac50f0ec9cc3c09e9061132c75d8d9a6f5a3f54f0cdb7a9") {
    throw new Error("Parser integrity mismatch.");
  }
  return (await import("data:text/javascript;base64," + parser.toString("base64"))).parse;
}

let parse;
try {
  parse = await loadParser();
} catch {
  process.stdout.write('"startup"\n');
  process.exitCode = 1;
}

function spansFor(source, suffix, scriptMode) {
  const plugins = [];
  if ([".ts", ".tsx", ".mts", ".cts"].includes(suffix)) {
    plugins.push(["typescript", { disallowAmbiguousJSXLike: suffix === ".mts" || suffix === ".cts" }]);
  }
  if ([".js", ".jsx", ".tsx"].includes(suffix)) {
    plugins.push("jsx");
  }
  const sourceType = scriptMode ?? (
    suffix === ".cjs" || suffix === ".cts" ? "commonjs"
      : suffix === ".mts" || suffix === ".mjs" ? "module" : "unambiguous"
  );
  const file = parse(source, { sourceType, plugins, attachComment: false });

  // Babel offsets are UTF-16 code units. The scanner indexes Unicode code points.
  const offsets = new Uint32Array(source.length + 1);
  let unit = 0;
  let point = 0;
  for (const character of source) {
    offsets[unit] = point++;
    unit += character.length;
  }
  offsets[unit] = point;

  const spans = (file.comments ?? []).map(comment => [offsets[comment.start], offsets[comment.end], 0]);
  const pending = [[file.program, null]];
  while (pending.length) {
    const [node, foreign] = pending.pop();
    const start = offsets[node.start];
    const end = offsets[node.end];
    if (node.type === "RegExpLiteral" || node.type === "InterpreterDirective") {
      spans.push([start, end, 0]);
    } else if (node.type === "StringLiteral" || node.type === "DirectiveLiteral") {
      spans.push([start, end, 1, start + 1, end - 1]);
    } else if (node.type === "TemplateElement") {
      spans.push([start, end, 1, start, end]);
    } else if (node.type === "JSXElement") {
      const opening = node.openingElement;
      const name = opening.name.name;
      const intrinsic = typeof name === "string" && /^[a-z]/.test(name);
      const namespace = intrinsic ? foreign ?? (name === "svg" || name === "math" ? name : null) : null;
      const childNamespace = namespace === "svg" && name === "foreignObject" ? null : namespace;
      for (const attribute of opening.attributes) {
        pending.push([attribute, namespace]);
      }
      for (const child of node.children) {
        pending.push([child, childNamespace]);
      }
    } else if (node.type === "JSXFragment") {
      for (const child of node.children) {
        pending.push([child, foreign]);
      }
    } else if (
      node.type === "JSXExpressionContainer" && ["JSXElement", "JSXFragment"].includes(node.expression.type)
    ) {
      pending.push([node.expression, foreign]);
    } else if (node.type === "JSXAttribute" && node.value?.type === "StringLiteral") {
      const first = offsets[node.value.start];
      const last = offsets[node.value.end];
      const name = node.name.type === "JSXNamespacedName"
        ? `${node.name.namespace.name}:${node.name.name.name}` : node.name.name;
      spans.push([first, last, 2, first + 1, last - 1, name, foreign !== null, node.value.value]);
    } else {
      for (const value of Object.values(node)) {
        if (Array.isArray(value)) {
          for (const child of value) {
            if (typeof child?.type === "string") pending.push([child, null]);
          }
        } else if (typeof value?.type === "string") {
          pending.push([value, null]);
        }
      }
    }
  }
  spans.sort((left, right) => left[0] - right[0]);
  return spans;
}

if (parse) {
  process.stdout.write('"ready"\n');
  const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of input) {
    try {
      const [source, suffix, scriptMode] = JSON.parse(line);
      process.stdout.write(JSON.stringify(spansFor(source, suffix, scriptMode)) + "\n");
    } catch {
      // Parse errors can include candidate source.
      process.stdout.write("null\n");
    }
  }
}
