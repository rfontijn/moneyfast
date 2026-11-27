---
description: Run only the explicitly authorized verification checks for a ScalpAI task, with isolated Docker resources and exact reporting.
agent: scalpai-implementer
---

# Verify a ScalpAI task

Task and authorized checks:

${input:verification:Paste the task ID and the exact checks you authorize}

1. **Confirm authorization.** Confirm that verification has been explicitly authorized and list
   exactly which checks are authorized (for example Ruff, mypy, pytest, dotnet build/test,
   Docker verification). If authorization is missing or unclear, stop and ask.
2. **Inspect first.** Inspect the approved diff, Git status, and the relevant test instructions
   in `README.md`, `pyproject.toml` and the test projects.
3. **Plan before executing.** Present a verification plan: each command, its working directory,
   what it proves, and, for Docker, the resources it will create and how they are identified.
4. **Run only the authorized checks.** Do not add unrequested checks, auto-format files or fix
   failures. Do not modify application code, tests or configuration to make checks pass.
5. **Isolate Docker resources.** If Docker verification is authorized, use a unique Compose
   project name, unique ports and per-run ownership markers so every created resource is
   uniquely identifiable as belonging to this run.
6. **Never clean up broadly.** Never run `docker system prune`, any other prune, `docker compose down`
   on a shared project, or any other broad or destructive command.
7. **Never touch unrelated resources.** Only remove containers, images, networks and volumes that
   were demonstrably created by this run. Never select resources by name pattern alone.
   Before removing any Docker resource:
   - Verify ownership using both the Docker resource labels and the resource IDs recorded for
     the current verification run. Ownership markers alone are insufficient.
   - Never remove an image unless it was demonstrably created by this run and is not shared
     with or used by any other container or resource.
   - If ownership cannot be proven, leave the resource untouched and report it.
8. **No Git writes.** Never stage, unstage, commit, reset or revert. Read-only Git inspection is allowed.
9. **Report exactly.** For each check, report:
   - The exact command and working directory.
   - The actual process exit code.
   - Complete test results (passed, failed, skipped).
   - Warnings and errors.
   - Cleanup results and any resources that remain.
   - Git status before and after.

   Do not claim success based on partial output.
10. **Stop on surprises.** Stop immediately on an unexpected failure, a timeout with uncertain
    completion, or any resource ownership ambiguity. Report the state and wait for instructions.

Verification does not authorize a commit. Stop after the report.
