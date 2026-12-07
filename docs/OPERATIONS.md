# Operations

## GitHub Release production update

### First installation of the updater

The production version that predates the Release updater cannot update itself. Deploy the first updater-capable commit with the existing verified V3 deployment package and the normal production-safe procedure. Do not replace the production source tree manually.

If the installed updater itself is blocked by a known download-control bug, use a CI-verified local V3 bootstrap package containing the exact V3 ZIP and `.metadata.json`. The bootstrap must verify filename, byte count, SHA-256, package revision and embedded manifest before invoking the normal `Deploy-FullBugRepairSafe.ps1`; it is only a transport/bootstrap path, not a weaker deployment path.

### Normal later update

1. Merge a tested change to `master`.
2. `.github/workflows/build-production-safe-deployment-v3.yml` runs the full target tests, PowerShell parsing, dependency audit, V3 package build and package integrity checks.
3. The build job uploads the ZIP and `.metadata.json` as a CI artifact.
4. On a `master` push only, a separate `publish-release` job downloads that verified artifact and publishes it as the latest GitHub Release.
5. Open the 6178 `/system` page and use **检查更新**.
6. For the private repository, configure a read-only GitHub token once. The value is not returned by the API or page.
7. Click **一键升级** and confirm. The start request only creates a background update worker and returns immediately; the page then polls local state.
8. During download, use **暂停下载** to preserve the `.part` file, **继续下载** to resume it, **重新连接** to close the current HTTP connection and reconnect from the same breakpoint, or **清空断点重下** to intentionally delete the current target package/partial and restart from byte 0.
9. The downloader uses 64 KiB chunks for responsive progress/control checks. In addition to socket read timeout, a low-speed window prevents trickle traffic from remaining fake-alive forever. Defaults are about 30 seconds below 32 KiB/s; `LOLAPI_UPDATE_LOW_SPEED_WINDOW` and `LOLAPI_UPDATE_MIN_BPS` can tune this.
10. The updater verifies metadata, target commit, package revision, SHA-256, safe ZIP paths and embedded manifest safety flags before starting the deployer.
11. On Windows, the verified `Start-VerifiedReleaseUpdate.ps1` helper is owned by Windows Task Scheduler rather than relying only on a `DETACHED_PROCESS` grandchild of the NSSM service. The updater creates/overwrites the fixed task `LOLDataSystem-ReleaseDeploy`, runs it as `SYSTEM` with highest privileges, and starts it immediately.
12. The Task Scheduler launcher writes its real PowerShell PID to `deployment.pid` before doing deployment work. The updater waits for this handshake; no PID means the deployment was not actually started and the state is failed rather than scheduled.
13. After the handshake, the launcher writes the first `launch.log` line and redirects helper output there. The deployer's PowerShell transcript remains `update.log`. The launcher process is owned by Task Scheduler, so it survives 6178/NSSM service-tree replacement during the V3 switch.
14. `scheduled` is only a transition state. `/admin/update/status` checks the deployment PowerShell PID and the current production commit: live PID => `deploying`; dead PID + target commit active => `complete`; dead PID + old commit => `failed`. The WebUI keeps polling through `scheduled/deploying` instead of stopping at “process started”.
15. If the helper fails before `Start-Transcript`, use `launch.log`; if it entered the deployer, use `update.log`. A valid Task Scheduler start must never leave both the PID handshake and launch diagnostics absent.
16. Candidate preflight native processes (Python/Node) must not be invoked directly under WinPS 5.1 with `$ErrorActionPreference = "Stop"`. The verified V3 artifact uses a `System.Diagnostics.Process` wrapper that captures stdout/stderr into the transcript and treats only a nonzero native ExitCode as failure. Benign warnings on stderr remain visible but cannot abort a successful command.

### Private Release download acceleration

The repository is private, so public GitHub proxy services are only best-effort candidates. They are probed without credentials and are never given the GitHub Release Token. A public proxy failing with 404/403/timeout is expected and must not cause credential forwarding.

