// Contributor-only panel regressions. Run with node --experimental-vm-modules --test.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const sourceDir = path.join(__dirname, "../mcp/ui/src");
const source = fs.readFileSync(path.join(sourceDir, "app.js"), "utf8");
const translations = fs.readFileSync(path.join(sourceDir, "i18n.js"), "utf8");
const settle = () => new Promise(setImmediate);

class Element {
  constructor() {
    this.dataset = {};
    this.listeners = {};
    this.children = [];
    this.attributes = {};
  }
  get textContent() {
    return this.children.map((child) => typeof child === "string" ? child : child.textContent).join("");
  }
  set textContent(text) { this.replaceChildren(text); }
  addEventListener(event, listener) { this.listeners[event] = listener; }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes[name] = value; }
  focus() {}
  close(value = "") { this.returnValue = value; this.listeners.close(); }
}

function verified(model = "demo-model") {
  const bridge = { model, thinking: null, default_profile: null, watch_timeout_sec: null,
    role_models: Object.fromEntries(["planner", "coder", "reviewer"].map((r) => [r, { model: null, thinking: null }])),
    notify_interval_sec: null, max_reviewers_per_round: null, ui_locale: null };
  return {
    defaults_status: "verified",
    bridge_defaults: bridge,
    codex_defaults: { model: null, thinking: null },
    effective_defaults: { ...bridge, role_models: structuredClone(bridge.role_models), default_profile: "default", watch_timeout_sec: 14400, ui_locale: "auto" },
    sources: { role_models: "default", model: model === null ? "unset" : "bridge_config", thinking: "unset", default_profile: "default",
      watch_timeout_sec: "default", notify_interval_sec: "default", max_reviewers_per_round: "default", ui_locale: "default" },
    catalog: { status: "unavailable" },
    models: [],
    profiles: [],
    warnings: [],
    include_hidden: false,
  };
}

const unavailable = {
  defaults_status: "unavailable", bridge_defaults: null, codex_defaults: null, effective_defaults: null, sources: null,
};
const read = (data = verified(), isError = false) => ({ isError, structuredContent: data });
const bridgePath = "/demo runtime/config.json";
const codexPath = "/demo codex/config.toml";
const bridgeRetry = "python3 -B bridge.py '--bridges-dir=/demo runtime' config set --model=actual-model --json";
const codexRetry = "python3 -B bridge.py '--bridges-dir=/demo runtime' '--codex-home=/demo codex' config set --sync-codex-config --json";
const mutation = (status, snapshot, receipt = {}, isError = status !== "ok", recovery = null, retry_commands = {}) => ({
  isError,
  structuredContent: {
    status, snapshot, recovery, receipt_verified: true, retry_commands,
    receipt: { status, exists: true, bridge_config_observed: true,
      bridge_defaults: snapshot.bridge_defaults ?? verified().bridge_defaults, config_path: bridgePath, ...receipt },
  },
});

async function panel(replies, hostContext = {}, capabilities = {}, hostReplies = []) {
  const callbacks = {};
  const nodes = new Map();
  const calls = [];
  const sent = [];
  const timers = [];
  const shared = [];
  const hostRequests = [];
  const documentElement = {};
  function id(key) {
    if (!nodes.has(key)) nodes.set(key, new Element());
    if (key === "refresh") nodes.get(key).dataset.label = "refresh";
    if (key === "share") nodes.get(key).dataset.label = "shareChat";
    return nodes.get(key);
  }
  class App {
    addEventListener(event, listener) { callbacks[event] = listener; }
    async connect() {}
    getHostContext() { return hostContext; }
    getHostCapabilities() { return capabilities; }
    async updateModelContext(data) { shared.push(data); }
    async request(message, schema) {
      hostRequests.push(JSON.parse(JSON.stringify(message)));
      assert.ok(hostReplies.length, "unexpected host request");
      const reply = hostReplies.shift();
      if (reply instanceof Error) throw reply;
      return schema.parse(reply);
    }
    async callServerTool({ name, arguments: args }) {
      calls.push(name);
      sent.push(JSON.parse(JSON.stringify(args)));
      assert.ok(replies.length, "unexpected call " + name);
      return replies.shift();
    }
  }

  const context = vm.createContext({
    document: {
      documentElement, getElementById: id, createElement: () => new Element(),
      querySelectorAll: (selector) => selector === "[data-label]" ? [id("refresh"), id("share")] : [],
    },
    Option: class { constructor(label, value) { this.textContent = label; this.value = value; } },
    URL,
    setTimeout: (callback) => timers.push(callback),
  });
  const names = ["App", "applyDocumentTheme", "applyHostStyleVariables", "applyHostFonts"];
  const sdk = new vm.SyntheticModule(names, function () {
    for (const name of names) this.setExport(name, name === "App" ? App : () => {});
  }, { context });
  const module = new vm.SourceTextModule(source, { context });
  const i18n = new vm.SourceTextModule(translations, { context });
  const zod = new vm.SyntheticModule(["z"], function () {
    this.setExport("z", {
      boolean: () => ({ optional: () => true }),
      object: (shape) => ({
        passthrough: () => ({
          parse(reply) {
            assert.equal(shape.isError, true);
            assert.ok(reply && typeof reply === "object" && !Array.isArray(reply));
            assert.ok(reply.isError === undefined || typeof reply.isError === "boolean");
            return reply;
          },
        }),
      }),
    });
  }, { context });
  const imports = { "./i18n.js": i18n, "@modelcontextprotocol/ext-apps/app-with-deps": sdk, zod };
  await module.link((specifier) => imports[specifier]);
  await module.evaluate();
  await settle();
  return {
    calls, id, sent, shared, hostRequests, documentElement, callbacks,
    receive: callbacks.toolresult,
    async fallback() {
      for (const callback of timers.splice(0)) callback();
      await settle();
    },
    async save(sync = true, model) {
      if (model) {
        id("model").value = model;
        id("model").listeners.change();
      }
      id("sync").checked = sync;
      id("sync").listeners.change();
      id("save").listeners.click();
      await settle();
    },
    async reset() {
      id("confirm-reset").listeners.click();
      await settle();
    },
    model: () => id("effective-model").children[0]?.textContent,
  };
}

const currentVersion = JSON.parse(fs.readFileSync(path.join(sourceDir, "../package.json"))).version;
const restart = { defaults_status: "server_restart_required", server_version: currentVersion,
  running_version: currentVersion, disk_version: "9.0.0" };

