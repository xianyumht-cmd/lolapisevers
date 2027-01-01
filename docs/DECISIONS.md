# Technical decisions

## 2027-01-01 — 临时限定 pip-audit 例外：Pillow CVE-2026-137940

- Decision: 在 Pillow 13.1.0 发布前，`tests.yml` 与 V3 构建 workflow 的 `pip_audit --strict` 仅对 `CVE-2026-137940` 增加 `--ignore-vuln`；其余依赖审计保持严格。
- Reasons: 当前 PyPI 最新 Pillow 仍是 13.0.0，13.1.0 尚未发布。NVD 描述该漏洞位于 `ImageMath` 的 `DIV_I`/`MOD_I` 整数除法/取模。仓库代码没有导入 `ImageMath`，也不使用这两个操作符，当前不可达。
- Consequences: 一旦 Pillow 13.1.0（或更高修复版）可用，应升级 `requirements.txt` 并移除两处 `--ignore-vuln`。若未来引入 `ImageMath` 除法/取模，必须先升级 Pillow。

## 2027-01-01 — WeGame 作为 So1 查战绩失败时的可选兜底 provider

- Decision: 保留 So1 为主 provider；仅当 So1 战绩查询抛异常或返回不可用战绩载荷时，调用已登录 WeGame 机器的 LOL 助手网关 `/wegame/cross_raw`，把结果投影为现有 legacy basic/ranked/history 三键结构。`query_profile` 使用 `/wegame/basic` 做同类兜底。`WEGAME_GATEWAY_URL` 为空时完全不改变现有行为。
- Reasons: So1 对隐藏玩家可以成功返回 `privacy=PRIVATE`，WeGame 对隐藏玩家固定拒绝 `8000021`，因此兜底不能取代 So1 主路径；WeGame 只提供近期对局且 `puuid` 实为 WeGame openid，不能与 So1 的 Riot puuid 历史快照混用。
- Consequences: 兜底结果在 basic 中携带 `_resolved_provider=wegame`（`_resolved_` 前缀使其不会出现在对外 raw 输出），`query_cross` 不将这类结果写入 So1 历史快照，也不参与 So1 的 partial-history 快照恢复。配置面纳入 `AppConfig`、`ops/app_env.example.ps1` 与 6178 主配置 WebUI/管理 API；启用 URL 时必须配置 Token，Token 只显示配置状态。WeGame 回退失败仍以 `So1ClientError` 收敛到原有“战绩查询暂不可用”503 语义。

## 2026-12-04 — WeGame 处罚领域契约与低覆盖率回退

- Decision: 为实际 JudgeLogin HTTPS 端点内置 v2 语义解析，并由有效配置自动显示该模式；不以可编辑的 Provider ID 或旧固定规则判定。保留用户启用状态、顺序、请求参数和密钥设置。
- 依据[观察契约](contracts/WEGAME_JUDGELOGIN.md)，用 `type=2` 确认处罚、用 `type=3` 确认提示；规则名只补充子类型。保持处罚与登录状态两个维度，即使无处罚也可以需要验证。未知类别且没有正向处罚证据时返回评估不可用，明确区别于无效响应和上游不可用。
- 旧 status 仍为正常/封禁，冻结与多处罚的精确状态位于 account_status；旧消费者仍能避免把受限账号当作正常。原始解冻 URL 与 trace_id 不进入公开结果。
- 如已启用完整限制查询端点，低覆盖率 clear 不能证明正常；仍可返回已确认的其他 Provider 封禁或带明确陈旧提示的处罚。未知状态不缓存。

## 2026-08-24 — Production updates use verified GitHub Releases

**Decision**

Future WebUI self-updates use GitHub Releases containing the existing V3 production-safe ZIP and its `.metadata.json`, rather than `git pull`, source-tree overwrite, or temporary GitHub Actions artifacts.

**Reasons**

- Release assets are immutable, auditable deployment inputs tied to a concrete commit.
- The V3 package already contains candidate validation, offline dependencies, production backup, readiness verification and automatic rollback.
- A running 6178 process must not overwrite its own source tree. WebUI only downloads and verifies the release, then starts an external PowerShell deployment process.
- Actions artifacts remain useful for PR candidate testing, but are retention-limited and are not a durable production update channel.

**Consequences**

- Every `master` push is tested and packaged; only after the V3 job succeeds can a separate job with `contents: write` publish the latest Release.
- Private-repository production machines need a GitHub token with only the permissions required to read Releases/contents. The real token is never returned by the WebUI.
- The updater rejects unknown package names, mismatched target commits, invalid SHA-256 values, non-V3 metadata, missing safety flags, path-traversal ZIPs, or embedded manifests that do not match the release target.

