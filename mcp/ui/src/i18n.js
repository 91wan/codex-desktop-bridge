export const messages = {
  en: {
    title: "Codex Defaults", live: "Live", offline: "Offline", connecting: "Connecting",
    language: "Panel language", english: "English", chinese: "简体中文",
    refresh: "Refresh defaults", effective: "Effective defaults", working: "Working",
    model: "Model", thinking: "Reasoning effort", default_profile: "Workflow profile",
    watch_timeout_sec: "Monitor timeout", notify_interval_sec: "Check-in reminder",
    summary_model: "Model", summary_thinking: "Effort", summary_default_profile: "Profile", summary_watch_timeout_sec: "Timeout",
    bridge_config: "Bridge override", codex_config: "Codex default", default: "Built-in", unset: "Unset",
    short_bridge_config: "Override", short_codex_config: "Codex", short_default: "Built-in", short_unset: "Unset",
    form: "Bridge overrides", modelWorkflow: "Model & Workflow", background: "Background Monitoring",
    modelLabel: "Default model", hiddenModels: "Show hidden models", thinkingLabel: "Reasoning effort",
    profileLabel: "Default workflow profile", directive: "Workflow directive",
    noDirective: "No inline directive.", sync: "Sync model and effort to Codex config.toml. Timeouts and language stay in Bridge.",
    inherit: "Inherit Codex default", inheritProfile: "Use built-in default",
    unavailable: "Unavailable", defaultTag: "Default", hiddenTag: "Hidden",
    custom: "Custom", customModel: "Custom model ID", customThinking: "Custom effort",
    watchLabel: "Total watch timeout", reminderLabel: "Check-in reminder", auto: "Auto",
    defaultWatch: "4h · Default", watchSeconds: "Watch timeout in seconds (60–86400)",
    reminderSeconds: "Reminder interval in seconds (60–14400)",
    invalidWatch: "Enter a whole number from 60 to 86400.",
    invalidReminder: "Enter a whole number from 60 to 14400.",
    invalidModel: "Enter a valid model ID.", invalidThinking: "Enter a valid effort ID.",
    save: "Save Defaults", reset: "Reset Overrides", share: "Share Summary", shareChat: "Share Summary with Chat",
    resetTitle: "Reset Bridge overrides?",
    resetDetail: "This clears all five Bridge overrides and keeps your Codex config.toml and panel language.",
    cancel: "Cancel", recovery: "Durability recovery", localeRecovery: "Language durability recovery",
    refreshRecovery: "Refresh to verify the visible defaults before using the durability retry commands.",
    retryIntro: "A refresh confirms visibility. A retry checks durability.",
    bridgeRetry: "Bridge override retry. Use it only if the original change is still intended.",
    codexRetry: "Codex sync retry. Verify the current Bridge model and effort before syncing them.",
    localeRetry: "Retry this language update if you still want the selected language.",
    localeFailed: "Could not confirm the language preference was saved. Select the language again to retry.",
    stale: "Showing the last verified values.", refreshed: "Defaults refreshed.",
    refreshFailed: "Could not refresh defaults. Use Refresh to retry.",
    resetDone: "Bridge overrides reset.", savedSynced: "Saved and synced to Codex.", saved: "Bridge defaults saved.",
    codexDurability: "Codex TOML may already reflect the update. Its durability is unconfirmed.",
    bridgePartial: "Bridge overrides published with an incomplete update.",
    updateFailed: "Could not confirm the Bridge update.",
    updateUncertain: "Could not confirm the update response. Review the refreshed settings before trying again.",
    updateRefreshFailed: "Could not confirm the update or refresh defaults. Use Refresh to retry.",
    shared: "Summary shared with chat.", shareFailed: "Could not share the summary with chat.",
    loadFailed: "Could not load defaults. Use Refresh to retry.", connectFailed: "Could not connect to the Antigravity host.",
    shareTitle: "Codex Bridge effective defaults.", reminderCadence: "Reminder {duration}",
    hour: "{count}h", minute: "{count}m", second: "{count}s",
  },
  "zh-CN": {
    title: "Codex 默认设置", live: "在线", offline: "离线", connecting: "连接中",
    language: "面板语言", english: "English", chinese: "简体中文",
    refresh: "刷新默认设置", effective: "生效设置", working: "处理中",
    model: "模型", thinking: "推理强度", default_profile: "工作流配置",
    watch_timeout_sec: "监控超时", notify_interval_sec: "进度提醒",
    summary_model: "模型", summary_thinking: "推理强度", summary_default_profile: "工作流", summary_watch_timeout_sec: "监控超时",
    bridge_config: "Bridge 覆盖", codex_config: "Codex 默认", default: "内置", unset: "未设置",
    short_bridge_config: "覆盖", short_codex_config: "Codex", short_default: "内置", short_unset: "未设置",
    form: "Bridge 覆盖项", modelWorkflow: "模型与工作流", background: "后台监控时间",
    modelLabel: "默认模型", hiddenModels: "显示隐藏模型", thinkingLabel: "推理强度",
    profileLabel: "默认工作流配置", directive: "工作流指令",
    noDirective: "此配置没有内嵌指令。", sync: "将模型和推理强度同步至 Codex config.toml。超时和语言保留在 Bridge 中。",
    inherit: "继承 Codex 默认值", inheritProfile: "使用内置默认值",
    unavailable: "不可用", defaultTag: "默认", hiddenTag: "隐藏",
    custom: "自定义", customModel: "自定义模型 ID", customThinking: "自定义推理强度",
    watchLabel: "监控总超时", reminderLabel: "进度提醒", auto: "自动",
    defaultWatch: "4h · 默认", watchSeconds: "监控超时秒数（60–86400）",
    reminderSeconds: "提醒间隔秒数（60–14400）",
    invalidWatch: "请输入 60 至 86400 的整数。",
    invalidReminder: "请输入 60 至 14400 的整数。",
    invalidModel: "请输入有效的模型 ID。", invalidThinking: "请输入有效的推理强度 ID。",
    save: "保存默认设置", reset: "重置覆盖项", share: "分享摘要", shareChat: "将摘要分享到聊天",
    resetTitle: "重置 Bridge 覆盖项？",
    resetDetail: "此操作会清除五个 Bridge 覆盖项，并保留 Codex config.toml 和面板语言。",
    cancel: "取消", recovery: "持久性恢复", localeRecovery: "语言设置恢复",
    refreshRecovery: "请刷新以核实当前设置，再使用持久性重试命令。",
    retryIntro: "刷新可核实当前设置。重试可确认持久性。",
    bridgeRetry: "Bridge 覆盖项重试。请先确认仍需应用原修改。",
    codexRetry: "Codex 同步重试。请先核对 Bridge 当前的模型和推理强度。",
    localeRetry: "如果仍希望保留当前所选语言，请重试这次语言更新。",
    localeFailed: "无法确认语言设置已保存。再次选择该语言可重试。",
    stale: "当前显示上次核实的设置。", refreshed: "已刷新默认设置。",
    refreshFailed: "无法刷新默认设置。请选择刷新重试。",
    resetDone: "已重置 Bridge 覆盖项。", savedSynced: "已保存并同步至 Codex。", saved: "已保存 Bridge 默认设置。",
    codexDurability: "Codex TOML 可能已更新，持久性尚未确认。",
    bridgePartial: "Bridge 覆盖项已写入，更新尚未全部完成。",
    updateFailed: "无法确认 Bridge 更新。",
    updateUncertain: "无法确认更新结果。请先核对刷新后的设置，再重试。",
    updateRefreshFailed: "无法确认更新或刷新默认设置。请选择刷新重试。",
    shared: "已将摘要分享到聊天。", shareFailed: "无法将摘要分享到聊天。",
    loadFailed: "无法加载默认设置。请选择刷新重试。", connectFailed: "无法连接到 Antigravity 宿主。",
    shareTitle: "Codex Bridge 生效设置。", reminderCadence: "每 {duration} 提醒",
    hour: "{count}h", minute: "{count}m", second: "{count}s",
  },
};

export function resolveLocale(preference, hostLocale, browserLanguage) {
  if (preference === "zh-CN" || preference === "en") return preference;
  const locale = [hostLocale, browserLanguage].find((value) => typeof value === "string" && value.trim());
  return /^zh/i.test(locale?.trim() ?? "") ? "zh-CN" : "en";
}

export function translate(locale, key, parameters = {}) {
  return messages[locale][key].replace(/\{(\w+)\}/g, (_, name) => String(parameters[name]));
}

export function formatDuration(locale, seconds) {
  if (seconds === null) return translate(locale, "auto");
  if (seconds % 3600 === 0) return translate(locale, "hour", { count: seconds / 3600 });
  if (seconds % 60 === 0) return translate(locale, "minute", { count: seconds / 60 });
  return translate(locale, "second", { count: seconds });
}
