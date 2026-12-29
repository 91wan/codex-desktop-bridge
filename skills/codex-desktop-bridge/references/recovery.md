# Recovery

For future work sent manually from Codex Desktop, use `watch --project PROJECT`. If the turn already started, `status --project PROJECT --json` shows `active_turn_id`, `active_turn_started_at`, `active_turn_count`, and `active_turn_trigger`. Run `watch --project PROJECT --attach-active --json` to follow the latest open turn from its start.

After an interruption to a bridge dispatch, inspect `status --all`, then select the recorded round with `watch --project PROJECT --resume-inflight --round-id ROUND_ID`. This checks the original dispatch and preserves its correlation.

Live `dispatch` and `dispatch --dry-run` refuse by default with exit `1` when the bound rollout has an active or unresolved open turn. With `--json`, the response includes reason `active_turn_in_progress`, `active_turn_*` fields, and the attach command. Use `--allow-queue-while-active` only to intentionally queue behind the existing turn.

From Antigravity, live waits show 🟢 in the sidebar. Success or explicit cancellation clears the badge. Pending questions and Reviewer pauses show 🟡. Failures and timeouts show 🔴. Use `--no-sidebar-badge` or `CODEX_BRIDGE_SIDEBAR_BADGE=0` to disable it.

| Exit code | Result | Next action |
| --- | --- | --- |
| `0` | Turn completed | Inspect delivery status, report, and evidence |
| `2` | Queue item still present | Check the live Desktop chat and binding before acting on the queue |
| `3` | Timeout | Inspect live progress and resume watching the existing round |
| `4` | Turn interrupted | Check live status and follow a live turn. If `active_turn_count == 0`, pause retries and replacement, report `abort_reason` and the workspace Git state, and wait for user confirmation |
| `5` | Queue consumed with no correlated turn | Inspect the Desktop chat and bridge status before deciding whether to retry |
| `6` | Dispatch acceptance uncertain | Resume the existing round by ID and check for acknowledgement |
| `7` | Design or review report missing or stale | Ask for the expected report and recheck that round with `--reverify-report` |
| `8` | Turn ended with `task_error` | Check the error classification, HTTP status, and local receipt |
| `9` | Question pending | Answer the original question or resume observation |
| `10` | Reviewer limit exceeded | Pause automation and verify the original turn for operator takeover |

## Take over after a Reviewer limit pause

1. On Exit `10`, pause automated rework, further dispatches, and Reviewer spawning. Record the original project, thread, turn, and round IDs, the observed Reviewer count, and the limit. Run single-project `status --json` to verify that the bound chat has exactly one active turn and that it is the original turn. Open that same chat in Desktop. Leave **Stop** alone if the identity or active turn is ambiguous, the turn has ended, or the active count is unavailable.
2. For a managed round, resume with the original `--resume-inflight --round-id ROUND_ID --no-loop-guard`. For standalone watch, use `--attach-active --turn-id TURN_ID --no-loop-guard` and retain the report baseline. When you intend to stop, start the exact watcher first if possible, then click **Stop** in the verified Desktop chat. If the turn has ended, check its exact terminal and project state. Resume or reconcile a managed round by its original ID. For a standalone turn that ended before attachment, check the original bound rollout read-only for that exact turn's terminal.
3. A matching `turn_aborted` follows Exit `4`. Report `abort_reason`, the original result, and the working tree state. At zero active turns, pause retry, redispatch, replacement, and archive until the operator decides. Record normal completion if it came first. If the abort cannot be verified, keep its status unconfirmed. To continue observing the same active turn, you may replace `--no-loop-guard` with a higher `--max-reviewers N`.

A separate app-server process cannot take over a running turn held by the Desktop writer. Use Desktop **Stop** after verifying the exact active turn. The matching rollout terminal is the evidence of an abort.

## Recover a turn-level error

After `task_error` (exit `8`, including `cyber_policy`) or `turn_aborted` (exit `4`), always run `status --project PROJECT --json` before taking recovery action. If `active_turn_count > 0`, inspect `active_turn_trigger` and follow the live turn with `watch --project PROJECT --attach-active --json`.

After `turn_aborted`, if live status shows `active_turn_count == 0`, treat it as a possible manual stop. Pause automatic retries, re-dispatch, archiving, and chat replacement. Report `abort_reason` and the current workspace Git state, then wait for user confirmation before proceeding.

