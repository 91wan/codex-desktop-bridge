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
            models.append({"id": "hidden-model", "model": "hidden-model", "hidden": True,
                           "supportedReasoningEfforts": [{"reasoningEffort": "high", "description": "Hidden effort"}]})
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
    assert.equal(client.getServerVersion().version, "2.8.4");
    const { tools } = await client.listTools();
    assert.equal(tools.length, 4);
    for (const tool of tools) {
      assert.deepEqual(tool.annotations, {
        readOnlyHint: ["open_codex_defaults", "app_get_defaults"].includes(tool.name),
        destructiveHint: false, idempotentHint: true, openWorldHint: false,
      });
    }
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
      const request = route.request();
      if (request.url() === hostUrl && request.isNavigationRequest() && request.frame() === page.mainFrame()) {
        return route.continue();
      }
      errors.push("Unexpected request: " + request.url());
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
      theme, locale: hostLocale, displayMode: width === 760 ? "fullscreen" : "inline",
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
    assert.deepEqual(await context.storageState({ indexedDB: true }), { cookies: [], origins: [] });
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

async function assertRoleLayout(frame, width) {
  const layout = await frame.locator("html").evaluate((html) => ({
    viewport: html.clientWidth,
    scroll: html.scrollWidth,
    rows: Array.from(html.querySelectorAll(".role-pair"), (row) => {
      const [model, effort] = Array.from(row.querySelectorAll("select"), (node) => node.getBoundingClientRect());
      const bounds = row.getBoundingClientRect();
      return {
        contained: model.width > 0 && effort.width > 0 && model.left >= bounds.left - .5 &&
          effort.right <= bounds.right + .5 && row.scrollWidth <= row.clientWidth,
        paired: Math.abs(model.top - effort.top) < .5 && model.right <= effort.left,
        stacked: model.bottom <= effort.top && Math.abs(model.left - effort.left) < .5,
      };
    }),
  }));
  assert.equal(layout.viewport, width);
  assert.ok(layout.scroll <= width, JSON.stringify(layout));
  assert.equal(layout.rows.length, 3);
  for (const row of layout.rows) {
    assert.ok(row.contained && (width < 360 ? row.stacked : row.paired), JSON.stringify(layout));
  }
}

