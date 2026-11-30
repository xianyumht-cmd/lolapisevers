# Project state

## 2026-11-30 — SO1 pure HTTP candidate: safety review in progress

- Existing feature branch `feat/so1-pure-http-transport`, initial implementation `bc64edf`, is a development candidate, not an accepted release. The reported production baseline remains detached `9b8a3d1` with Playwright; no production deployment or restart is part of this review.
- Synced the candidate with canonical master `7113bf0` without rewriting history. The five intervening commits affect only `.gitignore` and two project documents.
- Candidate security work: mandatory TLS verification, no credential-bearing redirects, exclusion of HTTP session files from Git, and inclusion of the new runtime module in the release manifest with drift regression coverage.
- Candidate now uses separate worker-owned Sessions, atomic credential snapshots and a read-only bounded readiness probe. Automatic cross-account retries on errors are disabled pending verified error/authorization contracts. Startup and the existing admin session action now use the selected transport's own bounded session initialization; health remains read-only. Remaining gates: cold-start lifecycle verification in the actual target environment, V3 candidate verification, configuration parity, CI, and confirmation of upstream authorization, quota and player privacy constraints. Do not enable or release the candidate before these gates are resolved.
- CI evidence for `2a83aec`: Linux and Windows unit tests and Ruff succeeded; Parser Center CI and the legacy package workflow succeeded. Tests and V3 failed the strict dependency audit (42 known Pillow 12.3.0 advisories, fixed version 13.0.0). The candidate pins Pillow 13.0.0, whose published Windows x64 wheels cover the V3-supported Python 3.11–3.14 range. The rerun at `ae55f93` passed all four workflows (46452655810, 46452655556, 46452655752, 46452655574). This validates the candidate build and automated checks, not a live production switch. The new transport diagnostics distinguish configured mode from observed runtime mode and keep credential values out of the response; PR #117 remains draft pending live authorization and validation.

更新时间：2026-11-30 +08:00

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
