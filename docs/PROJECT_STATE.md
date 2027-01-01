# Project state

## 2027-01-01 — WeGame 战绩兜底 provider（待 PR 发布，本机由 owner 手动升级）

新增 `services/wegame_gateway_client.py`，把已登录 WeGame 机器的 LOL 助手网关作为 So1 查战绩失败时的可选兜底：
So1 `query_summoner` 抛异常或返回不可用的战绩载荷时调用网关 `/wegame/cross_raw`，返回现有 `consume_cross_raw` / `validate_battle_identity` 可消费的 legacy 三键结构；So1 成功（含 `privacy=PRIVATE` 与可恢复的部分历史失败）时不访问网关。`query_profile` 同步覆盖。

配置 `WEGAME_GATEWAY_URL` / `WEGAME_GATEWAY_TOKEN` / `WEGAME_GATEWAY_TIMEOUT` / `WEGAME_FALLBACK_TIMEOUT` 已进入 `core/config.py`、`ops/app_env.example.ps1`、6178 主配置 WebUI 字段与管理 API；URL 为空默认关闭，启用 URL 时必须配置 Token。WeGame 回退结果带 `_resolved_provider=wegame` 标记，不写入 So1 历史快照。新增运行时文件后 V3 source manifest 由 121 增至 122，构建脚本、V3 workflow 与对应回归门槛已同步更新；Pillow 13.1.0 发布前仅对 `CVE-2026-137940` 保留限定 `pip-audit` 例外。

任务分支 `feat/wegame-battle-fallback-20270101`，基于生产线 `fix/so1-api-20261229`（`48c7e2d`，包含 4 个 SO1 上游迁移修复提交）并入最新 master。本地 710 tests 通过；待 PR 合入 master 后由 V3 workflow 产出可供更新器消费的 Release，本机 `D:\project2\lolapisevers` 的安装升级由 owner 手动触发。

## 2026-12-29 — SO1 upstream /api/* migration hotfix (local, not pushed)

The upstream `r1.lolso1.com` retired the signed `/user/login`, `/user/me` and
`/league/player/*` routes (all returned HTTP 404 `not_found` after
2026-12-29 02:30 local). Battle queries failed in `So1PureClient` with
`so1 query rejected`, and GroupGuard surfaced the generic
`QUERY_UPSTREAM_UNAVAILABLE` fallback.

The pure client now uses the new cookie-session REST API discovered from live
traffic (`POST /api/sessions`, `GET /api/users/me`,
`POST /api/league/players/resolve`, `POST /api/league/players/report`,
`GET /api/subscriptions?projectCode=league`). `report` is adapted into the
established legacy raw payload by `build_legacy_payload_from_report` so
downstream validation, `battle_v2` normalization, snapshots, text and image
delivery stay unchanged. Account-scoped rejections (`membership_expired`,
quota/credential failures) cool down only that pooled account and retry the
next one; global upstream rejections still do not rotate accounts.

Verified 2026-12-29 with pooled accounts: `混子星球国王#15027` and
`轻声漫语#19732` return 20 matches and 15 `battle_v2` rows; offline adapter
and failover regressions added in `tests/test_so1_report_adapter.py`.
Installed locally in `D:\project2\lolapisevers`; now included with the
WeGame fallback branch for GitHub release sync.

## BDU-PI — participant identity evidence and match image

PR #136 displays eligible SO1 peer Riot IDs in the existing match image
column and highlights the verified queried player. The owner confirmed SO1
visibility and permitted QQ delivery. Display labels live in the authorized
match cache and image projection. The shared wire and snapshot fields are
unchanged. See [the sanitized research record](research/SO1_BATTLE_DATA_SCHEMA.md).
Production installation and QQ device acceptance remain owner-side.

## BDU-VQ — visualization quality and delivery efficiency

Baseline master and latest service Release were d41160ce2b0d and
lolapi-d41160ce2b0d. The service now has dedicated match, rank, champion,
performance and mode image layouts, and a lower-cost list encode without
changing the SBC endpoints, snapshots, or GroupGuard. The PR's comparison
artifact contains actual synthetic PNGs and transport measurements. Formal
publication uses the master-only V3 workflow. Device installation and live load acceptance require separate evidence.

## SBC — service boundary and contract governance