For the private Release fast path:

1. The updater authenticates only to the official GitHub asset API with the read-only token and requests the ZIP asset with redirects disabled.
2. A 30x redirect is accepted only when the destination host is an allowlisted GitHub-owned asset host: `release-assets.githubusercontent.com` or `objects.githubusercontent.com`.
3. The temporary signed asset URL remains in process memory. The full signed URL is not written to `update-state.json`, logs, task arguments or public mirror requests.
4. The official signed CDN candidate defaults to 6 parallel Range requests. `LOLAPI_UPDATE_CDN_CONNECTIONS` may tune this from 2 through 8.
5. Existing contiguous `.zip.part` bytes remain the resume prefix. Parallel segments are temporary files; only a provably contiguous prefix is committed back to `.part` if pause/reconnect/failure interrupts the parallel transfer.
6. Every Range response must be HTTP 206 with an exact `Content-Range`. If the CDN does not support the required Range semantics, the updater falls back to a single connection against the same official signed URL and continues from the contiguous `.part` prefix.
7. The final ZIP is never trusted merely because the CDN transfer completed. The official Release metadata SHA-256, safe ZIP extraction and embedded V3 manifest checks remain mandatory before Task Scheduler deployment starts.

China-friendly public acceleration prefixes may be added or removed over time; runtime parallel probing and failover are the source of truth, not a hard-coded assumption that any free proxy will stay healthy.

### Release freshness and downgrade guard

Idle updater state is not allowed to trust a persisted `failed`, `interrupted`, `stalled` or old completed target as the newest release forever. When there is no live worker or deployment process, **检查更新** refreshes GitHub `releases/latest` and its metadata, then checks the commit relationship using GitHub's official Compare API.

The relation is evaluated as `current...target`:

- `identical` — current production and Release target are the same commit; no update is offered.
- `ahead` — the Release target is ahead of current production; this is the only relation that enables a normal forward one-click update.
- `behind` — the Release target is already contained in current production; the Release has not caught up and the updater must not downgrade production.
- `diverged` — the histories have split; automatic update is blocked.
- API error / unknown relationship — fail closed and block the update rather than guessing.

A previous failed task remains available only as `last_update_state` diagnostic history. It must not replace the freshly queried Release name/target in the idle status response.

The same relationship guard applies before **一键升级**, **继续下载**, **重新连接**, and **清空断点重下**. A stale `.part` or verified ZIP is never a reason to install a target that is behind the current production commit. If the saved target is behind, diverged, or cannot be verified, recovery actions are blocked until a safe forward Release exists.

Active worker and deployment polling remain local-only. The updater does not call GitHub Compare on every 1.2-second progress poll; GitHub refresh/compare happens only when the updater is idle or reconciling a finished task.

### Interrupted update recovery

`update-state.json` is persistent evidence of the last known state, not proof that a worker still exists. Active worker state includes the current process PID, run id and heartbeat.

When a newly started 6178 process finds an old active download state whose worker does not belong to the current process, it changes the state to `interrupted` and keeps the existing `.part` file. The operator can then use **继续下载** or **重新连接** only if that saved target is still a verified forward target; a service restart is not required just to recover a download.

A live worker whose heartbeat becomes unexpectedly stale is surfaced as `stalled` so the UI offers reconnect/recovery instead of indefinitely presenting a healthy-looking download.

Deployment is different from interrupted download. While the Task Scheduler-owned deployment PID is alive, download reset/reconnect controls are disabled so the verified package cannot be deleted and a second upgrade chain cannot be started underneath the active deployer.

A failed deployment does not invalidate an already verified final ZIP. If `downloaded_bytes == package_bytes`, SHA-256/manifest verification previously succeeded, and the saved target is still a safe forward target, retrying the deployment launcher should reuse the existing staging package rather than downloading the same 80+ MiB asset again.