test("restart notices take priority on every tool and only a matching refresh unlocks editing", async () => {
  for (const drift of [read(restart, true), read({ ...verified(), server_version: "1.0.0" })]) {
    for (const tool of ["open_codex_defaults", "app_get_defaults", "app_update_defaults", "app_set_ui_locale"]) {
      const replies = [read(unavailable, true), read({ ...verified("new-model"), server_version: currentVersion }),
        localeReceipt("zh-CN")];
      const view = await panel(tool === "open_codex_defaults" ? replies : [read(), drift, ...replies]);
      if (tool === "open_codex_defaults") view.receive(drift);
      await view.fallback();
      const { id } = view;
      if (tool === "app_get_defaults") await id("refresh").listeners.click();
      if (tool === "app_update_defaults") await view.save(false, "new-model");
      if (tool === "app_set_ui_locale") id("lang-zh").listeners.click();
      await settle();
      for (const key of ["fields", "save", "reset", "share", "sync"]) assert.equal(id(key).disabled, true, key);
      assert.equal(id("refresh").disabled, false);
      id("lang-zh").listeners.click();
      assert.match(id("error").textContent, /插件已在磁盘升级.*重启 Antigravity/);
      id("lang-en").listeners.click();
      assert.match(id("error").textContent, /Toggle codex-desktop-bridge.*Running .*disk version/s);
      assert.equal(id("locale-error").textContent, "");
      assert.deepEqual(view.calls, tool === "open_codex_defaults" ? [] : ["app_get_defaults", tool]);
      await id("refresh").listeners.click();
      assert.match(id("error").textContent, /Toggle codex-desktop-bridge/);
      await id("refresh").listeners.click();
      assert.equal(id("error").textContent, "");
      assert.equal(id("fields").disabled, false);
      assert.equal(view.model(), "new-model");
      id("lang-zh").listeners.click();
      await settle();
      assert.equal(view.calls.at(-1), "app_set_ui_locale");
      assert.equal(id("locale-error").textContent, "");
    }
  }
});

test("nested restart responses stop update recovery and cancel queued language writes", async () => {
  const first = deferred();
  const view = await panel([read(), first.pending, mutation("ok", { ...verified(), server_version: "1.0" })]);
  await view.fallback();
  view.id("lang-zh").listeners.click();
  view.id("lang-en").listeners.click();
  await view.save(false, "new-model");
  first.finish(read(unavailable, true));
  await settle();
  assert.deepEqual(view.calls, ["app_get_defaults", "app_set_ui_locale", "app_update_defaults"]);
  assert.equal(view.id("locale-error").textContent, "");
  assert.match(view.id("error").textContent, /Toggle codex-desktop-bridge/);
  assert.equal(view.id("fields").disabled, true);
});

test("late reads cannot erase drift reported during a refresh", async () => {
  const late = deferred();
  const view = await panel([read(), late.pending]);
  await view.fallback();
  const refreshing = view.id("refresh").listeners.click();
  view.receive(read(restart, true));
  late.finish(read({ ...verified(), server_version: currentVersion }));
  await refreshing;
  assert.equal(view.id("fields").disabled, true);
  assert.match(view.id("error").textContent, /Toggle codex-desktop-bridge/);
});

test("legacy read errors and incompatible snapshots include localized reload guidance", async () => {
  for (const failure of [read(unavailable, true), read({ ...verified(), server_version: null }),
    read({ defaults_status: "verified" })]) {
    const view = await panel([failure, read(), failure]);
    await view.fallback();
    assert.match(view.id("error").textContent, /Could not load defaults.*If you just upgraded/s);
    await view.id("refresh").listeners.click();
    assert.equal(view.id("fields").disabled, false);
    await view.id("refresh").listeners.click();
    assert.match(view.id("error").textContent, /Could not refresh.*If you just upgraded.*last verified/s);
    view.callbacks.hostcontextchanged({ locale: "zh-CN" });
    assert.match(view.id("error").textContent, /无法刷新.*如刚升级插件.*重启 Antigravity/s);
  }
});

test("incomplete or failed opening results leave the fallback active", async () => {
  for (const initial of [
    read({ bridge_defaults: verified().bridge_defaults }),
    read({ ...verified(), models: [null] }),
    read({ ...verified(), profiles: [null] }),
    read(verified(), true),
  ]) {
    const view = await panel([read(verified("fallback-model"))]);
    assert.doesNotThrow(() => view.receive(initial));
    assert.equal(view.model(), undefined);
    await view.fallback();
    assert.deepEqual(view.calls, ["app_get_defaults"]);
    assert.equal(view.model(), "fallback-model");
    assert.equal(view.id("fields").disabled, false);
  }
});

test("contradictory effective defaults or provenance are rejected at open and refresh", async () => {
  const base = verified();
  for (const contradiction of [
    { ...base, effective_defaults: { ...base.effective_defaults, model: "wrong-model" } },
    { ...base, effective_defaults: { ...base.effective_defaults, default_profile: null } },
    { ...base, codex_defaults: { ...base.codex_defaults, thinking: "demo-effort" } },
    { ...base, sources: { ...base.sources, model: "codex_config" } },
    { ...base, sources: { ...base.sources, thinking: "default" } },
  ]) {
    const view = await panel([read(base), read(contradiction)]);
    view.receive(read(contradiction));
    await view.fallback();
    assert.deepEqual(view.calls, ["app_get_defaults"]);
    assert.equal(view.model(), "demo-model");
    await view.id("refresh").listeners.click();
    assert.equal(view.model(), "demo-model");
    assert.equal(view.id("fields").disabled, true);
    assert.match(view.id("error").textContent, /last verified values/);
  }
});

test("opening with no verified defaults keeps editing disabled", async () => {
  const view = await panel([read(unavailable, true)]);
  await view.fallback();
  assert.equal(view.model(), undefined);
  assert.equal(view.id("fields").disabled, true);
  assert.equal(view.id("save").disabled, true);
  assert.equal(view.id("reset").disabled, true);
  assert.match(view.id("error").textContent, /Could not load defaults/);
});

