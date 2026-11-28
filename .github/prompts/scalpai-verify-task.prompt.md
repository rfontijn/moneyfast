---
description: Run only the explicitly authorized verification checks for a ScalpAI task, with isolated Docker resources and exact reporting.
agent: scalpai-implementer
---

# Verify a ScalpAI task

Task and authorization input:

${input:verification:Paste the task ID, confirmation that the complete diff was approved, and the exact checks authorized after that approval}

Verification is a separate phase. The project instructions' post-implementation checks belong
here, only after diff approval and separate exact verification authorization.

## Run-specific env preparation

If Docker verification is intended, before review starts the user records the exact path
outside the repository, user ownership, required variable names and non-secret run settings
in a preliminary verification plan and explicitly authorizes this preparation. The user
then personally creates the run-specific env file and enters the secret password without
providing it to the agent. The agent never receives, reads or reports the secret or file
contents. This user-owned preparation is not agent execution or verification authorization
and introduces no extra review milestone. Include it in the final verification plan; only
after review and diff approval may the user separately authorize the exact verification
actions, including process setup, fingerprints, comparisons and cleanup.

The file must remain unchanged from review start through the final comparisons. Creating,
changing or deleting it after review starts invalidates the review and derived approvals,
just like changes to ignored repository files. Do not prepare it during an active review.
If preparation was omitted, stop, let the review end and prepare it before a new review;
never repair the omission during verification. Its path and credential source are fixed
for the run. The cache and build exception never covers this file or the baseline directory.
The baseline directory is an explicitly authorized external verification output, not an
exempt repository cache. Authorized cleanup of the env file after final comparisons still
invalidates the review and approvals; report that invalidation and do not reuse them.

## Preconditions and authorization

1. Confirm the review is complete and the user explicitly approved the complete current diff
   after that review.
2. Confirm that after that approval the user separately authorized the exact checks in the
   input (for example Ruff, mypy, pytest, dotnet build/test, Docker verification), each
   listed explicitly. Earlier requests or pre-authorized checks do not count.
3. Confirm no file changed after the review started. Any file change after the review started
   or after diff approval, including ignored files such as `.env`, `.env.*` and `.venv`
   or creation, modification or deletion of the external run-specific env file,
   invalidates the review, the diff approval and the verification authorization. No
   exception applies before verification starts.
4. Obtain the user's explicit confirmation that no file at all, including every ignored file
   and directory and the external run-specific env file, has changed since the review
   started. A confirmation limited to relevant, tracked or configuration files is not
   sufficient.
5. If any precondition is missing, unclear or false, stop and ask; do not execute anything.
6. Verification never authorizes a commit. The user stages and commits manually.

## Read-only inspection and plan

1. Inspect the approved diff and the relevant project and test instructions before execution,
   including `README.md`, `backend/pyproject.toml` and the test projects (`backend/tests` and
   `frontend/ScalpAI.Web.Tests`). Use the VS Code Change View where available.
2. For status inspection, use `git --no-optional-locks status --short`,
   `git --no-optional-locks status --short --ignored` and, for critical paths,
   `git --no-optional-locks status --short --ignored --untracked-files=all -- <path>`.
   If another Git command is necessary, it must be strictly read-only and use
   `--no-optional-locks`. This option does not technically prevent Git writes; do not use
   any Git write operation.
3. Never read, inspect, print or summarize `.env` contents, secret-bearing configuration
   files, full connection strings, passwords, tokens or usernames. Computing a fingerprint as
   described under "File changes during verification", without displaying the content, the
   hash or loading either into the model context, is the only permitted access to such files.
4. Before executing, present every exact command (with secrets redacted), working directory,
   purpose and expected effects, including all preparatory inspection, fingerprint and
   credential actions, and cleanup. All of these must be covered by the authorization. Run
   only the explicitly authorized checks and stop if any operation is not explicitly
   authorized. Do not add checks, auto-format, fix failures, or modify application code,
   tests or configuration.