### Production-machine updater state

Pre-DLM-002 default Windows directory (retained for compatibility control state and old payloads):

`%PROGRAMDATA%\LOLDataSystem\updates`

Files include:

- `github-release-token.txt` — private-repository Release token; never committed or returned by the API.
- `update-state.json` — update state, worker identity, heartbeat, deployment PID and download progress without the token.
- `release-<id>-<sha>/` — verified staging directory, `.part` breakpoint/final ZIP, `Start-VerifiedReleaseUpdate.ps1`, `Task-VerifiedReleaseUpdate.ps1`, `deployment.pid`, `launch.log` and `update.log`.

Task Scheduler uses the fixed task name `LOLDataSystem-ReleaseDeploy`; a later update replaces that task definition instead of creating an unbounded number of tasks.

`LOLAPI_UPDATE_HOME` can override the updater directory. `LOLAPI_UPDATE_GITHUB_TOKEN` can supply the token from the environment instead of the token file.

Public mirror candidates are never given the private GitHub token. For a private repository they may fail authentication; the updater safely falls back to the GitHub-owned signed asset/CDN path and then the authenticated API path rather than leaking credentials to a third party.

GitHub commit-relation checks use the same read-only token only against `api.github.com`; the token is never forwarded to public acceleration mirrors.

### Windows service restart verification

The `/system` **重启服务** action is not considered successful merely because an external `Restart-Service` command was launched.

1. Before scheduling restart, the controller reads `sc.exe queryex LOLDataSystem` and records the service PID.
2. The detached PowerShell restart is scheduled and the UI enters a waiting/verification state.
3. After 6178 returns, `/admin/service/status` reads the new service PID.
4. The restart is `verified` only when the service is `Running` and the PID is non-zero and different from the recorded PID.
5. If no PID replacement is observed within about 60 seconds, the result becomes `unverified`; the UI must not claim success.

Because NSSM can restart the supervisor and its 5001/6178 children within a few seconds, a browser page being reachable shortly after `Restart-Service` is normal and by itself proves neither success nor failure. PID replacement is the verification signal.

### Safety gates

The WebUI updater refuses to schedule deployment when any of these checks fail:

- non-Windows platform;
- latest Release unavailable or private-repository Token missing;
- current/target commit relation is `behind`, `diverged`, or cannot be safely confirmed as a forward update;
- unexpected number/name of V3 ZIP or metadata assets;
- metadata schema, filename or target commit mismatch;
- non-V3 package revision;
- missing UTF-8 parser, baseline-readiness, native Git stderr-safety, or native process stderr-safety flags;
- ZIP byte count or SHA-256 mismatch;
- ZIP path traversal;
- embedded manifest target/revision mismatch;
- missing candidate-test, automatic-rollback, offline-dependency, UTF-8, baseline-readiness, native Git stderr-safety, or native process stderr-safety manifest flags;
- deployment script missing or introducing mandatory parameters the updater cannot resolve;
- Windows Task Scheduler cannot register/run the verified helper or no `deployment.pid` handshake is observed.

The Task Scheduler action contains only local verified staging paths; the GitHub token is never placed in task arguments, task files or launch logs.

Resetting a partial download is confined to the updater home and a strictly validated V3 package filename. Pause/reconnect/resume never weaken the package integrity or commit-relationship gates.

The V3 deployer remains the final authority for candidate testing, production backup, service switch, readiness verification and automatic rollback.

### Emergency local hotfix on the production tree

The normal path is always a tested `master` commit built into a V3 Release. A hotfix may touch the production tree directly only while a Release is being prepared, and only in this order:

