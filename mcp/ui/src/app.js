import {
  App, applyDocumentTheme, applyHostStyleVariables, applyHostFonts,
} from "@modelcontextprotocol/ext-apps/app-with-deps";

const app = new App({ name: "Codex Bridge Defaults", version: "2.4.0" });
const byId = (id) => document.getElementById(id);
const fieldNames = ["model", "thinking", "default_profile"];
const sources = {
  bridge_config: "Bridge Override",
  codex_config: "Codex Default",
  default: "Built-in",
  unset: "Unset",
};
const custom = { model: false, thinking: false };
const labels = { model: "model ID", thinking: "effort" };
const encoded = (value) => value === null ? "" : "value:" + value;
const hiddenModels = byId("hidden-models");
const sync = byId("sync");
const dialog = byId("reset-dialog");

let snapshot;
let defaultsAvailable = false;
const pendingRetries = {};
let draft = {};
let busy = true;
let connected = false;
let revision = 0;
let hostInputRevision;
let initialHidden = false;

function option(value, label, disabled = false) {
  const node = new Option(label, value);
  node.disabled = disabled;
  return node;
}

function appendUnique(options, value, label) {
  if (!options.some((item) => item.value === encoded(value))) {
    options.push(option(encoded(value), label));
  }
}

function renderChoice(field, inherit, options) {
  const choices = [option("", inherit)];
  for (const [value, label] of options) appendUnique(choices, value, label);
  if (draft[field] !== null && !custom[field]) {
    appendUnique(choices, draft[field], draft[field] + " (outside catalog)");
  }
  choices.push(option("custom", "Custom " + labels[field] + "…"));
  const select = byId(field);
  select.replaceChildren(...choices);
  select.value = custom[field] ? "custom" : encoded(draft[field]);
  const input = byId("custom-" + field);
  input.disabled = !custom[field];
  input.required = custom[field];
  input.value = custom[field] ? draft[field] : "";
  byId("custom-" + field + "-field").hidden = !custom[field];
}

function renderEfforts(current = snapshot) {
  const model = draft.model ?? current.codex_defaults.model;
  const selected = model === null
    ? current.models.find((entry) => entry.is_default)
    : current.models.find((entry) => entry.id === model);
  const efforts = (selected?.supported_reasoning_efforts ?? []).map(({ value, description }) => [
    value, description ? value + " · " + description : value,
  ]);
  renderChoice("thinking", "Inherit Codex default", efforts);
}

function renderDirective(current = snapshot) {
  const entry = current.profiles.find((row) => row.valid && row.name === (draft.default_profile ?? "default"));
  byId("directive").textContent = entry?.inline_directive ?? "No inline directive.";
}

function patch() {
  return Object.fromEntries(fieldNames.filter((field) => draft[field] !== snapshot.bridge_defaults[field])
    .map((field) => [field, draft[field]]));
}

const isRecord = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const isText = (value) => typeof value === "string";
const nullableText = (value) => value === null || isText(value);
const matchesKeys = (value, fields) => isRecord(value) && Object.keys(value).length === fields.length
  && fields.every((field) => Object.hasOwn(value, field));
const hasDefaults = (value, fields) => matchesKeys(value, fields)
  && fields.every((field) => nullableText(value[field]) && value[field] !== "");
const toolSucceeded = (result) => isRecord(result) && (result.isError === undefined || result.isError === false);

function matchingDefaults(data) {
  const { bridge_defaults: bridge, codex_defaults: codex, effective_defaults: effective, sources } = data;
  return hasDefaults(bridge, fieldNames) && hasDefaults(codex, ["model", "thinking"])
    && hasDefaults(effective, fieldNames) && matchesKeys(sources, fieldNames)
    && fieldNames.every((field) => {
      const fallback = field === "default_profile" ? "default" : codex[field];
      const source = field === "default_profile" ? "default" : fallback === null ? "unset" : "codex_config";
      return effective[field] === (bridge[field] ?? fallback)
        && sources[field] === (bridge[field] === null ? source : "bridge_config");
    });
}

