// Contributor-only integration harness. See test/README.md for the private fixture setup.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdir, mkdtemp, readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(fileURLToPath(new URL("../../../", import.meta.url)));
const dependencies = resolve(process.env.BRIDGE_UI_NODE_MODULES ?? join(root, "mcp/ui/node_modules"));
const scratchParent = process.env.BRIDGE_MATRIX_SCRATCH;
const chrome = process.env.BRIDGE_MATRIX_CHROME;
const playwrightDir = process.env.BRIDGE_MATRIX_PLAYWRIGHT;
assert.ok(scratchParent && chrome && playwrightDir,
  "Set BRIDGE_MATRIX_SCRATCH, BRIDGE_MATRIX_CHROME and BRIDGE_MATRIX_PLAYWRIGHT.");
const scratchRoot = resolve(scratchParent);
assert.ok(scratchRoot !== root && !scratchRoot.startsWith(root + "/"), "Use a private scratch directory.");
const require = createRequire(join(dependencies, "..", "package.json"));
const browserRequire = createRequire(join(resolve(playwrightDir), "package.json"));
const { chromium } = browserRequire("playwright-core");
const { build } = require("esbuild");
const { Client } = require("@modelcontextprotocol/client");
const { StdioClientTransport } = require("@modelcontextprotocol/client/stdio");
const python = process.env.BRIDGE_MATRIX_PYTHON ?? execFileSync("which", ["python3"], { encoding: "utf8" }).trim();
const server = join(root, "mcp/server.py");
const uri = "ui://codex-desktop-bridge/defaults.html";
const name = { name: "Bridge fixture host", version: "1.0.0" };
const quote = (value) => "'" + value.replaceAll("'", "'\\''") + "'";

const host = await build({
  absWorkingDir: root, nodePaths: [dependencies], write: false, bundle: true, platform: "browser",
  stdin: { resolveDir: root, contents: `
    import { AppBridge, PostMessageTransport } from "@modelcontextprotocol/ext-apps/app-bridge";
    window.mountView = async (html, hostInfo, hostContext) => {
      const frame = document.querySelector("iframe");
      const bridge = new AppBridge(null, hostInfo, { updateModelContext: { text: {} } }, { hostContext });
      bridge.oncalltool = (params) => window.forwardTool(params);
      bridge.onupdatemodelcontext = async (params) => { await window.captureSummary(params); return {}; };
      bridge.oninitialized = async () => {
        await bridge.sendToolInput({ arguments: {} });
        await bridge.sendToolResult(await window.forwardTool({ name: "open_codex_defaults", arguments: {} }));
      };
      await bridge.connect(new PostMessageTransport(frame.contentWindow, frame.contentWindow));
      frame.srcdoc = html;
    };
  ` },
});

const catalog = `
import json
import os
import sys

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialize":
        data = {"codexHome": os.environ["CODEX_HOME"], "userAgent": "demo-cli/0.174.1 (fixture)"}
    elif method == "initialized":
        continue
    elif method == "model/list":
        models = [{
            "id": "demo-model", "model": "demo-model", "displayName": "DEMO-MODEL", "isDefault": True,
            "supportedReasoningEfforts": [{"reasoningEffort": "demo-effort", "description": "Fixture description"}],
        }]
        if request["params"].get("includeHidden"):
            models.append({"id": "hidden-model", "model": "hidden-model", "hidden": True})
        data = {"data": models, "nextCursor": None}
    elif method == "config/read":
        data = {"config": {"model": "demo-model", "model_reasoning_effort": "demo-effort"}}
    else:
        raise AssertionError(method)
    print(json.dumps({"id": request["id"], "result": data}), flush=True)
`;

await mkdir(scratchRoot, { recursive: true, mode: 0o700 });
const scratch = await mkdtemp(join(scratchRoot, "matrix-"));
const screenshots = join(scratch, "screenshots");
await mkdir(screenshots);
console.log("Evidence directory:", scratch);
const generated = await readFile(join(root, "mcp/app.html"), "utf8");