test("failed refresh preserves prior values and locks mutation until a verified refresh", async () => {
  const view = await panel([read(), read(unavailable, true), read(verified("new-model"))]);
  await view.fallback();
  await view.id("refresh").listeners.click();
  assert.equal(view.model(), "demo-model");
  assert.equal(view.id("fields").disabled, true);
  assert.equal(view.id("save").disabled, true);
  assert.equal(view.id("reset").disabled, true);
  assert.match(view.id("error").textContent, /last verified values/);
  await view.save();
  assert.deepEqual(view.calls, ["app_get_defaults", "app_get_defaults"]);
  await view.id("refresh").listeners.click();
  assert.equal(view.model(), "new-model");
  assert.equal(view.id("fields").disabled, false);
});

test("contradictory update result or receipt uses a verified read and an uncertain update notice", async () => {
  const candidate = verified("wrong-model");
  const synced = { codex_config_synced: true, codex_config_path: codexPath };
  const published = { codex_config_synced: false, codex_config_published: true, codex_config_path: codexPath };
  for (const [action, contradictory] of [
    ["sync", mutation("ok", candidate, synced, true)],
    ["sync", mutation("ok", candidate, { ...synced, status: "error" })],
    ["sync", mutation("ok", candidate, published)],
    ["sync", mutation("ok", candidate, { ...synced, codex_config_published: true })],
    ["sync", mutation("ok", candidate)],
    ["sync", mutation("partial", candidate, {}, false)],
    ["sync", mutation("partial", candidate, { ...published, bridge_config_published: true,
      detail: "Directory sync incomplete" }, true, null, { codex: codexRetry })],
    ["bridge", mutation("ok", candidate, synced)],
    ["bridge", mutation("ok", candidate)],
    ["reset", mutation("error", candidate, { ...published, detail: "Directory sync incomplete" })],
    ["reset", mutation("ok", candidate)],
  ]) {
    const view = await panel([read(), contradictory, read(verified("actual-model"))]);
    await view.fallback();
    if (action === "reset") await view.reset();
    else if (action === "bridge") await view.save(false, "wanted-model");
    else await view.save();
    assert.deepEqual(view.calls, ["app_get_defaults", "app_update_defaults", "app_get_defaults"]);
    assert.equal(view.model(), "actual-model");
    assert.equal(view.id("status").textContent, "");
    assert.match(view.id("error").textContent, /Could not confirm the update response/);
    assert.equal(view.id("recovery").hidden, true);
  }
});

test("a confirmed write and unavailable refresh keep the receipt and stale display distinct", async () => {
  const view = await panel([read(), mutation("ok", unavailable, { codex_config_synced: true, codex_config_path: codexPath })]);
  await view.fallback();
  await view.save();
  assert.deepEqual(view.calls, ["app_get_defaults", "app_update_defaults"]);
  assert.equal(view.model(), "demo-model");
  assert.equal(view.id("fields").disabled, true);
  assert.equal(view.id("reset").disabled, true);
  assert.equal(view.id("status").textContent, "Saved and synced to Codex.");
  assert.match(view.id("error").textContent, /Could not refresh defaults.*last verified values/s);
});

test("genuine partial updates and sync durability warnings preserve the verified refresh", async () => {
  for (const [status, flags, retries, heading] of [
    ["partial", { bridge_config_published: true }, { bridge: bridgeRetry, codex: codexRetry }, /incomplete update/],
    ["partial", { bridge_config_published: true, codex_config_published: true }, { codex: codexRetry },
      /durability is unconfirmed/],
    ["error", { codex_config_published: true }, { codex: codexRetry }, /durability is unconfirmed/],
  ]) {
    const receipt = { ...flags, codex_config_path: codexPath, detail: "Fixture directory sync failure" };
    const view = await panel([read(),
      mutation(status, verified("actual-model"), receipt, true, "Use config set --sync-codex-config.", retries)]);
    await view.fallback();
    await view.save(true, status === "partial" ? "actual-model" : undefined);
    assert.deepEqual(view.calls, ["app_get_defaults", "app_update_defaults"]);
    assert.equal(view.model(), "actual-model");
    assert.equal(view.id("fields").disabled, false);
    assert.equal(view.id("status").textContent, "");
    assert.match(view.id("error").textContent, heading);
    assert.ok(view.id("recovery").textContent.includes(codexRetry));
  }
});

test("a Bridge durability retry remains actionable after visibility is verified", async () => {
  const actual = verified("actual-model");
  const view = await panel([read(),
    mutation("partial", unavailable, { bridge_config_published: true, bridge_defaults: actual.bridge_defaults,
      detail: "Directory sync incomplete" }, true, null, { bridge: bridgeRetry }), read(actual)]);
  await view.fallback();
  await view.save(false, "actual-model");
  assert.equal(view.id("fields").disabled, true);
  assert.match(view.id("recovery").textContent, /Refresh to verify/);
  assert.ok(!view.id("recovery").textContent.includes(bridgeRetry));
  await view.id("refresh").listeners.click();
  assert.equal(view.model(), "actual-model");
  assert.equal(view.id("save").disabled, true);
  assert.equal(view.id("sync").checked, false);
  assert.ok(view.id("recovery").textContent.includes(bridgeRetry));
  assert.deepEqual(view.calls, ["app_get_defaults", "app_update_defaults", "app_get_defaults"]);
  assert.equal(view.sent[1].sync_codex_config, false);
});

test("a partial receipt retains recovery when its accompanying defaults contradict each other", async () => {
  const actual = verified("actual-model");
  const contradictory = { ...actual, effective_defaults: { ...actual.effective_defaults, model: "wrong-model" } };
  const view = await panel([read(),
    mutation("partial", contradictory, { bridge_config_published: true, detail: "Directory sync incomplete" },
      true, null, { bridge: bridgeRetry }), read(actual)]);
  await view.fallback();
  await view.save(false, "actual-model");
  assert.deepEqual(view.calls, ["app_get_defaults", "app_update_defaults", "app_get_defaults"]);
  assert.equal(view.model(), "actual-model");
  assert.match(view.id("error").textContent, /incomplete update/);
  assert.ok(view.id("recovery").textContent.includes(bridgeRetry));
});

test("a Bridge-only save preserves Codex recovery until an explicit sync succeeds", async () => {
  const actual = verified("actual-model");
  const view = await panel([read(),
    mutation("error", verified(), { codex_config_published: true, codex_config_path: codexPath,
      detail: "Directory sync incomplete" }, true, null, { codex: codexRetry }),
    mutation("ok", actual),
    mutation("ok", actual, { codex_config_synced: true, codex_config_path: codexPath })]);
  await view.fallback();
  await view.save();
  await view.save(false, "actual-model");
  assert.equal(view.id("sync").checked, false);
  assert.ok(view.id("recovery").textContent.includes(codexRetry));
  await view.save();
  assert.equal(view.id("recovery").hidden, true);
  assert.deepEqual(view.sent.slice(1).map((args) => args.sync_codex_config), [true, false, true]);
});

