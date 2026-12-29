# Handoff protocol

Use the CLI next to the loaded skill. The external runtime root defaults to `~/.local/share/codex-desktop-bridge`. After `prepare-round`, use the returned paths for the task and report. The target Git repository stays available for implementation and independent review.

## Inspect models and manage defaults

```text
config show [--json]
config set [--model MODEL] [--thinking EFFORT] [--default-profile NAME]
  [--watch-timeout SEC] [--notify-interval SEC] [--ui-locale auto|zh-CN|en]
  [--max-reviewers N] [--ROLE-model MODEL] [--ROLE-thinking EFFORT]
  [--unset FIELD ...] [--sync-codex-config] [--json]
config unset [--model] [--thinking] [--default-profile] [--watch-timeout] [--notify-interval] [--ui-locale]
  [--max-reviewers] [--ROLE-model] [--ROLE-thinking] [--role-models] [--json]
config unset --all [--json]
models [--timeout SEC] [--include-hidden] [--json]
```

Bridge stores overrides in `config.json` under the selected external runtime root. A missing file means no stored settings. Reads require a regular single-link file, mode `0600`, at most 16 KiB, and a strict UTF-8 JSON object with only `model`, `thinking`, `default_profile`, `watch_timeout_sec`, `notify_interval_sec`, `max_reviewers_per_round`, `role_models`, and `ui_locale`. Model IDs have up to 128 ASCII characters, and effort IDs have up to 64. Each starts with a letter or digit and can include dots, underscores, and hyphens. Profiles follow the rules below.

Bridge accepts integer `watch_timeout_sec` from 60 to 86400 (default 14400) and integer `notify_interval_sec` from 60 to 14400 (default Auto). The panel reads `ui_locale` as `auto`, `zh-CN`, or `en`. Automatic language follows the host locale, then the browser language, then English. The panel's **Reset Overrides** clears launch, profile, monitoring and role overrides and keeps `ui_locale` under the same config lock.

`config show --json` and `models --json` report the stored Bridge values, Codex model and effort, effective defaults, and per-field sources. `config show --json` also reports `recommended_notification_timeout_sec`, the reminder interval in seconds or null for Auto. An unavailable Codex probe leaves the Codex values null and preserves the successful Bridge receipt. `config set` and `config unset` use a runtime config lock and atomic replacement. Clearing the last field removes the file under the same lock. After an unconfirmed directory sync, repeat the same update to verify durability. Sync is opt-in through `config set --sync-codex-config`. It requires and applies one or both stored main launch overrides to the root `model` and `model_reasoning_effort` in the selected Codex home's `config.toml`. The Codex home must already be a directory. Sync refuses linked or special files, inputs over 1 MiB, invalid TOML, and existing target values that cannot be safely replaced. It preserves the existing mode, using `0600` for a new file.

Replace `ROLE` with `planner`, `coder` or `reviewer`. A sparse `role_models` object stores only populated roles and valid `model` or `thinking` IDs. Use repeatable `config set --unset` targets such as `role_models`, `planner` or `planner.thinking`. Setting and clearing the same leaf conflicts. Use `config unset --role-models` for the group or `config unset --all` alone to include language. Role settings stay out of TOML.

Stored and effective defaults in receipts expand all three roles and both fields, using null for absent leaves. The group source is `bridge_config` or `default`. The panel submits only changed leaves to `app_update_defaults`. Null clears a group, role or leaf, and an empty string clears a leaf.

`persistent_reasoning_effort` warns that persistent/sleeping turns may omit `task_complete`, leaving `bridge watch` waiting until `watch_timeout_sec`. Show checks effective settings. Set, prepare and preview check the stored main effort offline plus stored or resolved roles. Each warning includes `code`, `scopes` and `detail`. Direct creation checks final observed effort and reports the string code. The advisory never blocks saving or launching.

`models` starts a short-lived app-server in an empty temporary working directory with plugins disabled and project trust suppressed. It issues read-only RPCs with the selected Codex account home and sends no thread or turn requests. Codex startup can initialize or update its own files in that home, such as SQLite stores, an installation ID, and system skills. The catalog uses one five-second default budget, follows up to 20 pages, and filters hidden models unless requested. The configuration read gets up to three seconds within that budget. A successful catalog remains available with a warning if the defaults read fails. `models` exits 0 on success, 1 when unavailable, 2 for argument errors, and 130 on interruption. A configured model absent from the visible catalog leaves the rows without a default badge. A configured effort becomes the displayed default on the selected row only when that row advertises the effort.

## Find a Desktop Project and bind a new chat

`projects --json` reads the Desktop Project catalog from a private, read-only Codex state snapshot. It retains Projects with duplicate names and lists missing roots. Active thread counts include top-level, unarchived sessions from recognized Desktop sources. A recorded Project ID determines membership. When the ID is null or the column is unavailable, the count uses the session's canonical working directory.

Select a Project by exact name with `--codex-project` or by ID with `--codex-project-id`. Use the ID when names repeat and specify `--root PATH` when the Project lists multiple roots. Use `--cwd PATH` to select an existing directory directly. Desktop may ask to register an unfamiliar directory.