async function fixture(label, offline = false) {
  const base = join(scratch, label);
  const home = join(base, "home");
  const codex = join(base, "codex");
  const runtime = join(base, "runtime");
  const tmp = join(base, "tmp");
  await Promise.all([home, codex, tmp, join(runtime, "profiles")]
    .map((path) => mkdir(path, { recursive: true, mode: 0o700 })));
  const profile = join(runtime, "profiles", "team-review.md");
  const storage = join(runtime, "config.json");
  const toml = join(codex, "config.toml");
  const originalToml = 'model = "demo-model"\n';
  const worker = join(base, "catalog.py");
  const executable = join(base, "catalog");
  await writeFile(worker, catalog);
  if (!offline) await writeFile(executable, "#!/bin/sh\nexec " + quote(python) + " -B " + quote(worker) + '\n', { mode: 0o700 });
  await writeFile(profile, "<!-- INLINE_DIRECTIVE: Check fixture evidence. -->\n# Team review\n");
  await writeFile(toml, originalToml, { mode: 0o600 });
  const client = new Client(name);
  const transport = new StdioClientTransport({
    command: python, args: ["-B", server], cwd: base,
    env: { HOME: home, CODEX_HOME: codex, CODEX_DESKTOP_BRIDGE_HOME: runtime, CODEX_BIN: executable,
      TMPDIR: tmp, PATH: "/usr/bin:/bin" }, stderr: "inherit",
  });
  try {
    await client.connect(transport);
    assert.equal(client.getServerVersion().version, "2.6.0");
    const { contents } = await client.readResource({ uri });
    assert.equal(contents[0].text, generated);
    const call = async (params) => client.callTool(params);
    return { call, storage, toml, originalToml, html: contents[0].text, close: () => client.close() };
  } catch (error) {
    await client.close();
    throw error;
  }
}

const hostPage = `<!doctype html><title>Fixture host</title>
  <style>body{margin:0}iframe{display:block;border:0;width:100%;height:800px}</style>
  <iframe sandbox="allow-scripts" title="Generated Bridge panel"></iframe>`;
const http = createServer((request, response) => {
  response.writeHead(request.url === "/" ? 200 : 404, { "Content-Type": "text/html; charset=utf-8" });
  response.end(request.url === "/" ? hostPage : "");
});
await new Promise((done, reject) => http.once("error", reject).listen(0, "127.0.0.1", done));
const hostUrl = `http://127.0.0.1:${http.address().port}/`;
const browserHome = join(scratch, "browser-home");
await mkdir(browserHome);
process.env.TMPDIR = scratch;
const browser = await chromium.launch({ executablePath: chrome, headless: true,
  env: { ...process.env, HOME: browserHome }, args: ["--disable-crash-reporter"],
}).catch((error) => {
  http.close();
  throw error;
});
const sdkManifest = JSON.parse(await readFile(join(dependencies, "@modelcontextprotocol/ext-apps/package.json"), "utf8"));
console.log("Chrome:", browser.version(), "SDK:", sdkManifest.version);
const callTool = (fixture, tool, args) => fixture.call({ name: tool, arguments: args });
const readConfig = async ({ storage }) => JSON.parse(await readFile(storage, "utf8"));
const discard = async (context, run) => {
  try { await run(); } finally { await context.close(); }
};

async function openView(service, width, theme, hostLocale, run) {
  const context = await browser.newContext({ viewport: { width, height: 800 }, locale: "en-US" });
  await discard(context, async () => {
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    const calls = [];
    const shared = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (message) => {
      if (["warning", "error"].includes(message.type())) errors.push(message.text());
    });
    await context.route(/^(?:https?|wss?):/, async (route) => {
      if (route.request().url() === hostUrl) return route.continue();
      errors.push("Unexpected external request: " + route.request().url());
      await route.abort();
    });
    await page.exposeFunction("forwardTool", async (params) => {
      const result = await service.call(params);
      calls.push({ ...params, result });
      return result;
    });
    await page.exposeFunction("captureSummary", (params) => { shared.push(params); });
    await page.goto(hostUrl);
    await page.addScriptTag({ content: host.outputFiles[0].text });
    await page.evaluate(({ html, name, theme, hostLocale, width }) => window.mountView(html, name, {
      theme, locale: hostLocale, displayMode: width === 360 ? "inline" : "fullscreen",
      styles: { variables: { "--border-radius-md": "8px" } },
    }), { html: service.html, name, theme, hostLocale, width });
    const frame = page.frameLocator("iframe");
    await frame.locator("#fields:enabled").waitFor();
    try {
      await run({ page, frame, calls, shared });
    } catch (error) {
      console.error("Browser diagnostics", { errors, tools: calls.map((call) => call.name) });
      await page.locator("iframe").screenshot({ path: join(screenshots, "failure.png") }).catch(() => {});
      throw error;
    }
    assert.deepEqual(errors, [], "Browser errors in " + [width, theme, hostLocale].join("/"));
  });
}

async function waitForResult(page, calls, name, expectedCount = 1) {
  for (let attempt = 0; attempt < 100; attempt++) {
    const matches = calls.filter((call) => call.name === name);
    if (matches.length >= expectedCount) {
      assert.equal(matches.at(-1).result.isError, false);
      return matches.at(-1);
    }
    await page.waitForTimeout(50);
  }
  throw new Error("No completed tool call: " + name);
}

