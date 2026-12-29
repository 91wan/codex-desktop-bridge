import {
  App, applyDocumentTheme, applyHostStyleVariables, applyHostFonts,
} from "@modelcontextprotocol/ext-apps/app-with-deps";
import { z } from "zod";

import { formatDuration, resolveLocale, translate } from "./i18n.js";

const appVersion = "2.8.4";
const app = new App({ name: "Codex Bridge Defaults", version: appVersion });
const toggleAuxPaneSchema = z.object({ isError: z.boolean().optional() }).passthrough();
const byId = (id) => document.getElementById(id);
const codexFields = ["model", "thinking"];
const launchIds = {
  model: /^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$/,
  thinking: /^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$/,
};
const builtinProfiles = ["default", "pr-review-loop"];
const reviewerField = "max_reviewers_per_round";
const presetFields = {
  watch_timeout_sec: { bounds: [60, 86400], presets: [3600, 7200, null, 28800], fallback: 14400, label: "defaultWatch" },
  notify_interval_sec: { bounds: [60, 14400], presets: [null, 1200, 1800, 3600], fallback: null, label: "auto" },
  [reviewerField]: { bounds: [1, 20], presets: [null, 2, 3, 5], fallback: null, label: "off" },
};
const coreFields = [...codexFields, "default_profile", "watch_timeout_sec"];
const summaryFields = [...coreFields, reviewerField];
const overrideFields = [...coreFields, "notify_interval_sec", reviewerField];
const roles = ["planner", "coder", "reviewer"];
const roleFields = roles.flatMap((role) => codexFields.map((key) => role + "-" + key));
const scalarFields = [...overrideFields, "ui_locale"];
const allFields = [...scalarFields, "role_models"];
const roleCount = (values) => roles.filter((role) => codexFields.some((key) => values[role][key])).length;
const fieldValue = (field) => {
  const [role, key] = field.split("-");
  return key ? draft.role_models?.[role][key] : draft[field];
};
const bridgeOnlyDefaults = { default_profile: "default", watch_timeout_sec: 14400,
  notify_interval_sec: null, [reviewerField]: null, ui_locale: "auto" };
const customValue = ":custom";
const custom = {};
let reviewerInputState = "pristine";
const inputFor = (field) => byId("custom-" + field);
const hiddenModels = byId("hidden-models");
const sync = byId("sync");
const dialog = byId("reset-dialog");

let snapshot;
let defaultsAvailable = false;
let restartRequired;
const pendingRetries = {};
let draft = {};
let busy = true;
let connected = false;
let auxPaneSupported = true;
let revision = 0;
let hostInput;
let initialHidden = false;
let hostLocale;
let localePreference;
let locale = "en";
let localeSequence = 0;
let localeWriting = false;
let pendingLocale;
let localeFailed = false;
let localeRetry;
let statusKey;
let errorKeys = [];
let errorDetail;
const t = (key, args) => translate(locale, key, args);

function option(value, label, disabled = false) {
  const node = new Option(label, value);
  node.disabled = disabled;
  return node;
}

function renderChoice(field, options, customLabel, inherit = "inherit") {
  const current = fieldValue(field);
  const choices = [option("", t(inherit))];
  const ids = new Set();
  for (const [value, label] of options) {
    if (ids.has(value)) continue;
    choices.push(option(value, label));
    ids.add(value);
  }
  if (!custom[field] && current !== null && !ids.has(current)) {
    choices.push(option(current, current));
  }
  choices.push(option(customValue, t(customLabel) + "…"));
  const select = byId(field);
  select.replaceChildren(...choices);
  select.value = custom[field] ? customValue : current ?? "";
}

function renderEfforts(role) {
  if (role) {
    const id = draft.role_models[role].model;
    const selected = !custom[role + "-model"] && snapshot.models.find((entry) => entry.id === id);
    const efforts = (selected ? [selected] : snapshot.models).flatMap((entry) =>
      entry.supported_reasoning_efforts.map(({ value }) => [value, value]));
    renderChoice(role + "-thinking", efforts, "customThinking", "followDefault");
    return;
  }
  const model = draft.model ?? snapshot.codex_defaults.model;
  const selected = snapshot.models.find((entry) => model === null ? entry.is_default : entry.id === model);
  const efforts = (selected?.supported_reasoning_efforts ?? []).map(({ value }) => [value, value]);
  renderChoice("thinking", efforts, "customThinking");
}