The canonical query route and legacy adapter share the verified BDU data path.
GroupGuard translates its command registry and supplies optional image guidance.
See the delivery contract and SBC runbook for mixed versions and release gates.
The published V3 build and the owner's installed build require separate evidence.

## BDU — 2026-12-07, release and compatibility correction (Issue #131)

PR #132 merged at e40bef75ec0260a283993479a26b166d949605f1. Formal V3
Release lolapi-e40bef75ec02 was published by run 47777662472; GroupGuard
PR #102 merged at 4d781b52697e2e7723e0d7e403deca3a3c0c9c2d, main
self-update artifact run 47777875140 succeeded. Host installation and live
acceptance have not been performed here.

The released BDU added compact overview, verified 15-match model, extended
views, time/help text, shared caches, bounded singleflight, stable match
context and DLM-compatible snapshots. Windows synthetic evidence: 667 tests,
36,584-byte overview at 70.6 ms, 80,052-byte 15x24 snapshot; not live P95.

Owner correction: the undocumented PUBLIC-only live metadata check was an
unapproved product regression. The interface must process authorized,
successful upstream results, verify identity and compute/render them
correctly; do not infer a denial from an undocumented optional enum.
Correction branch fix/bdu-response-compatibility began at e40bef75ec02;
first implementation ffd33845340f4c5828fc2ecc779142d42da921ec.
Actual upstream refusal, identity checks, anonymous peer projection, and
existing historical snapshot admission/retention boundaries remain intact.
No GroupGuard changes or new protocol/configuration. Provider enum semantics
and permission to redistribute data remain unverified by live evidence;
use only authorized fixtures for acceptance. The correction is published as lolapi-8b1d29aadb67 (master run 47781521023).

## 2026-12-04 — LolBan 登录提示造成 HTTP 503

- 事故基线已核对：PR #129 合并提交 `779a1d5cd272741031dd49b0e2cda4b37fcd6ff2`，正式 V3 Release `lolapi-779a1d5cd272` 含 ZIP 和匹配的 metadata。部署日期来自用户的生产证据。
- 在该提交上重放脱敏样本，重现新 `type=3` 规则被误判为 `unknown_instruction`。修复候选按指令类型确认类别，独立展示处罚、登录提示与评估完整性，保留冻结和快照保护。
- GroupGuard 消费者 `580f9176d275ca4bff7202162f790cef895c6bee` 接受开放字符串错误码，并以 `envelope.ok` 记录业务成败。命令执行完成指标与业务成功率含义不同。英语翻译回退仍依据短文本，插件层如需按稳定错误码本地化，应另行验证端到端交付。

## 2026-12-01 — LolBan 封禁时间与时长可读化

- `LolBanProvider.query()` 的 JSON body 不注入 form QQ（该修复已在 PR #119 合入，本任务保留并回归验证）；GET query 与 POST form 行为不变。
- Parser Center `to_lolban_payload` 和 `clean_payload` 都保留字符串 `ban_duration`，兼容 `ban_duration` / `banDuration` / `duration`。
- `format_lolban_text` 使用固定北京时间 UTC+08，将有效秒/毫秒时间戳格式化；有效时长显示天/小时/分钟，并在开始时间与时长均有效时计算预计解封时间。无法识别的时间仍原样显示，现有 `end_time` 文本保持不变。
- Parser Center 的自定义 `public_text` 封禁模板同样经过后端时间可读化，不再绕过格式化逻辑；正常号自定义文本保持原样。
- V3 Release 从不可变目标 worktree 生成 `payload/build-info.json`，验证 118 项 runtime manifest，并逐一校验 `services/lolban_service.py` 与 `services/api_parser_center.py` 的目标源码 hash。
- 本任务不修改 ignored 生产配置、不触碰生产工作树、不部署或重启服务；正式更新仍由本地 verified Release updater 触发。


## 2026-12-01 — lolban JSON 请求体修复与 V3 发布验收

