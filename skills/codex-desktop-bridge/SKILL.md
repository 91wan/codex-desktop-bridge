---
name: codex-desktop-bridge
description: >-
  Coordinates Antigravity design and review with work in a live Codex Desktop chat.
  Discovers Desktop Projects, creates and binds chats directly or through a launcher, dispatches
  Markdown handoffs, and watches for completion through codex queue and macOS kqueue.
---

# Codex Desktop Bridge

Invoke the `bridge.py` in the same directory as this `SKILL.md`. Replace `<skill-dir>` with the path to that directory and use `python3 -B "<skill-dir>/bridge.py" ...` for each command. Start with `doctor` when checking readiness.

1. For an explicit request to create a chat, identify the target with `projects --json` and check `ready_for.direct_new_task` in `doctor --json`. Prefer `new-task --codex-project-id ID --project PROJECT --direct --json` to create, bind, and activate it without a launcher or a manual Enter. Ask the user to choose if the target is ambiguous. For `bound_pending_activation`, use the same chat URL and `status --project PROJECT --json`. Resolve any uncertain creation before selecting another route.
   - If direct creation is unavailable before a native request, select a dedicated, lightweight launcher with an active writer, settled rounds, and an empty queue. Use `new-task --codex-project-id ID --project PROJECT --via LAUNCHER --json`.
   - If neither route is available before submission, use `new-task --codex-project-id ID --project PROJECT` for the guided link and prompt. Add `--wait` for observation and binding, and add `--open` when the user asks to open Desktop. For an existing chat, use `list --cwd REPO` and `bind --project PROJECT --thread THREAD_ID --repo REPO`.
2. Use `prepare-round --project PROJECT --mode MODE`. Write the objectives, constraints, and acceptance checks to the returned `task_path`. Use `impl` for a scoped implementation and `design` for a design that needs review before implementation. Add `--profile NAME` to select a workflow for this round, or use `bind --default-profile NAME` to set the project default. Custom profiles live under `$CODEX_DESKTOP_BRIDGE_HOME/profiles/` in the selected runtime root.
3. Use `dispatch --project PROJECT --round-id ROUND_ID --dry-run --json` when you need to preview the validation and message before dispatch. Start the live command without `--dry-run` as an Antigravity background task. Size its notification timeout for the queue wait and execution time. Tell the user what was dispatched, then yield the turn for the completion notification.
4. On completion, inspect the report, actual changes, and test evidence. For automatic rework use `--rework --batch-id BATCH_ID` and escalate when the configured loop limit is reached. Obtain explicit authorization for destructive or external changes.
   - For `task_error` (exit `8`), read `error_code` and `error_message` and follow the [recovery guidance](references/recovery.md#recover-a-turn-level-error) before rework.
5. For an explicitly requested archive of a bound chat with settled rounds and an empty readable queue, use `archive --project PROJECT --direct --json`. An idle writer uses the app-server fast path. An active writer queues one request in the target chat after the bridge verifies that its rollout has no open turns. A running turn or unverifiable rollout blocks self-archive. `archive --project PROJECT --via LAUNCHER --json` uses a separate eligible launcher and requires an idle target writer. Inspect `direct_archive_eligible` and `direct_archive_path` in live `status --json`, or invoke `archive --direct` directly so the bridge decides fail-closed. Avoid shell pre-filters based on `desktop_lock_active`.
   - The native call can archive spawned descendants. The bridge verifies their bindings in the same runtime and Codex home before launch. Leave descendants unbound while self-archive is in progress or its outcome is unknown.
   - Desktop turn and queue checks are snapshots. Work sent from Desktop or another CLI can reach the target between the final check and queue admission. Keep the target free of other messages or tasks from invocation until the outcome is known.
   - Self-archive can interrupt its own turn. The bridge confirms `archived=1` with an archive timestamp, the exact relocated rollout, and an idle writer before clearing the binding. On `recovery_required`, the request can still execute. Do not resend it. Confirm the exact chat is archived and its writer is idle before rerunning direct archive for binding cleanup. Follow the receipt's recovery instructions for the launcher route.

- For modes, batch handling, and delivery checks, see the [handoff protocol](references/protocol.md).
- For passive watch, uncertain dispatches, and interrupted runs, see [recovery](references/recovery.md).
