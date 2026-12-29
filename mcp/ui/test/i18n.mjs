import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { formatDuration, messages, resolveLocale } from "../src/i18n.js";

test("explicit preferences, host, browser and English fallback resolve in order", () => {
  for (const [preference, host, browser, expected] of [
    ["en", "zh-TW", "zh", "en"],
    ["zh-CN", "fr-FR", "en-GB", "zh-CN"],
    ["auto", "ZH-Hant-TW", "en-GB", "zh-CN"],
    [null, "en-US", "zh-CN", "en"],
    [null, "", "zh-Hans", "zh-CN"],
    [undefined, undefined, undefined, "en"],
  ]) assert.equal(resolveLocale(preference, host, browser), expected);
});

test("both dictionaries cover all labels in the template and use identical placeholders", async () => {
  const template = await readFile(new URL("../src/index.html", import.meta.url), "utf8");
  const keys = Object.keys(messages.en).sort();
  assert.deepEqual(Object.keys(messages["zh-CN"]).sort(), keys);
  for (const [, key] of template.matchAll(/data-(?:text|label)="([^"]+)"/g)) assert.ok(keys.includes(key), key);
  for (const key of keys) {
    assert.ok(messages.en[key].trim() && messages["zh-CN"][key].trim(), key);
    const placeholders = (locale) => (messages[locale][key].match(/\{\w+\}/g) ?? []).sort();
    assert.deepEqual(placeholders("en"), placeholders("zh-CN"), key);
  }
});

test("the localized profile opener follows the disclosure summary", async () => {
  const template = await readFile(new URL("../src/index.html", import.meta.url), "utf8");
  const disclosure = template.match(/<details id="directive-preview">([\s\S]*?)<\/details>/)?.[1];
  assert.match(disclosure, /<\/summary>\s*<button id="open-profile" type="button" data-text="openProfileFile" hidden>/);
  assert.match(template, /id="status" class="banner" role="status"/);
  assert.equal(messages.en.openProfileFile, "Open file");
  assert.equal(messages["zh-CN"].openProfileFile, "在侧栏打开文件");
});

test("durations remain concise and automatic reminders are translated", () => {
  for (const [seconds, expected] of [[14400, "4h"], [7200, "2h"], [5400, "90m"], [75, "75s"], [null, "自动"]]) {
    assert.equal(formatDuration("zh-CN", seconds), expected);
  }
});

test("summary terms are compact and separate from the full form and share labels", async () => {
  const template = await readFile(new URL("../src/index.html", import.meta.url), "utf8");
  const fields = ["model", "thinking", "default_profile", "watch_timeout_sec"];
  const headings = [...template.matchAll(/<dt data-text="summary_(\w+)">([^<]+)<\/dt><dd id="effective-\1">/g)];
  assert.deepEqual(headings.map(([, field]) => field), fields);
  assert.deepEqual(headings.map(([, , label]) => label), ["Model", "Effort", "Profile", "Timeout"]);
  assert.deepEqual(fields.map((field) => messages.en["summary_" + field]), ["Model", "Effort", "Profile", "Timeout"]);
  const chinese = messages["zh-CN"];
  assert.equal(messages.en.shareDescription, "Snapshot of the current Codex Bridge defaults.");
  assert.equal(chinese.shareDescription, "当前生效的 Codex Bridge 默认设置快照。");
  assert.deepEqual(fields.map((field) => chinese["summary_" + field]), ["模型", "推理强度", "工作流", "监控超时"]);
  assert.equal(messages.en.default_profile, "Workflow profile");
  assert.equal(chinese.default_profile, "工作流配置");
  assert.equal(messages.en.profileLabel, "Default workflow profile");
  assert.equal(chinese.profileLabel, "默认工作流配置");
});