- `LolBanProvider.query()` 对已配置 JSON body 的非 GET 请求不再注入 form `qq`；GET query 与 POST form 的既有自动注入行为保持不变。
- 回归覆盖最终 `requests_kwargs` 的 JSON/form/GET 三种形态，并通过本地 HTTP stub 检查实际 JSON 请求体与 `Content-Type: application/json`。
- 默认解析中心模板新增禁用状态的 `lolban-cha` JSON Provider 示例；Secret 使用 `$secret:CHA_LOLMAP_API_KEY`，不配置 `fields.qq`。生产 ignored 配置 `config/interface-parser-center.json` 不属于本次修改。
- 发布门槛：V3 构建从不可变目标 worktree 调用仓库自带 `Generate-BuildInfo.ps1`，并把生成结果嵌入 `payload/build-info.json`；CI 必须验证 `commit_sha` 为完整 40 位、`dirty=false`、source manifest 恰好 118 个运行时文件，并与目标 `services/lolban_service.py` 的实际 SHA-256 一致。部署器安装时仍会在生产目录重新生成正式 `build-info.json`。PR 候选包不是最终 Release；最终包以合并后 master push 触发的 V3 build/publish 为准。
- 本任务不部署或重启生产服务；生产更新仍由本地 WebUI 的已验证 Release updater 显式触发。

## 2026-12-01 — V3 offline preflight hotfix

- PR #117 merged at `19a23a6cab2531caef002b6fa4e1b86aadb11424`; V3 release `lolapi-19a23a6cab25` published by run 46456573267. Playwright remains the default; the owner performs actual production acceptance via WebUI. HTTP live performance, authorization and privacy constraints remain separate acceptance items.
- Owner's deployment transcript (2026-12-01 00:19–00:20 local) confirms the release bundle and Python 3.14 offline dependencies were accepted and all 565 local unit tests passed. Preflight failed before stopping production because `tests/check_ui_assets.py` called Node under SYSTEM and got WinError 2. Production was not stopped or changed.
- Hotfix branch `fix/v3-local-node-preflight-20261201`: keep strict CI JavaScript checks; pass explicit `--allow-missing-node` only from verified offline V3 deployment. Asset existence and content checks still run, and syntax failures remain fatal when Node exists. Candidate-directory read/traverse ACL is additive and scoped to built-in Administrators; no broad ACL changes. Actual target ACL behavior remains for owner acceptance.
- Master Tests run 46456573153 separately failed Linux manual login authorization test (429 vs 200). A zero timestamp represented “never started”, incorrectly causing cooldown for a monotonic clock below 30 seconds. Replace sentinel with None and regress first request plus immediate second request; retain 30-second limit. Rerun CI before merging the hotfix.

更新时间：2026-12-01 +08:00

## 2026-11-30 — 云端分支全量核验，生产线推送到 `master` 之前的基线

- 目的：2026-11-28 的页面壳鉴权修复此前只存在于本机，需要推送到 GitHub，供外部协作者基于仓库最新代码分析账号池与并发问题。
- 核验方法：不能用本地 `origin/*` 缓存判断云端新旧——该缓存的 `origin/master` 停在 2026-08-06，会得出“云端落后 400 个提交、184 个提交只在本机”的错误结论。改用 `git ls-remote` 读取 27 个远端分支，并在临时空仓库中用 `--filter=blob:none` 拉取全部提交与目录树逐一比对，不触碰生产工作树。
- 核验结论：云端 `master` 顶点 `d226080`（2026-10-09 18:52）是 27 个分支中最新的一条；其余 26 个分支 tip 全部 ≤ 2026-10-09，且没有任何分支含 `master` 缺失的文件。`master` 即云端最新代码，本机生产线 = `master` + 3 个未推送提交（`2720b42`、`9b8a3d1`、`825381e`）。
- 分支状态更正：旧表述“`master` 在 `f3f4776`、比这条线少 405 个 commit 且不同源”不成立。`f3f4776` 只是本地 `master` 指针（落后 `origin/master` 7 个提交）；`origin/master`（`d226080`）是 `9b8a3d1` 的直系祖先，`9b8a3d1..d226080` 为空，属于纯快进关系。
- 本地工件：生产树有 10 个未跟踪项（部署备份、`config/dynamic-query-providers.json` 运行期目录、`diagnostics/` 诊断转储、4 个 0 字节残渣 `2.0.0`、`26.0.1`、`cryptography)`、`pip`）。本轮只在 `.gitignore` 里补了前四类，残渣文件属生产树清理，未在本次提交中删除。
- 推送结果：任务分支 `hotfix/image-cache-page-auth-20261128` 已推送，5 个提交经 PR #116 以 merge commit `1a24d80` 合入 `master`。云端 `master` 现含 `2720b42`、`9b8a3d1`、`825381e` 与本轮两个提交（`.gitignore` 卫生、云端核验记录）。采用 merge commit 而非 squash，是为了让文档引用的 SHA 在 `master` 中保持可达。远端任务分支在合并后已删除，历史由 `master` 保留；本机开发树已切到 `master` 并与 `origin/master` 同步。
- 生产未受影响：`D:\project2\lolapisevers` 仍停在 detached `9b8a3d1`（`build-info.json` 未重新生成），`docs/` 与 `.gitignore` 均不在 117 文件 runtime manifest 内，服务未重启、未重新部署，5001 `/health` 仍报告 `commit_sha=9b8a3d1`、`dirty=false`。