function isVerifiedSnapshot(data) {
  return data?.defaults_status === "verified"
    && matchingDefaults(data)
    && isRecord(data.catalog) && ["ok", "unavailable"].includes(data.catalog.status)
    && [data.catalog.reason, data.catalog.detail, data.catalog.cli_version].every((value) =>
      value === undefined || nullableText(value))
    && typeof data.include_hidden === "boolean"
    && Array.isArray(data.warnings) && data.warnings.every(isText)
    && Array.isArray(data.models) && data.models.every((model) => isRecord(model)
      && isText(model.id) && isText(model.display_name)
      && typeof model.is_default === "boolean" && typeof model.hidden === "boolean"
      && Array.isArray(model.supported_reasoning_efforts)
      && model.supported_reasoning_efforts.every((effort) =>
        isRecord(effort) && isText(effort.value) && nullableText(effort.description)))
    && Array.isArray(data.profiles) && data.profiles.every((profile) => isRecord(profile)
      && isText(profile.name) && ["builtin", "custom"].includes(profile.source)
      && typeof profile.valid === "boolean" && nullableText(profile.inline_directive) && nullableText(profile.error));
}

function renderControls() {
  byId("panel").setAttribute("aria-busy", String(busy));
  byId("progress").hidden = !busy;
  const locked = busy || !connected || !defaultsAvailable;
  byId("fields").disabled = locked;
  byId("refresh").disabled = busy || !connected;
  byId("reset").disabled = locked || !Object.values(snapshot.bridge_defaults).some(Boolean);
  byId("share").disabled = locked;
  sync.disabled = !defaultsAvailable || (!draft.model && !draft.thinking);
  if (sync.disabled) sync.checked = false;
  byId("save").disabled = locked || (!sync.checked && Object.keys(patch()).length === 0);
}

function renderSnapshot(next, preserveDraft = false) {
  const edits = preserveDraft && snapshot ? patch() : {};
  draft = { ...next.bridge_defaults, ...edits };
  if (!preserveDraft) {
    custom.model = custom.thinking = sync.checked = false;
  }
  hiddenModels.checked = next.include_hidden;
  const catalog = byId("catalog");
  const live = next.catalog.status === "ok";
  catalog.dataset.live = String(live);
  catalog.textContent = live ? "Live Catalog" + (next.catalog.cli_version ? " · " + next.catalog.cli_version : "")
    : "Offline · Bridge Config Only";
  catalog.hidden = false;

  for (const field of fieldNames) {
    const value = document.createElement("span");
    value.className = "value";
    value.textContent = next.effective_defaults[field] ?? "—";
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = sources[next.sources[field]];
    byId("effective-" + field).replaceChildren(value, badge);
  }
  const warnings = [...next.warnings];
  if (!live && next.catalog.reason !== "cli_unavailable" && next.catalog.detail) {
    warnings.unshift(next.catalog.detail);
  }
  const warningList = byId("warnings");
  warningList.replaceChildren(...warnings.map((message) => {
    const item = document.createElement("li");
    item.textContent = message;
    return item;
  }));
  warningList.hidden = warnings.length === 0;

  renderChoice("model", "Inherit Codex default", next.models.map((entry) => [
    entry.id,
    entry.display_name + (entry.display_name === entry.id ? "" : " · " + entry.id)
      + (entry.is_default ? " (Codex default)" : "") + (entry.hidden ? " (hidden)" : ""),
  ]));
  renderEfforts(next);
  const options = [option("", "Inherit built-in default")];
  for (const [index, row] of next.profiles.entries()) {
    const label = row.name + (row.source === "builtin" ? " (built-in)" : "");
    options.push(row.valid ? option(encoded(row.name), label)
      : option("invalid:" + index, label + " · " + row.error, true));
  }
  if (draft.default_profile !== null && !options.some((item) => item.value === encoded(draft.default_profile))) {
    options.push(option(encoded(draft.default_profile), draft.default_profile + " (unavailable)", true));
  }
  const profile = byId("default_profile");
  profile.replaceChildren(...options);
  profile.value = encoded(draft.default_profile);
  renderDirective(next);
  snapshot = next;
  defaultsAvailable = true;
  renderRecovery();
  renderControls();
}