## 2026-08-24 — Release download control uses a background worker, not a long-lived request

**Decision**

The 6178 Release updater runs download/verification as a process-local background worker. The start API only accepts the task and returns; WebUI progress/control requests are separate short HTTP calls. Persisted state is not treated as proof that a worker is alive.

Windows service restart verification is likewise based on an observed service PID replacement, not on whether `Restart-Service` was successfully launched or whether the WebUI quickly became reachable again.

**Reasons**

- A long-lived `/admin/update/start` request couples browser/network lifetime to an 80+ MiB download and makes pause/reconnect semantics awkward.
- `update-state.json` survives process restarts, while Python download threads do not. Therefore a persisted `downloading` value can become false evidence after service restart.
- Socket read timeout does not detect a connection that continually trickles data below a useful throughput.
- NSSM can stop and restart the service and both child servers in a few seconds, so browser reachability cannot distinguish “never restarted” from “already restarted”.

**Consequences**

- Active update state includes worker PID, run id and heartbeat. A new process that sees an orphaned active state converts it to `interrupted` and offers breakpoint resume.
- WebUI exposes pause, resume, reconnect and explicit reset-from-zero controls.
- Download progress/control checks use smaller chunks plus a low-speed time window; low-speed reconnect keeps `.part` and never bypasses SHA-256/manifest validation.
- Service restart is only marked `verified` after `Running` is observed with a new non-zero PID; timeout leaves the result `unverified`.

## 2026-08-24 — ARAM recommendations must not invent combination win rates

**Decision**

The sea-rune image may derive practical pick directions from single-augment win rate and popularity, but derived recommendations must be labeled as such and must not be displayed as measured three-augment combination win rates.

**Reasons**

The current OP.GG upstream parser supplies per-augment performance/popularity data. Combining those values mathematically would not create a statistically valid observed combination win rate.

**Consequences**

- The image groups augments by quality and shows single-augment metrics directly.
- “稳健首选 / 高胜上限 / 热门容错” are decision aids derived from single-augment data.
- The rendered image explicitly states that those routes are not measured three-augment combination win rates.

## 2026-08-25 — Release self-update is forward-only and ancestry-gated

**Decision**

The WebUI updater may automatically install a Release only when GitHub can prove that the Release target is a descendant of the currently running production commit. A different SHA is not sufficient evidence of an upgrade.

Idle updater status refreshes the latest Release instead of letting an old failed/interrupted `update-state.json` remain authoritative. Commit relationship is evaluated against GitHub's official Compare API using `current...target`.

**Reasons**

- A production machine can legitimately run a tested PR candidate that is newer than the most recently published Release. In that state, `target != current` would incorrectly treat an older Release as an upgrade and could roll production backward.
- A persisted failed task describes an old attempt, not the current release channel. It must remain diagnostic history rather than determine the newest available target indefinitely.
- Production repositories may not have every future Release commit object locally, so a local-only `git merge-base` check is not reliable enough for the release channel. GitHub already has both commits and can authoritatively compare them.

**Consequences**

- `current...target = ahead` is the only normal automatic forward-update relation.
- `identical` means no update is required.
- `behind` means the Release is older than current production and downgrade is blocked.
- `diverged` or an unavailable/unknown relationship is fail-closed; automatic update is blocked rather than guessed.
- The same guard applies to start, resume, reconnect, and reset paths, not only to the WebUI button state.
- Active download/deployment polling remains local-only; GitHub Release and compare calls are made only while idle/reconciling so progress polling does not create API traffic or race the running state machine.

## 2026-08-25 — Release deployer is owned by Windows Task Scheduler

**Decision**

After a V3 Release has passed metadata, SHA-256, safe-extraction and manifest validation, the production helper is launched through a fixed Windows Task Scheduler task (`LOLDataSystem-ReleaseDeploy`) running as `SYSTEM` with highest privileges. `DETACHED_PROCESS` from the NSSM-hosted 6178 process is no longer the intended ownership boundary for the deployer.

The Task Scheduler launcher must write its real PowerShell PID to `deployment.pid` before the updater considers the deployment started. It also writes `launch.log` itself before invoking `Start-VerifiedReleaseUpdate.ps1`.

**Reasons**

- Production twice demonstrated that `CreateProcess` can return a PID for a detached PowerShell which disappears before `Start-Transcript` or any helper output, even though the V3 ZIP was fully downloaded and validated.
- A deployer that intentionally stops/replaces its own host service needs a lifecycle owner outside that service process tree. Task Scheduler is a Windows system service designed to own such independent jobs.
- Process creation success, task registration success, and task-run acceptance are not sufficient liveness proof; a helper-originated PID handshake is observable evidence that the intended PowerShell actually started.