function selectedProfile() {
  return snapshot?.profiles.find((row) => row.valid && row.name === (draft.default_profile ?? "default"));
}

function selectedProfileFile() {
  if (!defaultsAvailable || !auxPaneSupported || !app.getHostCapabilities()?.updateModelContext) return;
  const entry = selectedProfile();
  if (entry?.source !== "custom" || typeof entry.file_uri !== "string" || !entry.file_uri.startsWith("file:///")) return;
  try {
    const url = new URL(entry.file_uri);
    const path = decodeURIComponent(url.pathname);
    if (url.protocol === "file:" && !url.host && !url.search && !url.hash
        && url.href === entry.file_uri && path.endsWith(".md") && !path.includes("\0")) return entry.file_uri;
  } catch {
    return;
  }
}

function renderDirective() {
  byId("directive").textContent = selectedProfile()?.inline_directive ?? t("noDirective");
}

function patch() {
  const stored = snapshot.bridge_defaults;
  const edits = Object.fromEntries(overrideFields.filter((field) => draft[field] !== stored[field])
    .map((field) => [field, draft[field]]));
  for (const role of roles) {
    for (const key of codexFields) {
      const value = draft.role_models[role][key];
      if (value === stored.role_models[role][key]) continue;
      edits.role_models ??= {};
      edits.role_models[role] ??= {};
      edits.role_models[role][key] = value;
    }
  }
  return edits;
}

const isRecord = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const isText = (value) => typeof value === "string";
const nullableText = (value) => value === null || isText(value);
const matchesKeys = (value, fields) => isRecord(value) && Object.keys(value).length === fields.length
  && fields.every((field) => Object.hasOwn(value, field));
function validField(field, value, stored = false) {
  if (field === "role_models") {
    return matchesKeys(value, roles) && roles.every((role) => hasDefaults(value[role], codexFields, true));
  }
  if (value === null) return true;
  if (Object.hasOwn(presetFields, field)) {
    const [min, max] = presetFields[field].bounds;
    return Number.isInteger(value) && min <= value && value <= max;
  }
  if (field === "ui_locale") return ["auto", "zh-CN", "en"].includes(value);
  if (!isText(value) || !value) return false;
  if (field === "default_profile") {
    const normalized = value.normalize("NFC").toLowerCase();
    return value === value.trim() && !value.startsWith(".") && !value.endsWith(".")
      && !value.includes("/") && !value.includes("\\") && !/[\p{Cc}\p{Cf}\p{Cs}]/u.test(value)
      && (!builtinProfiles.includes(normalized) || builtinProfiles.includes(value));
  }
  return !stored || launchIds[field].test(value);
}

const hasDefaults = (value, fields, stored = false) => matchesKeys(value, fields)
  && fields.every((field) => validField(field, value[field], stored));
const toolSucceeded = (result) => isRecord(result) && (result.isError === undefined || result.isError === false);

function matchingDefaults(data) {
  const { bridge_defaults: bridge, codex_defaults: codex, effective_defaults: effective, sources } = data;
  return hasDefaults(bridge, allFields, true) && hasDefaults(codex, codexFields)
    && hasDefaults(effective, allFields) && matchesKeys(sources, allFields)
    && roles.every((role) => codexFields.every((key) =>
      bridge.role_models[role][key] === effective.role_models[role][key]))
    && sources.role_models === (roleCount(bridge.role_models) ? "bridge_config" : "default")
    && scalarFields.every((field) => {
      const bridgeOnly = Object.hasOwn(bridgeOnlyDefaults, field);
      const fallback = bridgeOnly ? bridgeOnlyDefaults[field] : codex[field];
      const source = bridgeOnly ? "default" : fallback === null ? "unset" : "codex_config";
      return effective[field] === (bridge[field] ?? fallback)
        && sources[field] === (bridge[field] === null ? source : "bridge_config");
    });
}

function isVerifiedSnapshot(data) {
  return data?.defaults_status === "verified"
    && (data.server_version === undefined || data.server_version === appVersion)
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
      && typeof profile.valid === "boolean" && nullableText(profile.inline_directive) && nullableText(profile.error)
      && (profile.file_uri === undefined || nullableText(profile.file_uri)));
}

