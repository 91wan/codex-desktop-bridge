---
name: codex-desktop-bridge
description: >-
  Coordinates Antigravity design and review with work in a live Codex Desktop chat.
  Discovers Desktop Projects, creates and binds chats through a launcher, dispatches
  Markdown handoffs, and watches for completion through codex queue and macOS kqueue.
---

# Codex Desktop Bridge

Invoke the `bridge.py` in the same directory as this `SKILL.md`. Replace `<skill-dir>` with the path to that directory and use `python3 -B "<skill-dir>/bridge.py" ...` for each command. Start with `doctor` when checking readiness.

1. For an explicit request to create a chat, use `projects --json` for the target and `status --all --json` or a known binding to select an eligible, bound Desktop launcher. Prefer `new-task --codex-project-id ID --project PROJECT --via LAUNCHER --json` for creation and binding without a manual Enter. Ask the user to select the target or launcher when identity is ambiguous. If no launcher is eligible before any relay is submitted, run `new-task --codex-project-id ID --project PROJECT` for the `codex://` link and first-message prompt. Add `--wait` for kqueue observation and binding, and add `--open` only when the user asks to open Desktop. For an existing chat, use `list --cwd REPO` and `bind --project PROJECT --thread THREAD_ID --repo REPO`.
2. Use `prepare-round --project PROJECT --mode MODE`. Write the objectives, constraints, and acceptance checks to the returned `task_path`. Use `impl` for a scoped implementation and `design` for a design that needs review before implementation. Add `--profile NAME` to select a workflow for this round, or use `bind --default-profile NAME` to set the project default. Custom profiles live under `$CODEX_DESKTOP_BRIDGE_HOME/profiles/` in the selected runtime root.
3. Use `dispatch --project PROJECT --round-id ROUND_ID --dry-run --json` when you need to preview the validation and message before dispatch. Start the live command without `--dry-run` as an Antigravity background task. Size its notification timeout for the queue wait and execution time. Tell the user what was dispatched, then yield the turn for the completion notification.
4. On completion, inspect the report, actual changes, and test evidence. For automatic rework use `--rework --batch-id BATCH_ID` and escalate when the configured loop limit is reached. Obtain explicit authorization for destructive or external changes.
5. For an explicitly requested archive of a known, settled chat, use `archive --project PROJECT --via LAUNCHER --json`. After a relay timeout or uncertain outcome, follow its returned recovery command for the original request. Start a fresh create only when the original request is conclusively closed before invocation.

- For modes, batch handling, and delivery checks, see the [handoff protocol](references/protocol.md).
- For passive watch, uncertain dispatches, and interrupted runs, see [recovery](references/recovery.md).