### Create or archive directly

```text
new-task (--codex-project NAME | --codex-project-id ID | --cwd PATH) --project PROJECT --direct
  [--root PATH] [--model MODEL] [--thinking EFFORT] [--title TITLE] [--timeout SECONDS] [--json]
archive --project PROJECT --direct [--timeout SECONDS] [--json]
```

Use the local Desktop Codex home. Direct creation and the idle-writer archive path use a CLI whose `app-server --help` exposes `--stdio`. Direct creation also requires a verified Desktop bundle. Use `doctor --json` to check `ready_for.direct_new_task`. On the app-server routes, the bridge checks that the server has opened the same default state database the bridge reads before sending a change. The direct deadline defaults to 30 seconds. Select one creation route. `--direct` excludes the launcher, guided-open, wait, and attachment options.

The short-lived direct server uses `--disable plugins app-server --stdio`. The flag applies to this process. Approval policy and sandbox settings inherit the effective Codex configuration. Queue, launcher relay and CLI help calls keep their usual arguments. A startup failure or stdout EOF before the first business request can return `app_server_startup_failed`. For an uncertain native request, use the receipt's recovery instructions.

Single-project `status --json` reports `direct_archive_eligible` and either `direct_archive_path` (`already_archived`, `app_server` or `self_archive`) or `direct_archive_block_reason`. These read-only checks describe the observed state. The archive command revalidates under its operation locks and checks native CLI capabilities as needed. With `status --all`, all three fields are `null`.

Direct creation starts a native thread without starting a model turn. The app server uses the local Codex configuration and can record project trust when its effective permissions already allow writing in the workspace. The bridge resolves model and reasoning effort independently from CLI flags, Bridge overrides, then native Codex defaults. It sends the resolved overrides on `thread/start` and verifies the start response. With no override for a field, Codex selects it natively. Use a single-line `--title` with no surrounding whitespace so Codex can store it exactly. If you omit the title, a new unnamed thread that has yet to be written to disk can receive the default title `New chat`. The bridge verifies any applied title along with the new UUID, workspace, and rollout through local readback, saves the binding, and opens the same thread URL in Desktop with `open -g`. Exit 0 and `activation: active` mean the Desktop writer was confirmed. Exit 3 with `bound_pending_activation` retains the binding to the same UUID. See [recovery](recovery.md) for pending activation and uncertain creation.

The direct receipt's `settings.requested` contains the overrides sent to Codex, with null for native selection. `settings.effective` reflects the observed settings. `settings.source` records `cli`, `bridge_config`, or `codex_config` for each field and retains that source if Desktop readback differs. The existing top-level model, effort, warning, and mismatch fields keep their previous semantics.

After binding and the activation attempt, a bounded read-only scan can add `workspace_has_active_sibling_turn` to `warnings` and include `active_sibling_projects`. Each entry contains `project`, `thread_id`, `active_turn_count`, `active_turn_id`, `active_turn_started_at`, `active_turn_trigger`, and `attach_command`. The list is sorted by project and capped at 16. The advisory preserves the creation status and exit code, so parallel chats and worktrees on the same root remain supported. The field appears only when the scan verifies at least one active sibling in the same Codex home and workspace.

Direct archive requires a known binding with settled rounds and a readable empty queue. An idle writer uses app-server `thread/archive`. An active writer uses `codex queue` once in the exact target chat after the bridge verifies a complete, turn-idle rollout. An open turn, unreadable rollout, or unknown writer blocks the request. A target already verified as archived and idle can clear its local binding using readback. All three routes preserve round history and report `archive_path` as `app_server`, `self_archive`, or `already_archived`.

A verified open turn on the direct self-archive path returns exit `1` with `status: rejected`, `reason: turn_in_progress`, a `detail` message, `active_turn_count`, the latest open turn's `active_turn_id`, `active_turn_started_at`, `active_turn_trigger`, and an `attach_command`. Unavailable turn fields are `null`. Use the attach command to observe the existing turn. Live status reports `direct_archive_eligible: false` and `direct_archive_block_reason: turn_in_progress` for this condition. [Recovery guardrails](recovery.md#recover-a-direct-desktop-operation)

The native archive can include spawned descendants. Before sending, the bridge checks for separate descendant bindings in the same runtime and Codex home. Self-archive holds the namespace through this check and CLI launch, then releases it while keeping the project locked until readback and publication finish. Leave descendants unbound until the outcome is known.

The Desktop turn and queue checks are snapshots. A user in Desktop or another CLI can start work in the target chat between the final observation and queue admission. From invocation until the result is known, avoid sending anything else to the target.

The self-archive prompt includes a `request_id` and calls the native archive tool once. Desktop may interrupt that turn. The bridge clears the binding after it confirms integer `archived=1` and a non-null `archived_at` in the pinned SQLite row, the exact relocated rollout with the active file gone, and an idle writer. See [recovery](recovery.md) after a timeout or uncertain outcome.

### Create or archive through a Desktop launcher

