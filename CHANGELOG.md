# Changelog

## [2.8.5] - 2026-12-29

- Start the five-second direct archive preflight budget in `status --json` after verifying the binding. Slow binding checks no longer cause false rejections of idle `.jsonl.zst` chats.
- `status --json` 在核验绑定后才开始计算直接归档预检的 5 秒时限，避免因绑定检查耗时较长而将空闲的 `.jsonl.zst` 会话误判为不可归档。

## [2.8.4] - 2026-12-29

- Read verified `.jsonl.zst` snapshots for single-project status, idle direct archive and settled receipt audits. Dispatch, live watch and launcher relays still require plaintext.
- Doctor uses one catalog snapshot to distinguish seven-day cold compression from recent compressed-only or missing history.
- Add tool annotations and bilingual shared-summary descriptions for Antigravity 2.43.
- Scan relay claims once per `prune --all` batch. Applying holds the namespace lock through deletion.
- 单项目状态查询、空闲会话直接归档和已结算回执核验可只读访问经验证的 `.jsonl.zst` 快照。派单、实时监控和中转仍要求明文。
- Doctor 复用同一份数据库快照，区分七天未活动的冷压缩、近期仅有压缩文件和历史缺失。
- 适配 Antigravity 2.43，增加工具注解和分享摘要的中英文说明。
- `prune --all` 每批只扫描一次中转关系，执行清理时持续持有命名空间锁，直至删除结束。

## [2.8.3] - 2026-12-21

- Preview or delete old, settled unbound project directories with `prune`. Optional reviewer counter cleanup keeps every lock file.
- Doctor distinguishes archived compression and active plaintext twins from compressed-only history. Paginated artifacts can pass when storage checks and recent plaintext rollouts are verified.
- Recognize gateway spending limits, strong-session requirements and access-program errors. Failed steering no longer explains a later manual stop.
- 新增 `prune`，可预览或删除已解绑、已收尾且超过保留期的项目目录。可选清理过期的 Reviewer 计数器，保留所有锁文件。
- Doctor 区分归档压缩文件、仍有明文副本的活动记录和仅有压缩文件的记录。存储检查和近期明文记录均通过核验时，分页数据库可正常通过检查。
- 识别网关消费限额、强会话认证和访问计划错误，避免将后续手动停止误归因于先前的转向失败。

## [2.8.2] - 2026-12-12

- In Antigravity 2.40.0, hide the floating composer in the Defaults side pane and show the `swap_horiz` skill icon.
- After installing or upgrading an enabled plugin in the default directory, request a hot reload of only `codex-desktop-bridge_defaults`. Use `--no-refresh-mcp` to skip it.
- 适配 Antigravity 2.40.0，在默认设置侧栏隐藏浮动输入框，并为技能添加 `swap_horiz` 图标。
- 在默认目录安装或升级已启用的插件后，仅请求热重载 `codex-desktop-bridge_defaults`，可用 `--no-refresh-mcp` 跳过。

## v2.8.1

- Count native Multi-Agent v2 roles from `agent_path` in status, settled results and the Exit 10 Reviewer guard. Doctor now reports whether direct chats can use v2.
- Stop MCP defaults calls when plugin files change. The panel explains how to reload in English and Chinese and keeps Refresh and language switching available.
- 单项目状态、结算结果和退出码 10 的 Reviewer 上限检查支持通过 `agent_path` 识别原生 Multi-Agent v2 角色。Doctor 会提示直建会话的 v2 启用情况。
- 插件文件变更后，旧 MCP 服务会暂停默认设置操作。面板显示中英文重载指引，仍可刷新和切换语言。

## v2.8.0

- Set Planner, Coder and Reviewer models and reasoning efforts independently from the CLI or bilingual Defaults panel. Rounds pin these Bridge-only settings alongside the unchanged workflow profile.
- Warn when `persistent` effort can leave a watcher waiting for a completion event. Saving defaults and launching chats remain available.
- 支持通过命令行和中英文默认设置面板分别设置三个子代理的模型与推理强度。轮次锁定覆盖值，工作流原文保持不变。选择 `persistent` 时会提示监控可能等到超时，仍可保存和启动。

## v2.7.2

- Accept newer Codex PreToolUse metadata and encrypted collaboration spawns with readable role names. Check Reviewer quotas without recording review-only calls.
- Disable plugins with the Codex CLI flag and report drift in configured Bridge hook copies.
- Localize the shared defaults pill and open valid custom profiles in the Antigravity side pane.
- Diagnose and reconcile stale sidebar badge leases. Include client turn IDs in live status and terminal receipts when the rollout supplies consistent attribution.

## v2.7.1

- Replace the optional PreToolUse Reviewer quota's rollout scan with the Route A exclusive-lock counter. Code Mode and top-level calls share the per-turn quota, and repeating an admitted tool-use ID leaves the count unchanged.
- Store quota state in `.reviewer_loop_state/` beside the policy, retaining up to 16 recently updated turns per session. The hook uses the PreToolUse event directly and requires no rollout file.

## v2.7.0

- Add bounded, read-only subagent telemetry to single-project status and new terminal results.
- Add a Bridge-only Reviewer limit and Exit 10 recovery for verified active turns. Manual takeover uses Desktop **Stop** and the original turn's terminal record.
- Add an opt-in version 2 PreToolUse quota for tagged Reviewer spawn attempts. Existing version 1 policies remain supported.
- Add Reviewer limit presets and custom validation to the bilingual defaults panel. Reset clears Bridge overrides and retains the panel language.