Use status for the settled round's code, classification, and HTTP status. The local result receipt includes the native message and any redacted details. Confirm the workspace state before deciding whether to retry.

| Classification | What to verify |
| --- | --- |
| `spend_limit` | Ask the budget owner to check the API key, project, or organization cap named by the code. |
| `rate_limit` | Check the service's wait window and the original turn status. |
| `usage_limit` | Check quota recovery or an authorized quota change and verify the original round settled. |
| `session_budget` | Review the session budget and observed usage before continuing the loop. |
| `context_window` | Review the context size and the authorized scope for a continuation. |
| `policy` | Check the provider policy and workspace state. For `policyCapacityUnavailable` or `policy_capacity_unavailable`, check capacity on the authorized route. |
| `transport` | Check connectivity, the original receipt, and the queue. Check the service limit first when HTTP 429 is also present. |
| Unclassified | Use the explicit code or status to check service capacity, configuration, or authorization. HTTP 429 alone requires checking the service's limit and original turn state. |

Resuming by round ID returns the first settled observation. If the user starts a permitted continuation with *Keep going* in Desktop, use `watch --project PROJECT --attach-active --json` while that turn is open. A missing `token_usage` can mean the observer missed the opening, crossed a rollout generation, or could not prove the range or a legacy baseline. An older terminal checkpoint can still settle the round and recover its embedded error. Reverification updates report evidence and preserves the original usage and error attribution.

## Reconcile after an interrupted watcher

Run `bridge reconcile --project PROJECT --json` to audit the project's receipts and see which in-flight rounds have a verified terminal event at the captured rollout EOF. Use `bridge reconcile --all --json` to include all projects. If settlement is authorized, rerun with `--apply` and explicit scope. A settled round receives its normal terminal receipt and leaves the in-flight index. Recheck live status before attempting a separate archive.

A receipt mismatch reports the original and observed statuses. Keep the original evidence and inspect the exact turn in Desktop. `watch --reverify-report` refuses to upgrade contradicted receipts. If a project is busy or a rollout is unverifiable, reconcile exits `1` and reports the affected item. A mismatch alone exits `0` and remains in the JSON audit output.

## Recover defaults or catalog discovery

`config show --json` returns Bridge defaults even when the Codex defaults probe is unavailable. With `models --json`, check `status` and `reason`. If the catalog succeeds but the config read fails, the receipt includes the model rows, null Codex defaults, and a warning. A rejected Bridge configuration requires correcting its permissions, contents, or referenced workflow profile.

If `config set --sync-codex-config` returns `status: partial`, check the receipt's `bridge_defaults`, `codex_config_synced`, and `detail`. Bridge published the requested overrides. Resolve the reported file, directory, or durability problem and retry with `config set --sync-codex-config`. A sync-only retry uses the stored Bridge values. When the receipt includes `codex_config_published: true`, the replacement became visible before a directory durability error.

## Recover a direct Desktop operation

Require archive exit `0` and verify the receipt reports `archived` for the intended chat before creating a replacement. Any shell sequence that joins archive and new-task must use fail-fast gating with `&&` or `set -e` and check the archive receipt before new-task.

If direct archive returns `rejected` with `reason: turn_in_progress` (exit `1`), treat it as a live turn. The receipt supplies `active_turn_count`, `active_turn_id`, `active_turn_started_at`, `active_turn_trigger`, and `attach_command`. Use that command to follow the existing chat. A missing trigger is shown as `null`.

If direct creation returns `bound_pending_activation` with exit 3, open the returned `codex://threads/…` URL in Desktop and use `status --project PROJECT --json` to confirm the writer is active. The binding already points to that chat. Do not rerun `new-task --direct`.

With `workspace_has_active_sibling_turn`, consult `active_sibling_projects` for related bindings and their attach commands. The warning is advisory and preserves the creation status and exit code. Parallel chats and worktrees under the same workspace root remain supported.

If direct startup returns `app_server_startup_failed`, check `doctor --json` for the selected CLI source, version, app-server capability and process cleanup. The short-lived server starts with the plugin feature disabled. Review configuration compatibility and confirm process cleanup before retrying. Use the receipt's native recovery path after an uncertain business request.

