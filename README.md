# Codex Desktop Bridge

[English](#english) · [简体中文](#简体中文)

## English

Codex Desktop Bridge is a native Antigravity plugin for sending work to a **live Codex Desktop chat** and reviewing it from Antigravity. The bridge sends a short trigger through `codex queue`. macOS `kqueue` watches the chat’s rollout log and returns the result to the Antigravity background task. Work stays visible in the Desktop GUI and uses the bound chat’s context.

| Workflow | Where work runs | How review starts |
| --- | --- | --- |
| Codex Desktop Bridge | Live Codex Desktop chat | Antigravity receives the correlated completion event |
| Manual copy and paste | Chat selected by the operator | The operator transfers the prompt and result |
| Headless `codex exec` wrapper | Terminal or CI process | The wrapper collects process output and exit status |

### Architecture

```mermaid
flowchart LR
    subgraph Control[Control plane]
        A[Antigravity] --> B[Bridge CLI]
        B -->|codex queue| C[Live Codex Desktop chat]
        B -->|Background task result| A
    end
    subgraph Data[Out-of-repo data plane]
        H[Task and report Markdown]
        S[Project state and round records]
        L[Codex rollout log]
    end
    B --> H
    B --> S
    C --> H
    C --> L
    L -->|macOS kqueue| B
```

The default runtime directory is `~/.local/share/codex-desktop-bridge`. The bridge keeps each binding and its handoff files under `projects/<project>`. Use `CODEX_DESKTOP_BRIDGE_HOME` or the global `--bridges-dir` option to choose another directory outside your Git worktrees.

### 30-second install

Use macOS with Antigravity, Codex Desktop, and Python 3.10 or later. Clone the source and run the copy installer.

```bash
git clone https://github.com/91wan/codex-desktop-bridge.git
cd codex-desktop-bridge
bash scripts/install.sh
```

The default plugin directory is `~/.gemini/config/plugins`. Set `ANTIGRAVITY_PLUGINS_DIR` or pass `--plugins-dir` for a custom directory. Pass `--source` to select another checkout or extracted package.

You can also manage the plugin as a direct Git checkout.

```bash
plugins_dir="${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}"
mkdir -p "$plugins_dir"
git clone https://github.com/91wan/codex-desktop-bridge.git "$plugins_dir/codex-desktop-bridge"
```

For development, run `bash scripts/install.sh --dev` from a checkout kept outside the plugin destination. This creates a link to that checkout. Run `bash scripts/install.sh --uninstall` from your source checkout to remove a verified copy or development link. Manage a direct checkout through Git. If the installer reports a legacy skill, inspect it and move it out of the skills directory yourself before using the plugin.

A copy upgrade preserves the installed manifest’s `disabled` setting. A development link uses the linked checkout’s setting, and the installer reports a change when the values differ. Antigravity’s saved plugin preference takes precedence over the manifest.

Inside Antigravity 2.40.0+, `install.sh` automatically requests a hot reload of `codex-desktop-bridge_defaults` after installing or upgrading an enabled plugin in the default directory. Skip it with `--no-refresh-mcp` or `CODEX_BRIDGE_NO_REFRESH_MCP=1`. Use `--refresh-mcp` to opt in for a custom directory. A failed reload does not affect installation.

The v2.8.4 installer can upgrade verified copies from v2.0.0 through the previous release. To downgrade, verify and uninstall the v2.8.4 copy before installing the older version. The bundled hook templates require manual activation in Codex. [Optional PreToolUse templates](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/templates/hooks/README.md)

With the plugin installed, check readiness.

```bash
plugin_dir="${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}/codex-desktop-bridge"
bridge() { python3 -B "$plugin_dir/skills/codex-desktop-bridge/bridge.py" "$@"; }
bridge doctor
```

`bridge doctor --json` returns local, read-only readiness checks for scripts. Use its hints to resolve missing prerequisites. From a source checkout you can also run `python3 -m pip install .` to install the `codex-desktop-bridge` CLI entry point in your Python environment.

Codex may compress chats after seven days of inactivity. In v2.8.4, `status --project NAME --json` and `archive --project NAME --direct` can read verified `.jsonl.zst` history without restoring a plaintext file. Direct archive requires an idle chat. For dispatch or live watch, open or continue the chat in Codex Desktop to restore plaintext.

In v2.3.0, `doctor --json` reports the selected CLI source and version and warns about compressed or paginated history. `status --json` shows whether the bound rollout remains observable. New round results can report terminal error attribution and observed token use. See the [v2.3.0 release notes](https://github.com/91wan/codex-desktop-bridge/blob/main/CHANGELOG.md#v230).

### Quick start

Open an Antigravity chat and ask in plain language.

> Act as architect and reviewer: create a new Codex Desktop task in my `<Project>` project and drive implementation through review.

Antigravity checks readiness, creates and binds the Desktop chat, dispatches Markdown handoffs, waits for completion via `kqueue`, and reviews the resulting diff. Use the numbered steps below for direct command-line control.

1. Use `projects` to find the Desktop Project ID, then create and bind the chat with `--direct`. On a ready local Desktop, the bridge opens the new chat in the background without a launcher or a manual Enter. One macOS run took about 1.5 seconds.

    ```bash
    bridge projects --json
    bridge new-task --codex-project-id PROJECT_ID --project example-project --direct --json
    ```

    Use `--root PATH` to select a registered root in a Project with several roots, or `--cwd PATH` to select an existing directory. If you omit `--title` and Codex has yet to write the thread to disk, the bridge can apply the default title `New chat` to complete binding without a model turn. If the receipt says `bound_pending_activation`, open its existing chat URL and check `bridge status --project example-project --json`. Keep working with that chat.

    Direct creation can return the advisory `workspace_has_active_sibling_turn` and a list of verified active bindings in `active_sibling_projects`. Each entry includes an attach command. Parallel chats and worktrees under one workspace root remain supported.

    When you request a model or Codex selects a reasoning effort, direct creation uses `thread/unsubscribe` and `thread/resume` to persist the settings before activation unless Codex already stored them. After activation, the bridge reads the catalog and rollout. Check the receipt's `model`, `reasoning_effort`, and `warnings` for the effective settings and any lost or unconfirmed selection. Warnings such as `desktop_reasoning_effort_mismatch` and `desktop_model_mismatch` accompany the observed values and the original selections in `requested_*`. A warning preserves the successful binding.

    If checks rule out direct creation before submission, use a dedicated, lightweight launcher whose writer is active, rounds are settled, and queue is empty.

    ```bash
    bridge status --all
    bridge new-task --codex-project-id PROJECT_ID --project example-project --via existing-launcher --json
    ```

    To recover an uncertain launcher submission, add `--resume-relay` with the original selectors. If both routes are unavailable before submission, use the guided Desktop link.

    ```bash
    bridge new-task --codex-project-id PROJECT_ID --project example-project --wait
    ```

    Open the displayed link, check the workspace in Codex Desktop, and send the prefilled confirmation as the first message. Add `--open` to launch the link from the command, or omit `--wait` to get just the link and the details for a later attachment.

    To bind a chat that already exists, run the following commands from its workspace and replace `THREAD_ID` with the ID returned by `list`.

    ```bash
    repo="$PWD"
    bridge list --cwd "$repo"
    bridge bind --project example-project --thread THREAD_ID --repo "$repo"
    ```

    See the [handoff protocol](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/protocol.md) for timeout recovery and shared Project roots.

2. Allocate a round and write the goal, scope, and acceptance checks to the returned `task_path`.

    ```bash
    bridge prepare-round --project example-project --mode impl
    ```

3. Dispatch the round using the ID returned by `prepare-round`. In Antigravity, run `dispatch` as a background task and let the completion notification resume the review. Review the report, the actual changes, and the test results before accepting the delivery.

    ```bash
    bridge dispatch --project example-project --round-id ROUND_ID
    ```

4. Use `watch` to follow work sent from Desktop. For a turn already running after a manual *Keep going*, check live status and attach to the latest open turn. To recover a bridge dispatch, resume its existing record by ID.

    ```bash
    bridge watch --project example-project
    bridge status --project example-project --json
    bridge watch --project example-project --attach-active --json
    bridge watch --project example-project --resume-inflight --round-id ROUND_ID
    ```

    After `task_error` (exit `8`, including `cyber_policy`) or `turn_aborted` (exit `4`), check live status before an archive or new-task intended to replace the chat. If `active_turn_count > 0`, inspect `active_turn_trigger` and attach to the existing turn. Resolve any policy issue before continuing work in Desktop.
    If live status shows `active_turn_count == 0` after `turn_aborted`, pause automatic retries and chat replacement until the user confirms how to proceed.

    While `dispatch` or `watch` waits from Antigravity, the sidebar title shows 🟢. Success or explicit cancellation clears the badge. Errors and timeouts show 🔴. Disable title updates with `--no-sidebar-badge` or `CODEX_BRIDGE_SIDEBAR_BADGE=0`.

5. When the user asks to archive a settled Desktop chat with an empty queue, use direct archive. An idle writer takes the app-server fast path. An active writer can self-archive through one queued turn in the target chat after the bridge verifies its rollout has no open turns. A running turn or unverifiable rollout blocks self-archive. The separate launcher route requires an idle target writer. Successful archive clears the active binding and preserves round history.

    ```bash
    bridge archive --project example-project --direct --json
    # Or use a separate launcher
    bridge archive --project example-project --via existing-launcher --json
    ```

    Require exit `0` and verify that the archive receipt reports `archived` for the intended chat before creating a replacement. For a shell sequence, use `&&` or `set -e` and verify the receipt before new-task. If direct archive rejects with `turn_in_progress`, inspect the `active_turn_*` fields and follow its `attach_command` to observe the existing turn.

    Codex's native archive call can also archive chats spawned by the target. Before launch, the bridge checks for separate descendant bindings in the same runtime and Codex home. Desktop turn and queue checks are snapshots. Desktop or another CLI can start work between the final check and queue admission. Avoid sending anything else to the target from invocation until the outcome is known. During self-archive, leave spawned descendants unbound. Direct receipts identify the route in `archive_path` and include a `request_id` for self-archive. After `recovery_required`, the request may still execute. Do not resend or bind a descendant while the outcome is unknown. Once Desktop confirms the exact chat is archived and its writer is idle, rerun direct archive to clear its local binding. Use `--resume-relay` with the original selectors to recover a launcher archive. Use `unbind` to clear a settled binding by itself. Preview round archives with `gc` before applying them.

    ```bash
    bridge unbind --project example-project
    bridge gc --project example-project --older-than-days 30
    ```

### Local project cleanup

`bridge.py prune` previews settled, unbound local project directories. The default `--older-than-days` is 14 days since the latest activity and accepts 0. Review the preview before adding `--apply` with `--project NAME` or `--all`. This permanently removes the directory, including tasks, reports and archived rounds. Desktop chats are unaffected.

```bash
bridge prune --older-than-days 14 --json
bridge prune --project example-project --older-than-days 14 --apply
bridge prune --all --include-hook-state --json
```

`--include-hook-state` also checks global Reviewer counters and cannot be combined with `--project`. Cleanup removes only expired counters and preserves lock files.

### Question cards

Live `dispatch` and `watch` pause with exit `9` and a 🟡 sidebar badge when the watched turn has an unanswered question. The in-flight round and checkpoint remain available. Use `status --project PROJECT --json` to read `pending_questions`.

Submit an async answer with `answer-question --project PROJECT --call-id CALL_ID --answer TEXT --watch --json`. For several answers on the same card, repeat `--answer-item INDEX=TEXT` or pass `--answers-json '[{"question_index":0,"answer":"Yes"},{"question_index":1,"answer":"Option B"}]'`. The `question_pending.answer_command` template expands to one flag per question on multi-question cards. You can submit a subset, and the first accepted submission consumes the call.

The optional trusted `PostToolUse` hook can deliver answers during the active turn. Multi-item delivery requires upgrading the separately copied `question_reply.py` using the hook setup instructions. An older hook yields `active_turn_file_only` for multi-item replies. When `delivery_mode` is `active_turn_hook`, Antigravity should immediately tell the user that Bridge injected the answer into the running turn. If the Desktop card is still visible, leave its options and **Send** alone. Wait for the turn to end or dismiss the card with **Skip** or **×**. Answer blocking questions in Desktop and resume with the receipt's watch command. See the [optional question reply hook](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/templates/hooks/README.md#optional-posttooluse-question-reply).

### Reviewer loop guard

For native Multi-Agent v2 (MAv2), call `spawn_agent` with a descriptive `task_name` such as `reviewer_1`, `fork_turns="none"` for a fresh context, and the selected `model` and `reasoning_effort`. Use `list_agents` to check state, `send_message` for messages, `followup_task` for more work and `interrupt_agent` to interrupt a child. For MAv1, keep the first-line `[ROLE: REVIEWER]` label or the matching Planner or Coder label. Telemetry and the Exit 10 guard prefer that label, then check the final segment of `agent_path` when the text is blank or untagged. A name like `coder_reviewer` counts as a Reviewer.

When direct creation is ready and the CLI lists `multi_agent_v2`, `doctor --json` reports `direct_multi_agent_v2` without changing readiness. If it warns, zero-turn `new-task --direct` chats may use MAv1. To enable v2, set `multi_agent_v2 = true` under `[features]` in `~/.codex/config.toml` yourself.

The Bridge watcher limit is Off by default. Set a per-run limit with `dispatch --max-reviewers N`, `watch --max-reviewers N`, or `answer-question --watch --max-reviewers N`. Use `--no-loop-guard` or `--max-reviewers 0` to turn it off for one run. Set a Bridge-only default of 1–20 with `config set --max-reviewers N` or the panel's **Reviewer limit** control.

When the watcher observes more Reviewers than the limit on the verified active turn, it returns `loop_limit_exceeded` (exit 10, 🟡) and keeps the original round in flight. The Desktop turn may continue. Use the receipt's `resume_watch_command` and follow the [Desktop Stop takeover steps](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/recovery.md#take-over-after-a-reviewer-limit-pause). Single-project status and new terminal receipts carry read-only `subagent_telemetry` when the scope is verifiable.

The optional [trusted PreToolUse quota](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/templates/hooks/README.md#reviewer-quota) blocks extra tagged Reviewer spawn attempts within one turn. Its quota is independent of the watcher and the rework batch limit.

### Codex Defaults panel in Antigravity

In Antigravity App v2.34.0 or later, open **Codex Defaults** from the side panel Plugins menu or **Codex Bridge** from Plugins in the left sidebar. In a conversation, call `open_codex_defaults` to open the side pane. Edit the model, reasoning effort, workflow profile, and background monitoring settings, then select **Save Defaults**. Codex TOML sync is an explicit opt-in for model and effort. In either panel, use **中 | EN** to change the display language and save it immediately without losing form edits. Until you choose a language, the panel follows the host locale, then the browser language. Confirm **Reset Overrides** to clear all Bridge overrides while keeping the panel language and Codex TOML.

If a reload notice appears after an upgrade, toggle `codex-desktop-bridge` off and on in Plugins or restart Antigravity, then select **Refresh**. Until the panel verifies the server, editing stays disabled and language changes apply only to the open panel.

The Antigravity App hides the panel's app-only tools from the conversation model. Refresh, Save, Reset, and language changes call Bridge directly with zero model turns. Where the host supports it, **Share Summary with Chat** adds a summary of where the effective defaults came from. Antigravity CLI connects to the same MCP server as plain-text tools, ignores app-only visibility, and has no visual panel. [Antigravity MCP Apps documentation](https://antigravity.google/docs/mcp-apps/)

The panel caps each Bridge subprocess at 512 KiB of standard output. An oversized profile response leaves a warning and the other defaults available. If the model catalog response exceeds the cap, the panel reports that it could not verify the defaults. Tool results that would reach 1 MiB return a short error so you can refresh before making another change.

The packaged panel runs with Python 3.10+ and the host's browser view. Node.js is only required to rebuild the bundled HTML. Rebuild from the repository root with these commands.

```bash
npm ci --prefix mcp/ui
node mcp/ui/build.mjs
node mcp/ui/build.mjs --check
```

### Background monitoring defaults

`dispatch`, `watch`, and `answer-question --watch` use the explicit `--timeout` when supplied, the Bridge watch timeout when configured, or four hours. In Antigravity, pass the non-null `recommended_notification_timeout_sec` from `config show --json` or a dispatch preview to background `run_command` as `NotificationTimeoutSeconds`. Auto leaves the host's behavior in effect.

```bash
codex-desktop-bridge config set --watch-timeout 7200 --notify-interval 1800 --ui-locale en
codex-desktop-bridge config unset --watch-timeout --notify-interval
```

Watch timeout accepts 60–86400 whole seconds, and the reminder interval accepts 60–14400. These settings and `ui_locale` (`auto`, `zh-CN`, or `en`) live in the Bridge runtime's `config.json`.

### Launch defaults and available models

```bash
codex-desktop-bridge config show --json
codex-desktop-bridge models --json
codex-desktop-bridge profiles --json
codex-desktop-bridge config set --model MODEL --thinking EFFORT
codex-desktop-bridge config unset --thinking
codex-desktop-bridge config set --model MODEL --unset thinking
```

Direct launches resolve each model and effort field from the CLI, Bridge defaults, then Codex. The JSON receipt gives the requested override, observed setting, and source. Add `--sync-codex-config` to `config set` when you intend to update the selected Codex home's top-level TOML defaults. The catalog runs read-only queries in a temporary working directory. Native Codex startup can initialize its own files in the selected account home.

### Subagent models

Open **Model & Workflow → Subagent models** to choose a model, an effort, or both for Planner, Coder and Reviewer. The badge counts roles with overrides. To use the CLI, replace these sample IDs with available values.

```bash
codex-desktop-bridge config set --planner-model demo-model --planner-thinking high --reviewer-thinking xhigh
codex-desktop-bridge dispatch --project PROJECT --task-text "Review changes" --mode review --reviewer-model other-model --dry-run --json
codex-desktop-bridge config set --unset planner.thinking
codex-desktop-bridge config unset --role-models
```

On a new round, `prepare-round` and `dispatch` merge each role flag over Bridge `role_models`. Unspecified values follow the profile. Use `--no-role-model-overrides` alone to suppress the group. Rounds keep their pinned values. Raw messages skip injection and reject role flags. Sync writes only the main model and effort. `config unset --all` must be used without individual flags and also clears the language.

With Codex 0.177.1+, `persistent` effort can put a turn to sleep without a normal `task_complete`. The panel and CLI warn that `bridge watch` may wait until `watch_timeout_sec`. You can still save and launch.

### Workflow profiles and dispatch previews

`bridge.py profiles --json` lists built-in and custom profiles with validation results and optional inline directives. The receipt omits full profile bodies. Discovery counts all directory entries, including non-Markdown files. It stops at the 4,097th entry or the 257th Markdown candidate and returns only built-in profiles with a warning. The same fallback applies if serialized custom rows exceed 256 KiB. The config presence check validates the file and its schema separately. The config commands can still read, change, or clear an already configured custom profile.

For a new round, `--profile NAME` takes precedence over the project default from `bind --default-profile NAME` and the Bridge-wide default from `config set --default-profile NAME`. The built-in default applies if none is set. Prepared rounds keep their pinned profile. The built-in `default` keeps the standard mode instructions. The built-in `pr-review-loop` adds an isolated worktree, independent review, and test evidence workflow. For a custom profile, save a UTF-8 Markdown file of at most 64 KiB as `$CODEX_DESKTOP_BRIDGE_HOME/profiles/NAME.md`, using the selected runtime root.

```bash
bridge prepare-round --project example-project --mode impl --profile pr-review-loop
bridge dispatch --project example-project --round-id ROUND_ID --dry-run --json
```

A prepared round keeps its profile snapshot in `round_meta.json`. Edits to a source profile apply to future rounds. `--dry-run` checks the current binding, round and quota, then shows the exact message for the preview token. An automatically selected round ID and the preview token are provisional. After reviewing the preview, run the dispatch command without `--dry-run` to send it.

A custom profile can add one leading `<!-- INLINE_DIRECTIVE: … -->` comment of at most 400 characters. See the [workflow profiles guide](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/profiles.md) for a template and preview checks.

After an interrupted watcher, run `bridge reconcile --project PROJECT --json` to identify terminated in-flight rounds and audit historical receipts against active or archived Codex rollout files. Add `--apply` with explicit project scope to settle verified in-flight rounds. Historical receipt mismatches remain audit findings.

Both `dispatch` and `dispatch --dry-run` refuse with exit `1` if the bound rollout has an active or unresolved open turn. This includes a turn Desktop resumed after a restart or a manual continuation. With `--json`, the response has reason `active_turn_in_progress`, `active_turn_*` fields, and an attach command. Use `bridge watch --project PROJECT --attach-active` to follow the existing turn, or pass `--allow-queue-while-active` to dispatch if you intend to queue behind it.

### Safety guardrails

- Bind the intended workspace and live chat before dispatch. Keep task Markdown and diagnostic output local unless you have reviewed what you intend to share.
- Use `design` and a review gate before implementation for broad changes. Require independent verification of the report and test evidence.
- Resume an uncertain dispatch by its existing round ID before considering a retry. The bridge correlates a short run token with the Desktop turn.
- Use `--rework --batch-id BATCH_ID` for automatic rework so the bridge can enforce the binding’s loop limit. Seek explicit authorization for destructive or external changes.

The [skill](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/SKILL.md) links to the handoff protocol and [recovery instructions](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/recovery.md).

### Roadmap and tests

The v2 bridge runs on macOS. Linux `inotify` pull requests are welcome.

Run tests in parallel, exercise both PATH environments, or use standard unittest discovery.

```bash
python3 -B scripts/run_tests.py
python3 -B scripts/run_tests.py --dual-env
python3 -B -m unittest discover -s tests
bash -n scripts/install.sh
```

[MIT License](https://github.com/91wan/codex-desktop-bridge/blob/main/LICENSE)

## 简体中文

[English](#english) · [独立中文版](https://github.com/91wan/codex-desktop-bridge/blob/main/README.zh-CN.md)

Codex Desktop Bridge 是 Antigravity 的原生插件，可以把任务派发给 **正在使用的 Codex Desktop 聊天**，并在 Antigravity 中审核。桥接工具通过 `codex queue` 发送简短触发消息，再用 macOS `kqueue` 监听会话日志，把关联轮次的结果交给 Antigravity 后台任务。用户可在 Desktop 界面查看执行进度，Codex 也能继续使用所绑定会话的上下文。

| 工作方式 | 任务运行位置 | 审核如何开始 |
| --- | --- | --- |
| Codex Desktop Bridge | 正在使用的 Codex Desktop 聊天 | Antigravity 收到关联轮次的完成事件 |
| 手动复制粘贴 | 操作者选中的聊天 | 操作者转发指令和结果 |
| 无界面的 `codex exec` 封装 | 终端或 CI 进程 | 封装程序收集输出和退出状态 |

### 架构

```mermaid
flowchart LR
    subgraph Control[控制面]
        A[Antigravity] --> B[桥接 CLI]
        B -->|codex queue| C[Codex Desktop 聊天]
        B -->|后台任务结果| A
    end
    subgraph Data[仓库外数据面]
        H[任务和报告 Markdown]
        S[项目状态和轮次记录]
        L[Codex 会话日志]
    end
    B --> H
    B --> S
    C --> H
    C --> L
    L -->|macOS kqueue| B
```

默认运行目录为 `~/.local/share/codex-desktop-bridge`，各项目的绑定及交接文件存放在 `projects/<project>` 下。可以通过 `CODEX_DESKTOP_BRIDGE_HOME` 或全局选项 `--bridges-dir` 指定其他 Git 工作树之外的目录。

### 30 秒安装

在 macOS 上准备 Antigravity、Codex Desktop 和 Python 3.10 或更高版本。克隆源码后运行复制安装。

```bash
git clone https://github.com/91wan/codex-desktop-bridge.git
cd codex-desktop-bridge
bash scripts/install.sh
```

默认插件目录为 `~/.gemini/config/plugins`。可以通过 `ANTIGRAVITY_PLUGINS_DIR` 或 `--plugins-dir` 修改。用 `--source` 可指定其他源码检出目录或解压后的包。

也可以直接克隆到插件目录，由 Git 管理。

```bash
plugins_dir="${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}"
mkdir -p "$plugins_dir"
git clone https://github.com/91wan/codex-desktop-bridge.git "$plugins_dir/codex-desktop-bridge"
```

开发时可在插件目标目录之外保留源码，然后运行 `bash scripts/install.sh --dev` 创建链接。从源码目录运行 `bash scripts/install.sh --uninstall` 可移除已验证的复制安装或开发链接。直接克隆的目录由 Git 管理。若安装器提示存在旧 skill，先检查并自行移出旧目录，再使用新插件。

复制升级会保留已安装清单中的 `disabled` 设置。开发链接使用所指向源码的设置，两者不同时安装器会提示。Antigravity 中已保存的插件设置优先于清单。

在 Antigravity 2.40.0+ 中，如果安装或升级到默认目录的插件已启用，`install.sh` 会自动请求热重载 `codex-desktop-bridge_defaults`。可用 `--no-refresh-mcp` 或 `CODEX_BRIDGE_NO_REFRESH_MCP=1` 跳过。自定义目录可用 `--refresh-mcp` 开启。热重载失败不影响安装。

v2.8.4 安装器支持升级从 v2.0.0 到上一版本经核验的复制安装。降级前先核验并卸载 v2.8.4，再安装旧版。随附的 Hook 模板需要在 Codex 中由操作者手动启用。[可选 PreToolUse 模板](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/templates/hooks/README.md)

安装后检查运行条件。

```bash
plugin_dir="${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}/codex-desktop-bridge"
bridge() { python3 -B "$plugin_dir/skills/codex-desktop-bridge/bridge.py" "$@"; }
bridge doctor
```

脚本可使用 `bridge doctor --json` 获取本地只读诊断结果。根据提示处理缺少的前置条件。也可在源码目录运行 `python3 -m pip install .`，在当前 Python 环境安装 `codex-desktop-bridge` 命令。

Codex 可能会压缩连续七天没有活动的会话。v2.8.4 的 `status --project NAME --json` 和 `archive --project NAME --direct` 可只读核验 `.jsonl.zst` 历史，无需先恢复明文文件。直接归档要求会话空闲。派单或实时监控前，请在 Codex Desktop 打开或继续该会话，让客户端恢复明文记录。

从 v2.3.0 起，`doctor --json` 会给出选用的 CLI 来源和版本，并提示压缩或分页历史。`status --json` 会显示已绑定的 rollout 是否可观测。新轮次结果可包含终态错误归因及从日志观测到的 token 用量。参见 [v2.3.0 发行说明](https://github.com/91wan/codex-desktop-bridge/blob/main/CHANGELOG.md#v230)。

### 快速上手

打开 Antigravity 聊天，直接用自然语言提出请求。

> 你来负责架构设计和审核，在 Codex 的 `<项目名>` 项目下新建一个 Codex Desktop 任务，并推进实现和审核。

Antigravity 会检查就绪状态，创建并绑定 Desktop 聊天、派发 Markdown 交接任务、通过 `kqueue` 等待完成，再审查代码差异。需要操作命令行时，可按下方步骤执行。

1. 用 `projects` 查找 Desktop 项目 ID，然后用 `--direct` 建聊并绑定。就绪的本机 Desktop 会在后台加载新聊天，省去 launcher 和手动发送确认消息。一次 macOS 实测约 1.5 秒。

    ```bash
    bridge projects --json
    bridge new-task --codex-project-id PROJECT_ID --project example-project --direct --json
    ```

    项目有多个根目录时，用 `--root PATH` 选择已登记的根。也可以用 `--cwd PATH` 选择现有目录。省略 `--title` 且 Codex 尚未将聊天写入磁盘时，桥接可用默认标题 `New chat` 完成绑定，无需模型回合。若收到 `bound_pending_activation`，打开回执中的现有聊天链接，并运行 `bridge status --project example-project --json` 检查状态，后续沿用同一聊天。

    直连创建可能附带 `workspace_has_active_sibling_turn` 提醒。`active_sibling_projects` 列出核实有活动轮次的关联绑定及跟踪命令。同一工作区根下仍支持多个聊天及 worktree 并行。

    指定模型或 Codex 选定推理档位时，direct 会先检查设置是否已持久化，必要时通过 `thread/unsubscribe` 和 `thread/resume` 在激活前保存。激活后，桥接会读回聊天目录库和 rollout。通过回执中的 `model`、`reasoning_effort` 和 `warnings` 核对实际设置。出现 `desktop_reasoning_effort_mismatch` 或 `desktop_model_mismatch` 时，回执会返回读到的值，并在 `requested_*` 中保留原选项。读回告警仍保留成功的绑定。

    预检确认直连不可用且尚未提交建聊时，可用独立的轻量 launcher。该启动聊天的 writer 要活跃，轮次已收尾，队列为空。

    ```bash
    bridge status --all
    bridge new-task --codex-project-id PROJECT_ID --project example-project --via existing-launcher --json
    ```

    Launcher 派发结果不明确时，沿用原选择参数并加 `--resume-relay`。若提交前两条路径均不可用，可用 Desktop 链接进行引导式绑定。

    ```bash
    bridge new-task --codex-project-id PROJECT_ID --project example-project --wait
    ```

    打开命令显示的链接，在 Codex Desktop 核对工作目录，并将预填的确认文本作为首条消息发送。可加 `--open` 直接唤起 Desktop，或省略 `--wait` 以获取链接和稍后核验绑定所需的信息。

    如需绑定已有会话，在其工作目录内运行下列命令，并把 `THREAD_ID` 换成 `list` 返回的会话 ID。

    ```bash
    repo="$PWD"
    bridge list --cwd "$repo"
    bridge bind --project example-project --thread THREAD_ID --repo "$repo"
    ```

    超时恢复及共用根目录的处理见[交接协议](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/protocol.md)。

2. 创建轮次，将目标、范围和验收条件写入返回的 `task_path`。

    ```bash
    bridge prepare-round --project example-project --mode impl
    ```

3. 使用 `prepare-round` 返回的轮次 ID 派发。在 Antigravity 中，将 `dispatch` 作为后台任务运行，收到完成通知后继续审核。验收前核对交付报告、实际改动和测试结果。

    ```bash
    bridge dispatch --project example-project --round-id ROUND_ID
    ```

4. 用 `watch` 监听从 Desktop 发出的工作。手动点击 *Keep going* 后，如果新轮次已经在运行，先查实时状态，再续接最新的未结束轮次。桥接派发中断后，按原轮次 ID 恢复监听。

    ```bash
    bridge watch --project example-project
    bridge status --project example-project --json
    bridge watch --project example-project --attach-active --json
    bridge watch --project example-project --resume-inflight --round-id ROUND_ID
    ```

    遇到 `task_error`（退出码 `8`，包括 `cyber_policy`）或 `turn_aborted`（退出码 `4`）后，若准备归档或新建来替换聊天，先查实时状态。若 `active_turn_count > 0`，查看 `active_turn_trigger` 并跟踪原聊天的活动轮次。在 Desktop 继续工作前，先处理策略问题。
    若 `turn_aborted` 后的实时状态显示 `active_turn_count == 0`，暂停自动重试和替换聊天，等待用户确认。

    从 Antigravity 运行 `dispatch` 或 `watch` 并进入等待后，侧栏标题显示 🟢。成功或主动取消时清除徽标，出错或超时显示 🔴。可用 `--no-sidebar-badge` 或 `CODEX_BRIDGE_SIDEBAR_BADGE=0` 关闭标题更新。

5. 用户要求归档轮次已收尾且队列为空的 Desktop 聊天时，优先用直连归档。Writer 空闲时走 app server 快速路径。Writer 活跃时，桥接先核实 rollout 中没有未结束的轮次，再向目标聊天排入一条自归档请求。轮次正在运行或 rollout 无法核实时会拒绝自归档。使用独立 launcher 时，目标 writer 必须空闲。归档成功后解除绑定并保留轮次历史。

    ```bash
    bridge archive --project example-project --direct --json
    # 或用独立 launcher
    bridge archive --project example-project --via existing-launcher --json
    ```

    创建替代聊天前，确认归档退出码为 `0`，且回执显示目标聊天为 `archived`。若用 shell 串联命令，需用 `&&` 或 `set -e` 在失败时停止，并在 new-task 前检查归档回执。若直连归档返回 `turn_in_progress`，查看 `active_turn_*` 字段并运行 `attach_command` 跟踪现有轮次。

    Codex 的原生归档请求可能一并归档目标派生的聊天。发送前，桥接会检查同一运行目录和 Codex 主目录中的派生聊天是否已有独立绑定。轮次和队列检查只反映检查时的状态。从最后一次检查到入队之间，仍可通过 Desktop 或其他 CLI 在目标聊天中启动任务。从发起自归档到结果明确前，请勿向目标聊天发送其他消息或任务。自归档执行期间请勿绑定这些派生聊天。直连回执中的 `archive_path` 标明所走路径，自归档会附带 `request_id`。若返回 `recovery_required`，排队的请求仍可能执行。结果未明时，请勿重发请求或绑定派生聊天。确认目标已归档且 writer 空闲后，可再次运行直连归档来解除本地绑定。Launcher 归档结果不明确时，沿用原选择参数并加 `--resume-relay`。只需解除已收尾项目的绑定时，可用 `unbind`。先用 `gc` 预览，再决定是否应用。

    ```bash
    bridge unbind --project example-project
    bridge gc --project example-project --older-than-days 30
    ```

### 清理本地项目

`bridge.py prune` 默认只预览已解绑、已收尾且超过保留期的本地项目目录。保留期从最近一次活动算起，`--older-than-days` 默认 14 天，可设为 0。先检查预览结果，再用 `--apply` 配合 `--project NAME` 或 `--all` 永久删除目录及其中的任务、报告和归档轮次。此操作不删除 Desktop 聊天。

```bash
bridge prune --older-than-days 14 --json
bridge prune --project example-project --older-than-days 14 --apply
bridge prune --all --include-hook-state --json
```

`--include-hook-state` 同时检查全局 Reviewer 计数器，不能与 `--project` 合用。应用时只删除过期的计数文件，保留锁文件。

### 问题卡片

`dispatch` 和 `watch` 发现正在观察的轮次有待回答的问题时，以退出码 `9` 暂停，侧栏显示 🟡，并保留在途轮次和检查点。用 `status --project PROJECT --json` 查看 `pending_questions`。

异步问题可用 `answer-question --project PROJECT --call-id CALL_ID --answer TEXT --watch --json` 提交回答。同一卡片有多项要回答时，可重复使用 `--answer-item INDEX=TEXT`，也可传入 `--answers-json '[{"question_index":0,"answer":"同意"},{"question_index":1,"answer":"选项 B"}]'`。多问题卡片的 `question_pending.answer_command` 会为每项生成一个参数。可以只回答部分题目，首次接受提交后即视为该 call 已处理。

启用并信任选配的 `PostToolUse` hook 后，可在当前轮次内交付回答。要在当前轮次内交付多项回答，请按安装说明升级单独复制的 `question_reply.py`。旧 hook 遇到多项回答时，Bridge 会返回 `active_turn_file_only`。当 `delivery_mode` 为 `active_turn_hook` 时，Antigravity 应立即告知用户，Bridge 已把回答注入正在运行的轮次。如果 Desktop 仍显示问题卡片，请不要点选项或 **Send**。可以等轮次结束，或点击 **Skip** 或 **×** 关闭卡片。阻塞式问题请在 Desktop 回答，再按回执中的命令继续观察。[可选问题回复 hook](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/templates/hooks/README.md#optional-posttooluse-question-reply)

### Reviewer 循环防护

使用原生 Multi-Agent v2（MAv2）时，调用 `spawn_agent`，用 `task_name` 标明角色（如 `reviewer_1`），用 `fork_turns="none"` 启动独立上下文，并传入选定的 `model` 和 `reasoning_effort`。可用 `list_agents` 查看状态、`send_message` 传递消息、`followup_task` 追加任务、`interrupt_agent` 中断子代理。MAv1 继续在首行写 `[ROLE: REVIEWER]` 或相应的 Planner、Coder 标签。遥测和退出码 10 的上限检查优先采用首行标签。文本为空或没有标签时，按 `agent_path` 末段识别角色，`coder_reviewer` 计入 Reviewer。

直建功能就绪且 CLI 列出 `multi_agent_v2` 时，`doctor --json` 会提供 `direct_multi_agent_v2` 提示，不影响就绪判断。出现警告时，`new-task --direct` 创建的零轮次会话可能使用 MAv1。如需启用 v2，请手动在 `~/.codex/config.toml` 的 `[features]` 下设置 `multi_agent_v2 = true`。

Bridge 监控上限默认关闭。可在 `dispatch`、`watch` 或 `answer-question --watch` 加 `--max-reviewers N`，仅覆盖本次运行。用 `--no-loop-guard` 或 `--max-reviewers 0` 临时关闭。用 `config set --max-reviewers N` 或面板的 **Reviewer 上限** 设置 1–20 的 Bridge 默认值。该设置只保存在 Bridge 中。

核实的活动 turn 超出上限时，watcher 返回 `loop_limit_exceeded`（退出码 10，🟡），保留原轮次。Desktop turn 可能仍在运行。用收据的 `resume_watch_command` 和 [Desktop Stop 接手步骤](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/recovery.md#take-over-after-a-reviewer-limit-pause) 处理。可核实作用域时，单项目状态和新结算收据含只读的 `subagent_telemetry`。

可选的[可信 PreToolUse 配额](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/templates/hooks/README.md#reviewer-quota)会在同一 turn 中拦截超额的带标签 Reviewer 调用。Hook 配额、watcher 上限和批次返工限制分别设置。

### Antigravity 中的 Codex 默认设置面板

使用 Antigravity App v2.34.0 或更高版本，在右侧面板的 Plugins 菜单打开 **Codex Defaults**，或在左侧栏的 Plugins 打开全页视图 **Codex Bridge**。在会话中调用 `open_codex_defaults` 也可打开右侧面板。编辑模型、推理强度、工作流配置和后台监控时间后，点击 **保存默认设置**。如需将模型和推理强度同步至 Codex TOML，请主动勾选。侧栏和全页视图均可通过 **中 | EN** 即时切换并保存语言，同时保留表单中的编辑内容。未指定语言时，面板优先跟随宿主语言，其次跟随浏览器语言。确认 **重置覆盖项** 会清除所有 Bridge 覆盖项，并保留面板语言和 Codex TOML。

升级后如出现重载提示，请在插件管理页关闭再重新开启 `codex-desktop-bridge`，或重启 Antigravity，然后刷新面板。提示期间暂停编辑，切换语言仅对当前面板生效。

Antigravity App 对会话模型隐藏仅供面板调用的工具。刷新、保存、重置和语言切换直接调用 Bridge，无需消耗模型轮次。宿主支持时，**Share Summary with Chat** 可将当前生效默认值的来源加入会话。Antigravity CLI 将同一 MCP 服务器的工具作为纯文本工具使用，忽略仅供面板使用的可见性标记，且不显示可视化面板。[Antigravity MCP Apps 官方文档](https://antigravity.google/docs/mcp-apps/)

面板将每次 Bridge 子进程的标准输出限制在 512 KiB。配置列表响应超限时，面板显示警告，其他默认值仍可用。模型目录响应超限时，面板会提示无法核实默认值。工具结果达到 1 MiB 时会返回简短错误，可先刷新再继续修改。

已打包面板运行时需要 Python 3.10+ 和宿主内的浏览视图。Node.js 仅用于重建单文件 HTML。在仓库根目录运行以下命令。

```bash
npm ci --prefix mcp/ui
node mcp/ui/build.mjs
node mcp/ui/build.mjs --check
```

### 后台监控默认值

`dispatch`、`watch` 和 `answer-question --watch` 依次采用显式 `--timeout`、Bridge 配置中的监控超时和内置的四小时默认值。在 Antigravity 中，若 `config show --json` 或派发预览返回的 `recommended_notification_timeout_sec` 有值，将其作为后台 `run_command` 的 `NotificationTimeoutSeconds`。选择自动时沿用宿主行为。

```bash
codex-desktop-bridge config set --watch-timeout 7200 --notify-interval 1800 --ui-locale zh-CN
codex-desktop-bridge config unset --watch-timeout --notify-interval
```

监控超时支持 60–86400 整秒，提醒间隔支持 60–14400 整秒。这两项及 `ui_locale`（`auto`、`zh-CN` 或 `en`）均保存在 Bridge 运行目录的 `config.json`。

### 启动默认值与模型列表

```bash
codex-desktop-bridge config show --json
codex-desktop-bridge models --json
codex-desktop-bridge profiles --json
codex-desktop-bridge config set --model MODEL --thinking EFFORT
codex-desktop-bridge config unset --thinking
codex-desktop-bridge config set --model MODEL --unset thinking
```

直接创建聊天时，模型和推理强度分别按命令行参数、Bridge 默认值、Codex 默认值的顺序确定。JSON 回执提供请求值、实测值和来源。需要写回所选 Codex 主目录的 TOML 顶层默认值时，给 `config set` 加 `--sync-codex-config`。模型目录在临时工作目录中执行只读查询。Codex 启动时可能在所选账户目录中初始化自己的文件。

### 子代理模型

在 **模型与工作流 → 子代理模型** 中，可分别为 Planner、Coder、Reviewer 设置模型或推理强度，也可同时设置两项。徽标显示已覆盖的角色数。命令行示例中的模型 ID 请替换为实际可用值。

```bash
codex-desktop-bridge config set --planner-model demo-model --planner-thinking high --reviewer-thinking xhigh
codex-desktop-bridge dispatch --project PROJECT --task-text "审查变更" --mode review --reviewer-model other-model --dry-run --json
codex-desktop-bridge config set --unset planner.thinking
codex-desktop-bridge config unset --role-models
```

新轮次中，`prepare-round` 和 `dispatch` 的角色参数逐项覆盖 Bridge 的 `role_models`，其余未设置项跟随工作流。单独使用 `--no-role-model-overrides` 可停用整组覆盖。已准备的轮次沿用锁定值。`--raw-message` 保留原文，不能和角色参数一起使用。同步只写入主模型及其推理强度。`config unset --all` 会同时清除语言偏好，不能与单项清除参数混用。

Codex 0.177.1 及以上版本中，`persistent` 推理强度可能让任务进入休眠，未发出常规 `task_complete`。面板与命令行会提示 `bridge watch` 可能一直等到 `watch_timeout_sec` 超时，仍可保存和启动。

### 工作流配置与派发预览

`bridge.py profiles --json` 列出内置和自定义工作流配置、校验结果及可选的单行指令。回执会省略配置正文。发现过程统计目录中的所有条目，包括非 Markdown 文件。遇到第 4,097 个目录条目或第 257 个 Markdown 候选时，立即停止，仅返回内置配置并给出警告。自定义条目的序列化体积超过 256 KiB 时也采用同样的处理方式。配置文件存在性检查单独验证文件及其结构。配置命令仍可读取、更换或清除已选用的自定义配置。

新轮次依次采用 `--profile NAME`、`bind --default-profile NAME` 设置的项目默认值、`config set --default-profile NAME` 设置的 Bridge 全局默认值及内置默认值。已准备的轮次继续使用已固定的配置。内置 `default` 沿用标准模式指令，`pr-review-loop` 提供隔离工作树、独立审查和测试证据的流程。自定义配置用 UTF-8 Markdown 编写，最大 64 KiB，保存在所选运行目录的 `$CODEX_DESKTOP_BRIDGE_HOME/profiles/NAME.md`。

```bash
bridge prepare-round --project example-project --mode impl --profile pr-review-loop
bridge dispatch --project example-project --round-id ROUND_ID --dry-run --json
```

已准备轮次的工作流快照保存在 `round_meta.json`，修改配置原件会影响之后的轮次。`--dry-run` 核对当前绑定、轮次和配额，再显示该预览令牌对应的实际消息文本。自动选出的轮次 ID 和预览令牌都是暂定值。确认预览后，去掉 `--dry-run` 即可派发。

自定义工作流可在 Markdown 开头的注释区添加一行 `<!-- INLINE_DIRECTIVE: … -->`，最多 400 字符。模板和预览验证方法见[工作流配置指南](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/profiles.md)。

监听中断后，用 `bridge reconcile --project PROJECT --json` 查找已结束但仍在途的轮次，并对照活动或已归档的 Codex rollout 核验历史结果。确认要结算时，带上明确的项目范围和 `--apply`。结算只处理能验证归属及终态的在途轮次，并保留历史结果中的差异记录。

如果绑定的 rollout 中有活动轮次，或仍有未判明是否结束的轮次，`dispatch` 与 `dispatch --dry-run` 默认返回退出码 `1`。Desktop 重启后自动续跑或手动继续都可能触发此保护。`--json` 会返回原因 `active_turn_in_progress`、`active_turn_*` 字段和接管命令。用 `bridge watch --project PROJECT --attach-active` 跟踪当前轮次。确需在其后排队时，给 `dispatch` 加上 `--allow-queue-while-active`。

### 安全边界

- 派发前核对绑定的工作区和聊天。任务 Markdown 和诊断输出默认留在本机，分享前先检查内容。
- 大范围改动先走 `design` 并审核方案，再派发实施。独立核验报告和测试证据。
- 派发结果不确定时按原轮次 ID 恢复检查，再决定是否重试。桥接工具使用短令牌关联 Desktop 中的执行轮次。
- 自动返工时使用 `--rework --batch-id BATCH_ID`，让桥接工具执行该绑定的返工轮次上限。破坏性操作或外部写入须明确授权。

[Skill 指南](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/SKILL.md)提供交接协议和[故障恢复说明](https://github.com/91wan/codex-desktop-bridge/blob/main/skills/codex-desktop-bridge/references/recovery.md)。

### 路线图与测试

v2 桥接功能支持 macOS，欢迎提交 Linux `inotify` 支持的 PR。

可并行运行测试、依次验证无 Codex 和常规 PATH 环境，或使用 unittest 的标准测试发现命令。

```bash
python3 -B scripts/run_tests.py
python3 -B scripts/run_tests.py --dual-env
python3 -B -m unittest discover -s tests
bash -n scripts/install.sh
```

[MIT 许可证](https://github.com/91wan/codex-desktop-bridge/blob/main/LICENSE)
