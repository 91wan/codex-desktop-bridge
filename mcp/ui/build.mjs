import { readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";

const dependencyDir = resolve(process.env.BRIDGE_UI_NODE_MODULES ?? fileURLToPath(new URL("node_modules/", import.meta.url)));
const require = createRequire(join(dependencyDir, "..", "package.json"));
const { build } = require("esbuild");

const root = new URL("./", import.meta.url);
const artifact = new URL("../app.html", root);
const read = (path) => readFile(new URL(path, root), "utf8");
const args = process.argv.slice(2);
if (args.length > 1 || (args.length === 1 && args[0] !== "--check")) {
  throw new Error("Usage: node mcp/ui/build.mjs [--check]");
}

const [template, css, sdkLicense, zodLicense, extraNotices] = await Promise.all([
  read("src/index.html"),
  read("src/styles.css"),
  readFile(join(dependencyDir, "@modelcontextprotocol/ext-apps/LICENSE"), "utf8"),
  readFile(join(dependencyDir, "zod/LICENSE"), "utf8"),
  read("third-party-notices.txt"),
]);
const bundled = await build({
  absWorkingDir: fileURLToPath(root),
  nodePaths: [dependencyDir],
  entryPoints: ["src/app.js"],
  bundle: true,
  format: "iife",
  minify: true,
  legalComments: "none",
  write: false,
});
const js = bundled.outputFiles[0].text.replace(/<\/script/gi, (tag) => "<\\/" + tag.slice(2));
if (/\b(?:src|srcset|href|action|poster|data)\s*=\s*["']?\s*(?:[a-z][a-z+.-]*:)?\/\//i.test(template)
    || /\bhttps?:\/\/|@import\b|\burl\s*\(/i.test(css)
    || /\b(?:fetch\s*\(|XMLHttpRequest\b|localStorage\b|sessionStorage\b)/.test(js)) {
  throw new Error("The app bundle must run without external assets, network calls or browser storage.");
}

const notices = [
  "Built with @modelcontextprotocol/ext-apps/app-with-deps. Host styling uses applyDocumentTheme, applyHostStyleVariables and applyHostFonts.",
  "Third-party notices for the bundled and minified MCP App.",
  "@modelcontextprotocol/ext-apps (including @modelcontextprotocol/client and @modelcontextprotocol/core)\n\n" + sdkLicense.trim(),
  "Zod\n\n" + zodLicense.trim(),
  extraNotices.trim(),
].join("\n\n");
if (notices.includes("-->")) throw new Error("A notice would close its HTML comment.");
const html = template
  .replace("<!-- styles -->", () => "<style>\n" + css + "</style>")
  .replace("<!-- script -->", () => "<!--\n" + notices + "\n-->\n  <script>\n" + js + "</script>");
if (Buffer.byteLength(html, "utf8") >= 10 * 1024 * 1024) throw new Error("App bundle must be below 10 MiB.");
if (args[0] === "--check") {
  if (await readFile(artifact, "utf8") !== html) {
    throw new Error("mcp/app.html is out of date. Run node mcp/ui/build.mjs.");
  }
  console.log("mcp/app.html matches the deterministic build.");
} else {
  await writeFile(artifact, html, "utf8");
}
