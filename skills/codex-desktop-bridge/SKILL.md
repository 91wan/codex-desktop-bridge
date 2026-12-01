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
5. For an explicitly requested archive, confirm the known bound target has settled rounds, an idle writer, and an empty readable queue. If it is active, switch away in Desktop and wait until the writer is idle. Use `archive --project PROJECT --direct --json`, or choose `archive --project PROJECT --via LAUNCHER --json` with a separate eligible launcher. The native archive call can also archive spawned descendants. Handle their separate bindings in the same runtime and Codex home before that call. Follow the original request's recovery guidance after timeout or uncertainty.

- For modes, batch handling, and delivery checks, see the [handoff protocol](references/protocol.md).
- For passive watch, uncertain dispatches, and interrupted runs, see [recovery](references/recovery.md).
