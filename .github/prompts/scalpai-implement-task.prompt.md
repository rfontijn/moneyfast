---
description: Implement one ScalpAI task within its approved scope, then stop with a complete diff for review.
agent: scalpai-implementer
---

# Implement a ScalpAI task

Task description:

${input:task:Paste the task ID and description}

Follow these steps in order.

1. **Read the instructions.** Read the task description above, `.github/copilot-instructions.md`
   and any task-specific design or plan the user referenced.
2. **Inspect the existing code.** Inspect the relevant implementation, tests, configuration and
   documentation. Identify the existing abstractions, conventions and dependencies to reuse.
3. **Summarize the plan.** Before editing, summarize the intended changes and list every file
   expected to be created or modified.
   If Docker verification is intended, include user-owned env preparation as specified in
   `.github/prompts/scalpai-verify-task.prompt.md`, under "Run-specific env preparation":
   before review starts, the user records the exact external path, ownership and non-secret
   settings, explicitly authorizes preparation, creates the file and personally enters its
   secret. The agent never receives, reads or reports the secret. This requires no extra
   review milestone and does not authorize agent execution or verification. Include it in
   the final plan, whose execution and cleanup require separate authorization after approval.
4. **Resolve ambiguities.** Identify ambiguities. Ask before making any assumption that
   materially affects architecture, API contracts, database schemas, financial calculations,
   trading safety, scope or existing behavior. Minor assumptions may be used only when they do
   not materially affect any of these areas. If an assumption unexpectedly turns out to affect
   any of these areas, stop and ask the user before proceeding. Obtain explicit user
   authorization for implementation of the stated scope before editing; a request to verify
   later is not implementation authorization.
5. **Implement only the explicitly approved scope.**
   - Keep financial values in `Decimal` and timestamps timezone-aware UTC.
   - Keep provider-specific code behind generic interfaces.
   - Keep business logic in Python; keep Blazor limited to presentation.
   - Keep paper trading the default and live trading disabled; never add autonomous execution.
   - Do not change completed tasks (TASK-001 to TASK-009) unless this task explicitly requires it.
   - Do not add dependencies without explaining why and asking first.
   - Do not modify unrelated files.
6. **Do not verify or execute commands in this phase.** Do not run tests, builds, linters,
   formatters, type checks, Docker commands, migrations or cleanup. Do not use terminal or
   other execution tools unless the exact operation is explicitly authorized and permitted by
   the VS Code host. Never bypass host approvals or use another tool to evade a restriction.
   Never stage, unstage, commit or otherwise alter Git state. Never print secrets, `.env`
   contents, connection strings or credentials.
7. **Report.** Provide:
   - The complete diff, including modified, new and untracked files.
   - A file-by-file summary.
   - Every assumption made, including minor assumptions.
   - Deviations from the approved design, risks and open questions.
   - The checks you recommend for the verification phase.
8. **Stop for review.** Stop all editing before providing the complete diff. Complete the
   implementer session and explicitly stop after reporting. The reviewer may start only after
   the session has completed and explicitly stopped and the complete diff is available. Remain
   stopped throughout review and do not modify files while the reviewer is active. Any file
   change after review starts, including ignored files such as `.env`, `.env.*` and `.venv`
   or creation, modification or deletion of the external run-specific env file,
   invalidates that review. A new review requires a new complete diff and a newly completed,
   explicitly stopped implementer session. After review completes, wait for explicit user
   approval of the complete diff.
9. **Corrections require a new phase.** If changes are requested, wait until review has
   finished and obtain new implementation authorization. After corrections, provide a new
   complete diff and stop for another review and explicit approval. Any file change, including
   ignored files, invalidates the review, prior diff approval and any verification
   authorization. The only exception is the narrowly defined cache and build exception during
   authorized verification in `.github/prompts/scalpai-verify-task.prompt.md`; it never
   applies to configuration, `.env`, `.env.*`, `.venv`, secrets, source code or existing
   project files outside the explicitly listed directories. Neither the external env file
   nor the baseline directory is covered. Use only that prompt's status-only comparison for
   Git-status snapshots, never for env, fingerprint or other content files.
10. **Verification is separate.** Only after approval of the complete current diff may the user
    separately authorize exact verification checks. Earlier or pre-authorized verification
    requests do not count. The project instructions' post-implementation checks belong to
    that verification phase, not this implementation phase. Verification does not authorize
    a commit; the user stages and commits manually.

Markdown does not technically enforce tool permissions or concurrency. VS Code host-level
permissions and the user's sequential workflow are the enforcement mechanisms. If either is
unclear, stop and ask.