1. Create a worktree from the **deployed** commit, not from `master` when the two differ: `git -C <prod> worktree add <dev-tree> -b hotfix/<task> <deployed-sha>`.
2. Commit the runtime change together with its regression test. `ops/run_service.ps1` compares runtime files against `build-info.json` and refuses managed startup on a mismatch, so an uncommitted working-tree edit can never be deployed.
3. `git -C <prod> checkout <hotfix-sha>`; production stays on a detached HEAD, exactly like a normal deployment.
4. Regenerate metadata: `powershell -ExecutionPolicy Bypass -File scripts\Generate-BuildInfo.ps1 -Release hotfix-<task>-<sha12>`.
5. Run the supervisor's own gate before restarting anything: dot-source `scripts\RuntimeSourceManifest.ps1` and call `Assert-RuntimeSourceManifest` against `build-info.json`'s `source_manifest`. A failure here means the service would refuse to start after the restart.
6. Restart `LOLDataSystem`, then verify by behaviour (the page returns 200, the listening PID actually changed), not by the restart command's exit code.
7. Roll back with `git checkout <previous-sha>` plus the backed-up `build-info.json`, then restart again. Ship the change through the normal Release flow afterwards; a hotfix must not stay a local-only commit forever.

## Development verification gates

### Ruff correctness gate

`.github/workflows/tests.yml` runs a mandatory `python-quality` job for pull requests targeting `master` and for pushes to `master`. The job installs the pinned Ruff version and executes:

```text
ruff check . --output-format=github
```

For local parity, use the same pinned version declared in the workflow:

```text
python -m pip install ruff==0.16.7
ruff check . --output-format=github
```

Ruff policy lives in `pyproject.toml`. Phase 1 intentionally enables correctness-oriented rules only (`E9`, `F63`, `F7`, `F82`) so this gate catches real Python mistakes without mixing in a repository-wide formatting rewrite.

When updating Ruff, change the pinned version in `.github/workflows/tests.yml`, run that exact version locally with `ruff check . --output-format=github`, run the normal unit-test/compile verification for the affected change, and update this runbook if the command, selected rules, or verification procedure changes. Do not silently widen lint rules in an unrelated feature PR.

## SO1 HTTP candidate (not yet accepted)

Keep production on its existing Playwright configuration until the candidate passes an authorized staging and V3 verification. The candidate's readiness probe performs one bounded read-only session check and cannot establish a login. A missing or rejected session is not ready. Startup attempts a single bounded initialization of the configured primary session; the existing authenticated administrator action can explicitly initialize it again. Neither path rotates accounts on rejection. An explicitly selected HTTP transport does not silently fall back on import errors. Cookie files use account hashes rather than names; legacy snapshots are not implicitly imported. Restrict the service working directory to the service identity and administrators; never include session snapshots or local credentials in release or diagnostic artifacts. Rotate exposed credentials and revoke old sessions locally. Do not disable the build-info gate to work around a failed readiness check.

The legacy `so1_browser` and `so1_session` readiness fields retain their existing V3 semantics. `/health` additionally reports `so1_transport` from the actual client (or `unavailable` if no client exists). The configuration page reports the saved transport and credential-presence flag as read-only configuration, not as proof of the current runtime. Unknown transport configuration is rejected rather than silently falling back. Do not interpret a successful V3 artifact build as a live service-switch verification.

### Offline WebUI preflight and candidate diagnostics

The verified V3 deployer explicitly passes `--allow-missing-node` to `tests/check_ui_assets.py`. All non-Node asset checks remain mandatory. If Node is present, all JavaScript syntax checks must pass; if absent, only the duplicate local syntax check is omitted with a warning. CI always invokes strict mode and also exercises the offline missing-Node branch before packaging. Node.js is not a required production runtime dependency. New candidate directories grant read/traverse rights to built-in Administrators by SID, retaining existing SYSTEM and other ACLs; use an elevated administrator session for diagnosis. No existing production ACL or failed candidate is modified by this preflight adjustment. A new release has a different target commit and must be downloaded and verified normally.

### V3 build-info provenance