5. Execute only commands and actions directly covered by the user's explicit verification
   authorization.
6. Authorization for a test command does not automatically authorize additional scripts,
   database inspections, Docker actions or other checks.
7. If a necessary action is not explicitly authorized, stop and request additional permission
   before proceeding.
8. Do not change commands or add extra checks without prior permission.

## File changes during verification

- Verification never permits changes to source code, tests, configuration or other project
  files.
- Any file change during verification, including ignored files, invalidates the review, the
  diff approval and the verification authorization, except for the narrowly defined
  automatically generated cache and build files listed below. Stop immediately and report
  the changed paths subject to the masked comparison-reporting rules below.
- The exception covers only files that the authorized checks automatically create or update
  during this verification run inside these ignored cache and build directories:
  `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `**/bin/`, `**/obj/` and
  `TestResults/`. It applies only when the verification plan explicitly lists these
  directories and the authorization covers them. It never applies to configuration, `.env`,
  `.env.*`, `.venv`, secrets, source code or existing project files outside the explicitly
  listed directories.

### Detecting changes to ignored files

Follow these steps explicitly; each step and every path outside the repository must be in
the verification plan and covered by the authorization. In the PowerShell examples, bind
`$repoPath`, `$filePath`, `$beforeStatusPath`, `$criticalPath`, `$criticalBeforeStatusPath`
and `$beforeHashPath` to the exact paths in that plan; snapshot and hash outputs are inside
the external run-specific baseline directory. These variables contain paths, never secrets.

1. The fingerprint list is mandatory and determined by these rules, not at the agent's
   discretion. It must contain:
   - every `.env` and `.env.*` file anywhere in the repository, except `.env.example`;
   - every configuration file that Docker Compose or the authorized tests read, for example
     the Compose files, `backend/pyproject.toml`, `alembic.ini` and `appsettings*.json`
     where present.
   - the user-created external run-specific env file when Docker verification is authorized.

   Enumerate `.env` files by name only and never read their content, for example:

   ```powershell
   Get-ChildItem -LiteralPath $repoPath -Recurse -Force -File -Filter '.env*' -ErrorAction Stop |
       Select-Object -ExpandProperty FullName
   ```

   List the complete set of paths in the verification plan for the user to confirm. If the
   set cannot be determined completely, stop.
2. Create a run-specific baseline directory outside the repository and record its exact path
   in the verification plan.
3. Before verification, write the status to `status-before.txt` in that baseline directory:

   ```powershell
   try {
       if (Test-Path -LiteralPath $beforeStatusPath -ErrorAction Stop) {
           throw 'Snapshot already exists.'
       }
       [string[]] $lines = @(
           git -C $repoPath --no-optional-locks status --short --ignored 2> $null)
       if ($LASTEXITCODE -ne 0) { throw 'Status capture failed.' }
       [System.IO.File]::WriteAllLines(
           $beforeStatusPath, $lines, [System.Text.UTF8Encoding]::new($false))
   } catch {
       'NOT EXEMPT'
       exit 1
   }
   ```

   Never overwrite `status-before.txt` after this step.
4. `git status --short --ignored` can show a completely ignored directory, such as `.venv/`
   or `**/obj/`, as a single line, hiding changes inside it. For every critical path
   (including every directory in the cache and build exception and every directory that
   contains a fingerprinted file), also record the expanded status before verification:

   ```powershell
   try {
       if (Test-Path -LiteralPath $criticalBeforeStatusPath -ErrorAction Stop) {
           throw 'Snapshot already exists.'
       }
       [string[]] $lines = @(
           git -C $repoPath --no-optional-locks status --short --ignored --untracked-files=all -- $criticalPath 2> $null)
       if ($LASTEXITCODE -ne 0) { throw 'Status capture failed.' }
       [System.IO.File]::WriteAllLines(
           $criticalBeforeStatusPath, $lines, [System.Text.UTF8Encoding]::new($false))
   } catch {
       'NOT EXEMPT'
       exit 1
   }
   ```

   Neither form detects content changes to existing ignored files; only fingerprints do.
5. Before verification, write a SHA256 fingerprint of each listed file to the baseline
   directory without displaying it, for example:

   ```powershell
   try {
       if (Test-Path -LiteralPath $beforeHashPath -ErrorAction Stop) {
           throw 'Fingerprint already exists.'
       }
       (Get-FileHash -Algorithm SHA256 -LiteralPath $filePath -ErrorAction Stop).Hash |
           Set-Content -LiteralPath $beforeHashPath -ErrorAction Stop
   } catch {
       'CHANGED'
       exit 1
   }
   ```

   Never print, echo or read back a hash into the model context, and never write it inside
   the repository. A failed baseline write never permits verification.
6. After verification, write the same status commands to `status-after.txt` and
   `status-after-<name>.txt` in the baseline directory. Compare each after file with its
   before file without overwriting the before file using "Status-only comparison" below.
   Never display raw status or comparison output. Only a status-code/path deviation proven
   to meet the existing cache and build exception may produce `EXEMPT`; everything else
   produces `NOT EXEMPT` and stops. Two empty snapshots have no deviations. Use the same
   fail-closed capture pattern as above with the exact after paths from the plan; do not
   reuse or overwrite any before path.
7. After verification, compare each fingerprint outside the model context and output only
   `CHANGED` or `UNCHANGED` per path, for example:

   ```powershell
   try {
       if (-not (Test-Path -LiteralPath $filePath -PathType Leaf -ErrorAction Stop) -or
           -not (Test-Path -LiteralPath $beforeHashPath -PathType Leaf -ErrorAction Stop)) {
           throw 'Fingerprint input is missing or invalid.'
       }
       $now = (Get-FileHash -Algorithm SHA256 -LiteralPath $filePath -ErrorAction Stop).Hash
       $before = Get-Content -Raw -LiteralPath $beforeHashPath -ErrorAction Stop
       if ($before -isnot [string]) { throw 'Baseline fingerprint is invalid.' }
       $before = $before.Trim()
       if ($now -isnot [string] -or $now -cnotmatch '^[0-9A-F]{64}$' -or
           $before -cnotmatch '^[0-9A-F]{64}$' -or $now -cne $before) {
           throw 'Fingerprint comparison failed.'
       }
       'UNCHANGED'
   } catch {
       'CHANGED'
       exit 1
   }
   ```

   A missing, added or unreadable file, invalid hash or unreliable comparison counts as
   `CHANGED`; stop immediately. Do not include hash values in errors or output.
8. Report only the file path and `CHANGED` or `UNCHANGED`; never content or hash values.
   For the external env file and paths within the baseline directory, replace the path in
   comparison reports with a fixed label (`ENV FILE` or `BASELINE`); do not display those paths.
   Their exact locations belong only in the authorized plan, not comparison output.
9. A change to an existing ignored configuration file invalidates the review and every
   approval based on it.
10. If a reliable before/after comparison is not possible, stop. Never assume a file is
    unchanged.

### Status-only comparison

Use this method only for the recorded Git-status snapshots, never for env files, hashes,
fingerprints or other content files. Run it outside the model context. Inputs are the exact
before/after snapshot paths recorded in the authorized plan and an exact-path allowlist
derived from artifacts demonstrably created or updated automatically by the authorized
checks in this run. An allowlist entry is permitted only inside the already listed ignored
cache and build directories and only if the plan and authorization cover that directory.
Do not infer provenance from a path or `!!` alone. A collapsed directory entry may be listed
only if all its expanded before/after snapshots were captured and compared first and their
deviations satisfy the same exception. Status snapshots do not detect content changes in
existing ignored files; apply the mandatory fingerprint list independently. This comparison
never establishes content equality.

Compare case-sensitively by status code and repository-relative path only. No content or
hashes are compared. The conservative parser below rejects quoting, renames, duplicate or
malformed entries and non-canonical paths; do not weaken it to make a run pass. For an
unknown path, parsing/read error, missing snapshot or uncertain provenance, output only
`NOT EXEMPT` and stop. For each deviation, output only `EXEMPT` or `NOT EXEMPT`, without
paths (including any env-file or baseline paths), raw lines, contents, hashes or exception
details. No deviations means no result lines, not an exemption of other checks.

This standalone PowerShell example has no default inputs. Bind `$beforePath`, `$afterPath`
and `$exemptPaths` to the exact authorized inputs outside the model context; `$exemptPaths`
contains only proven eligible Git-format relative paths, including a trailing `/` only for
an eligible collapsed directory. Git snapshot paths use `/` as emitted by Git, not Windows
filesystem separators. Missing inputs stop. Capture every snapshot only after a successful
status command; a nonzero exit code invalidates the snapshot and stops.

```powershell
try {
    if (-not $beforePath -or -not $afterPath -or $null -eq $exemptPaths) {
        throw 'Missing comparison inputs.'
    }
    function Read-StatusSnapshot([string] $path) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf -ErrorAction Stop)) {
            throw 'Missing snapshot.'
        }
        $entries = [System.Collections.Generic.HashSet[string]]::new(
            [System.StringComparer]::Ordinal)
        $validCodes = @(
            '!!', '??', ' M', ' A', ' T', ' D',
            'M ', 'MM', 'MT', 'MD', 'A ', 'AM', 'AT', 'AD',
            'T ', 'TM', 'TT', 'TD', 'D ', 'DD', 'AU', 'UD', 'UA', 'DU', 'AA', 'UU'
        )
        foreach ($line in @(Get-Content -LiteralPath $path -ErrorAction Stop)) {
            if ($line -cnotmatch '^([ MADRCU?!]{2}) ([^"\x00-\x1F]+)$') {
                throw 'Invalid status entry.'
            }
            $code = $Matches[1]
            $relative = $Matches[2]
            if ($validCodes -cnotcontains $code -or
                $relative -match '(^/|\\|:| -> |(^|/)\.\.?(/|$)|//)') {
                throw 'Unsupported status entry.'
            }
            if (-not $entries.Add($code + ' ' + $relative)) {
                throw 'Duplicate status entry.'
            }
        }
        return ,$entries
    }
    $allowed = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::Ordinal)
    foreach ($relative in @($exemptPaths)) {
        if ($relative -isnot [string] -or
            $relative -match '(^/|\\|:|"|[\x00-\x1F]|(^|/)\.\.?(/|$)|//)' -or
            $relative -cnotmatch '(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|bin|obj|TestResults)/' -or
            $relative -match '(^|/)(\.env[^/]*|\.venv)(/|$)') {
            throw 'Invalid exemption input.'
        }
        [void] $allowed.Add($relative)
    }
    $before = Read-StatusSnapshot $beforePath
    $after = Read-StatusSnapshot $afterPath
    $deviations = [System.Collections.Generic.HashSet[string]]::new(
        $before, [System.StringComparer]::Ordinal)
    $deviations.SymmetricExceptWith($after)
    [string[]] $ordered = @($deviations)
    [System.Array]::Sort($ordered, [System.StringComparer]::Ordinal)
    foreach ($entry in $ordered) {
        $code = $entry.Substring(0, 2)
        $relative = $entry.Substring(3)
        if ($code -cne '!!' -or -not $allowed.Contains($relative)) {
            'NOT EXEMPT'
            exit 1
        }
        'EXEMPT'
    }
} catch {
    'NOT EXEMPT'
    exit 1
}
```

An `EXEMPT` result never waives fingerprint checks, authorizes another action or widens the
cache and build exception. Do not show raw status through another reporting path.

## Isolated write targets

- Apart from the narrowly defined cache and build exception above, verification may write
  only to isolated targets outside the repository, such as a run-specific temporary
  directory or run-specific Docker volumes. List every write target in the verification plan;
  it must be explicitly covered by the authorization.
- Keep source code and host mounts read-only wherever possible.
- Redirect tool caches to those isolated targets where supported, for example:
  - Python: `PYTHONDONTWRITEBYTECODE=1` or `PYTHONPYCACHEPREFIX` pointing to a temporary
    directory.
  - pytest: `-p no:cacheprovider` or `-o cache_dir=<temporary directory>`.
  - pytest-cov: set `COVERAGE_FILE=<temporary directory>\.coverage` and pass every report
    with an explicit path outside the repository, for example
    `--cov-report=xml:<temporary directory>\coverage.xml` or
    `--cov-report=html:<temporary directory>\htmlcov`. Coverage output is not part of the
    cache and build exception.
  - mypy: `--cache-dir=<temporary directory>` (or `--cache-dir=/dev/null` inside containers).
  - NuGet: `NUGET_PACKAGES` pointing to a run-specific directory or volume.
  - .NET build output: prefer building from a disposable copy outside the repository.
    `--output` and `--results-directory` redirect build output and test results, but not
    `obj/`; without a disposable copy, `obj/` is written into the repository.
- If a check cannot run without writing to the repository beyond the narrowly defined cache
  and build exception, stop and request a safe alternative.

## Docker isolation

If and only if Docker verification is explicitly authorized:

- Use a unique Compose project name and unique host ports. Pass every Compose file explicitly
  with `-f`; never rely on implicit loading of `docker-compose.override.yml`, which mounts
  `frontend/ScalpAI.Web` read-write.
- Always pass an explicit run-specific env file outside the repository with `--env-file`, so
  Compose never loads the repository `.env`. Follow "Run-specific env preparation" above:
  the user owns preparation before review, and the agent never receives, reads, displays or
  reports the secret or file contents; only the fingerprint-only access above is permitted.
  Never copy development credentials, ports or other values from `.env` or from the Compose
  defaults. The user sets
  every variable the Compose files require, including unique `POSTGRES_PORT`, `BACKEND_PORT`
  and `FRONTEND_PORT` values, to run-specific values. Record the exact file path and its
  user ownership in the preliminary and final verification plans. Preparation does not
  authorize verification: after diff approval, obtain separate authorization for the final
  plan. Creating, changing or deleting the file after review starts invalidates the review
  and subsequent approvals.
- For each explicitly selected Compose file, determine every variable it reads, including
  Compose control variables and interpolated variables. Include `POSTGRES_DB`, `POSTGRES_USER`,
  `POSTGRES_PASSWORD`, `POSTGRES_PORT`, `BACKEND_PORT`, `FRONTEND_PORT`, `LOG_LEVEL`,
  `BITVAVO_*` and `CANDLE_*` where used. Record the complete variable names, intended
  non-secret settings, and the user-confirmed credential source in the verification plan.
  Do not read the env file to establish or compare its values.
- Run every Compose command in a separate process with an explicitly cleared environment.
  Allow only the minimum non-secret operating-system and Docker connection variables needed
  for the authorized local Docker target; list their names and source in the plan. No
  inherited Compose control or interpolation variable may remain. Explicitly set only
  `BITVAVO_ENABLED=false` in that process as a controlled Compose interpolation override;
  all other Compose values come from the user-created run-specific env file. Verify the
  allowlist does not overlap any other variable read by the selected Compose files. If the
  clean environment, selected local Docker target or variable coverage cannot be established,
  stop. Do not read a secret file to resolve a conflict; a conflicting inherited shell
  variable requires stopping unless this explicitly authorized clean-process method is used.
- The user confirms the run-specific non-secret settings and that no other configuration
  enables exchange connectivity. Keep `BITVAVO_ENABLED=false` for every Compose invocation
  and stop if any selected service or configuration could still connect to an external
  exchange. Include process creation, environment clearing, allowlisting, the controlled
  override, user file preparation and all associated inspections in the verification plan
  and obtain explicit authorization before performing any of them.
- Inspect Compose configuration only with output that cannot contain interpolated variables
  or secrets, such as `docker compose config --no-interpolate`,
  `docker compose config --services` or `docker compose config --volumes`, as far as that
  yields the required information. Never use full `docker compose config` output when
  variables or secrets may be interpolated. Inspect every bind mount, named and anonymous
  volume, port and network before starting containers.
- Never use unfiltered `docker inspect`. Use only targeted inspection with explicit
  `--format` fields such as `{{.Id}}`, `{{json .Mounts}}` and `{{json .NetworkSettings.Ports}}`.
  Never inspect `Config.Env`, the full container configuration or any other secret-bearing
  field.
- Do not let verification containers write to existing repository files through bind mounts.
  Use read-only mounts or disposable copies outside the repository, and write only to the
  isolated write targets above. Do not mount sensitive host directories unless strictly
  required and explicitly authorized.
- Use isolated run-specific volumes; never attach existing development volumes. Preserve
  existing developer resources and data.
- For each Docker resource that may be eligible for automatic cleanup, apply a unique,
  run-specific ownership label at creation wherever Docker supports labels, and record its
  exact resource ID during this verification run.
- Stop before starting containers if mount ownership or write effects cannot be established.

### Explicitly isolated Compose process example

Every Compose invocation, including configuration inspection and authorized Compose cleanup,
uses this isolation method with the exact approved arguments. This example requires
PowerShell 7 on Windows and a runtime
supporting `ProcessStartInfo.Environment` and `ArgumentList`; if unavailable, stop rather
than falling back to an inherited environment. Before execution, the plan must bind the
absolute Docker executable, working directory, exact argument array, complete selected
Compose variable-name list and the allowlisted non-secret Windows/Docker variable sources.
Confirm the selected Docker target is local and authorized without displaying credentials.
All preparation, process creation, environment checks, output handling, write targets and
cleanup must be explicitly in the final plan and authorization. The example is not itself
authorization.

The fixed allowlist requires `SystemRoot`, `WINDIR`, `PATH`, `TEMP`, `TMP`, `USERPROFILE`,
`APPDATA` and `LOCALAPPDATA` as Windows base variables, plus `DOCKER_HOST`, `DOCKER_CONTEXT`
and `DOCKER_CONFIG` only when explicitly needed and listed in the plan. Restore only these
planned variables from the current process; every chosen variable must exist, be nonempty
and have a confirmed non-secret source.
Never add other inherited variables. If TLS/authentication variables or another source are
needed but isolation cannot be established with this allowlist, stop. Neither these values
nor the full environment may be displayed. The env file supplies all Compose values except
the mandatory `BITVAVO_ENABLED=false` override.

Bind `$dockerExe`, `$workingDirectory`, `$composeArgs`, `$composeVariableNames` and
`$baseVariableNames` to the approved inputs. `$composeArgs` starts with `compose` and contains
the explicit `--project-name`, `--env-file`, every `-f` and the exact authorized operation.
No secret appears in arguments. This example discards process output without logging or
returning it to the model and is only for operations whose required result is the exit code.
For inspections requiring evidence, retain the same isolation setup and use only an explicitly
authorized narrow output handler for demonstrably non-secret fields. Include that exact
handler in the plan and authorization; do not discard required evidence or claim complete
results when output is unavailable. If evidence cannot be obtained safely, stop.

```powershell
try {
    if ($PSVersionTable.PSVersion.Major -lt 7 -or
        -not $IsWindows -or -not $dockerExe -or -not $workingDirectory -or
        $null -eq $composeVariableNames -or $null -eq $baseVariableNames -or
        @($composeVariableNames).Count -eq 0 -or
        @($baseVariableNames).Count -eq 0 -or @($composeArgs).Count -eq 0 -or
        $composeArgs[0] -cne 'compose') {
        throw 'Missing isolation prerequisites.'
    }
    if (-not [System.IO.Path]::IsPathFullyQualified($dockerExe) -or
        -not [System.IO.Path]::IsPathFullyQualified($workingDirectory) -or
        -not (Test-Path -LiteralPath $dockerExe -PathType Leaf -ErrorAction Stop) -or
        -not (Test-Path -LiteralPath $workingDirectory -PathType Container -ErrorAction Stop)) {
        throw 'Invalid process paths.'
    }
    $allowlist = @(
        'SystemRoot', 'WINDIR', 'PATH', 'TEMP', 'TMP',
        'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
        'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG'
    )
    foreach ($name in @('SystemRoot', 'WINDIR', 'PATH', 'TEMP', 'TMP',
                        'USERPROFILE', 'APPDATA', 'LOCALAPPDATA')) {
        if ($baseVariableNames -cnotcontains $name) {
            throw 'Missing required base-variable selection.'
        }
    }
    foreach ($option in @('--project-name', '--env-file', '-f')) {
        if ($composeArgs -cnotcontains $option) {
            throw 'Missing explicit Compose option.'
        }
    }
    $psi = [System.Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $dockerExe
    $psi.WorkingDirectory = $workingDirectory
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.Environment.Clear()
    if ($psi.Environment.Count -ne 0) { throw 'Environment was not cleared.' }
    foreach ($name in $baseVariableNames) {
        if ($name -isnot [string] -or $allowlist -cnotcontains $name -or
            $composeVariableNames -icontains $name) {
            throw 'Invalid base-variable selection.'
        }
        $value = [System.Environment]::GetEnvironmentVariable($name, 'Process')
        if ([string]::IsNullOrWhiteSpace($value)) {
            throw 'Missing base variable.'
        }
        $psi.Environment[$name] = $value
    }
    $psi.Environment['BITVAVO_ENABLED'] = 'false'
    foreach ($name in $composeVariableNames) {
        if ($name -isnot [string] -or $name -cnotmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
            throw 'Invalid Compose variable list.'
        }
        if ($name -ine 'BITVAVO_ENABLED' -and $psi.Environment.ContainsKey($name)) {
            throw 'Unexpected Compose variable.'
        }
    }
    foreach ($name in $psi.Environment.Keys) {
        if (($name -like 'COMPOSE_*') -or
            ($name -ine 'BITVAVO_ENABLED' -and $baseVariableNames -cnotcontains $name)) {
            throw 'Unexpected process variable.'
        }
    }
    if ($psi.Environment['BITVAVO_ENABLED'] -cne 'false') {
        throw 'Exchange override is missing.'
    }
    foreach ($argument in $composeArgs) {
        if ($argument -isnot [string] -or [string]::IsNullOrWhiteSpace($argument)) {
            throw 'Invalid Compose argument.'
        }
        $psi.ArgumentList.Add($argument)
    }
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $psi
    if (-not $process.Start()) { throw 'Process did not start.' }
    $stdout = $process.StandardOutput.BaseStream.CopyToAsync([System.IO.Stream]::Null)
    $stderr = $process.StandardError.BaseStream.CopyToAsync([System.IO.Stream]::Null)
    $process.WaitForExit()
    $stdout.GetAwaiter().GetResult()
    $stderr.GetAwaiter().GetResult()
    $exitCode = $process.ExitCode
    $process.Dispose()
    "Compose exit code: $exitCode"
    if ($exitCode -ne 0) { exit 1 }
} catch {
    'STOP: isolated Compose process failed.'
    exit 1
}
```

This code checks only the child environment and process result, not the env-file contents,
mount safety, effective Docker target or full configuration. Establish those separately by
the already required authorized non-secret checks and user confirmations before starting
containers; otherwise stop. Do not echo exceptions or captured process/environment values.

## Disposable database

For migration verification and any database test that creates or drops schemas:

- Use a demonstrably disposable, non-shared database. Never run destructive migration tests
  or downgrades against the normal development database.
- Establish the actual host, port, database name and instance/container ID without reading
  `.env`, full connection strings, passwords, tokens or usernames. Use only non-secret
  sources, such as `docker compose config --no-interpolate` and container IDs of the
  run-specific database container. If needed, ask the user to provide these non-sensitive
  database identification details explicitly.
- The user provides the credentials for `TEST_DATABASE_URL` through a secured environment
  variable or a temporary, run-specific credential. Never display, log or report the value
  of that variable, and never read `.env` or secret-bearing configuration files to obtain it.
- Report only these non-sensitive database identification details: host, port, database name
  and instance/container ID.
- Ensure the target contains no user data and is not shared. Apply the same rules to tests
  that create or drop schemas.
- Stop if the database target cannot be safely established, its disposability cannot be
  proven or credentials cannot be handled safely, and request a safe alternative approach.
- The verification authorization covers only the database target (host, port, database name
  and instance/container ID) and credential source stated in the verification plan. If
  either changes, that authorization lapses; stop and obtain new explicit authorization.

## Git and secrets

- Never stage, unstage, commit, reset, revert, checkout, stash or otherwise alter the index,
  refs or working tree.
- Use only strictly read-only Git inspection with `--no-optional-locks`.
- Redact passwords, tokens, API keys, connection strings and all other secret values.
  Prefer environment-based secret passing over command-line arguments.
- Never print `.env` or secret-bearing configuration. Reports must contain only redacted
  commands and output.

## Cleanup

- Broad, global and destructive cleanup/prune operations are always prohibited, for example
  `docker system prune`. Never clean up shared or default Compose projects.
- Targeted cleanup is not automatically authorized by permission to run tests or Docker
  verification. List every cleanup operation in the verification plan before execution, and
  obtain explicit verification authorization covering each operation. If cleanup is not
  explicitly authorized, leave the resources untouched and report them.
- Before removing any Docker resource, verify both its exact resource ID recorded during this
  verification run and its matching run-specific ownership label applied at creation. If a
  resource cannot be labelled, or its ID and label cannot both be verified, do not remove it
  automatically; leave it untouched and report it.
- Removing the run-specific env file and the baseline directory is targeted cleanup and must
  be listed in the verification plan and explicitly authorized. Remove only the exact paths
  recorded in the plan, never wildcards or other paths, and only after the final comparison
  and report data are complete. Before removal, verify that each path matches the recorded
  path exactly, lies outside the repository and belongs to this run. Verify specifically that
  the user created and owns the env file for this run, and that this run created the baseline
  directory. If location or ownership cannot be verified, leave it untouched and report the
  path. Never display the env file's content. File changes remain subject to the existing
  review and approval invalidation rules.
- Never remove existing or shared resources. Remove images only if this run created them and
  they are not shared or used elsewhere.
- If ownership cannot be proven, leave the resource untouched and report it. Do not rely on
  labels alone or names/patterns alone.

## Reporting and stop conditions

For each check, report:

- Exact command with secrets redacted, working directory and actual process exit code.
- Complete passed, failed and skipped results; redacted warnings and errors.
- Resolved mounts, ports and database target, redacted.
- Cleanup results, removed resource IDs and remaining resources.
- Only `EXEMPT` or `NOT EXEMPT` per deviation from the Git-status snapshot comparisons,
  including expanded snapshots; never raw status, raw comparisons, contents or hashes.
- The Compose variable names and isolated-process allowlist used, without secret values;
  report whether isolation and the disabled exchange setting were established.
- For each fingerprinted file: path and `CHANGED` or `UNCHANGED` only; use `ENV FILE` or
  `BASELINE` instead of external env-file or baseline paths. Never show contents or hashes.

Do not claim success based on partial output. Stop immediately on unexpected failures,
uncertain timeouts, unsafe mounts, database ambiguity, resource-ownership ambiguity, any file
change outside the narrowly defined cache and build exception, or when a reliable
before/after comparison is not possible. Report the state and wait for instructions.

Stop after the report.