function changeChoice(field) {
  revision++;
  const value = byId(field).value;
  custom[field] = value === "custom";
  draft[field] = custom[field] ? draft[field] ?? "" : value ? value.slice(6) : null;
  const input = byId("custom-" + field);
  input.disabled = !custom[field];
  input.required = custom[field];
  input.value = custom[field] ? draft[field] : "";
  byId("custom-" + field + "-field").hidden = !custom[field];
  if (custom[field]) input.focus();
  if (field === "model") renderEfforts();
  renderControls();
}

for (const field of ["model", "thinking"]) {
  byId(field).addEventListener("change", () => changeChoice(field));
  byId("custom-" + field).addEventListener("input", (event) => {
    revision++;
    draft[field] = event.target.value;
    if (field === "model") renderEfforts();
    renderControls();
  });
}
byId("default_profile").addEventListener("change", (event) => {
  revision++;
  draft.default_profile = event.target.value ? event.target.value.slice(6) : null;
  renderDirective();
  renderControls();
});
sync.addEventListener("change", () => {
  revision++;
  renderControls();
});

function showStatus(text) { byId("status").textContent = text; }
function showError(text) { byId("error").textContent = text; }

async function withWork(action) {
  revision++;
  busy = true;
  showStatus("");
  showError("");
  renderControls();
  try {
    await action();
  } finally {
    busy = false;
    renderControls();
  }
}

async function readDefaults(includeHidden) {
  const result = await app.callServerTool({ name: "app_get_defaults", arguments: { include_hidden: includeHidden } });
  if (!toolSucceeded(result) || !isVerifiedSnapshot(result.structuredContent)) throw new Error();
  return result.structuredContent;
}

function renderRecovery() {
  const entries = Object.entries(pendingRetries);
  const recovery = byId("recovery");
  recovery.hidden = entries.length === 0;
  if (!entries.length) {
    recovery.textContent = "";
  } else if (!defaultsAvailable) {
    recovery.textContent = "Refresh to verify the visible defaults before using the durability retry commands.";
  } else {
    const labels = {
      bridge: "Bridge override retry. Use it only if the original change is still intended.",
      codex: "Codex sync retry. Verify the current Bridge model and effort before syncing them.",
    };
    recovery.textContent = ["A refresh confirms visibility. A retry checks durability.",
      ...entries.map(([scope, entry]) => labels[scope] + "\n" + entry.command)].join("\n\n");
  }
}

function rememberRecovery(data) {
  if (!data.receipt_verified) return;
  const { receipt, retry_commands: retries } = data;
  const paths = { bridge: receipt.config_path, codex: receipt.codex_config_path };
  for (const scope of ["bridge", "codex"]) {
    if (retries[scope]) {
      pendingRetries[scope] = { path: paths[scope], command: retries[scope] };
    } else if (data.status === "ok" && pendingRetries[scope]?.path === paths[scope]
        && (scope === "bridge" || receipt.codex_config_synced === true)) {
      delete pendingRetries[scope];
    }
  }
  renderRecovery();
}

function showUnavailable(message) {
  defaultsAvailable = false;
  renderRecovery();
  hiddenModels.checked = snapshot?.include_hidden ?? false;
  showError(message + (snapshot ? " Showing the last verified values." : ""));
}