**Consequences**

- The task action contains only local staging paths and never includes the GitHub Token.
- A fixed task name is overwritten on later updates, avoiding unbounded scheduled-task accumulation.
- `deployment.pid`, `launch.log`, and `update.log` form separate evidence layers: startup handshake, launcher/helper diagnostics, and formal V3 deployment transcript.
- The existing status machine continues to use the real deployment PID plus current production commit to decide `deploying`, `complete`, or `failed`.
- Failure to register/run Task Scheduler or receive the PID handshake is a launch failure and must not be shown as `scheduled`.
- A deployment-launch failure does not invalidate an already verified V3 ZIP; retry should reuse staging rather than redownload the asset.

## 2026-08-28 — Configuration semantics are one runtime/control-plane contract

**Decision**

A configurable behavior has one canonical meaning across runtime logic, WebUI, admin/query APIs, defaults/migrations, and documentation. Configuration precedence and inheritance are part of that contract, not implementation details that each surface may re-create independently.

For effective values, an explicit group override must be distinguishable from a value inherited from the global/default layer. Feature/profile settings may only be masked when the canonical precedence contract says so, not merely because an already-resolved group object happens to contain the inherited value.

**Reasons**

- The 2026-08-28 GroupGuard audit found `queryCommandProfiles.lol_battle.outputFormat="image"` and `global.lolQueryOutputFormat="forward"` while the WebUI presented the profile value but runtime battle delivery still selected `forward` for a group without an explicit output override.
- WebUI `commandOut()` and runtime `resolveQueryOutputFormat()` had evolved different precedence semantics. The same saved configuration therefore produced different answers depending on which surface interpreted it.
- A control panel that displays a different effective value from runtime is operationally worse than an obvious error because it makes a correct operator configuration look ineffective.

**Consequences**

- Runtime and WebUI/API effective previews must use the same precedence contract and, where practical, the same server-side resolver or resolved value/source.
- Changes to configurable runtime behavior must update every affected control-plane surface in the same task/PR.
- Regression tests for changed configuration behavior must cover relevant global, feature/profile, explicit group override, and inherited/no-override cases and assert parity between runtime and WebUI/API effective values.
- Issue #98 tracks the current GroupGuard query-output precedence defect; production configuration is not force-overwritten as a workaround.

## 2026-09-14 — Python lint adoption is incremental and correctness-first

**Decision**

Adopt Ruff as a required Python CI gate, but start with correctness-oriented rules only (`E9`, `F63`, `F7`, `F82`). Repository-wide formatting, style normalization, stricter rule families, typing and complexity thresholds are separate follow-up work and must not be bundled into the first hygiene PR.

**Reasons**

- The repository already has broad Linux/Windows unit coverage and deployment validation, but no static Python quality gate that prevents obvious syntax/name mistakes from accumulating.
- Enabling a large style preset in one step would create a high-volume diff unrelated to runtime behavior, making review harder and increasing the chance that “de-AI cleanup” hides real changes.
- A small fail-fast baseline proves Ruff integrates cleanly with the current codebase and can then be expanded deliberately with measured remediation.

**Consequences**

- CI installs a pinned Ruff version and runs the correctness baseline on pull requests targeting `master` and on `master` pushes.
- New rule families require their own review of false positives and repository impact before becoming blocking.
- Formatting changes are not mixed into behavior/safety fixes unless a task explicitly owns that migration.

## 2026-12-01 — Strict CI versus optional offline Node recheck

Node remains mandatory in CI for all WebUI JavaScript syntax validation. The verified V3 offline candidate preflight may explicitly tolerate an absent Node executable; it still performs required asset checks and must fail on syntax errors when Node is available. This preserves the existing offline deployment contract without adding a machine-wide Node dependency. Candidate diagnostics are accessible to elevated built-in Administrators via a narrowly scoped additive ACL, not by relaxing service or production ACLs.

## 2026-12-01 — JSON Body Provider 不注入自动 form 参数

**Decision**

When a non-GET LolBan Provider has a configured JSON body, `LolBanProvider.query()` must not inject the fallback QQ parameter into `form`. GET providers continue to inject into query parameters, and non-GET form providers continue to inject into form data.

**Reasons**

The shared request builder exposes form data as `requests`' `data` argument and JSON as `json`. When both are non-empty, `requests` uses the form body and drops the JSON body. Keeping the JSON provider's body exclusive preserves its configured wire protocol.