function withLocale(base, preference) {
  return {
    ...base,
    bridge_defaults: { ...base.bridge_defaults, ui_locale: preference },
    effective_defaults: { ...base.effective_defaults, ui_locale: preference ?? "auto" },
    sources: { ...base.sources, ui_locale: preference === null ? "default" : "bridge_config" },
  };
}

test("compact provenance and catalog labels leave the shared summary intact", async () => {
  for (const [locale, status, short, full, summary] of [
    ["en", "Live", ["Override", "Codex", "Built-in", "Unset"],
      ["Bridge override", "Codex default", "Built-in", "Unset"], [
        "Codex Bridge effective defaults.", "Model · Bridge override", "Reasoning effort · Codex default",
        "Workflow profile · Built-in", "Monitor timeout · 4h · Built-in", "Check-in reminder · Auto · Built-in", "Reviewer limit · Off · Built-in",
      ]],
    ["zh-CN", "在线", ["覆盖", "Codex", "内置", "未设置"],
      ["Bridge 覆盖", "Codex 默认", "内置", "未设置"], [
        "Codex Bridge 生效设置。", "模型 · Bridge 覆盖", "推理强度 · Codex 默认",
        "工作流配置 · 内置", "监控超时 · 4h · 内置", "进度提醒 · 自动 · 内置", "Reviewer 上限 · 关闭 · 内置",
      ]],
  ]) {
    const data = withLocale(verified(), locale);
    data.codex_defaults.thinking = data.effective_defaults.thinking = "demo-effort";
    data.sources.thinking = "codex_config";
    data.catalog = { status: "ok", cli_version: "0.174.1" };
    const offline = withLocale(verified(null), locale);
    const view = await panel([read(offline)], {}, { updateModelContext: { text: {} } });
    view.receive(read(data));
    await view.fallback();
    const catalog = view.id("catalog");
    const [, version] = catalog.children;
    assert.equal(catalog.textContent, status + " 0.174");
    assert.equal(version.className, "pill-version");
    for (const node of [catalog, version]) {
      assert.equal(node.title, status + " 0.174.1");
      assert.equal(node.attributes["aria-label"], node.title);
    }
    const assertBadge = (field, index) => {
      const badge = view.id("effective-" + field).children[1];
      assert.equal(badge.textContent, short[index]);
      assert.equal(badge.title, full[index]);
      assert.equal(badge.attributes["aria-label"], full[index]);
    };
    ["model", "thinking", "default_profile"].forEach(assertBadge);
    await view.id("share").listeners.click();
    assert.equal(view.shared[0].content[0].text, summary.join("\n"));
    assert.deepEqual(JSON.parse(JSON.stringify(view.shared[0].content[0]._meta)), {
      "com.google.antigravity/ui": {
        label: locale === "en" ? "Codex Defaults" : "Codex 默认设置",
        description: locale === "en" ? "Snapshot of the current Codex Bridge defaults." : "当前生效的 Codex Bridge 默认设置快照。",
      },
    });

    await view.id("refresh").listeners.click();
    const offlineLabel = locale === "en" ? "Offline" : "离线";
    assert.equal(catalog.textContent, offlineLabel);
    assert.equal(catalog.title, offlineLabel);
    assert.equal(catalog.attributes["aria-label"], offlineLabel);
    assertBadge("model", 3);
  }
});

test("only a verified local profile in a conversation can open the side pane", async () => {
  const data = verified();
  const uri = "file:///demo%20runtime/profiles/workflow.md";
  const entry = (name, file_uri, source = "custom", valid = true) => ({
    name, file_uri, source, valid, inline_directive: null, error: valid ? null : "Invalid profile",
  });
  data.profiles = [
    entry("default", null, "builtin"), entry("workflow", uri), entry("builtin", uri, "builtin"),
    entry("invalid", uri, "custom", false), entry("remote", "file://example.test/workflow.md"),
    entry("malformed", "file:///bad%ZZ.md"), entry("web", "https://example.test/workflow.md"),
    entry("missing", null), entry("nonprofile", "file:///demo%20runtime/config.json"),
  ];
  const unsupported = Object.assign(new Error("Method not found"), { code: -32601 });
  const badResponse = new Error("Host failed");
  const view = await panel([], {}, { updateModelContext: {} }, [{ isError: true }, badResponse, { opened: true }, unsupported]);
  view.receive(read(data));
  await view.fallback();
  const open = view.id("open-profile");
  const select = (name) => view.id("default_profile").listeners.change({
    target: { value: name ? "profile:" + name : "" },
  });
  assert.equal(open.hidden, true);
  for (const name of ["builtin", "invalid", "remote", "malformed", "web", "missing", "nonprofile"]) {
    select(name);
    assert.equal(open.hidden, true, name);
    await open.listeners.click();
  }
  assert.equal(view.hostRequests.length, 0);
  select("workflow");
  assert.equal(open.hidden, false);
  assert.equal(view.id("save").disabled, false);
  const request = { method: "com.google.antigravity/toggle-aux-pane", params: { tabType: "fileView", uri } };
  for (let attempt = 0; attempt < 2; attempt++) {
    await open.listeners.click();
    assert.match(view.id("status").textContent, /Could not open/);
    assert.equal(view.id("error").textContent, "");
    assert.equal(open.hidden, false);
    assert.equal(view.id("save").disabled, false);
  }
  await open.listeners.click();
  assert.equal(view.id("status").textContent, "");
  await open.listeners.click();
  assert.match(view.id("status").textContent, /cannot open/);
  assert.equal(view.id("save").disabled, false);
  select("");
  select("workflow");
  assert.equal(open.hidden, true);
  await open.listeners.click();
  assert.deepEqual(view.hostRequests, [request, request, request, request]);

  const global = await panel([], {}, {});
  global.receive(read({ ...data, bridge_defaults: { ...data.bridge_defaults, default_profile: "workflow" } }));
  await global.fallback();
  assert.equal(global.id("open-profile").hidden, true);
});

function localeReceipt(preference, overrides = {}) {
  const { snapshot, ...data } = mutation("ok", withLocale(verified(), preference)).structuredContent;
  return { isError: false, structuredContent: {
    ...data, ui_locale: preference, effective_ui_locale: preference, source: "bridge_config", ...overrides,
  } };
}

