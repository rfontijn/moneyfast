---
description: Read-only review of the current ScalpAI changes against the task requirements, ending with an approval recommendation.
agent: scalpai-reviewer
---

# Review the current ScalpAI diff

Task requirements:

${input:task:Paste the task ID and its requirements}

Review scope:

${input:scope:Optional - exact files, directories or change to review; leave empty to review the complete working tree}

Implementer status:

${input:implementerStopped:Explicitly confirm that the implementer session has completed and explicitly stopped}

This is a read-only review. Make no changes. Inspect the repository directly, following the
"Permitted Git inspection commands", "Repository inspection procedure" and "Scoped reviews"
sections of the `scalpai-reviewer` agent. Use `read` and `search` for files and context, and
use terminal execution only for those exact allowlisted read-only Git commands, always with
`--no-ext-diff` and `--no-textconv` where listed. No VS Code `changes` tool, manual diff
export, PowerShell script or review package is required. If complete inspection is not
possible, stop with **Review incomplete**.

1. **Confirm preconditions.** Start review only after the user has explicitly confirmed above
   that the implementer session has completed and explicitly stopped. Never infer this from
   Git status, file timestamps, absence of changes or other indirect signals; if the
   confirmation is missing or ambiguous, stop with **Review incomplete**. Never start or
   continue review while the implementer session is active, even if no file changes are
   observed. The implementer must remain stopped throughout the review.
   Then complete the repository inspection procedure within the review scope. If a scope is
   given, use exactly that scope and never extend it; inventory other working-tree changes by
   path and status only, without reviewing them. If the scope cannot be reliably isolated,
   stop with **Review incomplete**.
   If Docker verification is intended, confirm the user recorded and explicitly authorized
   env preparation in a preliminary verification plan, then personally created the external
   run-specific file and entered its secret before review started. Confirm exact path,
   ownership and non-secret settings only; never receive, read or report the secret.
   Follow `.github/prompts/scalpai-verify-task.prompt.md`, under "Run-specific env preparation".
   No extra review milestone is required, and preparation never authorizes verification.
2. **Review the stable complete diff.** Compare the full diff within the review scope with the
   task requirements,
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
   If any changed or untracked file in the review scope cannot be inspected, identify its
   exact path, stop with **Review incomplete** and do not claim a complete review.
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
5. **Remain read-only.** Do not create, edit or delete files. Run no terminal commands other
   than the exact read-only Git inspection commands allowlisted in the `scalpai-reviewer`
   agent. Do not run tests, builds, linters, typing checks, Docker or migrations, never run
   external diff tools or textconv filters, and never perform Git write operations. The
   `execute` tool may technically permit more; this restriction is behavioral, not
   technically enforced. Do not initiate corrections or ask the implementer to make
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
7. **Recommend.** Unless the review stopped with **Review incomplete**, end with exactly one
   recommendation: **Approve**, **Approve with non-blocking observations**, or
   **Request changes**. For a scoped review, state the scope; the recommendation applies only
   to that scope.
   Do not approve merely because tests pass. If inspection was incomplete, state this, list
   the files that could not be inspected and give no recommendation. A reviewer
   recommendation, including **Approve**, is
   never the user's approval of the diff and does not authorize verification or a commit.
   Any file change after approval, including ignored files, invalidates that approval and any
   verification authorization, subject only to the cache and build exception referenced in
   step 2.
