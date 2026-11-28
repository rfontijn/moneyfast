---
description: Read-only review of the current ScalpAI changes against the task requirements, ending with an approval recommendation.
agent: scalpai-reviewer
---

# Review the current ScalpAI diff

Task requirements:

${input:task:Paste the task ID and its requirements}

This is a read-only review. Make no changes and run no terminal commands. Use the read-only
`changes` tool to inspect the diff. If it is unavailable, the only accepted alternative is a
complete user-supplied diff against HEAD plus a complete HEAD baseline of the affected files,
both stored outside the repository. If completeness or provenance of either cannot be
verified, stop and report the review as not started.

1. **Confirm preconditions.** Start review only after the implementer session has completed and
   explicitly stopped, and the complete diff (including modified, new and untracked files) is
   available. Never start or continue review while the implementer session is active, even if
   no file changes are observed. The implementer must remain stopped throughout the review.
   If these conditions are not met, stop without reviewing and report what is missing.
   If Docker verification is intended, confirm the user recorded and explicitly authorized
   env preparation in a preliminary verification plan, then personally created the external
   run-specific file and entered its secret before review started. Confirm exact path,
   ownership and non-secret settings only; never receive, read or report the secret.
   Follow `.github/prompts/scalpai-verify-task.prompt.md`, under "Run-specific env preparation".
   No extra review milestone is required, and preparation never authorizes verification.
2. **Review the stable complete diff.** Compare the full diff with the task requirements,
   `.github/copilot-instructions.md`, and relevant surrounding code. If the implementer session
   becomes active or any file, including a reviewed file, changes during review, stop
   immediately and report the review as incomplete; identify any files that changed. Any file
   change after review starts, including ignored files such as `.env`, `.env.*` and `.venv`
   or creation, modification or deletion of the external run-specific env file,
   invalidates that review and every approval based on it. The only exception is the narrowly
   defined cache and build exception during authorized verification in
   `.github/prompts/scalpai-verify-task.prompt.md`; it never applies to configuration, `.env`,
   `.env.*`, `.venv`, secrets, source code or existing project files outside the explicitly
   listed directories. Neither the external env file nor the baseline directory is covered.
   The status-only comparison in that prompt never applies to env, fingerprint or other
   content files, and the reviewer never executes it.
   If any changed or untracked file cannot be inspected, identify its exact path and do not
   claim a complete review.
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
5. **Remain read-only.** Do not create, edit or delete files. Do not run terminal commands,
   terminal Git commands, tests, builds, linters, typing checks, Docker or migrations, and
   never perform Git write operations. The read-only `changes` tool is explicitly permitted
   for inspecting the diff. Do not initiate corrections or ask the implementer to make
   changes during review. Corrections require a completed review, new implementation
   authorization, a new complete diff and a new review. Corrections invalidate prior diff
   approval and any verification authorization.
   The sequential user workflow and VS Code host-level permissions enforce this ordering;
   Markdown does not technically enforce permissions or concurrency.
6. **Report findings.** Classify each finding as a confirmed defect, potential concern or
   suggestion; assign Critical, High, Medium or Low severity; and give an exact file and line
   reference where possible, with impact and suggested resolution.
   For the final independent review of these five workflow files, report new findings only
   for concrete safety risks, actual contradictions, execution problems or demonstrably
   undermined safeguards. No new Low suggestions for cosmetic wording, optional refinements
   or alternative formulations. A safe stop in an exceptional situation is acceptable.
7. **Recommend.** End with exactly one recommendation: **Approve**,
   **Approve with non-blocking observations**, or **Request changes**.
   Do not approve merely because tests pass. If inspection was incomplete, state this and list
   the files that could not be inspected. A reviewer recommendation, including **Approve**, is
   never the user's approval of the diff and does not authorize verification or a commit.
   Any file change after approval, including ignored files, invalidates that approval and any
   verification authorization, subject only to the cache and build exception referenced in
   step 2.
