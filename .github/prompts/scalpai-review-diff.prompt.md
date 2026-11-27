---
description: Read-only review of the current ScalpAI changes against the task requirements, ending with an approval recommendation.
agent: scalpai-reviewer
---

# Review the current ScalpAI diff

Task requirements:

${input:task:Paste the task ID and its requirements}

This is a read-only review. Make no changes and run no commands.

1. **Review against the requirements.** Compare the current changes with the task requirements
   above and with `.github/copilot-instructions.md`.
2. **Inspect the complete diff.** Include modified files and every new (untracked) file.
   Read surrounding code where needed to understand the impact.
   If any modified or untracked file cannot be accessed or inspected, report its exact path.
   Do not silently omit inaccessible files, and do not claim that the complete diff was
   reviewed if one or more files could not be inspected.
3. **Check the scope.** Look for unintended changes, unrelated files, changes to completed tasks
   (TASK-001 to TASK-009), new dependencies, and silent changes to API contracts, database
   schemas or existing behavior.
4. **Review quality.** Check:
   - Correctness, edge cases and error handling.
   - Race conditions and async behavior.
   - Data integrity and migrations.
   - `Decimal` precision for financial values and timezone-aware UTC timestamps.
   - Candle finalization, data gaps and look-ahead bias.
   - Trading safety: paper default, live disabled, no autonomous execution, LONG only, no leverage.
   - Security: secrets, logging and input validation.
   - Architecture: module boundaries, provider isolation, no business logic in Blazor.
   - Maintainability and test quality.
5. **Report findings by severity** (Critical, High, Medium, Low). Mark each as a confirmed defect,
   a potential concern or a suggestion, and give an exact file and line reference where possible.
6. **Make no changes.** Do not create, edit or delete files.
7. **Run no commands.** No terminal commands, tests, linters, Docker or migrations, and no Git writes.
8. **Recommend.** End with exactly one recommendation: **Approve**,
   **Approve with non-blocking observations**, or **Request changes**.
   Do not approve merely because tests pass. If inspection was incomplete, state this in the
   recommendation and list the files that could not be inspected.