## 2026-11-28 — 控制面页面壳鉴权白名单补齐（/image-cache 等 6 个页面）

- 现象与根因见 `PITFALLS.md` 同名条目。修复在 `lanzou_update_push_api_server/security.py` 的 `PUBLIC_PATHS` 补登记 `/image-cache`、`/parser-center`、`/parser-center/secrets`、`/parser-center/advanced`、`/parser-center/report-queue`、`/query-console/lolban`；`/admin/*` 数据端点鉴权不变，页面壳本身仍是静态 HTML，不含服务端数据。
- 新增 `tests/test_control_page_auth_parity.py` 守住“页面壳公开 / 数据端点受保护”契约，防止下一个新页面重犯。
- 生产部署（2026-11-28 快照）：runtime 字节等于 `2720b42`（`build-info.json` release `hotfix-image-cache-page-auth-20261128-2720b42f14b6`，manifest 117 文件 / aggregate `31af52c0…c264bfc`，`dirty=false`）。生产树保持 detached，HEAD 停在 `9b8a3d1`（docs 记录提交；`docs/` 不在 runtime manifest 内，不改变校验结果）。`LOLDataSystem` 重启后 5001 `/health` 报告同一 release、6178 正常，6 个页面壳实测 200，`/admin/*` 无 token 仍 401。回滚目标是上一个部署 commit `d226080`，旧元数据备份为 `build-info.json.bak.20261128-122444`。
- 分支状态（2026-11-30 按云端实测更正）：`hotfix/image-cache-page-auth-20261128` 基于 `d226080`，本地领先 3 个提交。云端 `master` 顶点就是 `d226080`，它与本分支是直系快进关系（`9b8a3d1..master` 为空），不存在“不同源”。旧的“少 405 个 commit 且不同源”表述已作废，判定依据见上一条 2026-11-30 条目。
- 部署约束：`REQUIRE_BUILD_INFO=1`，`ops/run_service.ps1` 重启前用 `build-info.json` 的 source manifest 校验 117 个 runtime 文件。runtime 代码改动必须“提交 → 生产树 checkout 到该 commit → 重新生成 `build-info.json` → 预检 `Assert-RuntimeSourceManifest` → 重启”，直接改工作区文件会让服务拒绝启动；步骤见 `OPERATIONS.md` 的 Emergency local hotfix。

## Phase 1 code hygiene and safety gate — PR #110

- 第一阶段保持业务/架构边界不变，修复 `UpstreamHttpClient` 误吞 `KeyboardInterrupt` / `SystemExit`，并将 Parser Center / query-admin 的 URL 脱敏异常路径改为 fail-closed。
- 新增对应回归测试：进程控制异常必须向上传播；畸形 IPv6 URL 和非法端口 URL 不得把原始敏感字符串返回给管理接口。
- Python CI 新增 Ruff 0.16.7 correctness-only 基线（`E9`、`F63`、`F7`、`F82`），暂不做全仓格式化或大范围风格改写；PR target 统一为 canonical `master`。
- `.gitignore` 已移除历史误写的 `2.0.0`、`26.0.1`、`cryptography)`、`pip` 条目。
- `.deployment-package/full-bug-repair-20260801/chunk-00..03.txt` 已由 CI 证明仍是活动 V3 verifier 重建/哈希验证输入；一次清理尝试触发 `test_v3_baseline_readiness` 失败后，原 blob SHA 已无损恢复，当前不得按“历史生成物”删除。
- 本阶段不修改生产配置、不重启服务、不部署生产；HTTP 基础设施收敛、Provider registry、生命周期/DB 初始化重构、God-module 拆分和 WebUI asset/layout 重构留到后续阶段。

## LOL patch-day status contract — 2026-09-10

