# Python pull-request CI

This document covers RITSU Issue #8 only. The workflow lives at
`.github/workflows/python-quality.yml`. It does not activate KAGARI, execute
Home Lab operations, release artifacts, or modify branch protection.

## What runs

- Trigger: `pull_request` targeting `main` (`opened`, `reopened`,
  `synchronize`, `edited`, `ready_for_review`). The `edited` event also
  covers retargeting an existing PR to `main`, at the cost of rerunning
  checks on PR metadata edits. No privileged `pull_request_target`.
- Runner: GitHub-hosted `ubuntu-24.04`, job `python-quality (PR HEAD)`,
  timeout 30 minutes, read-only `contents: read` token.
- Source identity: checkout uses `github.event.pull_request.head.sha`
  with Git credentials not persisted. The next step compares `git rev-parse HEAD`
  with the event SHA before any test.
- Toolchain: Nix installer and checkout actions pinned to immutable full SHAs;
  `nix develop --no-update-lock-file` honors `flake.lock`, and existing
  `just project::check` runs doctor, Ruff format/lint, Mypy, Pytest
  (`uv run --locked` honors `uv.lock`), followed by the documented
  build SKIPPED message. No replacement of project check semantics.
- The pinned Nix installer receives GitHub's short-lived, read-only
  `GITHUB_TOKEN` and automatically writes it to `/etc/nix/nix.conf` even
  when `github_access_token` is empty. The immediately following fail-closed
  step removes all `access-tokens` lines and checks that none remain **before**
  `nix develop` executes PR-controlled code. This is NOT a token-free
  installer, and the token-handling boundary within the pinned installer is
  trusted. No extra secrets are provided.
- The installer uses `--no-daemon` (single-user mode on hosted Ubuntu),
  avoiding a background Nix daemon retaining the token after configuration
  removal. KVM and Nix `trusted-users` escalation are disabled. Nix builds
  then run as the ephemeral runner user rather than isolated daemon build
  users; the GitHub-hosted VM remains the trust boundary, not a sandbox
  for malicious PR code. The hosted runner retains its normal sudo capabilities.
  Public Nix/GitHub package downloads still require outbound network and
  may encounter unauthenticated GitHub API rate limits after token removal.
- No self-hosted runner, SSH to Adam, Home Lab endpoints, KAGARI Task,
  external deployment, uploaded artifact, or repository mutation.

## Evidence and limitations

`pull_request` normally labels a workflow run with a synthetic merge SHA.
This job tests the exact PR source HEAD instead, records its SHA in the job
log, and fails if the checkout SHA is different. The GitHub check-run
may still be associated with the PR merge ref; the checkout proof is
required before describing a result as an exact-head source test.

After opening a Draft PR, confirm its current head SHA, locate the job
`python-quality (PR HEAD)`, read its printed `Testing RITSU PR HEAD: ...`,
and ensure Ruff, Mypy, and Pytest all ran under `project::check` and that
the job concluded `success`. The existing build step reports SKIPPED;
do not claim a build test.

Negative assurance must be demonstrated on a disposable test-only branch
or isolated rehearsal by introducing one failing test and confirming the
quality job fails. A local failure alone does not prove GitHub job behavior.
Remove that induced failure before any Ready/Merge.

Branch protection required-check settings, CI activation, PR Ready/Merge
and all KAGARI/legacy v3 Task actions require separate authorization.