**Consequences**

- JSON-body request tests assert that the final request kwargs contain `json` and not `data`.
- POST form and GET query injection remain regression-tested.
- A local HTTP stub verifies the serialized request body and Content-Type, not just the intermediate configuration.

## 2026-12-01 — V3 package embeds generated target build-info

**Decision**

Every V3 production-safe ZIP includes `payload/build-info.json`, generated by `scripts/Generate-BuildInfo.ps1` from the immutable target worktree. The existing deployer still regenerates the production-root `build-info.json` after target checkout.

**Reasons**

A package ZIP and its outer metadata can pass hash validation while omitting the source-build attestation needed to independently verify the target runtime manifest. Generating the file from the immutable commit makes that provenance inspectable before deployment without replacing the deployer's final runtime generation.

**Consequences**

- V3 CI fails closed unless the embedded build-info has the exact 40-character target SHA, `dirty=false`, and exactly 118 runtime source entries.
- The CI gate checks the `services/lolban_service.py` and `services/api_parser_center.py` hashes against the immutable target worktree.
- The embedded file is covered by the package manifest; it is never manually authored or patched.

## 2026-12-01 — LolBan time semantics are rendered by the backend formatter

**Decision**

Keep Parser Center declarative: it extracts the raw `ban_time` and `ban_duration` fields. Convert timestamps and durations to user-readable text only in `services/lolban_service.py:format_lolban_text`, not in Provider configuration.

**Reasons**

Parser field rules support path extraction, exact-value mapping, defaults, string conversion and required-field validation; templates only replace placeholders. They cannot reliably apply a timezone, validate epoch bounds or add a duration to a start timestamp. The same formatter also owns the legacy non-Parser Provider path, so one backend implementation avoids divergent time semantics.

**Consequences**

- Use a fixed UTC+08 timezone from the standard library, avoiding an IANA timezone database dependency on Windows.
- Preserve unrecognized textual timestamps and out-of-range numeric values verbatim.
- Show duration only when it is a positive numeric value within the supported 100-year bound; show an estimated unlock time only when both the start timestamp and duration are valid.
- Keep existing `end_time` / `剩余时间` output unchanged.
- Preserve the duration field through both Parser Center normalization and the legacy clean-payload whitelist.


## Service quality collection

Use a local SQLite WAL store and bounded nonblocking request submission rather than a new monitoring service. Retain details for seven days and minute/hour/day buckets for 30/90/365 days subject to capacity and collection failures. Quantiles are histogram upper bounds with minimum samples (P50: 1, P95: 20, P99: 100); out-of-range quantiles are unknown. Unknown business results do not count as success. Never turn health polling into additional upstream authentication or querying. Preserve the existing GroupGuard delivery protocol; add optional timing, never persist legacy client IDs embedding identities. Findings are evidence-based local candidates, not automatic deployment or provider-switch instructions.

## 2026-12-02 — Storage lifecycle policy (LAPI-DLM-001)

Initial policy pending production measurement: MySQL cross cache 7-day usability, 14-day retention, 2048 rows, 256 KiB combined JSON per new write, up to 500 rows and 16 MiB of candidate payload per deletion batch, at most two batches per cycle. A nonblocking database-scoped advisory lock serializes cooperative admissions/reaping. At capacity, skip persistence and evict oldest eligible cache rows in maintenance; oversized legacy rows are reported, not blindly removed. Hourly maintenance retries backlog after five minutes; remote or unknown MySQL data volumes require operator review. Local optional writes reserve max(2 GiB, 5%); below 512 MiB defer MySQL/SQLite write maintenance. No extra scheduled upstream requests. Image cache uses a 512 MiB soft per-process admission budget and bounded eviction (oldest modified, TTL plus stale grace); it is not a cross-process hard byte quota. Python runtime log rotation uses 10 MiB and three backups per process. Log reads are limited to the final 2 MiB. Only strictly owned old partial downloads and corrupt JSON quarantine files are automatically removed; verified ZIPs, active staging, backups, diagnostics, business and audit records remain protected. No MySQL global config changes, binlog purges, OPTIMIZE TABLE or historical physical reclamation by application. Policy is read-only in 6178 until production measurements justify editable settings.

## 2026-12-02 — Deployment storage boundary (DLM-002)