- `GET /lol/patch-status?date=YYYY-MM-DD` is the narrow read-only contract for GroupGuard patch-day notification reconciliation.
- `services/lol_patch_schedule_service.py` owns the verified Riot 2026 patch schedule snapshot and returns deterministic `event_id=lol-patch-<patch>-<date>` only on an exact scheduled patch date.
- Calendar evaluation uses China Standard Time semantics and reports `schedule_timezone="Asia/Shanghai"`. Runtime conversion uses fixed UTC+08 rather than depending on host IANA tzdata, keeping Windows and Linux behavior identical for 2026 China time.
- The endpoint is side-effect free and does not send QQ messages. GroupGuard remains responsible for scheduling, licensed-group filtering, delivery, retry and deduplication.
- Riot explicitly notes that scheduled dates can change. Future schedule refreshes belong in the schedule service without changing the HTTP contract consumed by GroupGuard.
- This task does not expose the API publicly and does not deploy/restart production.

## LOL patch-day WebUI — Issues #105 / #108

- The 6178 control panel exposes `/lol-patch` as the dedicated `LOL 更新日` page and sidebar entry.
- The page reads `get_patch_status()` and `PATCH_SCHEDULE_2026` directly from the same patch schedule service used by `/lol/patch-status`, so the visible current/next patch and 2026 calendar cannot drift into a second hard-coded WebUI schedule.
- The page is observational for QQ delivery: it displays patch/date/event/source state but does not send group messages. GroupGuard remains the only owner of patch-day scheduling, licensed-group filtering, retry and deduplication.
- Follow-up #108 removes the duplicated GitHub Release updater from `/lol-patch`. The page does not load `release-update.js` and does not render Release Token, check/update, pause/resume/reconnect/reset, or update confirmation controls.
- `/system` remains the single canonical WebUI surface for LOLDataSystem one-click GitHub Release V3 upgrades. `/lol-patch` may link to `/system`, but it does not own or duplicate update controls.
- Existing `/admin/update/*` backend and loopback/admin-token protection remain unchanged.
- The page shell remains readable like the other control pages.
- This repository task itself does not deploy or restart production.

## Canonical development

- 默认开发分支：`master`；**GitHub 实时 `master` 提交是开发状态最终依据，不在本文件中把某个 SHA 永久写成“当前 master”**，避免状态文档自身合并后立刻使该声明过期。
- 本轮规则变更前最后一个包含 runtime 代码的已验证基线为 `62097ddd262543c0d90af2ef95f048e7cefa23c2`；对应 verified Release 为 `lolapi-62097ddd2625`。
- PR #99 已合并，只修改仓库规则/知识文档，不改变 runtime 行为，也不需要为了本规则单独强制生产部署。最新 `master` / latest Release 仍应在执行任务时从 GitHub 实时核验。
- Issue #96 已关闭，PR #97 已合并；WinPS 5.1 原生命令 stderr 误杀候选测试的问题已进入上述 runtime 基线。
- PR #95 的查询图片延迟 P0 也已包含在上述 runtime 基线中。
- 生产目录 `D:\project2\lolapisevers` 在普通开发中保持只读；仓库改动、CI、Issue/PR 或本地诊断不等于已授权生产部署。

## 当前开放问题：GroupGuard runtime / WebUI 配置语义漂移（Issue #98）

2026-08-28 对 `192.168.3.121` 的 `groupguard-snowluma` 做只读审计后，确认查询输出配置存在 runtime / WebUI 优先级不一致：

- `global.lolQueryOutputFormat="forward"`。
- `queryCommandProfiles.lol_battle.outputFormat="image"`。
- WebUI 查询管理页优先展示 feature/profile，因此战绩显示 `image`。
- runtime `resolveQueryOutputFormat()` 先读取 resolved/effective group 的 `lolQueryOutputFormat`；继承自 global 的 `forward` 会被当成群值并遮住 profile `image`。
- 真实战绩日志出现 `forward_send_direct`，证明这不是单纯页面文案问题。
- 当前 `config.json` 的 `groups` 为空，但 SQLite `group_config` 有 16 条持久化分群配置；判断群覆盖必须同时看 runtime storage，不能只看主 JSON。

这属于配置合同漂移，不应通过强制覆盖生产配置来规避。Issue #98 的修复方向是建立一套 canonical precedence，并让 runtime、WebUI effective preview、WebUI save/API 和回归测试共用同一语义。

## 已确认属于预期设计、不是缺陷

