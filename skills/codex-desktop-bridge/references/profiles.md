# Workflow profiles and inline directives

A workflow profile has two layers. An optional one-line directive appears directly in the Codex user message between the mode prompt and the pinned profile reference. This makes the immediate instruction prominent and gives later context summaries a short instruction to carry forward. Keep longer role assignments, review steps, and acceptance criteria in the profile Markdown outside the repository. This keeps the dispatch prompt and `~/.codex/AGENTS.md` concise. The mode and the task's authorized scope govern both layers.

## Store and select a profile

Save the file at `$CODEX_DESKTOP_BRIDGE_HOME/profiles/<name>.md` in the selected Bridge runtime. Use a regular, non-symlink UTF-8 file with visible content and a maximum size of 64 KiB. Set its permissions to mode `0600` with `chmod 600 "$CODEX_DESKTOP_BRIDGE_HOME/profiles/team-review.md"`.

For a new round, Bridge selects the explicit `--profile NAME` from `prepare-round` or `dispatch`, then the project default set with `bind --default-profile NAME`, the Bridge-wide default set with `config set --default-profile NAME`, and finally the built-in `default`. Preparing a round or dispatching an unprepared round pins the name, exact UTF-8 text, and SHA-256 in `round_meta.json`. Later dispatches use that snapshot and reject a conflicting `--profile`. Edits to the source file apply to future rounds. Prepare receipts and JSON dispatch previews retain the `profile` snapshot and report `profile_source` separately. For prepared rounds, expect `pinned` or `legacy`.

## Choose role models for a round

In **Subagent models** or `config set`, choose model and effort independently for Planner, Coder and Reviewer. For example, `--coder-model demo-model --reviewer-thinking high` leaves the other fields unchanged. For a new round, `prepare-round` and `dispatch` apply explicit fields over Bridge defaults, then leave unset fields to the workflow. Use `--no-role-model-overrides` without other role flags to suppress Bridge overrides.

The dispatch line appears after the mode prompt and any inline directive, before the pinned profile reference. It instructs the controller to pass exact values to `spawn_agent` unless `task.md` overrides them. Profile text and SHA-256 stay unchanged. With no active values the prompt stays byte-identical. Raw dispatch skips the line and rejects explicit role flags. An effort of `persistent` may allow sleep without `task_complete`, so the watcher can reach `watch_timeout_sec`.

For native Multi-Agent v2 (MAv2), pass the chosen `model` and `reasoning_effort` to `spawn_agent` with a readable `task_name` such as `release_reviewer`. Use `fork_turns="none"` for an independent review. Use `list_agents` for status, `send_message` for messages, `followup_task` for additional work and `interrupt_agent` to interrupt an existing child. Keep MAv1 first-line labels such as `[ROLE: REVIEWER]`. Telemetry and the Exit 10 guard use that label first, then the MAv2 `agent_path` leaf. Reviewer takes priority over other roles in a mixed leaf.

When direct creation is ready and the CLI advertises v2, check the read-only `direct_multi_agent_v2` advisory in `doctor --json`. If zero-turn direct chats risk MAv1 fallback, the operator can set `multi_agent_v2 = true` under `[features]` in `~/.codex/config.toml`. This setting is independent of the workflow profile.

## Write the directive

Use one leading `<!-- INLINE_DIRECTIVE: ... -->` comment on its own physical line, before the first heading or body line. A UTF-8 BOM, blank lines, and ordinary leading comments may precede it. Examples in the body and in code fences have no effect.

Bridge trims the directive and collapses runs of spaces and tabs to a single space. The result must contain visible text and fit within 400 Unicode characters. Bridge rejects duplicates, malformed HTML comment delimiters, control characters other than tabs, Unicode line separators, bidirectional controls, and the protocol markers `[AGY-BRIDGE-RUN:` and `[CODEX-BRIDGE-`.

Copy this example to `team-review.md` and fill in the role placeholders for your environment.

```markdown
<!-- INLINE_DIRECTIVE: Follow the task scope. Use a planner, one candidate writer, and an independent reviewer. -->
# Team review

- Planner (<planner-model>) reads the task and identifies the implementation and acceptance checks.
- Coder (<coder-model>) is the sole writer and runs the targeted checks on the candidate.
- Reviewer (<reviewer-model>) independently reviews the exact candidate and records findings. Start the spawn message with `[ROLE: REVIEWER]`. For Codex collaboration calls that encrypt the message, use a readable task name such as `reviewer_check` so the optional Reviewer quota can recognize the role.
- Record the candidate identity, check results, and unresolved findings in the round report.
```

## Verify a fixture round

Use a disposable Bridge runtime with a bound fixture project named `demo-project`. The first command creates a prepared round in that fixture. The second command is a read-only preview and sends no message.

```bash
bridge prepare-round --project demo-project --mode impl --profile team-review
bridge dispatch --project demo-project --round-id ROUND_ID_FROM_PREPARE --dry-run --json
```

Compare `inline_directive` in the prepare output, the metadata, and the preview. Check its placement in the preview's `message`. An optional directive can be omitted, in which case `inline_directive` is `null` and the existing message format is preserved.

Older round metadata can omit `inline_directive`. Dispatch and preview accept a digest-valid legacy pin with a 401–512 character directive and preserve the sidecar bytes. Explicitly preparing that round again requires the current 400-character limit. Use a new round with an updated profile to shorten its directive. When the metadata includes `inline_directive`, it must exactly match the value derived from the pinned profile.