async function assertLayout(frame, width, locale, theme, { compact = false, live = true } = {}) {
  const measured = await frame.locator("html").evaluate((html, locale) => {
    const find = (selector) => html.querySelector(selector);
    const rect = (element) => element.getBoundingClientRect();
    const inside = (element, outer) => {
      const bounds = rect(element);
      return bounds.width > 0 && bounds.height > 0 && bounds.left >= outer.left - 0.5 &&
        bounds.right <= outer.right + 0.5 && bounds.top >= outer.top - 0.5 &&
        bounds.bottom <= outer.bottom + 0.5 && element.scrollWidth <= element.clientWidth;
    };
    const panel = find("#panel");
    const summary = find(".summary");
    const boxes = Array.from(summary.querySelectorAll("dd"), (entry) => {
      const [value, badge, cadence] = Array.from(entry.children, rect);
      const sameRow = value.top < badge.bottom && badge.top < value.bottom;
      return {
        field: entry.id,
        badgeText: entry.children[1].textContent,
        room: rect(entry).width,
        valueWidth: value.width,
        badgeWidth: badge.width,
        valueTop: value.top,
        badgeTop: badge.top,
        sameRow,
        contained: Array.from(entry.children).every((child) => inside(child, rect(entry))) &&
          (sameRow ? badge.left >= value.right : badge.top >= value.bottom),
        cadenceBelow: !cadence || cadence.top >= Math.max(value.bottom, badge.bottom),
      };
    });
    const sameRow = (elements) => new Set(elements.map((element) => Math.round(rect(element).top))).size === 1;
    const watch = Array.from(html.querySelectorAll("#watch_timeout_sec-presets button"));
    const reviewerGroup = find("#max_reviewers_per_round-presets");
    const reviewers = Array.from(reviewerGroup.querySelectorAll("button"));
    const header = find(".panel-header");
    const headerControls = ["h1", "#catalog", ".language", "#refresh"].map(find);
    const catalog = find("#catalog");
    const version = find(".pill-version");
    const footer = find("footer.actions");
    const [reset, share, save] = ["#reset", "#share", "#save"].map(find);
    const named = (selector) => Boolean(find(selector).getAttribute("aria-label"));
    return {
      lang: html.lang, width: html.clientWidth, scroll: Math.max(html.scrollWidth, panel.scrollWidth),
      panelWidth: rect(panel).width, centered: Math.abs(rect(panel).left - (html.clientWidth - rect(panel).right)) < 0.5,
      columns: getComputedStyle(summary).gridTemplateColumns.split(" ").length,
      colorScheme: getComputedStyle(html).colorScheme,
      boxes,
      header: headerControls.every((element) => inside(element, rect(header)) &&
        Math.abs((rect(element).top + rect(element).bottom) - (rect(header).top + rect(header).bottom)) < 1) &&
        headerControls.every((element, i) => i === 0 || rect(element).left >= rect(headerControls[i - 1]).right - 0.5),
      statusRole: catalog.getAttribute("role"),
      catalogLabel: catalog.getAttribute("aria-label"), catalogTooltip: catalog.title,
      version: version && { text: version.textContent, visible: rect(version).width > 0,
        tooltip: version.title, label: version.getAttribute("aria-label") },
      watchCount: watch.length, watchSingleRow: sameRow(watch),
      reviewerCount: reviewers.length,
      reviewersContained: reviewers.every((button) => inside(button, rect(reviewerGroup))
        && rect(button).width >= 24 && rect(button).height >= 24),
      watchContained: watch.every((button) => inside(button, rect(find("#watch_timeout_sec-presets")))),
      footerContained: [reset, share, save].every((button) => inside(button, rect(footer))),
      footerSecondaryRow: sameRow([reset, share]),
      footerWrapped: rect(save).top >= Math.max(rect(reset).bottom, rect(share).bottom),
      footerSingleRow: sameRow([reset, share, save]),
      footerAligned: Math.abs(rect(reset).left - rect(footer).left) < 0.5 &&
        Math.abs(rect(save).right - rect(footer).right) < 0.5,
      labels: ["#refresh", "#share", "#lang-zh", "#lang-en"].every(named),
      refreshIconHidden: find("#refresh svg").getAttribute("aria-hidden"),
      pressed: find(locale === "zh-CN" ? "#lang-zh" : "#lang-en").getAttribute("aria-pressed"),
      directiveOpen: find("#directive-preview").open,
    };
  }, locale);
  const detail = JSON.stringify(measured);
  assert.equal(measured.lang, locale);
  assert.ok(measured.scroll <= measured.width && measured.width === width, detail);
  assert.equal(measured.panelWidth, Math.min(width, 460));
  assert.ok(measured.centered, detail);
  assert.equal(measured.columns, width - 28 <= 260 ? 1 : 2);
  assert.equal(measured.colorScheme, theme);
  assert.equal(measured.boxes.length, 5);
  assert.ok(measured.boxes.every((box) => box.contained && box.cadenceBelow && (!compact || box.sameRow)), detail);
  assert.ok(measured.header, detail);
  assert.equal(measured.statusRole, "status");
  const label = live ? (locale === "zh-CN" ? "在线" : "Live") + " 0.174.1" : locale === "zh-CN" ? "离线" : "Offline";
  assert.equal(measured.catalogLabel, label);
  assert.equal(measured.catalogTooltip, label);
  assert.deepEqual(measured.version,
    live ? { text: "0.174", visible: width >= 378, tooltip: label, label } : null);
  assert.equal(measured.watchCount, 5);
  assert.equal(measured.reviewerCount, 5);
  assert.ok(measured.reviewersContained, detail);
  assert.ok(measured.watchContained, detail);
  if (width >= 360) assert.ok(measured.watchSingleRow, detail);
  assert.ok(measured.footerContained && measured.footerSecondaryRow && measured.footerAligned, detail);
  if (width <= 320 && locale === "en") assert.ok(measured.footerWrapped, detail);
  else assert.ok(measured.footerSingleRow, detail);
  assert.equal(measured.labels, true);
  assert.equal(measured.refreshIconHidden, "true");
  assert.equal(measured.pressed, "true");
  assert.equal(measured.directiveOpen, false);
  return measured.boxes;
}