Decoded the embedded V3 deployer and verified that after service stop it backs up, removes and restores the complete project data tree, and moves virtual environments between production, candidate and backup directories. Therefore new update payloads cannot safely be stored under project/data. Use a sibling <project>-data/{updates,backups,candidates} by default, not a subdirectory of the checkout. LOLAPI_DATA_HOME controls the new deployment artifact home; LOLAPI_UPDATE_HOME retains legacy precedence and controls both staging and control state when explicitly set. New update staging is outside the checkout; backups and candidates fall back to historical same-volume roots when configured home is on another drive or overlaps. The first DLM-002 release patches the V3 default backup/candidate roots because old updater helpers cannot supply the new arguments. Preserve the original ProgramData update-state.json and token as the stable rollback handoff, and discover old/new task markers; reuse a same-target legacy ZIP or partial in place. Never move an active deployment, reparse path or live DB. Existing business and configuration paths are not relocated by this release. Path inventory is authenticated metadata only; no credentials or raw file contents. This is staged consolidation, not a claim that every historical byte has been migrated.

## ARAM image presentation boundary

Keep the image display labels independent of the provider identifier: show data freshness and equipment availability rather than duplicating backend source names. The API JSON retains original provider/source attribution and upstream diagnostics. This does not grant third-party data reuse permission or guarantee confidentiality of the public repository. OP.GG requests appropriate attribution when using its data (https://help.op.gg/hc/en-us/articles/31091405109401-Can-I-use-OP-GG-data); operators must ensure the overall delivery channel meets applicable attribution requirements. Changing image presentation requires a renderer cache revision and tests for the visible text and freshness-dependent cache identity.


## 2026-12-07 — BDU defaults to a compact overview and explicit on-demand views

Decision (PR #132 / Issue #131): preserve the single battle command and the
existing group delivery envelope; centralize query tails at the service.
Default to a compact dark overview of the latest 15 records with one visible
match, prominent last-game activity and deterministic summary. Time/help are
text-only. Detailed requests reuse the validated model rather than fetching
extra upstream data. Retain stable opaque list contexts and the existing DLM
policy; do not persist raw participant dumps. Identity mismatch is a
failure, not a reason to serve a historical result.
Use fresh authorization plus a classified transient history error for fallback.
The original PUBLIC-only live check is superseded by the compatibility
correction below.
No new paid dependencies or databases. Live public-enum and load acceptance
remain distinct from synthetic CI evidence.


## 2026-12-07 — CPP and upstream response contract correction

The owner confirmed BDU must not reduce existing legitimate query coverage
through an invented metadata policy. Split identity validation from upstream
access decisions. Do not require the undocumented PUBLIC enum for processing
an otherwise successful authorized live response; explicit upstream refusals
are not successes, even when they carry embedded data. Preserve existing
historical admission limits, identity consistency and all BDU views.
No new access method, credential strategy, data exposure to third parties
beyond the existing delivery surface, or GroupGuard protocol change.
The field's actual semantics and live authorized-use acceptance remain
unverified. This supersedes the earlier live PUBLIC-only design; AGENTS.md
CPP requires old/new compatibility tests before publication.

## 2026-12-07 — SBC canonical queries and consumer annotations

Give the versioned canonical request its own route so older services cannot
interpret new business parameters as an ordinary battle query. Keep the
published GroupGuard path and its v1 acknowledgement. The two routes share
one verified business execution. Discovery makes no upstream requests.
Consumer annotations remain bounded and request-local in battle images.

## 2026-12-07 — BDU-VQ uses compact dedicated PNG tables

Use the validated BDU model for dedicated match, rank, champion, performance,
and mode renderers. Use the same layout for filtered projections and preserve
the optimized overview and list. Prefer an inexpensive indexed PNG pass for
flat cards and dense lists after comparing dimensions, encoded size, payload
size and latency. Keep existing delivery fallback and captions on a render
failure. A business query remains successful when its preferred image cannot
be produced and an allowed text/forward result is available.

For match detail use the verified queried Riot ID, existing local item and
champion icons, and locally available verified item, spell, and rune names.
Empty slots, missing values and unknown assets have distinct readable
fallbacks. New views make no blocking or background asset requests. The
existing overview/list refresh budget remains in place.

## 2026-12-07 — BDU-PI uses SO1 peer Riot IDs in match images

The owner confirmed that SO1 normally displays peer Riot IDs and that the
intended QQ group match images may use them. The recorded owner confirmation
is the basis for this project decision. Public provider documents and Riot
developer policy are separate sources. See [the SO1 research record](research/SO1_BATTLE_DATA_SCHEMA.md).

Normalize the game name and tagline from the existing authorized match
response. Keep one bounded display label per eligible peer with the
short-lived, revocable match data. Project it only to the selected match
image. Keep the shared roster and persistent snapshots limited to their
existing fields. Missing or masked labels leave the participant row intact.
The queried player's highlight uses the already verified profile.