The V3 ZIP embeds `payload/build-info.json`, generated by the repository's `scripts/Generate-BuildInfo.ps1` against the immutable target worktree. The V3 CI gate checks its full target commit, clean state, 121-file runtime manifest (DLM-002), and the `services/lolban_service.py` and `services/api_parser_center.py` hashes against the target worktree; the embedded file is also covered by the package manifest hash. The deployment helper continues to regenerate the production-root `build-info.json` after checking out the target commit; the embedded copy is build provenance, not a hand-authored replacement.


## Service quality operations

After a verified V3 update, open 6178 `/service-quality`, authenticate using the existing administrator mechanism, and check collector heartbeat and runtime build. Normal traffic populates history; no traffic means no samples. Use the range, feature and build filters, request trace lookup and sanitized summary export. A stale heartbeat or dropped events means incomplete evidence. The local `data/service-quality.db` and SQLite sidecars are mutable runtime data, not source-manifest files; preserve them across upgrade and rollback. Do not copy an active WAL database as a plain file; use SQLite backup or a stopped-service consistent copy. Do not use the quality page to probe upstream accounts. Compare like traffic, transport and cache conditions before attributing changes to a release.

## LAPI-DLM-001 acceptance and storage incident runbook

1. After verified upgrade, inspect /build-info and 5001/6178 health; open authenticated 6178 /storage-governance after the collection grace. Confirm build, freshness, actual volume free bytes, bounded row count, last reaper, allocated table bytes and separately binlog bytes/variables. Unknown and incomplete are not zero. Compare samples after one hour and seven days.
2. Verify a normal battle query and an upstream fallback within the 7-day maximum; old or invalid age is not eligible. Simulate optional storage failure only in staging. Measure latency, concurrent writes, skipped persistence, retention backlog, disk pressure and quality WAL behavior. Validate deployment rollback retains existing runtime data; do not test against real user data without explicit approval.
3. Before changing MySQL settings, obtain read-only SHOW VARIABLES for version, log_bin, binlog_expire_logs_seconds / expire_logs_days; SHOW BINARY LOGS; information_schema table sizes; filesystem volume free space; backup age, replication and PITR needs. Do not assume 14 days is an engine default. No automated purge or OPTIMIZE TABLE. For physical reclamation evaluate InnoDB tablespace mode, required temporary space, locking, backup and rollback; use an independently authorized maintenance window.
4. Inventory measures directory logical file sizes, not exact on-disk allocation. The cache reaper may temporarily increase binlog. It budgets at most 16 MiB of candidate payload (not a guarantee of physical binlog bytes), defers critical/unknown data volumes, and reports oversize rows. Existing MySQL physical allocation and legacy data can exceed the new logical admission cap. SQLite main page limit does not bound all WAL bytes; writer checks WAL at 64 MiB and defers new writes if checkpoint cannot reduce it. No automatic vacuum. Log reader searches only final 2 MiB. Existing stdout/stderr and supervisor logs, complete packages, active extraction, rollback/config backups, diagnostics and business history remain visible/protected rather than blindly removed.
5. New policies are initial defaults, not tuned production quotas. Record real daily write volume and fallback usage, then approve any tuning or changes to recovery policy separately. The owner operates production update and acceptance.

## DLM-002 production storage transition

The first DLM-002 update must be downloaded using the currently installed updater's existing location (normally %PROGRAMDATA%\LOLDataSystem\updates). Do not manually move that active staging folder or its state/marker files. After upgrade, check /build-info, 5001/6178 health and authenticated /storage-governance. The default new download directory is <project>-data\updates beside the project; the updater page reports the exact release-specific manual package folder. A matching existing legacy ZIP/partial can be reused in place with normal SHA-256/manifest verification. A new target uses the new root. New V3 default backup/candidate locations are <project>-data\backups and <project>-data\candidates; later helpers explicitly pass the effective same-volume paths. Existing old backup/candidate folders remain protected. LOLAPI_DATA_HOME is an optional absolute administrator-controlled deployment artifact root, not a live SQLite/MySQL relocation switch. Existing LOLAPI_UPDATE_HOME retains its former full override semantics; changing it may change where state/token are read and requires an idle, authorized migration and restart. Do not change either path while an update/deployment is active. New updater staging must be outside the checkout and is restricted to SYSTEM/Administrators before use; do not use shared or untrusted storage. If permissions prevent staging, fix the service-owned directory through the administrator, do not bypass the safety check.