## v2.6.2

- Submit several answers to one async question call with repeatable `--answer-item` or `--answers-json`. The Bridge delivers the batch through one hook reply or one native queue message.
- Show a Desktop card notice on hook receipts so Antigravity can tell the user to leave the stale card alone. Upgrade the separately copied question hook to deliver multiple answers in an active turn.

## v2.6.1

- Center the defaults panel at a compact 460px maximum width and keep the effective defaults in a 2×2 grid with compact value and source rows. The grid falls back to one column at very narrow widths.
- Keep the header on one row and let the footer wrap as needed at 320px. All five watch presets fit on one row from 360px through the full-page view.

## v2.6.0

- Add Bridge-only total watch timeout and check-in reminder settings. Dispatch previews report the effective watch timeout and the recommended Antigravity notification interval.
- Refresh the Antigravity panel with responsive defaults, concise model and effort choices, a collapsible workflow directive, and timeout presets with custom durations.
- Add immediate English and Simplified Chinese language switching. Language persists in Bridge and survives resetting the five overrides.
- Delete the empty Bridge config when its last value is cleared and support durability retries for that deletion.

## v2.5.0

- Surface async and blocking Codex question cards in live status. Dispatch and watch pause with exit 9 and preserve the in-flight checkpoint.
- Add answer-question with an optional trusted PostToolUse hook for active async turns and native queue fallback for verified idle turns.
- Package both question hook templates while retaining copy upgrades from verified earlier releases.

## [2.4.0]

- Add the Antigravity App side pane and full-page defaults panel with a bundled, offline-capable UI.
- Add read-only profile discovery with validation and optional inline directives. Oversized directories return built-in profiles with a warning.
- Cap Bridge subprocess output and MCP tool result size for the Antigravity panel.
- Allow a single Bridge config update to set and remove overrides together, with optional Codex TOML sync.
- Upgrade verified older plugin copies to the MCP App layout.

## v2.3.3

- Add external Bridge defaults for the direct launch model, reasoning effort, and workflow profile. Direct chat receipts report the requested overrides, observed settings, and source for each field.
- Add an opt-in sync for the top-level Codex TOML model and reasoning values. Preserve unrelated TOML and report partial publication when a Codex write fails after Bridge has saved its defaults.
- Add a bounded Codex model catalog with hidden-model filtering and a separate account-defaults probe.

## v2.3.2

- Add a standalone workflow profiles guide and echo the pinned `inline_directive` in round metadata, prepare output, and JSON dispatch previews. New directives have a 400-character limit.
- Verify exact turn outcomes before upgrading cached report delivery. Refuse upgrades when the rollout contradicts the receipt or the evidence is unverifiable.
- Add read-only rollout reconciliation and explicit settlement of verified terminal in-flight rounds. Historical receipt mismatches remain available for audit. Reconciliation scans up to 128 MiB of rollout history and can stream oversized non-lifecycle records when their proof fields remain verifiable.

## v2.3.1

- Report verified active-turn details and an attach command when direct archive rejects an open turn. Live status and dispatch rejections now include `active_turn_trigger` when available.
- Add a warn-only advisory for active chats bound to the same workspace during direct creation. Parallel chats and worktrees remain supported.
- Require a fresh status check after turn-level errors or aborts and a verified archive receipt before creating a replacement chat.
- After `turn_aborted` (exit `4`) with `active_turn_count == 0`, pause retries and chat replacement until the user confirms.

## v2.3.0

- Diagnose compressed and paginated rollout storage. `paginated_with_plaintext` remains observable when the bound plaintext and `UserMessage` correlation are verified. Refuse dispatch, standalone watch, and archive when the required history cannot be proved, including conflicting catalog and bound paths for paginated threads.
- Start the short-lived direct create and idle archive app-server with `-c features.plugins=false`.
- Attribute terminal errors by native code, explicit limit kind, and HTTP status. `status --json` projects bounded identifiers and redacts internal checkpoint error text. Settled v2.2.x summaries can still be previewed without the new diagnostic fields.
- Report observed per-turn and per-model token usage from a bounded streaming window on one rollout file descriptor, with deduplicated native deltas and a verified legacy fallback.
- Ship optional fail-closed `PreToolUse` templates for read-only, protected branch, and upload privacy policies in copy, development link, and wheel distributions. The example requires separate manual activation.
- Expose `selected_cli_source` and `selected_cli_version` in `doctor --json`, with `null` when the corresponding evidence is unavailable.

JSON value compatibility for newly produced results

- A decoded camelCase `codexErrorInfo` without `message` can now supply `error_code` and leaves `error_message` as `null`.
- A verified `turn_aborted` can now populate formerly empty error fields. It still exits `4`. Existing finalized receipts retain their stored values.

## v2.2.6

- Refuse dispatch and preview when the bound rollout has an active or unresolved open turn. Return guidance for attaching to it.
- Add `--allow-queue-while-active` for intentional queueing behind an open turn.

## v2.2.5

- Persist direct new-chat model and reasoning effort before Desktop activation without starting a model turn.
- Read back Desktop settings after activation and report mismatches or missing confirmation in the bound receipt.