function deferred() {
  let finish;
  const pending = new Promise((resolve) => { finish = resolve; });
  return { finish, pending };
}

function type(view, field, value) {
  const input = view.id("custom-" + field);
  input.value = value;
  input.listeners.input({ target: input });
}

test("custom ID patterns accept the Bridge grammar under the HTML v flag", async () => {
  const view = await panel([read()]);
  await view.fallback();
  for (const [field, max] of [["model", 128], ["thinking", 64]]) {
    const pattern = new RegExp(view.id("custom-" + field).pattern, "v");
    for (const valid of ["a", "0", "Demo-1._alpha", "a".repeat(max)]) {
      assert.equal(pattern.test(valid), true, field + " should accept " + valid);
    }
    for (const invalid of ["", "-demo", ".demo", "_demo", "bad id", "a/b", "aé", "a\n", "a".repeat(max + 1)]) {
      assert.equal(pattern.test(invalid), false, field + " should reject " + invalid);
    }
  }
});

test("model labels use exact IDs and concise tags, and efforts omit descriptions", async () => {
  const data = verified();
  data.models = [{
    id: "demo-model", display_name: "DEMO-MODEL", is_default: true, hidden: true,
    supported_reasoning_efforts: [{ value: "demo-effort", description: "Verbose fixture description" }],
  }];
  const view = await panel([read(data), localeReceipt("zh-CN")]);
  await view.fallback();
  const option = (field) => view.id(field).children[1];
  assert.equal(option("model").value, "demo-model");
  assert.equal(option("model").textContent, "DEMO-MODEL · Default · Hidden");
  assert.equal(option("thinking").textContent, "demo-effort");
  view.id("lang-zh").listeners.click();
  await settle();
  assert.equal(option("model").textContent, "DEMO-MODEL · 默认 · 隐藏");
  assert.equal(option("thinking").textContent, "demo-effort");
  assert.equal(view.id("refresh").attributes["aria-label"], "刷新默认设置");
});

test("unlisted model and effort overrides keep their exact option labels and values across a language change", async () => {
  const data = verified("other-model");
  data.bridge_defaults.thinking = data.effective_defaults.thinking = "demo-effort";
  data.sources.thinking = "bridge_config";
  data.models = [{
    id: "demo-model", display_name: "Demo Model", is_default: true, hidden: false,
    supported_reasoning_efforts: [{ value: "low", description: "Fixture description" }],
  }];
  const view = await panel([read(data), localeReceipt("zh-CN")], { locale: "en-US" });
  await view.fallback();

  const choices = () => ["model", "thinking"].map((field) => {
    const select = view.id(field);
    const selected = select.children.find((option) => option.value === select.value);
    return [selected.value, selected.textContent, selected.disabled];
  });
  const expected = [["other-model", "other-model", false], ["demo-effort", "demo-effort", false]];
  assert.equal(view.documentElement.lang, "en");
  assert.deepEqual(choices(), expected);
  view.id("lang-zh").listeners.click();
  await settle();
  assert.equal(view.documentElement.lang, "zh-CN");
  assert.deepEqual(choices(), expected);
  assert.equal(view.id("save").disabled, true);
});

test("the latest language persists serially while drafts and overlapping refresh results stay isolated", async () => {
  const first = deferred();
  const refresh = deferred();
  const last = deferred();
  const initial = verified();
  const view = await panel([read(initial), first.pending, refresh.pending, last.pending], { locale: "en-US" });
  await view.fallback();
  view.id("model").value = ":custom";
  view.id("model").listeners.change();
  type(view, "model", "custom-model");
  view.id("sync").checked = true;
  const durations = view.id("watch_timeout_sec-presets").children;
  durations.at(-1).listeners.click();
  type(view, "watch_timeout_sec", "9000");
  view.id("lang-zh").listeners.click();
  assert.equal(view.documentElement.lang, "zh-CN");
  assert.equal(view.id("custom-model").value, "custom-model");
  assert.equal(view.id("custom-watch_timeout_sec").value, "9000");
  assert.equal(view.id("sync").checked, true);
  // Hidden-model refresh retains the draft. Its old locale cannot override a newer intent.
  view.id("hidden-models").checked = true;
  const reading = view.id("hidden-models").listeners.change();
  view.id("lang-en").listeners.click();
  view.id("lang-zh").listeners.click();
  view.id("lang-en").listeners.click();
  assert.equal(view.documentElement.lang, "en");
  assert.equal(view.calls.filter((name) => name === "app_set_ui_locale").length, 1);
  first.finish(localeReceipt("zh-CN"));
  await settle();
  assert.deepEqual(view.sent.filter((args) => Object.hasOwn(args, "ui_locale")), [
    { ui_locale: "zh-CN" }, { ui_locale: "en" },
  ]);
  last.finish(localeReceipt("en"));
  await settle();
  refresh.finish(read({ ...withLocale(initial, "zh-CN"), include_hidden: true }));
  await reading;
  assert.equal(view.documentElement.lang, "en");
  assert.equal(view.id("custom-model").value, "custom-model");
  assert.equal(view.id("custom-watch_timeout_sec").value, "9000");
  assert.equal(view.id("sync").checked, true);
  assert.equal(view.id("hidden-models").checked, true);
});

test("a contradictory language receipt reports failure without rolling back the language or disabling edits", async () => {
  const view = await panel([read(), localeReceipt("zh-CN", { source: "default" }), localeReceipt("zh-CN")]);
  await view.fallback();
  view.id("lang-zh").listeners.click();
  await settle();
  assert.equal(view.documentElement.lang, "zh-CN");
  assert.equal(view.id("fields").disabled, false);
  assert.match(view.id("locale-error").textContent, /无法确认语言设置已保存/);
  view.id("lang-zh").listeners.click();
  await settle();
  assert.equal(view.id("locale-error").textContent, "");
  assert.deepEqual(view.calls, ["app_get_defaults", "app_set_ui_locale", "app_set_ui_locale"]);
});