function presetValueLabel(field, value) {
  if (value === null && field === reviewerField) return t("off");
  return field === reviewerField ? String(value) : formatDuration(locale, value);
}

function checkCustomFields() {
  let valid = true;
  for (const field of [...codexFields, ...roleFields, ...Object.keys(presetFields)]) {
    const invalid = custom[field] && !validField(field.split("-").at(-1), fieldValue(field), true);
    const showError = Boolean(invalid) && (field !== reviewerField || reviewerInputState === "committed");
    const input = inputFor(field);
    const errorId = "invalid-" + field;
    input.setAttribute("aria-invalid", String(showError));
    byId(errorId).hidden = !showError;
    if (field === reviewerField) {
      input.setAttribute("aria-describedby", "reviewer-limit-help" + (showError ? " " + errorId : ""));
      const announcement = byId("reviewer-validation-status");
      const message = showError ? t("invalidReviewer") : "";
      if (announcement.textContent !== message) announcement.textContent = message;
    }
    valid &&= !invalid;
  }
  return valid;
}

function renderRoleStatus() {
  if (!snapshot) return;
  const count = roleCount(draft.role_models);
  byId("role-count").textContent = count ? t("roleCount", { count }) : t("profileDefault");
  const notice = byId("persistent-notice");
  const main = draft.thinking ?? snapshot.codex_defaults.thinking;
  notice.hidden = main !== "persistent" && !roles.some((role) => draft.role_models[role].thinking === "persistent");
  const text = notice.hidden ? "" : t("persistent");
  if (notice.textContent !== text) notice.textContent = text;
}

function renderControls() {
  renderRoleStatus();
  byId("panel").setAttribute("aria-busy", String(busy));
  byId("progress").hidden = !busy;
  const locked = busy || !connected || !defaultsAvailable;
  byId("fields").disabled = locked;
  byId("refresh").disabled = busy || !connected;
  byId("reset").disabled = locked || !(overrideFields.some((field) => snapshot.bridge_defaults[field] !== null)
    || roleCount(snapshot.bridge_defaults.role_models));
  byId("share").disabled = locked;
  byId("open-profile").hidden = !selectedProfileFile();
  sync.disabled = !defaultsAvailable || (!draft.model && !draft.thinking);
  if (sync.disabled) sync.checked = false;
  const valid = checkCustomFields();
  byId("save").disabled = locked || !valid || (!sync.checked && Object.keys(patch()).length === 0);
}

function renderPresetLabels() {
  for (const [field, { buttons, label }] of Object.entries(presetFields)) {
    for (const [value, button] of buttons) {
      button.textContent = value === customValue ? t("custom") : value === null ? t(label) : presetValueLabel(field, value);
      if (field === reviewerField && value === customValue) {
        button.setAttribute("aria-expanded", String(Boolean(custom[field])));
      }
      button.setAttribute("aria-pressed", String(custom[field] ? value === customValue : value === draft[field]));
    }
  }
}

function renderEffective() {
  const catalog = byId("catalog");
  const live = !restartRequired && snapshot?.catalog.status === "ok";
  const status = t(!snapshot && busy ? "connecting" : live ? "live" : "offline");
  const cliVersion = live ? snapshot.catalog.cli_version : null;
  const version = /^v?\d+\.\d+/.exec(cliVersion ?? "")?.[0].replace(/^v/, "");
  const catalogLabel = version ? status + " " + cliVersion : status;
  catalog.title = catalogLabel;
  catalog.setAttribute("aria-label", catalogLabel);
  if (version) {
    const pillVersion = document.createElement("span");
    pillVersion.className = "pill-version";
    pillVersion.textContent = version;
    pillVersion.title = catalogLabel;
    pillVersion.setAttribute("aria-label", catalogLabel);
    catalog.replaceChildren(status + " ", pillVersion);
  } else {
    catalog.textContent = status;
  }
  catalog.dataset.live = String(live);
  if (!snapshot) return;
  for (const field of summaryFields) {
    const value = document.createElement("span");
    value.className = "value";
    const effective = snapshot.effective_defaults[field];
    value.textContent = Object.hasOwn(presetFields, field) ? presetValueLabel(field, effective) : effective ?? "—";
    const badge = document.createElement("span");
    const source = snapshot.sources[field];
    const fullSource = t(source);
    badge.className = "badge";
    badge.textContent = t("short_" + source);
    badge.title = fullSource;
    badge.setAttribute("role", "note");
    badge.setAttribute("aria-label", fullSource);
    const children = [value, badge];
    const reminder = snapshot.effective_defaults.notify_interval_sec;
    if (field === "watch_timeout_sec" && reminder !== null) {
      const cadence = document.createElement("span");
      cadence.className = "cadence";
      cadence.textContent = t("reminderCadence", { duration: formatDuration(locale, reminder) });
      children.push(cadence);
    }
    byId("effective-" + field).replaceChildren(...children);
  }
}