async function refresh(preserveDraft) {
  await withWork(async () => {
    try {
      renderSnapshot(await readDefaults(hiddenModels.checked), preserveDraft);
      showStatus("Defaults refreshed.");
    } catch {
      showUnavailable("Could not refresh defaults. Use Refresh to retry.");
    }
  });
}

function configPath(value, filename) {
  return isText(value) && value.startsWith("/") && value.endsWith("/" + filename) && !value.includes("\0");
}

function matchesMutation(data, args) {
  const { status, receipt, receipt_verified: verified, retry_commands: retries } = data;
  if (!verified) {
    return status === "error" && matchesKeys(receipt, ["status", "detail"]) && isText(receipt.detail)
      && matchesKeys(retries, []);
  }

  const syncRequested = args.sync_codex_config === true;
  const bridgePublished = receipt.bridge_config_published === true;
  const codexPublished = receipt.codex_config_published === true;
  const synced = receipt.codex_config_synced === true;
  const bridge = receipt.bridge_defaults;
  const codexPath = receipt.codex_config_path ?? null;
  if (!hasDefaults(bridge, fieldNames) || typeof receipt.exists !== "boolean"
      || !configPath(receipt.config_path, "config.json")
      || (!receipt.exists && (bridgePublished || Object.values(bridge).some(Boolean)))
      || bridgePublished !== (status === "partial")
      || (bridgePublished && !args.reset_all && !fieldNames.some((field) => Object.hasOwn(args, field)))
      || synced !== (syncRequested && status === "ok")
      || (codexPublished && (!syncRequested || status === "ok"))
      || (codexPath !== null && (!syncRequested || !configPath(codexPath, "config.toml")))
      || ((synced || codexPublished || (syncRequested && bridgePublished))
        && (codexPath === null || !(bridge.model || bridge.thinking)))
      || (status !== "ok" && !isText(receipt.detail))) {
    return false;
  }
  if ((status !== "error" || codexPublished) && !fieldNames.every((field) =>
    (!args.reset_all && !Object.hasOwn(args, field)) || bridge[field] === (args[field] || null))) {
    return false;
  }
  const scopes = [];
  if (bridgePublished && !codexPublished) scopes.push("bridge");
  if (syncRequested && (bridgePublished || codexPublished)) scopes.push("codex");
  return matchesKeys(retries, scopes) && scopes.every((scope) => isText(retries[scope]) && retries[scope]);
}

function isUnavailableSnapshot(snapshot) {
  return snapshot?.defaults_status === "unavailable" && snapshot.bridge_defaults === null
    && snapshot.codex_defaults === null && snapshot.effective_defaults === null && snapshot.sources === null;
}

function updateReceipt(result, args) {
  const data = result?.structuredContent;
  if (!isRecord(data) || !["ok", "partial", "error"].includes(data.status) || !isRecord(data.receipt)
      || data.receipt.status !== data.status || !nullableText(data.recovery)
      || (data.status === "ok" ? !toolSucceeded(result) : result.isError !== true)
      || (data.receipt.detail !== undefined && !nullableText(data.receipt.detail))
      || ["bridge_config_published", "codex_config_synced", "codex_config_published"].some((key) =>
        data.receipt[key] !== undefined && typeof data.receipt[key] !== "boolean")
      || typeof data.receipt_verified !== "boolean" || !matchesMutation(data, args)) {
    throw new Error();
  }
  return data;
}

