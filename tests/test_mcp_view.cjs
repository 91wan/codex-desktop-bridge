// Contributor-only panel regressions. Run with node --experimental-vm-modules --test.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../mcp/ui/src/app.js"), "utf8");
const settle = () => new Promise(setImmediate);

class Element {
  constructor() {
    this.dataset = {};
    this.listeners = {};
    this.textContent = "";
  }
  addEventListener(event, listener) { this.listeners[event] = listener; }
  replaceChildren(...children) { this.children = children; }
  setAttribute() {}
}

function verified(model = "demo-model") {
  const bridge = { model, thinking: null, default_profile: null };
  return {
    defaults_status: "verified",
    bridge_defaults: bridge,
    codex_defaults: { model: null, thinking: null },
    effective_defaults: { ...bridge, default_profile: "default" },
    sources: { model: "bridge_config", thinking: "unset", default_profile: "default" },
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
    receipt: { status, exists: true, bridge_defaults: snapshot.bridge_defaults ?? verified().bridge_defaults,
      config_path: bridgePath, ...receipt },
  },
});

async function panel(replies) {
  const callbacks = {};
  const nodes = new Map();
  const calls = [];
  const sent = [];
  const timers = [];
  function id(key) {
    if (!nodes.has(key)) nodes.set(key, new Element());
    return nodes.get(key);
  }
  class App {
    addEventListener(event, listener) { callbacks[event] = listener; }
    async connect() {}
    getHostContext() { return {}; }
    getHostCapabilities() { return {}; }
    async callServerTool({ name, arguments: args }) {
      calls.push(name);
      sent.push(JSON.parse(JSON.stringify(args)));
      assert.ok(replies.length, "unexpected call " + name);
      return replies.shift();
    }
  }

  const context = vm.createContext({
    document: { getElementById: id, createElement: () => new Element() },
    Option: class { constructor(label, value) { this.value = value; } },
    setTimeout: (callback) => timers.push(callback),
  });
  const names = ["App", "applyDocumentTheme", "applyHostStyleVariables", "applyHostFonts"];
  const sdk = new vm.SyntheticModule(names, function () {
    for (const name of names) this.setExport(name, name === "App" ? App : () => {});
  }, { context });
  const module = new vm.SourceTextModule(source, { context });
  await module.link(() => sdk);
  await module.evaluate();
  await settle();
  return {
    calls, id, sent,
    receive: callbacks.toolresult,
    async fallback() {
      for (const callback of timers.splice(0)) callback();
      await settle();
    },
    async save(sync = true, model) {
      if (model) {
        id("model").value = "value:" + model;
        id("model").listeners.change();
      }
      id("sync").checked = sync;
      id("sync").listeners.change();
      id("defaults").listeners.submit({ preventDefault() {} });
      await settle();
    },
    async reset() {
      id("reset-dialog").returnValue = "reset";
      id("reset-dialog").listeners.close();
      await settle();
    },
    model: () => id("effective-model").children?.[0].textContent,
  };
}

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