const profileValue = (name) => name === null ? "" : "profile:" + name;

function renderChoices() {
  const models = snapshot.models.map((entry) => [
    entry.id, entry.display_name + (entry.display_name.toLowerCase() === entry.id.toLowerCase() ? "" : " · " + entry.id)
      + (entry.is_default ? " · " + t("defaultTag") : "") + (entry.hidden ? " · " + t("hiddenTag") : ""),
  ]);
  renderChoice("model", models, "customModel");
  renderEfforts();
  for (const role of roles) {
    renderChoice(role + "-model", models, "customModel", "followProfile");
    renderEfforts(role);
  }
  renderRoleStatus();
  const options = [option("", t("inheritProfile"))];
  for (const [index, row] of snapshot.profiles.entries()) {
    const label = row.name + (row.source === "builtin" ? " · " + t("default") : "");
    options.push(row.valid ? option(profileValue(row.name), label)
      : option(":invalid:" + index, label + " · " + t("unavailable"), true));
  }
  if (draft.default_profile !== null && !options.some((item) => item.value === profileValue(draft.default_profile))) {
    options.push(option(profileValue(draft.default_profile), draft.default_profile + " · " + t("unavailable"), true));
  }
  const profile = byId("default_profile");
  profile.replaceChildren(...options);
  profile.value = profileValue(draft.default_profile);
  renderDirective();
}

function renderLanguage() {
  locale = resolveLocale(localePreference, hostLocale, globalThis.navigator?.language);
  document.documentElement.lang = locale;
  document.title = t("title");
  for (const node of document.querySelectorAll("[data-text]")) node.textContent = t(node.dataset.text);
  for (const node of document.querySelectorAll("[data-label]")) node.setAttribute("aria-label", t(node.dataset.label));
  for (const id of ["refresh", "share"]) byId(id).title = t(byId(id).dataset.label);
  byId("lang-zh").setAttribute("aria-pressed", String(locale === "zh-CN"));
  byId("lang-en").setAttribute("aria-pressed", String(locale === "en"));
  renderEffective();
  if (snapshot) renderChoices();
  renderPresetLabels();
  renderMessages();
  renderRecovery();
}

function renderSnapshot(next, preserveDraft, observedLocaleSequence) {
  const edits = preserveDraft && snapshot ? patch() : {};
  if (preserveDraft) {
    for (const field of overrideFields) {
      if (custom[field]) edits[field] = draft[field];
    }
  }
  const values = {};
  for (const role of roles) {
    values[role] = { ...next.bridge_defaults.role_models[role], ...edits.role_models?.[role] };
    for (const key of codexFields) {
      if (preserveDraft && custom[role + "-" + key]) values[role][key] = draft.role_models[role][key];
    }
  }
  if (!snapshot) byId("subagent-models").open = roleCount(values) !== 0;
  draft = { ...next.bridge_defaults, ...edits, role_models: values };
  for (const field of [...codexFields, ...roleFields, ...Object.keys(presetFields)]) {
    if (preserveDraft && custom[field]) continue;
    if (field === reviewerField) reviewerInputState = "pristine";
    custom[field] = Object.hasOwn(presetFields, field) && !presetFields[field].presets.includes(draft[field]);
    renderCustomInput(field, fieldValue(field));
  }
  if (!preserveDraft) sync.checked = false;
  hiddenModels.checked = next.include_hidden;
  const warnings = [...next.warnings];
  if (next.catalog.status !== "ok" && next.catalog.reason !== "cli_unavailable" && next.catalog.detail) {
    warnings.unshift(next.catalog.detail);
  }
  const warningList = byId("warnings");
  warningList.replaceChildren(...warnings.map((message) => {
    const item = document.createElement("li");
    item.textContent = message;
    return item;
  }));
  warningList.hidden = warnings.length === 0;

  // A confirmed write or a new selection clears an unconfirmed language intent.
  if (!localeWriting && !localeFailed && observedLocaleSequence === localeSequence) {
    localePreference = next.bridge_defaults.ui_locale;
  }
  snapshot = next;
  defaultsAvailable = true;
  renderLanguage();
  renderControls();
}