test("invalid custom durations cannot save and explicit 14400 does not collapse to unset", async () => {
  const data = verified();
  const saved = withLocale(data, "en");
  saved.bridge_defaults.watch_timeout_sec = 14400;
  saved.bridge_defaults.notify_interval_sec = 75;
  saved.effective_defaults.notify_interval_sec = 75;
  saved.sources.watch_timeout_sec = saved.sources.notify_interval_sec = "bridge_config";
  const afterReset = withLocale(verified(null), "en");
  const view = await panel([read(withLocale(data, "en")), mutation("ok", saved), mutation("ok", afterReset)]);
  await view.fallback();
  const watch = view.id("watch_timeout_sec-presets").children;
  const notify = view.id("notify_interval_sec-presets").children;
  assert.equal(watch[2].attributes["aria-pressed"], "true");
  assert.equal(notify[0].attributes["aria-pressed"], "true");
  watch.at(-1).listeners.click();
  notify.at(-1).listeners.click();
  for (const invalid of ["59", "86401", "60.5", ""]) {
    type(view, "watch_timeout_sec", invalid);
    assert.equal(view.id("custom-watch_timeout_sec").attributes["aria-invalid"], "true");
    assert.equal(view.id("save").disabled, true);
  }
  type(view, "watch_timeout_sec", "14400");
  type(view, "notify_interval_sec", "14401");
  assert.equal(view.id("custom-notify_interval_sec").attributes["aria-invalid"], "true");
  assert.equal(view.id("save").disabled, true);
  type(view, "notify_interval_sec", "75");
  await view.save(false);
  assert.deepEqual(view.sent[1], { watch_timeout_sec: 14400, notify_interval_sec: 75,
    sync_codex_config: false, include_hidden: false });
  assert.equal(watch.at(-1).attributes["aria-pressed"], "true");
  assert.equal(view.id("custom-watch_timeout_sec").value, "14400");
  await view.reset();
  assert.deepEqual(view.sent[2], { reset_all: true, include_hidden: false });
  assert.equal(watch[2].attributes["aria-pressed"], "true");
  assert.equal(notify[0].attributes["aria-pressed"], "true");
  assert.equal(view.id("reset").disabled, true);
  assert.equal(view.documentElement.lang, "en");
});

test("reviewer custom bounds defer errors and save a Bridge-only override", async () => {
  const initial = verified();
  const field = "max_reviewers_per_round";
  const saved = withLocale(verified(), "en");
  saved.bridge_defaults[field] = saved.effective_defaults[field] = 20;
  saved.sources[field] = "bridge_config";
  const view = await panel([read(initial), mutation("ok", saved)]);
  await view.fallback();
  const presets = view.id(field + "-presets").children;
  assert.deepEqual(Array.from(presets, (chip) => chip.textContent), ["Off", "2", "3", "5", "Custom"]);
  assert.equal(presets[0].attributes["aria-pressed"], "true");
  presets.at(-1).listeners.click();
  assert.equal(presets.at(-1).attributes["aria-expanded"], "true");
  const input = view.id("custom-" + field);
  const error = view.id("invalid-" + field);
  assert.equal(error.hidden, true);
  type(view, field, "21");
  assert.equal(error.hidden, true);
  assert.equal(view.id("save").disabled, true);
  input.listeners.blur();
  assert.equal(input.attributes["aria-describedby"], "reviewer-limit-help invalid-" + field);
  assert.equal(input.attributes["aria-invalid"], "true");
  assert.equal(error.hidden, false);
  type(view, field, "20");
  assert.equal(input.attributes["aria-invalid"], "false");
  assert.equal(input.attributes["aria-describedby"], "reviewer-limit-help");
  assert.equal(error.hidden, true);
  await view.save(false);
  assert.deepEqual(view.sent[1], { [field]: 20, sync_codex_config: false, include_hidden: false });
  assert.equal(view.id("effective-" + field).children[0].textContent, "20");
});

test("monitor and locale snapshot fields must have valid types and agree with their provenance", async () => {
  const initial = verified();
  const view = await panel([read(initial)]);
  for (const invalid of [
    { bridge_defaults: { ...initial.bridge_defaults, notify_interval_sec: true } },
    { bridge_defaults: { ...initial.bridge_defaults, max_reviewers_per_round: 21 } },
    { bridge_defaults: Object.fromEntries(Object.entries(initial.bridge_defaults)
      .filter(([field]) => field !== "max_reviewers_per_round")) },
    { effective_defaults: { ...initial.effective_defaults, watch_timeout_sec: "14400" } },
    { bridge_defaults: { ...initial.bridge_defaults, watch_timeout_sec: 60.5 } },
    { bridge_defaults: { ...initial.bridge_defaults, ui_locale: "fr" } },
    { sources: { ...initial.sources, ui_locale: "bridge_config" } },
  ]) {
    view.receive(read({ ...initial, ...invalid }));
    assert.equal(view.model(), undefined);
  }
  await view.fallback();
  assert.equal(view.model(), "demo-model");
});

test("snapshots validate stored override grammar while allowing Codex-native names", async () => {
  const base = verified();
  const native = verified(null);
  native.codex_defaults = { model: "Vendor/model name", thinking: "Vendor effort" };
  Object.assign(native.effective_defaults, native.codex_defaults);
  Object.assign(native.sources, { model: "codex_config", thinking: "codex_config" });
  const view = await panel([read(native)]);
  for (const [field, value] of [
    ["model", "bad id"], ["model", "m".repeat(129)], ["thinking", "two words"], ["thinking", "t".repeat(65)],
    ["default_profile", "../demo"], ["default_profile", "Default"], ["default_profile", "PR-REVIEW-LOOP"],
    ["default_profile", "demo\u200fprofile"],
  ]) {
    view.receive(read({
      ...base,
      bridge_defaults: { ...base.bridge_defaults, [field]: value },
      effective_defaults: { ...base.effective_defaults, [field]: value },
      sources: { ...base.sources, [field]: "bridge_config" },
    }));
    assert.equal(view.model(), undefined, field + " = " + value);
  }
  await view.fallback();
  assert.equal(view.model(), "Vendor/model name");
  assert.equal(view.id("effective-thinking").children[0].textContent, "Vendor effort");
});

