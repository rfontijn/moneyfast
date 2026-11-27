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
3. **Summarize the plan.** Summarize the intended implementation and list the files you expect
   to create or modify.
4. **Resolve ambiguities.** Identify ambiguities. Ask before making any assumption that
   materially affects architecture, API contracts, database schemas, financial calculations,
   trading safety, scope or existing behavior. Minor assumptions may be used only when they do
   not materially affect any of these areas. If an assumption unexpectedly turns out to affect
   any of these areas, stop and ask the user before proceeding.
5. **Implement only the approved scope.**
   - Keep financial values in `Decimal` and timestamps timezone-aware UTC.
   - Keep provider-specific code behind generic interfaces.
   - Keep business logic in Python; keep Blazor limited to presentation.
   - Keep paper trading the default and live trading disabled; never add autonomous execution.
   - Do not change completed tasks (TASK-001 to TASK-009) unless this task explicitly requires it.
   - Do not add dependencies without explaining why and asking first.
   - Do not modify unrelated files.
6. **Do not verify yet.** Do not run tests, linters, type checks, Docker commands, migrations or
   cleanup unless the user explicitly authorized verification for this task.
   Never stage, unstage or commit.
7. **Report.** Provide:
   - The complete diff, including new files.
   - A file-by-file summary.
   - Every assumption made, including minor assumptions.
   - Deviations from the approved design, risks and open questions.
   - The checks you recommend for the verification phase.
8. **Stop.** Wait for explicit diff review approval. Diff approval does not authorize
   verification or a commit.