```text
new-task (--codex-project NAME | --codex-project-id ID) --project PROJECT --via LAUNCHER
  [--root PATH] [--model MODEL] [--thinking EFFORT] [--title TITLE] [--timeout SECONDS] [--json]
new-task (--codex-project NAME | --codex-project-id ID) --project PROJECT --via LAUNCHER
  --resume-relay [--root PATH] [--timeout SECONDS] [--json]
archive --project PROJECT --via LAUNCHER [--resume-relay] [--timeout SECONDS] [--json]
```

Use `--via` as the alternative when the direct route is unavailable before submission. Choose a dedicated, lightweight launcher with an existing binding in the same bridge runtime and default local Desktop Codex home. A new submission requires a verified active Desktop writer, a unique launcher binding, settled rounds, and a readable empty queue. The target for creation must be a saved single-root Project with unique ownership of the canonical root. The launcher resolves that same root in the local native catalog, using the native project ID there. For `--via`, omit `--cwd`, `--open`, and `--wait`. `--root` checks the selected Project's single root.

An optional model ID starts with a letter or digit and continues with letters, digits, dots, underscores, or hyphens. Thinking accepts `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, or `ultra`. Use a nonempty, single-line title free of control characters. Desktop determines available combinations and normalizes titles. The bridge verifies explicit settings before binding. Omitted settings use Desktop defaults. A positive finite `--timeout` shares one deadline across submission, watching, and readback, with a 180-second default. A resume uses the saved request and can use a fresh observation budget.

The bridge reserves a dedicated launcher round and queues one task without `--resume`. That round runs the fixed native operation for the exact target. The bridge validates the original launcher execution and report against the same round. Creation also requires the exact native prompt in the child rollout, a fresh local Desktop row, unique matching evidence across candidates, and the requested settings. When the verified launcher result precedes the child’s SQLite or rollout records, the bridge waits for those records within the same deadline. Binding succeeds after the native evidence is verified and committed to the target slot.

`archive` requires a settled bound target with an idle writer and a readable empty queue. Use a distinct launcher and target. An archive requests `archived=true` in Desktop. The bridge verifies that the exact target row stores the integer `1` for `archived`, then clears the active binding and preserves the round history. A settled target already verified as archived can clear its binding idempotently. For a timeout or an uncertain outcome, follow the [recovery instructions](recovery.md).

Threads created directly are eligible existing bindings. The launcher and Desktop-link routes retain their own proofs for newly created threads.

### Create with the Desktop link

Without `--direct` or `--via`, `new-task` returns a `codex://` link, a confirmation prompt, a `request_id` and `requested_at_ms`. Use the prompt as the first message in the new chat. `--open` launches the link in the verified local Desktop app using the default Desktop Codex home. `--wait` observes local changes with kqueue and waits up to 180 seconds by default. Set `--timeout SECONDS` with `--wait` to change the deadline. With JSON output, the wait prints the initial link guidance to stderr and the final result to stdout. Formal work starts with a Markdown handoff after binding.

Automatic binding checks the new chat's UUID, Desktop provenance, exact working directory, and matching first-message nonce in Codex state and the rollout log. With a Project selector, a recorded Project ID must match. A null ID allows binding when the selected root belongs to exactly one Project. For Projects that share a root and whose chats lack a recorded Project ID, verify the intended chat manually. An existing binding can be reused with the same thread, workspace and Codex home after its rounds settle.

After a timeout (exit 3), find the chat's UUID and repeat the original target and root options with `--attach-thread UUID --request-id REQUEST_ID --created-after REQUESTED_AT_MS`. If proof is insufficient, confirm the chat and directory in Desktop and use `bind --project PROJECT --thread UUID --repo PATH`.

## Prune local runtime data

`prune [--project NAME | --all] [--older-than-days DAYS] [--include-hook-state] [--apply] [--json]` previews by default. Applying requires an explicit scope. Only settled, unbound projects with no relay claims qualify. The retention period defaults to 14 days and accepts 0. Activity includes state and result timestamps and tree modification times. Hook state is global, so omit `--project` to include it. The bridge preserves all hook lock files.

Batch prune reads sibling relay claims once. An unreadable state blocks the batch. Applying holds the namespace lock from that scan through deletion and tries each project lock without waiting. Preview creates no locks.

JSON lists `projects` and `hook_state` with `candidate`, `pruned`, `skipped`, `busy` or `blocked` status. `reclaimed_bytes` totals verified file sizes, projected during dry-run. Busy or blocked entries give exit 1. Applying permanently removes eligible local files, including archived rounds.

## Verify rollout storage

`doctor --json` reports `plugin_version`, the root config's `default_model`, and the CLI selected for this invocation. `selected_cli_source` is `desktop_bundle`, `env`, `path`, or `null`. `selected_cli_version` is the parsed version including its prerelease suffix, or `null`. `ready_for.direct_self_archive` reports host, runtime, queue and catalog schema readiness.

The `rollout` checks report scoped evidence from the selected CLI's isolated feature list and root configuration, a bounded sample of rollout paths, and the headers of local paginated history artifacts. Their IDs are `rollout_storage_features`, `compressed_rollout_artifacts`, and `paginated_thread_history`. These diagnostics leave `ready_for` and the doctor exit code unchanged.