async function assertLayout(frame, width, locale, theme) {
  const measured = await frame.locator("html").evaluate((html, locale) => {
    const panel = html.querySelector("#panel");
    const summary = html.querySelector(".summary");
    const boxes = Array.from(summary.querySelectorAll("dd")).map((entry) => {
      const bounds = entry.getBoundingClientRect();
      return Array.from(entry.children).every((child, index) => {
        const rect = child.getBoundingClientRect();
        const previous = entry.children[index - 1]?.getBoundingClientRect();
        return rect.left >= bounds.left && rect.right <= bounds.right + 1 && rect.height > 0 &&
          (!previous || rect.top >= previous.bottom) && child.scrollWidth <= child.clientWidth;
      });
    });
    const sameRow = (selectors) => new Set(selectors.map((selector) =>
      Math.round(html.querySelector(selector).getBoundingClientRect().top))).size === 1;
    const named = (selector) => Boolean(html.querySelector(selector).getAttribute("aria-label"));
    return {
      lang: html.lang, width: html.clientWidth, scroll: Math.max(html.scrollWidth, panel.scrollWidth),
      columns: getComputedStyle(summary).gridTemplateColumns.split(" ").length,
      colorScheme: getComputedStyle(html).colorScheme,
      boxes, footer: sameRow(["#reset", "#share", "#save"]),
      labels: ["#refresh", "#share", "#lang-zh", "#lang-en"].every(named),
      refreshIconHidden: html.querySelector("#refresh svg").getAttribute("aria-hidden"),
      pressed: html.querySelector(locale === "zh-CN" ? "#lang-zh" : "#lang-en").getAttribute("aria-pressed"),
      directiveOpen: html.querySelector("details").open,
    };
  }, locale);
  assert.equal(measured.lang, locale);
  assert.ok(measured.scroll <= measured.width && measured.width === width, JSON.stringify(measured));
  assert.equal(measured.columns, width === 360 ? 2 : 4);
  assert.equal(measured.colorScheme, theme);
  assert.deepEqual(measured.boxes, [true, true, true, true]);
  assert.equal(measured.footer, true);
  assert.equal(measured.labels, true);
  assert.equal(measured.refreshIconHidden, "true");
  assert.equal(measured.pressed, "true");
  assert.equal(measured.directiveOpen, false);
}