test("mutation receipts reject malformed stored overrides and unobserved claims", async () => {
  const base = verified();
  for (const flags of [
    { bridge_defaults: { ...base.bridge_defaults, model: "bad id" } },
    { bridge_defaults: { ...base.bridge_defaults, thinking: "two words" } },
    { bridge_defaults: { ...base.bridge_defaults, default_profile: "../demo" } },
    { bridge_config_observed: 1 },
    { bridge_config_observed: undefined },
    { status: "error", detail: "Fixture read failed", bridge_config_observed: false, exists: false,
      bridge_defaults: verified(null).bridge_defaults },
  ]) {
    const error = flags.status === "error";
    const reply = mutation(error ? "error" : "ok", base, error ? flags
      : { codex_config_synced: true, codex_config_path: codexPath, ...flags });
    const view = await panel([read(base), reply, read(base)]);
    await view.fallback();
    await view.save();
    assert.deepEqual(view.calls, ["app_get_defaults", "app_update_defaults", "app_get_defaults"]);
    assert.match(view.id("error").textContent, /Could not confirm the update response/);
  }
});

test("same-language durability retry survives a refresh and a failed retry", async () => {
  const preference = "zh-CN";
  const saved = withLocale(verified(), preference);
  const retry = "python3 -B bridge.py config set --ui-locale=zh-CN --json";
  const locale = { ui_locale: preference, effective_ui_locale: preference, source: "bridge_config" };
  const partial = mutation("partial", saved, { bridge_config_published: true, detail: "Fixture sync failed" },
    true, "Repeat the same language update to confirm durability.", { bridge: retry });
  Object.assign(partial.structuredContent, locale);
  const failedRetry = mutation("error", saved, { detail: "Fixture sync still failing" });
  Object.assign(failedRetry.structuredContent, locale);
  const view = await panel([read(), partial, read(saved), failedRetry, read(saved), localeReceipt(preference)]);
  await view.fallback();

  view.id("lang-zh").listeners.click();
  await settle();
  for (let attempt = 0; attempt < 2; attempt++) {
    assert.equal(view.documentElement.lang, preference);
    assert.match(view.id("locale-error").textContent, /无法确认语言设置已保存/);
    assert.ok(view.id("locale-recovery").textContent.includes(retry));
    await view.id("refresh").listeners.click();
    assert.ok(view.id("locale-recovery").textContent.includes(retry));
    view.id("lang-zh").listeners.click();
    await settle();
  }
  assert.deepEqual(view.sent.filter((args) => Object.hasOwn(args, "ui_locale")), [
    { ui_locale: preference }, { ui_locale: preference }, { ui_locale: preference },
  ]);
  assert.equal(view.id("locale-error").textContent, "");
  assert.equal(view.id("locale-recovery").hidden, true);
});

const unconfirmedPreference = "zh-CN";
const visibleLocale = withLocale(verified(), unconfirmedPreference);
const unverifiedLocaleReply = {
  isError: true,
  structuredContent: { status: "error", receipt: { status: "error", detail: "Fixture receipt unavailable" },
    receipt_verified: false, recovery: null, retry_commands: {}, ui_locale: null, effective_ui_locale: null, source: null },
};
const observedLocaleError = mutation("error", visibleLocale, { detail: "Fixture directory sync failed" });
Object.assign(observedLocaleError.structuredContent, {
  ui_locale: unconfirmedPreference, effective_ui_locale: unconfirmedPreference, source: "bridge_config",
});

for (const [kind, reply] of [["unverified reply", unverifiedLocaleReply], ["observed sync error", observedLocaleError]]) {
  test(kind + " remains retryable after Refresh without a recovery command", async () => {
    const retry = deferred();
    const view = await panel([read(), reply, read(visibleLocale), retry.pending]);
    await view.fallback();
    view.id("lang-zh").listeners.click();
    await settle();
    assert.match(view.id("locale-error").textContent, /无法确认语言设置已保存/);
    assert.equal(view.id("locale-recovery").hidden, true);

    await view.id("refresh").listeners.click();
    assert.equal(view.documentElement.lang, unconfirmedPreference);
    assert.match(view.id("locale-error").textContent, /无法确认语言设置已保存/);
    view.id("lang-zh").listeners.click();
    view.id("lang-zh").listeners.click();
    assert.deepEqual(view.sent.filter((args) => Object.hasOwn(args, "ui_locale")), [
      { ui_locale: unconfirmedPreference }, { ui_locale: unconfirmedPreference },
    ]);
    assert.match(view.id("locale-error").textContent, /无法确认语言设置已保存/);
    retry.finish(localeReceipt(unconfirmedPreference));
    await settle();
    assert.equal(view.id("locale-error").textContent, "");
    assert.equal(view.id("locale-recovery").hidden, true);
  });
}

test("a different language selection supersedes the previous unconfirmed intent", async () => {
  const replacement = deferred();
  const view = await panel([read(), unverifiedLocaleReply, read(withLocale(verified(), "en")), replacement.pending]);
  await view.fallback();
  view.id("lang-zh").listeners.click();
  await settle();
  await view.id("refresh").listeners.click();
  assert.equal(view.documentElement.lang, "zh-CN");
  assert.match(view.id("locale-error").textContent, /无法确认语言设置已保存/);
  view.id("lang-en").listeners.click();
  assert.equal(view.documentElement.lang, "en");
  assert.equal(view.id("locale-error").textContent, "");
  assert.deepEqual(view.sent.filter((args) => Object.hasOwn(args, "ui_locale")), [
    { ui_locale: "zh-CN" }, { ui_locale: "en" },
  ]);
  replacement.finish(localeReceipt("en"));
  await settle();
});

function roleSnapshot(patches = {}, hidden = false) {
  const data = verified(null);
  data.include_hidden = hidden;
  for (const [role, fields] of Object.entries(patches)) {
    Object.assign(data.bridge_defaults.role_models[role], fields);
    Object.assign(data.effective_defaults.role_models[role], fields);
    data.sources.role_models = "bridge_config";
  }
  const catalog = [["demo-model", ["high", "medium"]], ["other-model", ["high", "xhigh"]]];
  if (hidden) catalog.push(["hidden-model", ["low"]]);
  data.models = catalog.map(([id, efforts]) => ({
    id, display_name: id, is_default: id === "demo-model", hidden: id === "hidden-model",
    supported_reasoning_efforts: efforts.map((value) => ({ value, description: null })),
  }));
  return data;
}

function chooseRole(view, field, value) {
  view.id(field).value = value;
  view.id(field).listeners.change();
}