- 121 自撤回开启：约 50% 概率、10–30 秒随机撤回，用于风控。
- `global.outputLocale="en"` 是当前预期输出语言。
- 121 全局问答关闭、查询开启符合当前查询机器人分工。

## 其他现场观察（未在本规则任务中修改）

- 当前启动日志仍出现 OneBot `send_group_msg` 被拒绝（`result=120`）的发送失败；有战绩请求已走到图片消息阶段后被 OneBot 拒绝。这与 Issue #98 的输出优先级问题是不同层次。
- 动态命令校验日志曾发现旧 HTTP Provider/参数映射错误；应作为独立后续问题处理，避免与配置优先级修复混在同一个改动里。
- 部分 SQLite 分群记录保存的是历史整份配置快照，部分只保存小范围覆盖；后续若做配置清理，必须保留真正有意的群级差异，不能直接批量删除。

## Durable prevention

PR #99 已把“runtime / WebUI 配置同步”升级为仓库级强制要求：

- 任一配置 key、默认值、可选值、归一化、继承/优先级或配置驱动的 runtime 行为发生变化时，必须在同一 task/PR 检查并同步 runtime、WebUI display/effective preview、WebUI edit/save、API、docs 和 tests。
- WebUI 若声称展示“最终/生效”值，不得使用与 runtime 不同的优先级；优先返回 canonical value + source。
- 配置行为回归必须覆盖相关的 global、profile/feature、explicit group override、inherited/no-override 层，并验证 runtime 与控制面一致。

## Next actions

1. 按 Issue #98 修复 GroupGuard 查询输出 precedence，先用测试定义 canonical contract，再同步 runtime + WebUI/API；不要先强制改生产配置。
2. #98 独立完成并验证后，再分别处理 OneBot `result=120` 和动态命令加载错误。
3. 若后续整理 16 条分群配置，先生成只读差异报告，区分 intentional override 与历史快照，再决定是否压缩覆盖。


## Service quality implementation (merged PR #121)

`feat/service-quality-observability` introduces passive request telemetry, bounded SQLite history and the 6178 `/service-quality` page. Merged as 9b4a0cf56a22; V3 Release lolapi-9b4a0cf56a22 published. The owner identified 4e86369c2fd2 as the incident production build; the subsequent upgrade is not yet independently verified. The V3 source manifest count changes from 118 to 119. Real latency, resource cost, upgrade/rollback and GroupGuard delivery acceptance require the corresponding deployment evidence. Legacy GroupGuard client request IDs contain group/user identifiers and are deliberately excluded from quality storage; only UUIDv4 client IDs are retained. API-generated request IDs and optional delivery timing remain available to callers.

## LAPI-DLM-001 (Issue #123)

Owner-reported incident at 2026-12-02 08:10 UTC+8: 3.2 GB storage growth; actual MySQL allocation and binlog composition remain unverified. The database implementation was unchanged between 4e86369c2fd2 and 9b4a0cf56a22. PR #124 merged as 6e5ae12776ae and formal Release lolapi-6e5ae12776ae implements bounded cache admission/reaping, disk guard, telemetry cleanup, asset inventory and 6178 storage page. V3 source count is 120. CI and runtime acceptance must be tracked in Issue #123; do not equate code changes with recovered physical space. Production binlog policy, backup/restore objectives and any full-history reclamation require owner evidence and authorization.

## LAPI-DLM-002 (Issue #125)

The new deployment storage layout consolidates future update ZIP/extraction, candidate worktrees and deployment backups in a sibling <project>-data directory on the project volume by default. Existing data/ SQLite, snapshots, logs, monitor state/config and SO1 session paths are deliberately unchanged for rollback compatibility. Existing ProgramData updater control state/token and historical payloads remain; same-target legacy cache may be reused without moving it. 6178 reports resolved paths, including MySQL datadir and binlog base name when available. V3 source count is 121. Physical migration of existing business data/MySQL and deletion of historical artifacts remain separate owner-authorized work; production acceptance is unverified.

## ARAM image presentation (Issue #127)

The requested display-only change removes repeated provider branding from the hero summary, source metric and equipment status. Image data freshness, update time and equipment availability remain visible. JSON provider/source attribution and internal diagnostics remain unchanged; use of third-party data remains subject to its applicable terms. Renderer cache version 6 invalidates the previous image variant. Production acceptance and publication are tracked in Issue #127.