If native creation may have occurred before a binding was confirmed, use the returned details and check Desktop and the bridge slot first. Preserve a returned UUID for verification, and confirm the exact chat and workspace before any manual binding. An absent receipt or lost response leaves the native outcome uncertain.

If the receipt includes `process_cleanup: unverified`, the bridge stopped because it could not confirm that the CLI probe or app-server process and its group had exited. When the receipt includes recovery instructions, use them for the original command.

If direct archive cannot confirm the outcome, inspect the exact chat and binding from the receipt. When `archive_path` is `self_archive` and the receipt reports `recovery_required` (exit 6), retain its `request_id`. A queued request can execute after the command times out or is interrupted. While the outcome is unknown, do not resend it, send other work to the target, or bind any spawned descendant. Desktop can interrupt the self-archiving turn during a successful archive. Check Desktop storage and the writer state for confirmation.

Once the exact target is confirmed archived and its writer is idle, rerun `archive --project PROJECT --direct --json` to finish clearing the remaining binding through `already_archived`. If the receipt reports that unbind is already visible and durability is uncertain, check the binding state before taking further archive action.

## Recover rollout observation

Run `status --project PROJECT --json` and inspect `rollout_observation` for the exact binding. `paginated_with_plaintext` means the bound thread can be observed through its verified JSONL file. Codex may compress a chat after seven idle days. With `compressed_readonly`, you can inspect the verified `.jsonl.zst` snapshot and audit settled receipts. If `direct_archive_eligible` is true and archival was requested, use `archive --project PROJECT --direct` for the idle chat. Before dispatch, live watch or relay, open or continue the chat in Codex Desktop and wait for the plaintext file to return. Leave both rollout files under Desktop control.

With `rollout_paginated_only`, `rollout_compressed_only`, or `rollout_mixed_history`, recheck after Desktop materializes verified plaintext or use a thread with a verified rollout for new work. For `rollout_history_unavailable`, verify the binding and the selected Codex home in Desktop.

Keep the original round when its queue outcome is unknown or it was already queued. Once its history is readable, resume with `watch --project PROJECT --resume-inflight --round-id ROUND --json`. For a pending launcher operation, use the original `--resume-relay` command from the receipt. A verified pre-queue refusal can release its reservation. A format refusal after a native operation may require verifying the exact UUID in Desktop before clearing or repairing the binding.

## Recover a Desktop launcher relay

For `new-task --via` and `archive --via`, exit `0` means `bound` or `archived`, `1` means a confirmed rejection, `3` means the observation deadline expired, and `6` means `recovery_required`. Use the retained request ID, timestamp, launcher round ID, and recovery command from the result. Retry observation with the same target and launcher. Use the original Project and root selector for create, and omit `--model`, `--thinking`, and `--title` on resume.

```bash
new-task --codex-project-id ID --project PROJECT --via LAUNCHER --resume-relay --json
archive --project PROJECT --via LAUNCHER --resume-relay --json
```

Timeout, uncertain queue acceptance, interrupted execution, missing evidence, and multiple possible children all preserve the original operation for recovery. Keep using its `--resume-relay` command. Submitting a second create, sending a fresh cold-start prompt, or replaying the reserved launcher round can duplicate the operation. Start a fresh request only after conclusive evidence that the original request closed before any native invocation. Resuming observes the prior request and works if the launcher writer is now idle.

For creation, the bridge may also return an exact `--attach-thread` command when it can identify a candidate. This path reuses the original claim, nonce, creation time, Project, and native evidence. Preserve all returned arguments. A manually edited or reverified report cannot supply the original execution evidence.

To resume a dispatched archive, the bridge checks the original launcher call and paired native success for the exact chat, the originally verified report and its digest, and the settled chat’s integer `archived=1` readback. The same evidence is required to confirm an unbind that may already be visible after an interruption. Missing or changed evidence keeps the request in recovery. If the chat was already archived and settled at reservation, the recorded reservation can use local readback to finish the unbind.

If `doctor` reports a missing or stale CLI, follow its executable hint and rerun the check. To migrate a settled legacy runtime tree, preview with `migrate --from LEGACY_ROOT`, review the results, and pass `--apply` when ready. `gc` previews eligible archives and `gc --apply --project PROJECT` moves eligible rounds to the project archive.