Codex may compress chats after seven days of inactivity. Doctor samples up to 32 recent unarchived threads from the same state snapshot. Age uses activity time, falling back to file modification time. The directory scan also checks recent files by modification time. Archived compression, cold files and readable plaintext twins are informational. Incomplete scans and hot or age-unverified compressed-only files warn. With paginated artifacts, `paginated_with_plaintext` requires verified local storage, disabled storage features, at least one readable plaintext rollout and no missing or hot compressed-only entries in the sample.

Single-project `status --json` reports `rollout_observation` for the bound thread. The object includes `backend`, `state`, `reason`, `detail`, and `hint`. It is `null` for an unbound project and for `status --all`. `rollout_exists` and `rollout_size_bytes` describe the recorded path. Active turn fields require readable history.

| State | Meaning |
| --- | --- |
| `plain` | The bound plaintext rollout is observable. |
| `plain_with_compressed_twin` | The same-name plaintext has a matching legacy session header and proves the required range. When the compressed twin is nonempty, the plaintext must be strictly newer. |
| `paginated_with_plaintext` | The thread uses paginated history and has a verified plaintext rollout with a matching session header. The same freshness and range checks apply when a compressed twin exists. |
| `compressed_readonly` | A verified `.jsonl.zst` snapshot is readable with `backend: "zstd_jsonl"`. |
| `compressed_only` | A compressed rollout cannot be verified or the requested operation requires plaintext. |
| `mixed_history` | The plaintext twin lacks the required freshness, identity or range proof. |
| `paginated_only` | The catalog confirms paginated history for the thread and no plaintext or compressed rollout was found. |
| `unavailable` | The bound rollout is missing, unsafe or cannot be verified. |

Plaintext states use `backend: "plaintext_jsonl"`. When plaintext is absent, single-project status, idle `archive --direct` and settled receipt audits can read a verified compressed snapshot. The bridge passes an open descriptor to Python's `compression.zstd` or the local `zstd` executable. Decoding uses an unlinked temporary file, a five-second deadline or the remaining operation budget, and a 128 MiB output limit. It leaves the original under Desktop control.

Open or continue a compressed chat in Desktop to restore plaintext before dispatch, live watch or relay. Dispatch checks the format before reservation and before queueing, including dry run, asynchronous queueing and resume. The queue-behind-active option only relaxes the active-turn rule. Launcher relay checks its rollout and the bound archive target before claim and queue. Direct operations verify the exact UUID's history before using it as creation or archival evidence.

For paginated plaintext, the bridge can match the first-line run marker on an `item_completed` event with a `UserMessage`. The event's turn ID supplies keyed evidence when its paired user response record has no turn ID. A copied cursor that needs evidence of a known turn requires a matching keyed marker or an explicit terminal event for that turn. The follower prefers an explicit terminal and verifies the evidence record in order before using an anonymous abort or saving a checkpoint.