async function update(args) {
  if (busy || !connected || !defaultsAvailable) return;
  await withWork(async () => {
    sync.checked = false;
    try {
      const result = await app.callServerTool({
        name: "app_update_defaults",
        arguments: { ...args, include_hidden: hiddenModels.checked },
      });
      const data = updateReceipt(result, args);
      let next = data.snapshot;
      if (!isVerifiedSnapshot(next) && !isUnavailableSnapshot(next)) {
        next = await readDefaults(hiddenModels.checked).catch(() => null);
      }
      const refreshed = isVerifiedSnapshot(next);
      if (refreshed) renderSnapshot(next);
      else defaultsAvailable = false;
      rememberRecovery(data);

      let heading;
      if (data.status === "ok") {
        showStatus(args.reset_all ? "Bridge overrides reset."
          : data.receipt.codex_config_synced === true ? "Saved and synced to Codex." : "Bridge defaults saved.");
      } else if (data.receipt.codex_config_published === true) {
        heading = "Codex TOML may already reflect the update. Its durability is unconfirmed.";
      } else {
        heading = data.status === "partial" ? "Bridge overrides published with an incomplete update."
          : "Could not confirm the Bridge update.";
      }
      const detail = [heading, data.receipt.detail, data.recovery].filter(Boolean).join("\n");
      if (refreshed) {
        showError(detail);
      } else {
        showUnavailable(["Could not refresh defaults. Use Refresh to retry.", detail].filter(Boolean).join("\n"));
      }
    } catch {
      // The mutation may have persisted even when the host returned a contradictory or missing receipt.
      try {
        renderSnapshot(await readDefaults(hiddenModels.checked));
        showError("Could not confirm the update response. Review the refreshed settings before trying again.");
      } catch {
        showUnavailable("Could not confirm the update or refresh defaults. Use Refresh to retry.");
      }
    }
  });
}

hiddenModels.addEventListener("change", () => refresh(true));
byId("refresh").addEventListener("click", () => refresh(false));
byId("defaults").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!byId("save").disabled) update({ ...patch(), sync_codex_config: sync.checked });
});
byId("reset").addEventListener("click", () => {
  dialog.returnValue = "";
  dialog.showModal();
});
dialog.addEventListener("close", () => {
  if (dialog.returnValue === "reset") update({ reset_all: true });
});
byId("share").addEventListener("click", async () => {
  if (!defaultsAvailable || !app.getHostCapabilities()?.updateModelContext) return;
  await withWork(async () => {
    const [model, effort, profile] = fieldNames.map((field) => sources[snapshot.sources[field]]);
    try {
      await app.updateModelContext({
        content: [{ type: "text", text: "Codex Bridge effective defaults. Model " + model
          + ", effort " + effort + ", workflow profile " + profile + "." }],
      });
      showStatus("Summary shared with chat.");
    } catch {
      showError("Could not share the summary with chat.");
    }
  });
});

function applyContext(context) {
  if (context?.theme) applyDocumentTheme(context.theme);
  if (context?.styles?.variables) applyHostStyleVariables(context.styles.variables);
  const fonts = context?.styles?.css?.fonts;
  if (fonts) applyHostFonts(fonts);
}

app.addEventListener("hostcontextchanged", applyContext);
app.addEventListener("toolinput", ({ arguments: args }) => {
  hostInputRevision = revision;
  initialHidden = args?.include_hidden === true;
});
app.addEventListener("toolresult", (result) => {
  const expectedRevision = hostInputRevision ?? 0;
  hostInputRevision = undefined;
  const data = result?.structuredContent;
  if (toolSucceeded(result) && isVerifiedSnapshot(data) && revision === expectedRevision && (!busy || revision === 0)
      && (!snapshot || (!sync.checked && Object.keys(patch()).length === 0))) {
    renderSnapshot(data);
    showError("");
  }
});

async function connect() {
  try {
    await app.connect();
    connected = true;
    applyContext(app.getHostContext());
    byId("share").hidden = !Boolean(app.getHostCapabilities()?.updateModelContext);
    if (!snapshot) {
      await new Promise((resolve) => setTimeout(resolve, 100));
      if (!snapshot) {
        const next = await readDefaults(initialHidden);
        if (!snapshot) renderSnapshot(next);
      }
    }
  } catch {
    if (!snapshot) showError(connected ? "Could not load defaults. Use Refresh to retry."
      : "Could not connect to the Antigravity host.");
  } finally {
    busy = false;
    renderControls();
  }
}

connect();