test("role disclosure, effort union, unlisted values, validation and draft refresh", async () => {
  const first = roleSnapshot();
  const next = roleSnapshot({ planner: { thinking: "xhigh" }, reviewer: { model: "outside-model" } }, true);
  const saved = roleSnapshot({ planner: { model: "demo-model", thinking: "xhigh" }, coder: { thinking: "persistent" },
    reviewer: { model: "outside-model" } }, true);
  const view = await panel([read(first), read(next), mutation("ok", saved)]);
  await view.fallback();
  const { id } = view;
  const options = (key) => Array.from(id(key).children, (option) => option.value);
  assert.equal(id("subagent-models").open, false);
  assert.equal(id("role-count").textContent, "Profile default");
  assert.equal(id("reset").disabled, true);
  assert.deepEqual(options("planner-thinking"), ["", "high", "medium", "xhigh", ":custom"]);
  id("subagent-models").open = true;
  chooseRole(view, "planner-model", "demo-model");
  assert.deepEqual(options("planner-thinking"), ["", "high", "medium", ":custom"]);
  chooseRole(view, "planner-model", ":custom");
  type(view, "planner-model", "bad id");
  assert.equal(id("invalid-planner-model").hidden, false);
  assert.equal(id("save").disabled, true);
  type(view, "planner-model", "demo-model");
  assert.ok(options("planner-thinking").includes("xhigh"));
  chooseRole(view, "coder-thinking", ":custom");
  type(view, "coder-thinking", "x".repeat(65));
  assert.equal(id("invalid-coder-thinking").hidden, false);
  type(view, "coder-thinking", "persistent");
  assert.equal(id("persistent-notice").hidden, false);
  assert.equal(id("role-count").textContent, "2 overridden");
  assert.equal(id("save").disabled, false);
  assert.equal(id("sync").disabled, true);
  assert.deepEqual(first.bridge_defaults, verified(null).bridge_defaults);
  id("hidden-models").checked = true;
  await id("hidden-models").listeners.change();
  assert.equal(id("subagent-models").open, true);
  assert.equal(id("role-count").textContent, "3 overridden");
  assert.equal(id("custom-planner-model").value, "demo-model");
  assert.equal(id("planner-thinking").value, "xhigh");
  assert.equal(id("custom-coder-thinking").value, "persistent");
  assert.equal(id("reviewer-model").value, "outside-model");
  for (const role of ["planner", "coder", "reviewer"]) assert.ok(options(role + "-model").includes("hidden-model"));
  assert.ok(options("reviewer-thinking").includes("low"));
  await view.save(false);
  assert.deepEqual(view.sent.at(-1), { role_models: { planner: { model: "demo-model" }, coder: { thinking: "persistent" } },
    include_hidden: true, sync_codex_config: false });
  assert.equal(id("save").disabled, true);
  assert.equal(id("planner-thinking").value, "xhigh");
  assert.ok(options("planner-thinking").includes("xhigh"));
});

test("effective persistent notice follows main, role and locale without blocking Save", async () => {
  const data = roleSnapshot();
  data.codex_defaults.thinking = data.effective_defaults.thinking = "persistent";
  data.sources.thinking = "codex_config";
  const view = await panel([read(data), localeReceipt("zh-CN")]);
  await view.fallback();
  const notice = view.id("persistent-notice");
  assert.match(notice.textContent, /watch_timeout_sec/);
  chooseRole(view, "thinking", "high");
  assert.equal(notice.hidden, true);
  chooseRole(view, "thinking", ":custom");
  type(view, "thinking", "persistent");
  assert.equal(notice.hidden, false);
  assert.equal(view.id("save").disabled, false);
  type(view, "thinking", "high");
  assert.equal(notice.hidden, true);
  chooseRole(view, "reviewer-thinking", ":custom");
  type(view, "reviewer-thinking", "persistent");
  view.id("lang-zh").listeners.click();
  await settle();
  assert.match(notice.textContent, /休眠/);
  assert.equal(view.id("role-count").textContent, "已覆盖 1 项");
  assert.equal(view.id("save").disabled, false);
  chooseRole(view, "reviewer-thinking", "");
  assert.equal(notice.hidden, true);
  chooseRole(view, "thinking", "");
  assert.equal(notice.hidden, false);
});

test("role-only overrides auto-open once, share saved values, reset and preserve manual disclosure", async () => {
  const active = roleSnapshot({ planner: { model: "demo-model", thinking: "high" }, reviewer: { thinking: "persistent" } });
  const view = await panel([read(active), read(active), mutation("ok", roleSnapshot(), { exists: false })],
    {}, { updateModelContext: {} });
  await view.fallback();
  const { id } = view;
  assert.equal(id("subagent-models").open, true);
  assert.equal(id("role-count").textContent, "2 overridden");
  assert.equal(id("reset").disabled, false);
  id("subagent-models").open = false;
  await id("refresh").listeners.click();
  assert.equal(id("subagent-models").open, false);
  chooseRole(view, "planner-model", "other-model");
  await id("share").listeners.click();
  const [item] = view.shared[0].content;
  assert.match(item.text, /Planner · demo-model \(high\) · Bridge override/);
  assert.match(item.text, /Reviewer · Follow profile \(persistent\) · Bridge override/);
  assert.ok(item._meta["com.google.antigravity/ui"].label);
  await view.reset();
  assert.equal(id("role-count").textContent, "Profile default");
  assert.equal(id("reset").disabled, true);
  assert.equal(id("persistent-notice").hidden, true);
  assert.deepEqual(view.sent.at(-1), { reset_all: true, include_hidden: false });
});

test("role snapshots and receipts reject bad shapes, conflicting provenance, stale clears and false existence", async () => {
  for (const damage of [
    (data) => { delete data.bridge_defaults.role_models.coder; },
    (data) => { data.bridge_defaults.role_models.planner.model = "bad id"; },
    (data) => { data.effective_defaults.role_models.reviewer.extra = "bad"; },
    (data) => { data.effective_defaults.role_models.reviewer.thinking = "high"; },
    (data) => { data.sources.role_models = "bridge_config"; },
  ]) {
    const data = roleSnapshot();
    damage(data);
    const view = await panel([read(data)]);
    await view.fallback();
    assert.equal(view.id("fields").disabled, true);
  }
  const base = roleSnapshot({ coder: { thinking: "high", model: "demo-model" } });
  for (const flags of [{}, { exists: false }, { bridge_defaults: { ...base.bridge_defaults, role_models: {} } }]) {
    const view = await panel([read(base), mutation("ok", base, flags), read(base)]);
    await view.fallback();
    chooseRole(view, "coder-thinking", "");
    await view.save(false);
    assert.deepEqual(view.sent[1].role_models, { coder: { thinking: null } });
    assert.match(view.id("error").textContent, /Could not confirm/);
  }
});