function renderCustomInput(field, value) {
  const input = inputFor(field);
  input.disabled = !custom[field];
  input.required = custom[field];
  input.value = custom[field] ? String(value ?? "") : "";
  byId("custom-" + field + "-field").hidden = !custom[field];
}

for (const field of [...codexFields, ...roleFields]) {
  const [name, leaf] = field.split("-");
  const key = leaf ?? name;
  function setValue(value) {
    revision++;
    const target = leaf ? draft.role_models[name] : draft;
    target[key] = value;
    if (key === "model") renderEfforts(leaf ? name : undefined);
    renderControls();
  }
  byId(field).addEventListener("change", () => {
    const value = byId(field).value;
    custom[field] = value === customValue;
    setValue(custom[field] ? fieldValue(field) ?? "" : value || null);
    renderCustomInput(field, fieldValue(field));
    if (custom[field]) inputFor(field).focus();
  });
  inputFor(field).addEventListener("input", (event) => setValue(event.target.value));
  inputFor(field).pattern = launchIds[key].source;
}

for (const [field, settings] of Object.entries(presetFields)) {
  settings.buttons = new Map();
  for (const value of [...settings.presets, customValue]) {
    const button = document.createElement("button");
    button.type = "button";
    if (field === reviewerField && value === customValue) {
      button.setAttribute("aria-controls", "custom-" + field + "-field");
    }
    button.addEventListener("click", () => {
      if (!defaultsAvailable || busy) return;
      revision++;
      custom[field] = value === customValue;
      if (custom[field] && !validField(field, draft[field])) {
        inputFor(field).focus();
        return;
      }
      if (field === reviewerField) reviewerInputState = "pristine";
      draft[field] = custom[field] ? draft[field] ?? settings.fallback ?? NaN : value;
      renderCustomInput(field, Number.isNaN(draft[field]) ? "" : draft[field]);
      if (custom[field]) inputFor(field).focus();
      renderPresetLabels();
      renderControls();
    });
    settings.buttons.set(value, button);
  }
  byId(field + "-presets").replaceChildren(...settings.buttons.values());
  inputFor(field).addEventListener("input", (event) => {
    revision++;
    const raw = event.target.value;
    draft[field] = /^[0-9]+$/.test(raw) ? Number(raw) : NaN;
    if (field === reviewerField && (reviewerInputState !== "committed" || validField(field, draft[field]))) {
      reviewerInputState = "edited";
    }
    renderControls();
  });
}

const reviewerInput = inputFor(reviewerField);
function commitReviewerInput() {
  reviewerInputState = "committed";
  renderControls();
}
reviewerInput.addEventListener("blur", () => {
  if (reviewerInputState === "edited") commitReviewerInput();
});
reviewerInput.addEventListener("invalid", commitReviewerInput);
reviewerInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.isComposing && !validField(reviewerField, draft[reviewerField])) {
    event.preventDefault();
    commitReviewerInput();
  }
});

byId("default_profile").addEventListener("change", (event) => {
  revision++;
  draft.default_profile = event.target.value ? event.target.value.slice("profile:".length) : null;
  renderDirective();
  renderControls();
});
sync.addEventListener("change", () => {
  revision++;
  renderControls();
});

function detectRestart(data) {
  const drift = [data, data?.snapshot].find((item) => item?.defaults_status === "server_restart_required"
    || (isText(item?.server_version) && item.server_version !== appVersion));
  if (!drift) return false;
  const running = isText(drift.running_version) ? drift.running_version : drift.server_version;
  const disk = isText(drift.disk_version) ? drift.disk_version
    : drift.defaults_status === "server_restart_required" ? undefined : appVersion;
  restartRequired = { running, disk };
  defaultsAvailable = false;
  localeSequence++;
  pendingLocale = localeRetry = undefined;
  localeFailed = false;
  statusKey = errorDetail = undefined;
  errorKeys = [];
  hiddenModels.checked = snapshot?.include_hidden ?? false;
  renderEffective();
  renderMessages();
  renderRecovery();
  renderControls();
  return true;
}