try {
  const live = await fixture("live");
  try {
    const initial = { model: "demo-model", thinking: null, default_profile: "team-review",
      watch_timeout_sec: 7200, notify_interval_sec: 1800, max_reviewers_per_round: 3 };
    assert.equal((await callTool(live, "app_update_defaults", initial)).isError, false);
    for (const theme of ["light", "dark"]) {
      for (const width of [288, 320, 360, 375, 378, 420, 460, 760]) {
        for (const locale of ["zh-CN", "en"]) {
          const hostLocale = locale === "zh-CN" ? "en" : "zh-Hans";
          assert.equal((await callTool(live, "app_set_ui_locale", { ui_locale: locale })).isError, false);
          await openView(live, width, theme, hostLocale, async ({ page, frame }) => {
            const boxes = await assertLayout(frame, width, locale, theme, { compact: true });
            assert.deepEqual(await frame.locator(".summary dt").allTextContents(),
              locale === "zh-CN" ? ["模型", "推理强度", "工作流", "监控超时", "Reviewer 上限"]
                                : ["Model", "Effort", "Profile", "Timeout", "Reviewer limit"]);
            assert.equal(boxes[1].badgeText, "Codex");
            if (width === 320 && theme === "dark") console.log("320px summary bounds", locale, JSON.stringify(boxes));
            assert.equal(await frame.locator('#model option[value="demo-model"]').textContent(),
              locale === "zh-CN" ? "DEMO-MODEL · 默认" : "DEMO-MODEL · Default");
            assert.equal(await frame.locator('#thinking option[value="demo-effort"]').textContent(), "demo-effort");
            assert.match(await frame.locator(".cadence").textContent(), /30m/);
            const presets = frame.locator("#max_reviewers_per_round-presets button");
            assert.deepEqual(await presets.allTextContents(), locale === "zh-CN"
              ? ["关闭", "2", "3", "5", "自定义"] : ["Off", "2", "3", "5", "Custom"]);
            assert.equal(await presets.nth(2).getAttribute("aria-pressed"), "true");
            assert.equal(await frame.locator("#effective-max_reviewers_per_round .value").textContent(), "3");
            await page.locator("iframe").screenshot({ path: join(screenshots, `${theme}-${width}-${locale}.png`) });

            if ([320, 360, 460].includes(width)) {
              const disclosure = frame.locator("#subagent-models");
              assert.equal(await disclosure.getAttribute("open"), null);
              assert.equal(await frame.locator("#role-count").textContent(),
                locale === "zh-CN" ? "跟随工作流" : "Profile default");
              await disclosure.locator("summary").press("Enter");
              await frame.locator("#planner-model").selectOption(":custom");
              await frame.locator("#custom-planner-model").fill("m".repeat(128));
              await frame.locator("#planner-thinking").selectOption(":custom");
              await frame.locator("#custom-planner-thinking").fill("bad id");
              await frame.locator("#invalid-planner-thinking").waitFor();
              assert.equal(await frame.locator("#save").isDisabled(), true);
              await frame.locator("#custom-planner-thinking").fill("persistent");
              await frame.locator("#persistent-notice").waitFor();
              assert.equal(await frame.locator("#save").isEnabled(), true);
              assert.equal(await frame.locator("#role-count").textContent(),
                locale === "zh-CN" ? "已覆盖 1 项" : "1 overridden");
              await assertRoleLayout(frame, width);
              await disclosure.locator("summary").press("Enter");
            }

            await presets.first().press("Enter");
            assert.equal(await presets.first().getAttribute("aria-pressed"), "true");
            await presets.last().press("Enter");
            const input = frame.locator("#custom-max_reviewers_per_round");
            const error = frame.locator("#invalid-max_reviewers_per_round");
            await input.waitFor();
            assert.equal(await input.evaluate((element) => element.matches(":focus")), true);
            assert.deepEqual(await input.evaluate((element) => [element.min, element.max, element.step]), ["1", "20", "1"]);
            assert.equal(await error.isVisible(), false);
            await input.fill("21");
            assert.equal(await input.evaluate((element) => element.validity.rangeOverflow), true);
            assert.equal(await error.isVisible(), false);
            assert.equal(await frame.locator("#save").isDisabled(), true);
            await input.press("Tab");
            assert.equal(await input.getAttribute("aria-invalid"), "true");
            assert.equal(await input.getAttribute("aria-describedby"),
              "reviewer-limit-help invalid-max_reviewers_per_round");
            await error.waitFor();
            await input.fill("1");
            assert.equal(await input.getAttribute("aria-invalid"), "false");
            assert.equal(await error.isVisible(), false);
            assert.equal(await frame.locator("#save").isEnabled(), true);
            await assertLayout(frame, width, locale, theme, { compact: true });
            if (width === 288 || width === 320) {
              await page.locator("iframe").screenshot({ path: join(screenshots, `reviewer-custom-${theme}-${width}-${locale}.png`) });
            }
          });
          console.log("PASS", theme, width, locale);
        }
      }
    }

    let upgraded = false;
    const stale = { ...live, call: (params) => upgraded && params.name === "app_get_defaults"
      ? { isError: true, content: [{ type: "text", text: "Restart required" }],
        structuredContent: { defaults_status: "server_restart_required", running_version: "2.8.4", disk_version: "9.0.0" } }
      : live.call(params) };
    await openView(stale, 320, "light", "en-US", async ({ frame, calls }) => {
      upgraded = true;
      await frame.locator("#refresh").click();
      await frame.locator('#error[data-restart="true"]').waitFor();
      await frame.locator("#refresh:enabled").waitFor();
      for (const [key, notice] of [["zh", /重启 Antigravity/], ["en", /restart Antigravity/]]) {
        await frame.locator("#lang-" + key).click();
        assert.match(await frame.locator("#error").textContent(), notice);
        assert.equal(await frame.locator("#locale-error").textContent(), "");
        assert.ok(await frame.locator("#fields").evaluate((fieldset) => fieldset.disabled && fieldset.matches(":disabled")));
        assert.ok(await frame.locator("#model").isDisabled());
        const widths = await frame.locator("#error").evaluate((banner) => [
          document.documentElement.clientWidth, document.documentElement.scrollWidth,
          banner.clientWidth, banner.scrollWidth,
        ]);
        assert.equal(widths[0], 320);
        assert.equal(widths[1], widths[0]);
        assert.equal(widths[3], widths[2]);
      }
      assert.ok(!calls.some(({ name }) => name === "app_set_ui_locale"));
    });

    const longModel = "m".repeat(128);
    const longEffort = "e".repeat(64);
    assert.equal((await callTool(live, "app_update_defaults", {
      model: longModel, thinking: longEffort, watch_timeout_sec: 86399, notify_interval_sec: 14399,
    })).isError, false);
    for (const width of [288, 320]) {
      await openView(live, width, "light", "en-US", async ({ frame }) => {
        const boxes = await assertLayout(frame, width, "en", "light");
        assert.equal(await frame.locator("#effective-model .value").textContent(), longModel);
        assert.equal(await frame.locator("#effective-thinking .value").textContent(), longEffort);
        assert.equal(await frame.locator(".cadence").textContent(), "Reminder 14399s");
        assert.ok(boxes.slice(0, 2).every((box) => !box.sameRow));
      });
    }
    assert.equal((await callTool(live, "app_update_defaults", initial)).isError, false);
    console.log("PASS 288px single-column fallback and long values with cadence at 288px and 320px");

    await openView(live, 360, "dark", "en-US", async ({ page, frame, calls, shared }) => {
      await frame.locator("#share").press("Enter");
      await frame.getByText("Summary shared with chat.").waitFor();
      assert.deepEqual(shared.shift().content[0]._meta["com.google.antigravity/ui"], {
        label: "Codex Defaults", description: "Snapshot of the current Codex Bridge defaults.",
      });
      const watch = frame.locator("#watch_timeout_sec-presets button");
      const watchBounds = () => watch.evaluateAll((buttons) => buttons.map((button) => {
        const { x, y, width, height } = button.getBoundingClientRect();
        return [x, y, width, height];
      }));
      const resting = await watchBounds();
      await watch.first().press("Enter");
      assert.equal(await watch.first().getAttribute("aria-pressed"), "true");
      assert.deepEqual(await watchBounds(), resting);
      await watch.nth(1).press("Enter");
      assert.equal(await watch.nth(1).getAttribute("aria-pressed"), "true");
      assert.deepEqual(await watchBounds(), resting);
      await frame.locator("#subagent-models summary").press("Enter");
      await frame.locator("#reviewer-model").selectOption("demo-model");
      await frame.locator("#reviewer-thinking").selectOption(":custom");
      await frame.locator("#custom-reviewer-thinking").fill("persistent");
      await frame.locator("#subagent-models summary").press("Enter");
      await frame.locator("#hidden-models").check();
      await waitForResult(page, calls, "app_get_defaults");
      await frame.locator('#model option[value="hidden-model"]').waitFor({ state: "attached" });
      assert.equal(await frame.locator("#subagent-models").getAttribute("open"), null);
      assert.equal(await frame.locator('#coder-model option[value="hidden-model"]').count(), 1);
      assert.equal(await frame.locator('#coder-thinking option[value="high"]').count(), 1);
      assert.equal(await frame.locator('#reviewer-thinking option[value="high"]').count(), 0);
      assert.equal(await frame.locator("#custom-reviewer-thinking").inputValue(), "persistent");
      assert.match(await frame.locator("#persistent-notice").textContent(), /watch_timeout_sec/);
      for (const [field, value] of [["model", "other-model"], ["thinking", "demo-effort"]]) {
        await frame.locator("#" + field).selectOption(":custom");
        const input = frame.locator("#custom-" + field);
        await input.fill("bad id");
        assert.equal(await input.evaluate((element) => element.validity.patternMismatch), true);
        await input.fill(value);
        assert.equal(await input.evaluate((element) => element.validity.patternMismatch), false);
      }
      await frame.locator("#sync").check();
      await frame.locator("#directive-preview summary").press("Enter");
      assert.match(await frame.locator("#directive").textContent(), /Check fixture evidence/);
      await frame.locator("#watch_timeout_sec-presets button").last().press("Enter");
      await frame.locator("#custom-watch_timeout_sec").fill("59");
      assert.equal(await frame.locator("#custom-watch_timeout_sec").getAttribute("aria-invalid"), "true");
      assert.equal(await frame.locator("#save").isDisabled(), true);
      await frame.locator("#custom-watch_timeout_sec").fill("14400");
      await frame.locator("#notify_interval_sec-presets button").last().press("Enter");
      await frame.locator("#custom-notify_interval_sec").fill("75");
      await frame.locator("#max_reviewers_per_round-presets button").last().press("Enter");
      const reviewerInput = frame.locator("#custom-max_reviewers_per_round");
      for (const [value, validity] of [["0", "rangeUnderflow"], ["20.5", "rangeOverflow"], ["1.5", "stepMismatch"], ["", "valueMissing"]]) {
        await reviewerInput.fill(value);
        assert.equal(await reviewerInput.evaluate((element, key) => element.validity[key], validity), true);
        assert.equal(await frame.locator("#save").isDisabled(), true);
      }
      await reviewerInput.fill("20");
      await frame.locator("#lang-zh").click();
      assert.equal(await frame.locator("html").getAttribute("lang"), "zh-CN");
      assert.equal(await frame.locator("#custom-model").inputValue(), "other-model");
      assert.equal(await frame.locator("#custom-thinking").inputValue(), "demo-effort");
      assert.equal(await frame.locator("#custom-watch_timeout_sec").inputValue(), "14400");
      assert.equal(await frame.locator("#custom-notify_interval_sec").inputValue(), "75");
      assert.equal(await reviewerInput.inputValue(), "20");
      assert.equal(await frame.locator("#sync").isChecked(), true);
      assert.equal(await frame.locator("#hidden-models").isChecked(), true);
      assert.equal(await frame.locator("#directive-preview").getAttribute("open"), "");
      await waitForResult(page, calls, "app_set_ui_locale");
      assert.equal((await readConfig(live)).model, "demo-model");
      await frame.locator("#sync").uncheck();
      await frame.locator("#save").press("Enter");
      const saved = await waitForResult(page, calls, "app_update_defaults");
      const role_models = { reviewer: { model: "demo-model", thinking: "persistent" } };
      assert.deepEqual(saved.arguments.role_models, role_models);
      assert.match(await frame.locator("#persistent-notice").textContent(), /休眠/);
      assert.equal(saved.arguments.watch_timeout_sec, 14400);
      assert.equal(saved.arguments.notify_interval_sec, 75);
      assert.equal(saved.arguments.max_reviewers_per_round, 20);
      assert.ok(!Object.hasOwn(saved.arguments, "ui_locale"));
      assert.deepEqual(await readConfig(live), { ...initial, role_models, model: "other-model", ui_locale: "zh-CN",
        thinking: "demo-effort", watch_timeout_sec: 14400, notify_interval_sec: 75, max_reviewers_per_round: 20 });
      await frame.locator("#share").press("Enter");
      await frame.getByText("已将摘要分享到聊天。").waitFor();
      assert.deepEqual(shared[0].content[0]._meta["com.google.antigravity/ui"], {
        label: "Codex 默认设置", description: "当前生效的 Codex Bridge 默认设置快照。",
      });
      assert.equal(shared[0].content[0].text, [
        "Codex Bridge 生效设置。", "模型 · Bridge 覆盖", "推理强度 · Bridge 覆盖",
        "工作流配置 · Bridge 覆盖", "监控超时 · 4h · Bridge 覆盖", "进度提醒 · 75s · Bridge 覆盖",
        "Reviewer 上限 · 20 · Bridge 覆盖", "Reviewer · demo-model (persistent) · Bridge 覆盖",
      ].join("\n"));
    });
    console.log("PASS pressed-state bounds, native custom ID patterns, duration bounds, draft-preserving language toggle, explicit default timeout and full summary share");

    await openView(live, 760, "light", "en-US", async ({ page, frame, calls }) => {
      await assertLayout(frame, 760, "zh-CN", "light");
      assert.equal(await frame.locator("#subagent-models").getAttribute("open"), "");
      assert.equal(await frame.locator("#reviewer-thinking").inputValue(), "persistent");
      for (const [field, value] of [["model", "other-model"], ["thinking", "demo-effort"]]) {
        assert.equal(await frame.locator("#" + field).inputValue(), value);
        assert.equal(await frame.locator("#" + field + " option:checked").textContent(), value);
      }
      assert.equal(await frame.locator("#custom-watch_timeout_sec").inputValue(), "14400");
      assert.equal(await frame.locator("#custom-max_reviewers_per_round").inputValue(), "20");
      assert.equal(await frame.locator("#effective-max_reviewers_per_round .value").textContent(), "20");
      await frame.locator("#reset").press("Enter");
      await frame.locator("dialog[open]").waitFor();
      await frame.locator("#cancel-reset:focus").waitFor();
      assert.match(await frame.locator("#reset-detail").textContent(), /所有.*config\.toml.*面板语言/);
      await page.locator("iframe").screenshot({ path: join(screenshots, "reset-dialog-zh-CN.png") });
      await frame.locator("#confirm-reset").press("Enter");
      await waitForResult(page, calls, "app_update_defaults");
      await frame.locator("#reset:disabled").waitFor();
      assert.deepEqual(await readConfig(live), { ui_locale: "zh-CN" });
      assert.equal(await frame.locator("#role-count").textContent(), "跟随工作流");
      assert.equal(await frame.locator("#persistent-notice").isVisible(), false);
      assert.equal(await frame.locator("#max_reviewers_per_round-presets button").first().getAttribute("aria-pressed"), "true");
      assert.equal(await frame.locator("#effective-max_reviewers_per_round .value").textContent(), "关闭");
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
      await assertLayout(frame, 360, "zh-CN", "dark", { live: false });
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
