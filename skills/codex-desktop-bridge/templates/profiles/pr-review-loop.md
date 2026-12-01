# Pull request review workflow

1. Confirm the requested behavior, the exact parent commit, the worktree and branch to use, and the acceptance checks. Check that the isolated worktree is clean and verify the baseline.
2. Make scoped changes on that branch. Keep one reviewable candidate and record its commit and test evidence.
3. Ask an independent reviewer to inspect the exact candidate before merge. Reproduce findings, correct confirmed defects, and repeat review if the candidate changes.
4. Run the project's full required tests on the reviewed candidate. Record the commands, results, candidate commit, and remaining risks in the report.
5. Keep the reviewed candidate available for verification. Obtain authorization for merge, publication, or deployment.