function renderMessages() {
  byId("status").textContent = !restartRequired && statusKey ? t(statusKey) : "";
  const error = byId("error");
  error.dataset.restart = String(Boolean(restartRequired));
  if (restartRequired) {
    const { running, disk } = restartRequired;
    error.textContent = t("serverRestartRequired") + (running && disk && running !== disk
      ? "\n" + t("serverRestartVersions", restartRequired) : "");
  } else {
    error.textContent = [...errorKeys.map((key) => t(key)), errorDetail].filter(Boolean).join("\n");
  }
  byId("locale-error").textContent = localeFailed ? t("localeFailed") : "";
  byId("locale-recovery").hidden = !localeRetry;
  byId("locale-recovery").textContent = localeRetry ? t("localeRetry") + "\n" + localeRetry : "";
}

function showStatus(key) { statusKey = key; renderMessages(); }
function showError(keys = [], detail) { errorKeys = keys; errorDetail = detail; renderMessages(); }

function localeObservation() { return localeWriting ? undefined : localeSequence; }

async function withWork(action) {
  revision++;
  busy = true;
  showStatus("");
  showError();
  renderControls();
  try {
    await action();
  } finally {
    busy = false;
    renderControls();
  }
}

async function readDefaults(includeHidden) {
  const previous = restartRequired;
  const result = await app.callServerTool({ name: "app_get_defaults", arguments: { include_hidden: includeHidden } });
  if (detectRestart(result?.structuredContent) || previous !== restartRequired
      || !toolSucceeded(result) || !isVerifiedSnapshot(result.structuredContent)
      || (previous && result.structuredContent.server_version !== appVersion)) throw new Error();
  return result.structuredContent;
}