try {
  const live = await fixture("live");
  try {
    const initial = { model: "demo-model", thinking: "demo-effort", default_profile: "team-review",
      watch_timeout_sec: 7200, notify_interval_sec: 1800 };
    assert.equal((await callTool(live, "app_update_defaults", initial)).isError, false);
    for (const theme of ["light", "dark"]) {
      for (const width of [360, 760]) {
        for (const locale of ["zh-CN", "en"]) {
          const hostLocale = locale === "zh-CN" ? "en" : "zh-Hans";
          assert.equal((await callTool(live, "app_set_ui_locale", { ui_locale: locale })).isError, false);
          await openView(live, width, theme, hostLocale, async ({ page, frame }) => {
            await assertLayout(frame, width, locale, theme);
            assert.match(await frame.locator("#catalog").textContent(), /^(在线|Live) · 0\.174$/);
            assert.equal(await frame.locator('#model option[value="demo-model"]').textContent(),
              locale === "zh-CN" ? "DEMO-MODEL · 默认" : "DEMO-MODEL · Default");
            assert.equal(await frame.locator('#thinking option[value="demo-effort"]').textContent(), "demo-effort");
            assert.match(await frame.locator(".cadence").textContent(), /30m/);
            await page.locator("iframe").screenshot({ path: join(screenshots, `${theme}-${width}-${locale}.png`) });
          });
          console.log("PASS", theme, width, locale);
        }
      }
    }

    await openView(live, 360, "dark", "en-US", async ({ page, frame, calls, shared }) => {
      await frame.locator("#hidden-models").check();
      await waitForResult(page, calls, "app_get_defaults");
      await frame.locator('#model option[value="hidden-model"]').waitFor({ state: "attached" });
      for (const [field, value] of [["model", "other-model"], ["thinking", "demo-effort"]]) {
        await frame.locator("#" + field).selectOption(":custom");
        const input = frame.locator("#custom-" + field);
        await input.fill("bad id");
        assert.equal(await input.evaluate((element) => element.validity.patternMismatch), true);
        await input.fill(value);
        assert.equal(await input.evaluate((element) => element.validity.patternMismatch), false);
      }
      await frame.locator("#sync").check();
      await frame.locator("details summary").press("Enter");
      assert.match(await frame.locator("#directive").textContent(), /Check fixture evidence/);
      await frame.locator("#watch_timeout_sec-presets button").last().press("Enter");
      await frame.locator("#custom-watch_timeout_sec").fill("59");
      assert.equal(await frame.locator("#custom-watch_timeout_sec").getAttribute("aria-invalid"), "true");
      assert.equal(await frame.locator("#save").isDisabled(), true);
      await frame.locator("#custom-watch_timeout_sec").fill("14400");
      await frame.locator("#notify_interval_sec-presets button").last().press("Enter");
      await frame.locator("#custom-notify_interval_sec").fill("75");
      await frame.locator("#lang-zh").click();
      assert.equal(await frame.locator("html").getAttribute("lang"), "zh-CN");
      assert.equal(await frame.locator("#custom-model").inputValue(), "other-model");
      assert.equal(await frame.locator("#custom-thinking").inputValue(), "demo-effort");
      assert.equal(await frame.locator("#custom-watch_timeout_sec").inputValue(), "14400");
      assert.equal(await frame.locator("#custom-notify_interval_sec").inputValue(), "75");
      assert.equal(await frame.locator("#sync").isChecked(), true);
      assert.equal(await frame.locator("#hidden-models").isChecked(), true);
      assert.equal(await frame.locator("details").getAttribute("open"), "");
      await waitForResult(page, calls, "app_set_ui_locale");
      assert.equal((await readConfig(live)).model, "demo-model");
      await frame.locator("#sync").uncheck();
      await frame.locator("#save").press("Enter");
      const saved = await waitForResult(page, calls, "app_update_defaults");
      assert.equal(saved.arguments.watch_timeout_sec, 14400);
      assert.equal(saved.arguments.notify_interval_sec, 75);
      assert.ok(!Object.hasOwn(saved.arguments, "ui_locale"));
      assert.deepEqual(await readConfig(live), { ...initial, model: "other-model", ui_locale: "zh-CN",
        watch_timeout_sec: 14400, notify_interval_sec: 75 });
      await frame.locator("#share").press("Enter");
      await frame.getByText("已将摘要分享到聊天。").waitFor();
      assert.match(shared[0].content[0].text, /Codex Bridge 生效设置/);
      assert.match(shared[0].content[0].text, /75s/);
    });
    console.log("PASS native custom ID patterns, duration bounds, draft-preserving language toggle, explicit default timeout and summary share");

    await openView(live, 760, "light", "en-US", async ({ page, frame, calls }) => {
      await assertLayout(frame, 760, "zh-CN", "light");
      for (const [field, value] of [["model", "other-model"], ["thinking", "demo-effort"]]) {
        assert.equal(await frame.locator("#" + field).inputValue(), value);
        assert.equal(await frame.locator("#" + field + " option:checked").textContent(), value);
      }
      assert.equal(await frame.locator("#custom-watch_timeout_sec").inputValue(), "14400");
      await frame.locator("#reset").press("Enter");
      await frame.locator("dialog[open]").waitFor();
      await frame.locator("#cancel-reset:focus").waitFor();
      assert.match(await frame.locator("#reset-detail").textContent(), /五个.*config\.toml.*面板语言/);
      await page.locator("iframe").screenshot({ path: join(screenshots, "reset-dialog-zh-CN.png") });
      await frame.locator("#confirm-reset").press("Enter");
      await waitForResult(page, calls, "app_update_defaults");
      await frame.locator("#reset:disabled").waitFor();
      assert.deepEqual(await readConfig(live), { ui_locale: "zh-CN" });
      assert.equal(await frame.locator("html").getAttribute("lang"), "zh-CN");
      assert.equal(await readFile(live.toml, "utf8"), live.originalToml);
    });
    console.log("PASS persisted language across iframe reload and reset");
  } finally {
    await live.close();
  }
  const offline = await fixture("offline", true);
  try {
    await openView(offline, 360, "dark", "zh-TW", async ({ page, frame, calls }) => {
      await assertLayout(frame, 360, "zh-CN", "dark");
      assert.equal(await frame.locator("#catalog").textContent(), "离线");
      await page.locator("iframe").screenshot({ path: join(screenshots, "offline-zh-CN.png") });
      await frame.locator("#lang-en").click();
      await waitForResult(page, calls, "app_set_ui_locale");
      assert.deepEqual(await readConfig(offline), { ui_locale: "en" });
    });
    console.log("PASS offline catalog with writable language preference");
  } finally {
    await offline.close();
  }
} finally {
  try { await browser.close(); } finally { await new Promise((done) => http.close(done)); }
}
