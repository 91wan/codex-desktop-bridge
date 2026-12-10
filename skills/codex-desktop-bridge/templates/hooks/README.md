# Optional Codex PreToolUse guard

These four files ship with the Bridge copy installer, development checkout, and Python wheel. To use the guard, configure it manually in a dedicated Codex home. Bridge commands never register or consult the hook.

1. Copy `guard.py` and `guard-policy.example.json` to an operator-controlled directory outside the workspace. Rename the policy to `guard-policy.json`. Protect both files and their parent directories from writes by agent tools.
2. Copy the single `PreToolUse` handler from `hooks.example.json` into the dedicated home's `hooks.json`. Replace all three placeholder paths with canonical absolute paths for Python 3.10+, the script, and the policy. Use shell-safe quoting for paths with spaces and keep Python's `-I` flag. The example uses one synchronous handler and a three-second host timeout.
3. In that home, review the handler in `/hooks` or the host's hook controls and trust the exact definition. Check the effective project, plugin, user, and managed hook layers for other matching handlers. Test an allowed call and verify the absence of side effects for blocked, failed, and timed-out calls on each tool route you rely on.

Use this as an input guard for trusted tool implementations. Host trust, matching, and tool routing determine whether a call reaches the handler. A later handler can rewrite arguments. File and Git state can change between a check and execution. Keep the corresponding OS permissions, sandbox, trusted-tool checks, and remote branch policies in place. See the [Codex Hooks guide](https://learn.chatgpt.com/docs/hooks).

## Policy schema

The version 2 example enables the original three guards in `design` mode with empty allowlists and a null Reviewer quota. Version 1 retains the original strict ten-key schema. Version 2 adds exactly one key, `max_reviewers_per_turn`. It requires a whole number from 1 to 20 when `reviewer_loop` is enabled, and null otherwise. Set `mode` explicitly to `design`, `review`, `impl`, or `custom`. Each enabled guard must permit a call. Use canonical names from hook stdin. A tool may hold only one declared role. Declarations attest to tool behavior and should only name tools you control or have verified.

| Guard | Declaration and accepted input |
| --- | --- |
| `read_only` | During `design` and `review`, requires an exact `read_tools` match. A row has `name`, `path_arg`, and `root`. Give one path key and a canonical absolute directory root, or set both fields to `null` for a static empty-argument read. Relative paths are anchored to hook `cwd`. The path must exist under the root, with no symlink components, traversal, or hard-linked regular file. The tool must use the same path semantics and recheck containment when it opens the entry. |
| `protected_branch` | Blocks raw shell, interpreter, patch, generic dispatch, and tools outside the explicit allowlists. All commit and push calls, including those for `refs/heads/main` and `refs/heads/master`, need an exact grant. Set `repository` to a canonical checkout root and `git_tool` to `{"name": "mcp__example__structured_git"}`. The tool must take exactly `operation`, `repo_path`, `target_ref`, and `expected_head`, plus `remote` and `source_oid` for push. A grant has `operation`, `repository`, `target_ref`, and `remote` (`null` for commit). The tool must verify repository identity, HEAD, full target ref, and push source and remote at execution. Branch switching, extra operands, and implicit refspecs fall outside the contract. |
| `upload_privacy` | Without an explicit declaration, blocks calls outside the read and local Git allowlists. An `upload_tools` row names one verified inline-text sender using `name`, `text_arg`, and a nonempty `fixed_args` object of literal scalar routing values. The tool must transmit the field as literal UTF-8 to the pinned destination. It must have no indirect sources, attachment resolution, recipient inference, or hidden uploads. File, URL, blob, directory, and archive arguments are unsupported. Git push is blocked while this guard is enabled. |
| `reviewer_loop` | A version 2 guard for tagged Reviewer spawn attempts. See the [Reviewer quota](#reviewer-quota) below. |

For an upload, both raw and NFC-normalized text are checked. Text is limited to 32 KiB. Each of `deny_literals` and `deny_regex` accepts up to 32 nonempty entries of at most 256 UTF-8 bytes each. Regex matching has a half-second budget across the call. The command accepts at most 128 KiB of JSON stdin and 64 KiB for the regular, single-link policy file. Duplicate keys, unrecognized policy fields, malformed patterns, and incompatible declarations fail closed. PreToolUse requires its core fields, validates known metadata types, and ignores unknown top-level metadata.

Exit `0` with empty stdout permits the call. Exit `2` returns a fixed rule identifier on stderr. Invalid input, runtime failure, and regex timeout exit `1` with a fixed diagnostic. The command never prints policy text, tool arguments, or matched values. For hosts in scope, `onFailure: "block"` must enforce error and timeout results.

## Reviewer quota

For a quota-only policy, copy the version 2 example, set `mode` to `"custom"`, set `guards` to `["reviewer_loop"]`, and set `max_reviewers_per_turn` to a number such as `3`. When other guards are enabled, their existing restrictions also apply. If you configured a separately copied `guard.py` in an earlier release, update that copy and verify hook trust to use the new counter.

The counter applies the same quota to Code Mode and top-level calls. It recognizes `spawn_agent` and `collaborationspawn_agent` by a first-line ASCII `[ROLE: REVIEWER]` label or a delimited `reviewer` role token in `task_name` (case-insensitive, with optional trailing digits). Use a readable task name such as `reviewer_check` when Codex encrypts the message. A readable non-Reviewer spawn leaves the counter untouched. The hook uses the session, turn, and tool-use IDs from PreToolUse and never opens the rollout.

The hook creates `.reviewer_loop_state/` beside the policy. It uses one exclusive lock per session, so concurrent calls share the same quota. Each admitted tool-use ID occupies one slot for its turn. Replaying that ID within a retained turn is idempotent. Closing a child or a downstream spawn failure leaves the slot consumed. The state file is limited to 16 KiB and retains at most 16 recently updated turns per session. Keep the directory and files private to the hook's user (modes `0700` and `0600` respectively).

With `review_only: true`, the hook checks existing state without consuming a slot or creating state. An exceeded quota returns exit 2 with `BRIDGE_LOOP_LIMIT`. Malformed spawn fields, an opaque spawn without a readable role signal, invalid state, or an unavailable lock return exit 2 with `BRIDGE_LOOP_UNVERIFIED`. Both messages ask the model to stop spawning and return control to the operator. The counter is a local circuit breaker for Reviewer loops in one Codex turn. Processes running as the same user can modify local hook configuration and state. After CLI upgrades, test hook trust and verify that blocked calls produce no tool side effects on the routes you use.

## Verified host behavior

The app-server from Desktop's `codex-cli 0.173.0-alpha.4.1` was exercised with a temporary `CODEX_HOME`, a loopback model fixture, and synthetic tools and files. `hooks/list` showed the single handler with `matcher: "*"` and confirmed its change from untrusted to trusted. The fixture captured canonical names and checked tool side effects.

| Probe | Observed result |
| --- | --- |
| Bash, `apply_patch`, and model-routed MCP | Trusted allow calls reached the tool. Denied calls left their target markers absent. |
| Subagent and code mode | The subagent launch and a nested Bash call inside code mode were denied before tool execution. |
| Invalid policy, missing handler executable, and host timeout | With the trusted handler and `onFailure: "block"`, the shell marker remained absent. |
| Missing, invalid, or untrusted hook registration | The host ran the fixture shell call without an active handler. An unknown JSON root key produced a load warning. |
| Additional trusted handler | It rewrote an approved MCP path after the guard ran. The tool received the rewritten path. |
| Direct `mcpServer/tool/call` app-server request | The MCP marker was written without a PreToolUse dispatch. |
| Structured Git and inline upload fixtures | The trusted Git fixture withheld its execution marker when the checked-out ref changed after hook approval. An inline text call reached its fixture. A call with a substituted attachment source was blocked before reaching it. |


## Optional PostToolUse question reply

Codex Desktop discovers user-level hooks from `~/.codex/hooks.json` in **Settings → Hooks**. Copy `question_reply.py` to an operator-controlled directory and merge the `PostToolUse` entry from `question-hooks.example.json` into the existing configuration. Replace the placeholders with canonical absolute paths for Python 3.10+ and the script. Keep the `-I` flag, async setting, and 600-second host timeout. Review and explicitly trust the definition in Desktop. Bridge installation leaves user hook configuration alone.

The handler only serves `request_user_input_async` in a uniquely bound Bridge session. For a nondefault Bridge runtime, add `--bridges-dir` with the canonical runtime path to the hook command. It checks the binding, transcript, turn, call ID, and private reply files. It waits for up to 540 seconds by default and bounds `--wait-timeout` to 1–590 seconds. A manual Desktop reply, an ended turn, an invalidated transcript, or the timeout suppresses output. The acknowledgment records that the hook emitted an answer for Codex to drain. The matching developer message in the rollout confirms injection.

Use `bridge.py answer-question --project PROJECT --call-id CALL_ID --answer TEXT --watch --json` for a single answer. For several answers on the same card, repeat `--answer-item INDEX=TEXT` or pass `--answers-json` with a JSON array of `{"question_index":0,"answer":"Yes"}` items. The `question_pending.answer_command` template includes one flag per question on multi-question cards. You can submit a subset in one operation. The first accepted submission consumes the call.

For active-turn delivery of multiple answers, copy the updated `question_reply.py` to the operator-controlled path above and check hook trust in **Settings → Hooks**. Bridge writes the existing schema v1 for one answered item and schema v2 for multiple items. An older hook yields an `active_turn_file_only` receipt for multi-item replies. If you see a file-only receipt, check hook version and trust, or answer in Desktop.

If the receipt or nested `answer_receipt` says `active_turn_hook`, Antigravity should immediately tell the user that the answer was injected into the running turn and to avoid options and **Send** on the stale Desktop card. Wait for the turn to end or dismiss the card with **Skip** or **×**. Answer blocking questions in Desktop.