function renderRecovery() {
  const entries = Object.entries(pendingRetries);
  const recovery = byId("recovery");
  recovery.hidden = Boolean(restartRequired) || entries.length === 0;
  if (!entries.length) {
    recovery.textContent = "";
  } else if (!defaultsAvailable) {
    recovery.textContent = t("refreshRecovery");
  } else {
    recovery.textContent = [t("retryIntro"),
      ...entries.map(([scope, entry]) => t(scope + "Retry") + "\n" + entry.command)].join("\n\n");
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

function showUnavailable(keys, detail) {
  if (restartRequired) return;
  defaultsAvailable = false;
  renderRecovery();
  hiddenModels.checked = snapshot?.include_hidden ?? false;
  showError(snapshot ? [...keys, "stale"] : keys, detail);
}

async function refresh(preserveDraft) {
  await withWork(async () => {
    const observedLocale = localeObservation();
    try {
      const next = await readDefaults(hiddenModels.checked);
      restartRequired = undefined;
      renderSnapshot(next, preserveDraft, observedLocale);
      showStatus("refreshed");
    } catch {
      showUnavailable(["refreshFailed", "serverRestartHint"]);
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
  if (receipt.bridge_config_observed !== true || !hasDefaults(bridge, allFields, true)
      || typeof receipt.exists !== "boolean"
      || !configPath(receipt.config_path, "config.json")
      || receipt.exists !== (scalarFields.some((field) => bridge[field] !== null) || roleCount(bridge.role_models) > 0)
      || bridgePublished !== (status === "partial")
      || (bridgePublished && !args.reset_all && !allFields.some((field) => Object.hasOwn(args, field)))
      || synced !== (syncRequested && status === "ok")
      || (codexPublished && (!syncRequested || status === "ok"))
      || (codexPath !== null && (!syncRequested || !configPath(codexPath, "config.toml")))
      || ((synced || codexPublished || (syncRequested && bridgePublished))
        && (codexPath === null || !(bridge.model || bridge.thinking)))
      || (status !== "ok" && !isText(receipt.detail))) {
    return false;
  }
  if (status !== "error" || codexPublished) {
    if (!scalarFields.every((field) =>
      !(args.reset_all && field !== "ui_locale") && !Object.hasOwn(args, field)
        || bridge[field] === (args[field] || null))) return false;
    for (const role of roles) {
      const changes = args.role_models?.[role];
      for (const key of codexFields) {
        const clear = args.reset_all || args.role_models === null || changes === null;
        if (!clear && changes?.[key] === undefined) continue;
        if (bridge.role_models[role][key] !== (clear ? null : changes[key] || null)) return false;
      }
    }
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

async function writeLocale() {
  if (localeWriting || !connected || restartRequired) return;
  localeWriting = true;
  try {
    while (pendingLocale) {
      const { preference, sequence } = pendingLocale;
      pendingLocale = undefined;
      try {
        const args = { ui_locale: preference };
        const result = await app.callServerTool({ name: "app_set_ui_locale", arguments: args });
        if (detectRestart(result?.structuredContent)) return;
        const data = updateReceipt(result, args);
        const stored = data.receipt_verified ? data.receipt.bridge_defaults.ui_locale : null;
        const source = data.receipt_verified ? stored === null ? "default" : "bridge_config" : null;
        const recoveryMatches = data.status === "partial" ? Boolean(data.recovery) : data.recovery === null;
        if (!recoveryMatches || data.ui_locale !== stored || data.source !== source
          || data.effective_ui_locale !== (data.receipt_verified ? stored ?? "auto" : null)) throw new Error();
        if (sequence === localeSequence) {
          localeFailed = data.status !== "ok";
          if (!localeFailed) localeRetry = undefined;
          else if (data.retry_commands.bridge) localeRetry = data.retry_commands.bridge;
        }
      } catch {
        if (sequence === localeSequence) localeFailed = true;
      }
    }
  } finally {
    localeWriting = false;
    renderMessages();
  }
}

function chooseLocale(preference) {
  if (preference === localePreference && (!localeFailed || localeWriting) && (pendingLocale || connected)) return;
  if (preference !== localePreference) {
    localeFailed = false;
    localeRetry = undefined;
  }
  revision++;
  localePreference = preference;
  localeSequence++;
  if (!restartRequired) pendingLocale = { preference, sequence: localeSequence };
  renderLanguage();
  void writeLocale();
}

byId("lang-zh").addEventListener("click", () => chooseLocale("zh-CN"));
byId("lang-en").addEventListener("click", () => chooseLocale("en"));

async function update(args) {
  if (busy || !connected || !defaultsAvailable) return;
  await withWork(async () => {
    sync.checked = false;
    const observedLocale = localeObservation();
    try {
      const result = await app.callServerTool({
        name: "app_update_defaults",
        arguments: { ...args, include_hidden: hiddenModels.checked },
      });
      if (detectRestart(result?.structuredContent) || restartRequired) return;
      const data = updateReceipt(result, args);
      let next = data.snapshot;
      if (!isVerifiedSnapshot(next) && !isUnavailableSnapshot(next)) {
        next = await readDefaults(hiddenModels.checked).catch(() => null);
      }
      if (restartRequired) return;
      const refreshed = isVerifiedSnapshot(next);
      if (refreshed) renderSnapshot(next, false, observedLocale);
      else defaultsAvailable = false;
      rememberRecovery(data);

      let heading;
      if (data.status === "ok") {
        showStatus(args.reset_all ? "resetDone"
          : data.receipt.codex_config_synced === true ? "savedSynced" : "saved");
      } else if (data.receipt.codex_config_published === true) {
        heading = "codexDurability";
      } else {
        heading = data.status === "partial" ? "bridgePartial" : "updateFailed";
      }
      const keys = heading ? [heading] : [];
      if (refreshed) {
        showError(keys, data.receipt.detail);
      } else {
        showUnavailable(["refreshFailed", "serverRestartHint", ...keys], data.receipt.detail);
      }
    } catch {
      if (restartRequired) return;
      // The mutation may have persisted even when the host returned a contradictory or missing receipt.
      try {
        renderSnapshot(await readDefaults(hiddenModels.checked), false, observedLocale);
        showError(["updateUncertain"]);
      } catch {
        showUnavailable(["updateRefreshFailed", "serverRestartHint"]);
      }
    }
  });
}

hiddenModels.addEventListener("change", () => refresh(true));
byId("refresh").addEventListener("click", () => refresh(false));
// The host sandbox may block native submit events before they can be canceled.
byId("defaults").addEventListener("submit", (event) => event.preventDefault());
byId("save").addEventListener("click", () => {
  if (!byId("save").disabled) update({ ...patch(), sync_codex_config: sync.checked });
});
byId("reset").addEventListener("click", () => {
  dialog.returnValue = "";
  dialog.showModal();
});
byId("cancel-reset").addEventListener("click", () => dialog.close());
byId("confirm-reset").addEventListener("click", () => dialog.close("reset"));
dialog.addEventListener("close", () => {
  if (dialog.returnValue === "reset") update({ reset_all: true });
});
byId("open-profile").addEventListener("click", async () => {
  const uri = selectedProfileFile();
  if (!uri) return;
  try {
    const result = await app.request({
      method: "com.google.antigravity/toggle-aux-pane",
      params: { tabType: "fileView", uri },
    }, toggleAuxPaneSchema);
    showStatus(result.isError ? "openProfileFailed" : undefined);
  } catch (error) {
    if (error?.code === -32601) {
      auxPaneSupported = false;
      byId("open-profile").hidden = true;
      showStatus("openProfileUnsupported");
    } else {
      showStatus("openProfileFailed");
    }
  }
});

byId("share").addEventListener("click", async () => {
  if (!defaultsAvailable || !app.getHostCapabilities()?.updateModelContext) return;
  await withWork(async () => {
    const summary = [...overrideFields].map((field) => {
      const source = t(snapshot.sources[field]);
      return t(field) + " · " + (Object.hasOwn(presetFields, field)
        ? presetValueLabel(field, snapshot.effective_defaults[field]) + " · " : "") + source;
    });
    for (const role of roles) {
      const { model, thinking } = snapshot.bridge_defaults.role_models[role];
      if (!model && !thinking) continue;
      const value = (model ?? t("followProfile")) + (thinking ? " (" + thinking + ")" : "");
      summary.push(role[0].toUpperCase() + role.slice(1) + " · " + value + " · " + t("bridge_config"));
    }
    try {
      await app.updateModelContext({
        content: [{ type: "text", text: [t("shareTitle"), ...summary].join("\n"),
          _meta: { "com.google.antigravity/ui": { label: t("title"), description: t("shareDescription") } } }],
      });
      showStatus("shared");
    } catch {
      showError(["shareFailed"]);
    }
  });
});

function applyContext(context) {
  if (context?.theme) applyDocumentTheme(context.theme);
  if (context?.styles?.variables) applyHostStyleVariables(context.styles.variables);
  const fonts = context?.styles?.css?.fonts;
  if (fonts) applyHostFonts(fonts);
  if (context?.locale !== undefined) hostLocale = context.locale;
  renderLanguage();
}

app.addEventListener("hostcontextchanged", applyContext);
app.addEventListener("toolinput", ({ arguments: args }) => {
  hostInput = { revision, locale: localeObservation() };
  initialHidden = args?.include_hidden === true;
});
app.addEventListener("toolresult", (result) => {
  const observed = hostInput ?? { revision: 0, locale: 0 };
  hostInput = undefined;
  const data = result?.structuredContent;
  if (detectRestart(data) || restartRequired) return;
  if (toolSucceeded(result) && isVerifiedSnapshot(data) && revision === observed.revision && (!busy || revision === 0)
      && (!snapshot || (!sync.checked && Object.keys(patch()).length === 0))) {
    renderSnapshot(data, false, observed.locale);
    showError();
  }
});

async function connect() {
  try {
    await app.connect();
    connected = true;
    applyContext(app.getHostContext());
    if (pendingLocale) void writeLocale();
    byId("share").hidden = !Boolean(app.getHostCapabilities()?.updateModelContext);
    if (!snapshot && !restartRequired) {
      await new Promise((resolve) => setTimeout(resolve, 100));
      if (!snapshot && !restartRequired) {
        const observedLocale = localeObservation();
        const next = await readDefaults(initialHidden);
        if (!snapshot) renderSnapshot(next, false, observedLocale);
      }
    }
  } catch {
    if (!snapshot && !restartRequired) showError(connected ? ["loadFailed", "serverRestartHint"] : ["connectFailed"]);
  } finally {
    busy = false;
    renderEffective();
    renderControls();
  }
}

renderLanguage();
connect();
