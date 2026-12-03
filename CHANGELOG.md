# Changelog

## v2.2.6

- Refuse dispatch and preview when the bound rollout has an active or unresolved open turn. Return guidance for attaching to it.
- Add `--allow-queue-while-active` for intentional queueing behind an open turn.

## v2.2.5

- Persist direct new-chat model and reasoning effort before Desktop activation without starting a model turn.
- Read back Desktop settings after activation and report mismatches or missing confirmation in the bound receipt.