The original ProgramData update-state.json and github-release-token.txt remain in the compatibility control root. Do not delete the old root wholesale. The existing application databases, JSON states, config, SO1 sessions and logs remain at their original locations and continue to be backed up by the existing V3 contract where applicable. The storage page displays resolved paths and logical byte counts; it may report overlapping paths and missing/unknown data. Existing historical ZIPs, rollback backups, candidates and MySQL data are not moved or deleted automatically. To reclaim old volume space, first verify no active deployment, exact restore references, measured volume use, and a tested recovery plan. MySQL migration is separate (DBMS backup/restore, service config, binlog recovery objectives, verified consistency). The initial release does not grant permission to purge or move production database files.


## BDU coordinated rollout (candidate)

- Backend: use the existing V3 exact-master ZIP plus matching metadata Release
  channel. Do not install a PR build as a formal release.
- Consumer: use the existing GroupGuard exact-main successful self-update
  artifact and plugin distribution workflow where applicable. Update backend
  first; new tail requests must not be silently interpreted by an old backend.
- Verify ordinary query, time text, list plus third-match selection, region and
  mode filters, text/image fallback, cache source and data timestamp. Use
  operator-authorized samples only, including success with optional metadata
  absent or unknown. Verify explicit refusal has no image, raw payload, cache
  or snapshot disclosure. A returned PRIVATE label alone does not establish
  permission to redistribute data; use fixtures with confirmed authorization.
  The compatibility correction only changes lolapisevers; the existing
  GroupGuard 4d781b52697e build remains compatible.
- Verify real cold/warm query and end-to-end P95, image bytes, snapshot writes
  and fallback under network failure, plus exact commit/build identity. No
  new secrets/configuration, no bulk delete or production restart in this PR.

## SBC coordinated upgrade

1. Verify the V3 Release built from master. Check the ZIP, metadata,
   embedded manifest, build identity and Windows runner evidence.
2. In lolapisevers WebUI /system, choose **检查更新**, then **一键升级**.
   Verify the expected installed build, /api/v1/query/capabilities and an
   authorized legacy and canonical battle request.
3. In GroupGuard WebUI check for an update from the successful main push
   artifact. Verify the installed build and run GroupGuard command acceptance.
   The existing plugins Release distributes the OneBot package separately.
4. Updater-capable service installations can skip intermediate releases if the
   target is a verified forward descendant. A pre-updater installation uses
   the existing verified V3 bootstrap. SBC requires no config or data migration.

## BDU-VQ rendering acceptance

Run python -m tests.bdu_render_evidence --output <directory> to generate
synthetic PNGs and measurements. The pull request workflow provides comparable
before/after artifacts with matching inputs on the same Linux runner. Each
representative view gets three unmeasured warmups and 30 measured renders
with PNG dimensions, encoded size, actual JSON envelope size including
Base64, median and P95. Controlled ASGI match measurements run 20 cold/warm
pairs with a 10 ms synthetic upstream and an eight-query burst. Peak process
RSS includes the benchmark and ASGI workload. These are fixture measurements.

Update the V3 service through the usual /system one-click update and verify
the installed build identity. On an authorized test account, check a
Hextech list then its first match, a standard ranked match and an Arena
match when available. Review the team grouping, target, items/spells, unknown
values, source freshness, and guidance. Test plain text and forwarded output
through the installed GroupGuard. Inspect images at ordinary mobile QQ size.
A service-only update is sufficient for existing SBC consumers.
