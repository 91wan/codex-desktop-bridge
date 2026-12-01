# Recovery

For work sent manually from Codex Desktop, use `watch --project PROJECT`. After a disconnect, sleep, or restart, inspect `status --all`, then select the recorded round with `watch --project PROJECT --resume-inflight --round-id ROUND_ID`. This checks the original dispatch and preserves its correlation.

| Exit code | Result | Next action |
| --- | --- | --- |
| `0` | Turn completed | Inspect delivery status, report, and evidence |
| `2` | Queue item still present | Check the live Desktop chat and binding before acting on the queue |
| `3` | Timeout | Inspect live progress and resume watching the existing round |
| `4` | Turn interrupted | Inspect the chat and verify the current worktree before choosing a recovery |
| `5` | Queue consumed with no correlated turn | Inspect the Desktop chat and bridge status before deciding whether to retry |
| `6` | Dispatch acceptance uncertain | Resume the existing round by ID and check for acknowledgement |
| `7` | Design or review report missing or stale | Ask for the expected report and recheck that round with `--reverify-report` |

## Recover a Desktop launcher relay

For `new-task --via` and `archive --via`, exit `0` means `bound` or `archived`, `1` means a confirmed rejection, `3` means the observation deadline expired, and `6` means `recovery_required`. Use the retained request ID, timestamp, launcher round ID, and recovery command from the result. Retry observation with the same target and launcher. Use the original Project and root selector for create, and omit `--model`, `--thinking`, and `--title` on resume.

```bash
new-task --codex-project-id ID --project PROJECT --via LAUNCHER --resume-relay --json
archive --project PROJECT --via LAUNCHER --resume-relay --json
```

Timeout, uncertain queue acceptance, interrupted execution, missing evidence, and multiple possible children all preserve the original operation for recovery. Keep using its `--resume-relay` command. Submitting a second create, sending a fresh cold-start prompt, or replaying the reserved launcher round can duplicate the operation. Start a fresh request only after conclusive evidence that the original request closed before any native invocation. Resuming observes the prior request and works if the launcher writer is now idle.

For creation, the bridge may also return an exact `--attach-thread` command when it can identify a candidate. This path reuses the original claim, nonce, creation time, Project, and native evidence. Preserve all returned arguments. A manually edited or reverified report cannot supply the original execution evidence.

To resume a dispatched archive, the bridge checks the original launcher call and paired native success for the exact chat, the originally verified report and its digest, and the settled chat’s integer `archived=1` readback. The same evidence is required to confirm an unbind that may already be visible after an interruption. Missing or changed evidence keeps the request in recovery. If the chat was already archived and settled at reservation, the recorded direct path uses local readback to finish the unbind.

If `doctor` reports a missing or stale CLI, follow its executable hint and rerun the check. To migrate a settled legacy runtime tree, preview with `migrate --from LEGACY_ROOT`, review the results, and pass `--apply` when ready. `gc` previews eligible archives and `gc --apply --project PROJECT` moves eligible rounds to the project archive.