On a format refusal, dispatch JSON returns `status: "rejected"` and watch JSON returns `status: "error"`, with `reason`, `detail`, and `hint` and exit 1. A format error during observation leaves the original in-flight attempt available for recovery. Settled results and compatible terminal checkpoints can resolve from their original evidence. See [rollout recovery](recovery.md#recover-rollout-observation).

## Allocate and dispatch

| Mode | Use | Delivery |
| --- | --- | --- |
| `design` | Significant architecture, cross-module work, or migration | Design report with alternatives, constraints, and verification plan |
| `impl` | Scoped implementation, or work against an approved design | Implementation, test evidence, and a report |
| `review` | Independent review of an exact worktree or candidate | Review report with findings and supporting evidence |
| `custom` | Another authorized handoff with explicit scope | Deliverables described in the task |

For significant changes, approve the plan and reference its report in a separate implementation round. For every mode, state the target, permissions, deliverables, and verification commands in `task.md`. Use `--batch-id BATCH_ID` when preparing related rounds. Dispatch inherits a prepared round’s locked mode and batch.

### Pin a workflow profile

For a new round, the CLI uses `--profile NAME`, then the project default from `bind --default-profile NAME`, the Bridge default from `config set --default-profile NAME`, and finally the built-in `default`. Prepare receipts and dispatch previews report the selection through `profile_source`. The reserved `default` uses the standard mode prompts, and `pr-review-loop` provides a generic review workflow. Save custom profiles as UTF-8 Markdown under `$CODEX_DESKTOP_BRIDGE_HOME/profiles/NAME.md` in the selected runtime root. Files must have visible content and fit within 64 KiB.

`prepare-round` or the first live dispatch pins the profile name, digest, and text in `round_meta.json`. The bridge validates the digest on dispatch and retries using this snapshot. A conflicting `--profile` is rejected. Older metadata uses `default` when no profile was recorded. In a non-default round, the dispatch message directs Codex to `profile.text`. The selected mode and the task’s authorized scope still govern execution. Use `--raw-message` only with an effective `default` profile and a mode that permits it.

New rounds also pin normalized `role_models` and `role_models_source` (`default`, `bridge_config`, `cli`, `merged` or `disabled`). Per-field `--ROLE-model` and `--ROLE-thinking` take precedence over Bridge defaults. Use `--no-role-model-overrides` alone for profile defaults. Matching fields may be repeated on retry. Conflicting selections fail. Legacy rounds without a pin retain empty defaults. Raw messages reject explicit role options and suppress injection without changing a prepared pin.

A profile may include one `<!-- INLINE_DIRECTIVE: single-line text -->` in its leading Markdown comments, after an optional UTF-8 BOM, blank lines, or ordinary leading comments. The bridge places the directive after the mode prompt and above the pinned profile reference. Directive text can include double-hyphen flags such as `--dry-run`. Embedded `<!--`, `-->`, and `--!>` are rejected, as is `<!-` immediately before the closing delimiter. Blank or repeated directives, control characters other than tabs, Unicode line separators, bidi controls, and Bridge protocol prefixes are also rejected. The bridge trims the directive and collapses runs of spaces and tabs to one space, with a 400-character limit after normalization. The pinned profile retains its original bytes and SHA-256. The run marker remains the first line of the dispatch and preview messages. Preparation and unprepared dispatch record `inline_directive` at the top level of the metadata. Preparation and JSON preview echo it as a string or `null`. Round metadata reads reject duplicate keys and validate a present directive against the pinned profile before recovery or settlement. Older metadata may omit the field. See the [workflow profiles guide](profiles.md) for legacy pins and verification.

### Preview dispatch

`dispatch --dry-run --json` validates the binding, round, paths, profile, and rework quota and returns the formatted message. Omit `--json` for a readable preview. The preview uses read-only checks and stops if the project lock is busy or the records need reconciliation. `--allow-resume` requires a confirmed idle Desktop writer. The token is provisional, and an automatically selected round ID may change before live dispatch.

Dispatch attaches the watcher before submitting the correlated queue trigger. Use Antigravity’s background task mechanism and wait for its completion notification. The watch budget for `dispatch`, `watch`, and `answer-question --watch` follows explicit `--timeout`, then Bridge `watch_timeout_sec`, then four hours. Dispatch previews report `watch_timeout_sec`, `notify_interval_sec`, `recommended_notification_timeout_sec`, and `max_reviewers_per_round`. When the recommendation is set, pass it to background `run_command` as `NotificationTimeoutSeconds`. With Auto, omit the parameter and use the host's behavior. Choose the watch budget to cover the expected queue wait and execution time.

## Reviewer limit and subagent telemetry

`dispatch`, `watch`, and `answer-question --watch` accept either `--max-reviewers N` or `--no-loop-guard`. Use a decimal non-negative integer. Zero disables the guard. An explicit flag takes precedence over the Bridge default. `config set --max-reviewers N` stores a Bridge-only integer between 1 and 20 in `max_reviewers_per_round`. Remove it with `config unset --max-reviewers`. An unset or null value means Off. The MCP panel offers Off, 2, 3, 5, and Custom. Only model and effort can sync into Codex TOML. Dry-run echoes the effective limit without starting a watcher, and no-wait dispatch does not poll. Internal Desktop launcher relays keep their own wait contract.

The watcher samples only a uniquely verified active turn at most once every 15 seconds. A matching terminal takes precedence over a pending question (Exit 9), followed by the Reviewer pause (Exit 10). When the sample exceeds the limit, the watcher drains again before pausing. The pause preserves the in-flight reservation and its owned checkpoint. Its receipt includes `status: "loop_limit_exceeded"`, `reason: "max_reviewers_exceeded"`, project, thread, turn and round IDs, `observed_reviewers`, `max_reviewers`, `subagent_telemetry`, and `resume_watch_command`. Standalone watches use a null round ID. The generated resume command disables the guard for that invocation and preserves the watch target and relevant options. Exit 9 commands carry their invocation's effective limit. A combined answer watch also preserves `answer_receipt`. The Desktop turn can keep running. Use the [operator takeover steps](recovery.md#take-over-after-a-reviewer-limit-pause).

Single-project status reports `subagent_telemetry` scoped to a unique verified active turn (`active_turn`) or a verified idle thread (`thread_total`). New settled receipts and standalone terminal JSON use `turn`. `reconcile --apply` observes telemetry on its first settlement. Bulk status reports null without an extra snapshot. Unavailable or ambiguous observations return null. Resuming a settled round or reverifying a report preserves the first observation, including earlier receipts that omit the field.

The object includes `scope`, `spawned_total`, `thread_spawned_total`, `active_children`, `role_counts`, `latest_reviewer`, `active_turn_elapsed_sec`, and `observed_tree_tokens`. Counts cover direct and transitive children. An open edge represents an unclosed child. Closed Reviewer children also count toward the limit. Roles come from the first physical line of the stored first user message or, if it is blank, the title. A child without a stored label counts as `other`, even if the spawn request was tagged. The latest Reviewer includes its thread ID, UTC millisecond timestamps, edge status, and token counter. Token counters estimate the observed tree total and can include earlier work. Strict rollout `token_usage` uses its own evidence. Child rollout first-turn ancestry and a full creation-time bucket must establish turn membership. No raw prompt, title, nickname, or path is returned.

The optional [PreToolUse Reviewer quota](../templates/hooks/README.md#reviewer-quota) limits tagged spawn requests per turn before execution. The watcher counts observed Reviewer children. Batch rework still uses the independent `max_auto_loops` policy.

## Live watch and sidebar title

```text
status --project PROJECT --json
watch --project PROJECT --attach-active [--turn-id TURN_ID] [--report-file PATH] [--timeout SECONDS] [--no-sidebar-badge] [--json]
```

Live status reads the rollout and returns the latest open turn's `active_turn_id`, `active_turn_started_at`, and `active_turn_trigger`, with `null` for unavailable values. `active_turn_count` is zero when the rollout is idle and `null` when it is missing or unreadable. All four fields are `null` with `status --all`. Active-turn rejections from `dispatch` and `dispatch --dry-run` also include `active_turn_trigger`.

`--attach-active` replays the latest open turn from its opening event and follows its terminal event. Pass `--turn-id TURN_ID` with `--attach-active` to select a specific open turn. If that turn has ended or its ownership is ambiguous, attachment returns `attach_turn_unavailable`. When overlapping anonymous events make the latest open turn ambiguous, attachment asks for clearer rollout evidence. Use it after an allowed manual *Keep going*, including after a resolved `cyber_policy` error. Plain `watch` can wait for future work when no turn is open. `--attach-active` is incompatible with `--resume-inflight`, `--round-id`, `--reverify-report`, and `--from-offset`.

With the Antigravity conversation environment present, live `dispatch` and `watch` update its title through the loopback ConversationService. 🟢 marks a wait. The last watcher clears the prefix on success or explicit cancellation and sets 🔴 on failure or timeout. Untitled conversations are left to Antigravity's automatic naming. Title updates are best effort. Add `--no-sidebar-badge` to the command or set `CODEX_BRIDGE_SIDEBAR_BADGE=0` to disable them.

## Round result timing

Dispatch and resumed watches write `result.json`. Standalone watches, including `--from-offset` and `--attach-active`, return the same timing fields in JSON output.

| Field | Meaning |
| --- | --- |
| `dispatched_at` | Timestamp from the dispatch receipt, or `null` when unavailable. |
| `turn_started_at` | Time from the matched `task_started` or `turn_started` event. If the start event is outside the read window, the terminal event's numeric `started_at` can supply it. |
| `turn_completed_at` | Terminal rollout event time, or `null` when unavailable. Start and terminal events prefer their ISO timestamps and fall back to UTC timestamps from numeric epoch seconds. |
| `completed_at` | Time the watcher prepared the result. `gc` uses this field for its cutoff. |
| `elapsed_sec` | Round wall time in seconds. Uses the dispatch time or, if unavailable, the turn start time. The end is the terminal event time when it is at or after the selected start, then the watcher completion time if valid. Falls back to `watch_elapsed_sec` without a usable interval. |
| `watch_elapsed_sec` | Local elapsed seconds for the invocation that produced the receipt. This may be short when a watch resumes after the turn has finished. |
| `duration_ms` | Codex's own reported turn duration in milliseconds, when available. |
| `report_digest` | Snapshot of the report with `exists`, `size`, `non_empty`, and `sha256` from the same read. |

Resuming a legacy checkpoint replays available turn history from the dispatch boundary. A watch with an unverified history requires an explicit turn ID to attribute an abort to the round.

For a finalized `task_complete` round, `watch --reverify-report` refreshes report verification and its digest. When a turn ID is available, the bridge requires a historical thread ID from the completion or dispatch receipt and checks that exact turn against verified plaintext rollout history. A terminal error, abort, or unverifiable candidate blocks the upgrade. A missing rollout or a complete verified snapshot with no terminal for the turn preserves legacy reverification. The first committed terminal receipt fixes the turn identity, timing, error attribution, and observed token usage for that dispatch. Delivery upgrades and repeated resumes preserve those values, including `null` or a field absent from an older receipt.

### Reconcile interrupted rounds and audit receipts

Run `reconcile [--project NAME | --all] [--json]` to scan active Bridge rounds. The default scans all projects under shared, nonblocking locks and changes no files. The bridge checks exact session and turn identities in Codex `sessions/` or `archived_sessions/`. It rejects conflicting, partial or paginated-only history. Only settled receipt audits can use one verified compressed rollout at the recorded or catalog path or its unambiguous archive relocation. In-flight reconciliation and report reverification still require plaintext. Each scan has a five-second budget, a 128 MiB aggregate rollout limit, a 16-segment limit, an 8,192-entry discovery limit, and a 131,072-record limit per segment. Catalog and report reads keep their separate 16 MiB limit. The audit streams 128 KiB rollout chunks. Oversized records can pass only when bounded decoding establishes that they carry no required lifecycle or correlation evidence. Oversized decoding retains at most 128 JSON source characters per string value before replacing it, permits up to 8,192 source characters per key and 128 nested containers, and keeps the retained JSON below 1,048,576 characters. An observation window crossing a record with discarded text cannot produce supplemental evidence. An unavailable catalog hint can be bypassed by independently verified plaintext. Bridge `archive/` rounds are outside the scan.

For an unbound project's historical receipt with no recorded Codex home and no explicit `--codex-home`, the bridge uses the default Codex home as a search root. A result still requires a verified rollout with the exact session UUID and terminal turn ID.

The JSON result has a `rounds` array. `stale_inflight` rows include a verified `observed_status` and a shell-quoted `settle_command`. `receipt_mismatch` rows show the recorded and observed terminal status and available error or abort details. `--apply` requires `--project NAME` or `--all` and takes a nonblocking exclusive lock for each project. It commits only verified terminal dispatches that still own the round, using the normal result, dispatch, and state updates. Existing receipts, active rounds, and reserved Desktop relay rounds are preserved.

Exit `0` covers completed scans, including reported receipt mismatches, verified errors or aborts, and active or unsettled rounds. Exit `1` means at least one busy, blocked, or unverifiable item, or missing apply scope. Other projects are still processed. Argparse returns `2` for conflicting scope flags or other usage errors.

## Turn-level errors

A matched `task_complete` or `turn_complete` rollout event carrying a non-empty error settles the round as `task_error` with exit `8`. A matched `turn_aborted` settles with exit `4` and retains its abort reason. The bridge uses the abort's embedded error when present. A standalone error supplies attribution only before the matched abort in a verified same-generation window, with exact thread and turn IDs and an explicit `will_retry: false` or `willRetry: false`. Later retry, output, sampling, or an ambiguous turn invalidates that attribution. A standalone error leaves the turn unsettled.

New receipts and standalone watch JSON always include `error_code`, `error_message`, `error_http_status`, `error_limit_kind`, and `error_additional_details`. Missing values are `null`. Code preserves the provider spelling. HTTP status requires an unambiguous JSON integer from 100 through 599. Classification is one of `auth`, `spend_limit`, `rate_limit`, `usage_limit`, `session_budget`, `context_window`, `policy`, or `transport`. A bare HTTP 429 leaves classification unset. Additional details accept text in either wire casing. The bridge removes controls, redacts recognizable credentials, home paths, and email addresses, then caps the detail at 1,024 UTF-8 bytes. Human output summarizes the classification and a bounded single-line message.

Pause retries for `gateway_spend_limit_exceeded` until the gateway owner checks the budget. The `auth` category covers `daybreak_red_strong_session_required` and `strong_session_required` (re-authenticate with passkey/SSO) and `access_program_not_enabled` (verify eligibility and enablement). A generic `unauthorized` remains unclassified. An `active_turn_not_steerable` notification leaves the turn running and cannot explain a subsequent manual stop.

`status --json` projects code, HTTP status, and classification from the matching last-round receipt. Both status modes withhold provider error contents in internal terminal and pending-abort checkpoints while preserving cursor and identity data. The local receipts retain the native message. For `task_error`, both delivery fields are `not_applicable`. The result still records whether the report exists and changed, along with its digest. See [turn-level recovery](recovery.md#recover-a-turn-level-error).

## Observed token usage

`token_usage` is `null` when the bridge lacks a proven observation. Otherwise it has `coverage: "observed"`, a `source`, `totals`, and `by_model`. Each total contains `input_tokens`, `cached_input_tokens`, `output_tokens`, `reasoning_output_tokens`, and `total_tokens`. Cached and reasoning counts are subsets of input and output and can be `null` when unavailable. Total adds input and output. Model buckets sort by model name, with `model: null` for unattributed usage at the end.

The primary source, `token_usage_record`, sums per-response deltas for the exact thread and turn and deduplicates by response ID. Cumulative counters, compaction snapshots, and other turns contribute zero. When the turn has no native usage records, `token_count` can provide a verified cumulative delta if the window has a same-generation baseline before the turn opening and one unambiguous active turn. The unnamed model bucket holds that fallback. Usage describes the observed rollout and has no billing guarantee.

The follower hashes complete raw lines through the matched terminal and verifies the range with one bounded streaming pass on the same open file descriptor. Limits are 64 MiB per range, 1 MiB per physical line, 128 KiB per read, and 750 ms of supplemental scanning within the watch deadline. An unproven opening or terminal, a skipped prefix, a rollover across file generations, or a changed range leaves supplemental attribution and usage unavailable. `status` reads receipt fields without recomputing usage.

`terminal_observation_v1` can accompany a terminal checkpoint in the same atomic write. Its bounded schema ties usage and any preceding abort error to the dispatch owner, file generation, exact byte boundaries, range hash, and terminal object hash. When the checkpoint proves the terminal but its observation is absent or invalid, resume can still settle using the terminal event and its embedded error.

## Review and rework

Check the returned status and delivery fields. For design and review, confirm a verified fresh report. Inspect the actual diff and test results before accepting implementation. Automatic rework uses a new round with `--rework --batch-id BATCH_ID` in the same batch. The binding’s default automatic rework limit is three. Ask for a decision if the limit is reached.

Dispatch normally uses the live Desktop writer. Use `--allow-resume` only with a confirmed idle writer and a task that calls for resume. Seek explicit authorization for publication, deployment, destructive changes, and other external writes.


## Question cards in a live rollout

Single-project status exposes `pending_questions` for the open turn, or `null` when verified history is unavailable. `status --all` returns `null` per project. A question contains `call_id`, `question_kind` (`async` or `blocking`), `turn_id`, `created_at`, normalized `questions` with `id`, `header`, `title` and `options`, `answered`, `answered_by`, `reply_submitted`, `hook_active`, and `hook_acknowledged`. Each option has a `label` and optional `description`. Status and answer receipts report `hook_acknowledged` only after the hook marker clears and the matching acknowledgment remains in place.

Live dispatch and watch return exit `9` on an open card for the watched turn. The `question_pending` payload includes the selected question, all open `pending_questions` for that turn, the round ID when available, `answer_command` (null for blocking questions), `watch_command`, and an actionable `note`. Antigravity displays a 🟡 sidebar badge. For an async card with one question, `answer_command` uses `--answer=<ANSWER>`. For a multi-question async card, it expands to `--answer-item=0=<ANSWER_0> --answer-item=1=<ANSWER_1> ...`. The pause retains the reservation and checkpoint and writes no terminal result. Resume with `watch --resume-inflight`, attach with `watch --attach-active --turn-id TURN_ID`, or submit with `answer-question --watch`. Generated standalone watch commands carry the question's turn ID. The printed commands also carry any standalone report path and its original freshness baseline. A reserved round uses its own report, and an idle fallback starts without the prior turn's report. When skipped history exceeds the question replay limits, watch can still pause on newly observed calls with verified ownership and call IDs absent from the validated prefix. `--no-question-pause` continues through cards, and the repeatable `watch --ignore-call-id CALL_ID` skips selected cards.

`answer-question` requires a bound, verified plaintext rollout. Call IDs accept 1–128 ASCII letters, digits, periods, underscores, and hyphens, with traversal rejected. Choose one of these input modes.

- `--answer TEXT` takes optional zero-based `--question-index INT` (default `0`).
- Repeated `--answer-item INDEX=TEXT` takes canonical zero-based ASCII indices and splits each item at the first `=`.
- `--answers-json JSON` takes a non-empty array of objects with exactly the integer `question_index` and string `answer` fields.

Batch submissions may include a subset of the card. Each index must be unique and on the card. Bridge sorts the items by index and submits them together. The first accepted submission consumes the call. Successful receipts include `answered_questions` with the submitted indices and titles.

Answers accept visible UTF-8 text up to 8 KiB per item. Control characters other than newline and tab, bidi controls, and Bridge or Codex protocol markers are rejected. The complete active-turn JSON sidecar has a 16 KiB limit including metadata and escaping. Both batch input modes also have a 16 KiB limit on the complete idle-turn native envelope, including when the batch contains one item. Idle `--answer` keeps its legacy behavior, so escaping can grow its native envelope beyond 16 KiB. Every idle envelope must parse as one complete native reply before Bridge reserves a queue submission. If Bridge reports `reply_too_large`, shorten the answers or submit a smaller subset.

- Answer blocking cards in Codex Desktop.
- For an active async card, Bridge saves one private reply under the project lock. One answered item uses schema v1. Two or more use schema v2 with an `answers` list. Upgrade the separately copied hook to deliver v2 replies. An older hook yields `active_turn_file_only` for v2. The optional `PostToolUse` hook watches the reply directory and bound transcript with macOS kqueue. It suppresses delivery if the turn closes, the user replies in Desktop, the transcript is invalidated, or the hook times out. The hook emits a developer-context marker and acknowledges the file. Acknowledgment records hook handling. The same-turn developer message in the rollout proves injection. Without acknowledgment, the receipt reports `active_turn_file_only` and provides hook setup guidance. When the standalone or nested receipt reports `delivery_mode == "active_turn_hook"`, it includes `desktop_card_note`. Antigravity should promptly tell the user the answer was injected into the running turn and to avoid clicking options or **Send** on the stale Desktop card. The user can wait for the turn to end or dismiss the card with **Skip** or **×**.
- When the owning turn has ended and the bound rollout proves the chat is idle, the command queues one native reply envelope with every submitted item. A different active turn, unresolved ownership, an existing valid submission on the active turn, or a recorded answer causes refusal. A private reservation blocks another queue submission while acceptance or delivery remains uncertain. Sidecar basenames retain ordinary lowercase call IDs. IDs with uppercase letters or a final `.hook`, `.delivered`, or `.queue` are stored as `~` followed by lowercase Base32 of the full ID without padding. Reply JSON carries the original call ID. A fallback watch starts at the pre-enqueue cursor and requires an exact native reply and a queue opening for the same turn. A printed answer command chooses the route at submission. Passing `--round-id` requires an active turn reserved for that round. Combined watch output includes `answer_receipt`.

See the [optional hook setup](../templates/hooks/README.md#optional-posttooluse-question-reply).
