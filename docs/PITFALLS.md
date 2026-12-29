# PITFALLS

## 2026-12-04 — 查询成功不代表账号正常

- 事故：上游查询成功且返回保护性冻结，旧解析器只识别 safe_ban，默认 clear 导致误报正常。
- 后续事故：PR #129 在原始解析和恢复规范化两处只接受 `login_17_13`。测试把合法的陌生提示当作预期失败，CI 因此无法发现 `time_10480_4` 触发 503。
- 防复发：生成未知规则名并对多项指令做排列测试。规则名可以影响子类型，不应改变已识别的类别。领域状态必须由完整、已验证的业务证据推导；不枚举固定数组下标，不以 HTTP 200 或 result=0 作为无处罚判据。未知指令及低能力回退不能证明正常。
- 数据契约升级应覆盖清洗、持久化恢复、实际运行配置、控制面和下游文本链路，不能仅修改默认 JSON。回归样本必须脱敏，不保存真实 QQ、解冻链接或追溯 ID。

## 2026-09-14 — 安全边界必须 fail-closed，生成物删除前必须先证明不是活动构建输入

- **现象**：第一阶段代码卫生审查同时发现两个边界问题：`UpstreamHttpClient` 的外层 `except BaseException` 会把 `KeyboardInterrupt` / `SystemExit` 转成普通上游失败；URL 脱敏函数在解析异常时会返回原始字符串。清理仓库时又一度把 `.deployment-package/full-bug-repair-20260801/chunk-00..03.txt` 当成历史 Base64 包删除，随后 `test_v3_baseline_readiness` 立即因缺少 4 个 chunk 失败。
- **根因**：异常捕获和脱敏 fallback 采用了“尽量继续运行”的宽松策略；仓库清理又仅凭目录名/文件形态判断“生成物”，没有先检查测试、构建脚本和哈希合同。实际上这 4 个 chunk 仍是 V3 verifier 重建和 SHA-256 验证的活动输入。
- **防止复发**：
  1. 普通业务边界默认只捕获 `Exception`；`KeyboardInterrupt`、`SystemExit` 等进程控制异常必须继续向上传播，除非该层明确拥有关闭协议。
  2. 脱敏、安全过滤、权限检查等 security primitive 发生解析异常时必须 fail-closed；无法安全解析的 URL 返回整体遮蔽值，不能回退原文。
  3. 删除任何“看起来像生成物/旧包”的已跟踪文件前，必须先搜索代码、测试、workflow、manifest/hash 校验和构建脚本引用；存在活动引用时先迁移合同，再删除文件。
  4. 对构建输入的清理结论以 CI 和可验证引用为准，不以目录名推断。若清理导致既有完整性测试失败，应恢复原 blob，而不是修改测试去迎合删除。
  5. Python 代码卫生门禁采用增量策略：先用 Ruff 的 correctness 规则阻止确定性错误，再单独规划格式化/风格扩展，避免“去 AI 化”演变成大面积无行为价值的 diff。

## 2026-08-11 — OP.GG ARAM 平衡卡的实时 HTML 不能按单一展示形态解析

- **现象**：海符榜基础 ARAM 层在真实环境中把亚索显示为“完整平衡暂不可用”，而 OP.GG 当前实际有攻速 `+2.5%`；库奇能拿到平衡值但版本显示“未校验”。
- **根因**：OP.GG 的原始 HTML 与浏览器最终可见文本存在小差异。版本可能只出现为 `Ver:` / `Version:`；正负号和数值可能被标签/空白拆成 `+ 2.5%`。另外平衡卡附近可能混入广告或普通统计数字，不能把所有数字都当作未知平衡字段。
- **防止复发**：
  1. 版本提取同时兼容 `Patch`、`Ver`、`Version` 和中英文版本文本。
  2. 平衡数值允许符号与数字之间出现空白，并在输出前归一化。
  3. 完整性 fail-closed 只针对未识别的带符号 `+X/-X` 调整数值；普通无符号页面数字不能触发解析失败。
  4. 回归至少覆盖亚索（单个正向攻速）、库奇（承伤 + 冷却）、萨勒芬妮（多项持续 debuff）三类形态。
  5. 不能只依赖手写的理想化 fixture；真实页面验收仍是发布前必要步骤。

## 2026-08-19 — SO1 readiness 不能只检查持久化 Session 而不自愈

- **现象**：生产环境 `/health` 持续 `degraded`、`/readyz` 返回 503，但 MySQL 与 Chromium 都正常；SO1 `/user/me` 返回未认证。执行一次真实 `/cross_query` 后，现有查询链路自动登录成功，随后健康状态立即恢复 `ready=true`。
- **根因**：旧 `check_readiness()` 只验证持久化 Session，并把未认证统一归为 `session_expired_or_challenge`；真正的 `_login()` 只在业务查询路径执行。因此 SO1 服务端作废 Session 后，即使账号密码仍有效，服务也会一直降级到下一次业务查询恰好触发登录。
- **防止复发**：
  1. readiness 对缺失/失效 Session 使用单飞（single-flight）的受控自动恢复，健康状态不再依赖“碰巧来一次业务查询”。
  2. 先区分 `ERR_UNAUTHORIZED`/Session 失效与验证码、Cloudflare 等 challenge；检测到 challenge 时禁止自动登录，并进入冷却等待人工处理。
  3. 登录失败必须限频/冷却，避免高频 health 探测反复打登录接口触发风控；健康响应只暴露安全的 reason/error class，不暴露账号、密码、Cookie 或上游响应正文。
  4. 回归测试至少覆盖并发单飞、失败冷却、challenge 阻断、状态文件损坏、缺少凭据和 `ERR_UNAUTHORIZED` 精确分类。
  5. 生产验收应主动制造一个失效 Session，确认仅访问 health/readiness 即可安全自愈，无需再用虚假召唤师触发 `/cross_query`。

## 2026-08-20 — 从登录自启迁移到 NSSM 时必须退休旧 Startup 链

- **现象**：机器已经由 `LOLDataSystem` / NSSM 自动启动 `ops\run_service.ps1`，但用户 Startup 目录仍残留指向同一项目 `start_hidden.vbs` 的快捷方式。登录时旧链会再次执行 `start_hidden.vbs -> run_server.bat -> powershell -> run_service.ps1`，与正式服务形成第二条启动入口，可能造成 5001/6178 端口冲突、额外 PowerShell/Python 进程和误导性的 CPU/进程排查结果。
- **根因**：早期使用登录 Startup 隐藏启动，后续新增 `install_persistence.ps1` 创建 NSSM 服务和 KeepAlive 任务时，只增加了新持久化入口，没有把旧 Startup 入口纳入迁移/验收条件；文档还曾把 `run_server.bat` 写成“推荐统一入口”，与“正式长期运行只保留服务”相互矛盾。
- **防止复发**：
  1. 正式长期运行的唯一入口是 `LOLDataSystem`；`run_server.bat` / `start_hidden.vbs` 只允许临时手动调试。
  2. 持久化安装前检查是否存在非服务拥有的 `run_service.ps1` supervisor；发现时先报 PID 并停止迁移，不自动杀进程。
  3. 服务和 KeepAlive 建立并验证“恰好一个 service-owned supervisor”后，再扫描所有可见用户 Startup 与 Common Startup。
  4. 只处理明确指向当前项目 `start_hidden.vbs`、`run_server.bat` 或 `ops\run_service.ps1` 的启动项；命中项移动到 `logs\retired-startup\<时间戳>` 并保存 manifest，不直接删除。
  5. `health_check.ps1` 必须持续报告 supervisor 数量、父进程归属和旧 Startup 残留，避免端口正常就误判拓扑正常。
  6. 看到 PowerShell 每几秒在任务管理器排序中上浮时，先区分“同一常驻 PID 周期性活动”和“不断创建新 PID”；不能仅凭 `run_service.ps1` 的 5 秒轮询就断言它是高 CPU 根因。

## 2026-08-24 — Release 更新不能把持久化状态或“已安排重启”当成活性证据

- **现象**：Release 下载在 `github-api` 只有约 0.01 MB/s 时长期显示 `downloading`；服务重启后页面仍能读到旧的百分比并继续显示“升级中”。同时 WebUI 的“重启服务”在后台安排 `Restart-Service` 后立即提示成功，无法证明 NSSM 服务是否真的换过进程。
- **根因**：
  1. HTTP read timeout 只能发现一段时间完全无字节；持续涓流会一直续命。
  2. 旧下载器用 1 MiB chunk 才更新一次进度，低速链路下很久没有 UI 变化。
  3. `update-state.json` 是磁盘快照，不是 worker 存活证明；进程重启后快照仍保留 active 状态。
  4. 服务控制只证明“重启命令已启动”，没有记录并比较重启前后服务 PID。
- **防止复发**：
  1. 长任务状态必须同时携带进程内 worker 身份、`worker_pid`/`run_id` 和 heartbeat；新进程读到旧 active 状态时要自动降级为 `interrupted`，不能伪装成仍在执行。
  2. 网络下载采用小 chunk + 时间窗口吞吐判定；read timeout 之外必须有低速熔断，触发时保留 `.part` 并从断点重连。
  3. WebUI 的“暂停/继续/重连/重下”应是显式控制面，不使用“重启整个服务”代替下载控制。
  4. Windows 服务重启成功必须观察到 `Running` 且服务 PID 从旧值变为新值；页面是否很快恢复访问不能作为成功/失败判断。
  5. 任何“scheduled/accepted”类响应在 UI 中都只能显示为“已安排/等待验证”，不得直接显示为最终成功。

## 2026-08-25 — 第三方百分比字段必须在数据边界统一单位

- **现象**：OP.GG 海符榜实测图片出现 `9180%`、`9826%`、`684%` 等明显不可能的胜率/热度；同一份结构中上游实际值是 91.80、98.26、6.84。
- **根因**：`utils.formatters.pct()` 的契约是输入 0~1 比例并乘 100 输出百分号，而 OP.GG `performance` / `popular` 曾直接透传上游值；上游当前可能返回 0~100 百分点，也可能返回 0~1 比例，导致渲染层重复乘 100。
- **防止复发**：
  1. 外部来源的比例/百分比只能在 parser/service 边界做一次单位归一化，业务层和 renderer 不允许再猜单位。
  2. OP.GG 规则固定为：0~1 视为比例；大于 1 且不超过 100 视为百分点并除以 100；显式 `%` 字符串按百分点处理；负值、非有限数和 >100 视为异常数据。
  3. 排序、推荐、JSON 和图片必须共享同一个规范化字段，不能只在图片上临时 `/100`。
  4. 回归测试至少覆盖 `0.918`、`91.8`、`91.8%`、`6.84` 和非法值，最终通过统一 `pct()` 验证不会再输出 >100% 的误值。

## 2026-08-25 — detached 部署的 `Popen` 成功不是部署成功

- **现象**：83 MB Release ZIP 已下载到 100%，WebUI 显示 `scheduled / 独立部署进程已启动` 数分钟不变；staging 中有 ZIP、`extracted` 和 `Start-VerifiedReleaseUpdate.ps1`，却没有 `update.log`。生产 commit 仍停在旧版本。
- **根因**：旧状态机在 `subprocess.Popen()` 成功返回 PID 后立即把 `scheduled` 当作终态；worker 随后退出，WebUI 也停止轮询。它既不检查 detached PowerShell PID，也不检查生产 commit 是否切换；stdout/stderr 被送到 `DEVNULL`，所以 PowerShell 如果在 `Start-Transcript` 之前退出会完全没有诊断证据。
- **防止复发**：
  1. `scheduled` 只能是过渡态，后续 status 必须同时检查 detached PID 与当前生产 commit。
  2. PID 存活时显示 `deploying`；PID 退出且 commit 已切到目标才标记 `complete`；PID 退出且 commit 未切换必须标记 `failed`。
  3. 外部 PowerShell stdout/stderr 写入 staging `launch.log`，`update.log` 继续记录正式部署 transcript；启动前失败也必须可诊断。
  4. Popen 后短暂检查 `poll()`，立即退出直接记录 `deployment_launch_failed`，禁止展示“部署已启动”假成功。
  5. 部署阶段禁止 reset/reconnect 删除已验证包或启动第二条升级链；WebUI 必须继续轮询到明确的 complete/failed。
  6. 状态向前推进时必须清除历史 `error`，避免“100% + 部署中 + 旧 ConnectTimeout”同时出现。

## 2026-08-25 — Release 新旧关系不能只用 `target != current` 判断

- **现象**：生产已成功部署到 `3f209e...`，但 WebUI 仍把旧失败任务 `a446dab9...` 显示成“最新 Release / 可恢复目标”。实际上 `3f209e...` 是 `a446dab9...` 之后的前向提交，恢复旧任务会把生产代码降级。
- **根因**：controller 将 `failed` / resumable 状态视为本地短路状态，后续 status 不再查询 GitHub；同时更新判断只比较 SHA 是否不同，没有判断 Git 提交祖先关系，无法区分“目标比当前新”“目标比当前旧”和“双方已分叉”。
- **防止复发**：
  1. 持久化失败/中断状态只能作为历史或可恢复断点证据，不能永久覆盖空闲状态下重新获取的 `releases/latest`。
  2. 一键升级必须判断提交关系，而不是只判断 SHA 不同。对 GitHub Release 使用官方 Compare API：`current...target` 的 `ahead` 才是安全前向更新；`behind` 表示 Release 落后于当前，必须禁止降级；`diverged` 或无法确认时 fail-closed。
  3. 相同关系守卫必须覆盖 start、resume、reconnect、reset；不能只在前端禁用按钮，因为旧 API 调用仍可能启动任务。
  4. 活跃 worker / detached deploy 的进度轮询继续只读本地状态；空闲状态再刷新 GitHub，避免对活动任务引入竞态和额外网络请求。
  5. 手动检查空闲状态避免重复请求：一次 Release/metadata + 一次 compare 足够，不应先由旧 controller 请求一轮、guard 再请求一轮。
  6. 若无法证明 Release 是当前提交之后的前向目标，宁可显示“不可安全升级”也不能自动猜测或降级。

## 2026-08-25 — NSSM 服务中的 detached grandchild 不是可靠的部署所有权边界

- **现象**：状态机和 `launch.log` 都已补齐后，生产从 `4a4a210...` 在线升级 `02bf948e...`：83 MB ZIP 100% 下载并校验成功，但 `powershell.exe` PID 在真正创建 `update.log` 前退出；`launch.log` 文件由父进程创建成功却仍是空文件。
- **根因**：`CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS` 只改变控制台/进程组语义，不等价于把进程生命周期转交给一个独立的系统托管者。在 NSSM/Windows 服务/作业对象环境中，grandchild 仍可能在 helper 获得稳定执行机会前消失。单纯“再多等几秒”或“再多重定向一个日志”不能解决进程所有权问题。
- **防止复发**：
  1. 会主动停止/替换自身宿主服务的部署器，必须由宿主进程树之外的稳定系统组件托管；Windows 使用 Task Scheduler/SYSTEM，而不是依赖 service child 的 DETACHED_PROCESS。
  2. 任务真正启动的证据必须是 helper 自己写出的 handshake/PID，而不是 `CreateProcess`、`schtasks /Run` 或任务注册命令返回 0。
  3. helper 在任何延时或正式部署前先写 `deployment.pid`，随后写 `launch.log` 首行；未出现握手应立即判定启动失败。
  4. Task Scheduler action 只引用已通过 SHA-256/manifest 校验的本地 staging helper，禁止把 GitHub Token、下载 URL 凭据或动态未校验脚本放进任务参数。
  5. 已完整校验的 V3 ZIP 与部署托管失败是两个不同层次；托管失败时应复用 staging，不得默认重新下载 80+ MiB 包。

## 2026-08-25 — 私有 Release 不能把“多加公共镜像”当成唯一提速方案

- **现象**：生产下载私有仓库 Release 时，多个公共 GitHub 加速前缀均探测失败，最终只能回退 `github-api`，实际吞吐降到十几 KB/s；继续机械增加公共代理并不能保证私有资产可读。
- **根因**：公共 GitHub 文件代理通常没有访问私有 Release 的仓库凭据。把私有 GitHub Token 拼进第三方代理 URL 虽可能绕过鉴权问题，却会把长期凭据暴露给不受信任的中间服务，安全代价不可接受。
- **防止复发**：
  1. 第三方镜像永远只做无凭据 best-effort 候选，失败就自动跳过，不能为提速向其发送 GitHub Token。
  2. 私有 Release 的认证只发生在 `api.github.com`；从官方 asset API 的 30x 响应取得 GitHub 自有 `release-assets.githubusercontent.com` / `objects.githubusercontent.com` 临时签名 URL。
  3. 临时签名 URL 只在当前进程内存使用，不写状态、日志、计划任务或外部镜像请求。
  4. 对 GitHub 官方签名 CDN 可使用受限并发 Range 提升吞吐；每段必须验证 206/Content-Range，失败时回退单连接断点续传。
  5. 无论下载源多快，最终完整性仍只由官方 metadata SHA-256 + safe extract + V3 manifest 决定，下载加速层没有权力降低发布安全门。

## 2026-08-28 — WinPS 5.1 不能用 `$ErrorActionPreference=Stop` 直接承接 Python/Node stderr

- **现象**：Release `lolapi-e0dbf15c15d2` 已下载并校验完成，Task Scheduler/SYSTEM 也正常启动部署器，但候选预检在生产切换前退出。Python 3.14 对测试源码的无效转义输出 `SyntaxWarning` 到 stderr，WinPS 5.1 将其变成终止错误；重复部署会在同一点失败。
- **根因**：V3 之前只把 Git 原生命令改成 `System.Diagnostics.Process` 捕获 stdout/stderr，候选阶段的 Python/Node 仍使用 `& $candidatePython ...` / `& $node.Source ...`。在 Windows PowerShell 5.1 的错误流语义下，“stderr 有内容”与“进程 ExitCode 非 0”不是同一件事，不能用 PowerShell ErrorRecord 代替原生进程退出码。
- **防止复发**：
  1. 部署关键路径的原生命令使用显式 process wrapper；stdout/stderr 作为诊断文本捕获，真实成功/失败只由进程 ExitCode 判定。
  2. wrapper 必须同时异步读取 stdout/stderr，避免大量 unittest/pip 输出造成管道死锁；非零 ExitCode 继续 fail-closed。
  3. Python 测试源码不得留下会在新 Python 版本升级成 `SyntaxWarning` 的无效转义；CI 增加全仓编译 warning 检查。
  4. V3 metadata/manifest 对这种兼容性使用独立安全标志，并在最终 ZIP 校验阶段确认 wrapper marker 存在、直接候选 Python/Node 调用不存在。
  5. 候选预检失败必须发生在停止生产服务之前；日志出现 `Production was not stopped or changed.` 时，不要把它误判为下载失败或生产半升级。

## 2026-08-28 — GroupGuard runtime 与 WebUI 不能各自实现配置优先级

- **现象**：121 的查询管理页把 `lol_battle` 显示为 `image`，同时页面底部显示默认 `forward`；真实战绩查询却出现 `forward_send_direct`。只读审计确认 `queryCommandProfiles.lol_battle.outputFormat="image"`、`global.lolQueryOutputFormat="forward"`，且测试群没有显式战绩输出覆盖。
- **根因**：WebUI `commandOut()` 已演进为优先展示 feature/profile 输出，而 runtime `resolveQueryOutputFormat()` 仍先读取已经合并后的 group/effective `lolQueryOutputFormat`。由于 effective group 对象会带入继承自 global 的 `forward`，runtime 无法区分“本群明确覆盖 forward”和“只是继承 global forward”，于是错误地让继承值遮住 profile `image`。同一配置契约在 WebUI 与 runtime 被分别实现，更新其中一侧后产生语义漂移。
- **防止复发**：
  1. 配置 key、默认值、可选值、归一化、继承和优先级属于一个跨 runtime/WebUI/API 的合同；修改任一项时必须在同一 task/PR 检查并同步所有受影响表面。
  2. 最终生效值必须区分 explicit group override 与 inherited/effective value；不能因为 resolved group 对象里存在字段就把它当成群覆盖。
  3. WebUI 的“最终/生效”预览优先消费服务端 canonical resolver 返回的 value + source；浏览器若自行推导，必须与 runtime 共用同一优先级并有 parity regression。
  4. 回归至少覆盖：global default、feature/profile、显式 group override、完全继承/无 override 四层，并断言 runtime delivery 与 WebUI/API preview 一致。
  5. 发现 drift 时修共享契约和测试，不能只改页面标签或只改 runtime 分支。Issue #98 跟踪当前查询输出优先级缺陷。

## 2026-11-28 — 页面壳被控制面鉴权拦住，浏览器只看到 JSON 401

- **现象**：配置 `WEBUI_ADMIN_TOKEN` 后，浏览器打开 `http://127.0.0.1:6178/image-cache` 只显示 `{"ok":false,"error":"admin token required",...}`；`/parser-center`、`/parser-center/secrets`、`/parser-center/advanced`、`/parser-center/report-queue`、`/query-console/lolban` 同样是 JSON 401，而总览页的快捷入口正指向其中几项。加 `?token=` 后缀无效。
- **根因**：`lanzou_update_push_api_server/security.py` 的 `PUBLIC_PATHS` 是手工白名单，这 6 个页面路由从未登记。`control_api_guard` 只读 `x-admin-token` 或 `Authorization: Bearer`，不接受 query 参数；`WEBUI_ADMIN_TOKEN` 为空时 loopback 直接放行，所以开发期完全不暴露。一旦配置 token，页面壳也被拦截，而浏览器地址栏无法附加自定义 header，页面从浏览器端永久不可达。这是页面/数据白名单漂移，不是 token 用法问题。
- **防止复发**：
  1. 契约：HTML 页面壳一律公开，数据端点一律放 `/admin/` 下由 `control_api_guard` 保护；`PUBLIC_PATHS` 里不允许出现 `/admin/` 路径。
  2. `tests/test_control_page_auth_parity.py` 枚举 `create_app()` 注册的全部 `HTMLResponse` GET 路由，断言每个页面壳公开、每个数据端点仍受保护；新增页面忘登记会直接失败。
  3. 排查同类现象先看 `/security/status`：`token_configured=true` 时那份 401 JSON 是预期拦截体，不是页面渲染故障，不要靠“重启服务/换端口”猜。
  4. 任何“给 URL 加 token 后缀”的临时方案都不成立，改动必须落在共享鉴权白名单或页面内 token UI 上。

## 2026-11-30 — 用本地 `origin/*` 缓存判断云端是否有更新

- **现象**：核对“本机哪些提交没进云端”时，依据本地 `origin/master`（停在 2026-08-06）得出“云端落后 400 个提交、184 个提交只存在于本机”，并把生产线描述成“`master` 少 405 个 commit 且不同源”。直接查询 GitHub 后事实相反：云端 `master` 已是 2026-10-09 的 `d226080`，是生产线 HEAD 的直系祖先，真实差距只有 3 个提交。
- **根因**：`origin/*` 只反映上一次 `git fetch` 写入的本地缓存，不会被任何读取操作刷新。本仓库最后一次从 GitHub 拉取早于 2026-10-09，之后一次 `FETCH_HEAD` 还来自本地部署 bundle，缓存因此长期静默过期。把缓存当成远端现实，会把“别人已推送的提交”误判为“只存在本机”。
- **防止复发**：
  1. 判断远端状态只用在线查询：`git ls-remote`、GitHub API 或仓库页面；`origin/*` 只能表示“上次见过的状态”。
  2. 需要比对内容而非只比 ref 时，在临时空仓库执行 `git fetch --filter=blob:none`（只取提交与目录树），不要在生产工作树里 fetch。
  3. “不同源/已分叉”的结论必须由 `git merge-base --is-ancestor` 加双向 `rev-list --count A..B` 与 `B..A` 支撑，不能由分支名或单侧提交数推断。
  4. 分支数量多时，逐条核对每个 head 的 tip 日期与“远端独有提交”数量；只查默认分支会漏掉并行任务分支。

## SO1 candidate security review (2026-11-30)

A tracked top-level runtime module is not automatically included in the runtime source manifest: add its path to the explicit whitelist and test manifest drift. Never disable TLS verification or globally suppress TLS warnings. Treat HTTP session snapshots as credentials and exclude them from Git and diagnostic bundles. A transport health probe must not report authentication success without evidence; V3 readiness checks remain mandatory.

## 2026-11-30 — A passing unit suite does not imply a releasable dependency set

PR #117's initial candidate passed the unit/quality checks but both strict dependency audits failed on Pillow 12.3.0 (42 advisories). Upgrade the pinned dependency to a verified fixed version, inspect removed APIs and platform wheel availability, and rerun the full test and V3 package workflows. Never treat a dependency audit failure as a reason to skip the release gate. Evidence: Actions runs 46449184884 and 46449185025.

## 2026-12-01 — CI tools are not target-machine runtime prerequisites

V3 Release `lolapi-19a23a6cab25` passed package CI but local SYSTEM preflight stopped at Python's unconditional Node invocation (WinError 2), despite the outer deployer allowing absent Node. Keep CI strict and make only the verified offline deployment invocation opt in to missing-Node tolerance. Never swallow actual syntax failures or missing assets. Preserve the production-still-running preflight boundary. Also avoid zero as a monotonic timestamp sentinel: a fresh clock can legitimately be below the cooldown window.

## 2026-12-01 — JSON Body Provider 同时生成 form 会覆盖 JSON 请求体

- **现象**：封号 Provider 对 POST JSON 接口持续返回 HTTP 400，日志只有 `ProviderResponseError: 第三方接口返回错误（HTTP 400）`，Provider 永远失败；上游可能提示“QQ号码格式不正确”。
- **根因**：`LolBanProvider.query()` 在 URL 不含 `$qq` 时无条件向非 GET 请求注入 form `qq`。当 Provider 已配置 JSON body 时，`PreparedRequest.requests_kwargs()` 同时产生 `data` 与 `json`；`requests` 在 body 编码时优先使用非空 `data`，JSON 参数被丢弃。若配置显式保留 `Content-Type: application/json`，线上表现就是 urlencoded 请求体搭配 JSON Content-Type。
- **防止复发**：
  1. 非 GET Provider 只有在没有 JSON body 时才允许自动注入 form `qq`；GET 仍注入 query。
  2. JSON Provider 的单测必须检查最终 `requests_kwargs` 中存在 `json` 且不存在 `data`，并分别保护既有 POST form / GET query 行为。
  3. 至少使用本地 HTTP stub 验证实际请求体可解析为 JSON 且 Content-Type 为 `application/json`；只检查配置对象或 `PreparedRequest.json_body` 不足以证明线上编码正确。

## 2026-12-01 — Parser declarative fields cannot humanize time semantics

- **现象**：WeGame 封禁 Provider 返回的 `start_stmp` / `duration` 是机器值，若直接透出会显示 Unix 秒数和秒数，用户无法判断封禁发生时间与预计解封时间。
- **根因**：Parser Center 的声明式字段规则只负责路径提取、精确映射、默认值、字符串化和必填校验；模板只做占位符替换，不具备时区转换、时间戳范围判断或时间加法。把这些语义塞进 Provider 配置会重复实现且无法可靠处理。
- **防止复发**：Parser 只提取并透传原始 `ban_duration`；`clean_payload` 也必须在白名单重建时保留它。北京时间固定使用标准库 UTC+08，在 `format_lolban_text` 统一做人类可读化；只转换 2000–2100 范围内的秒/毫秒时间戳，无法识别的文本或数字原样保留。回归同时覆盖标准文本和 Parser Center `public_text` 路径，防止模板短路后又显示裸时间戳。

## 2026-12-01 — V3 ZIP hashes can pass while target build-info is absent

- **现象**：V3 外层 artifact、ZIP SHA-256 和部署包 manifest 均通过，但 ZIP 中没有独立的 `build-info.json`，无法在部署前检查目标 commit 与运行时源码清单。
- **根因**：既有部署器只在生产目录完成目标 commit checkout 后调用 `Generate-BuildInfo.ps1`；V3 打包阶段没有把同一生成器的输出嵌入 ZIP。
- **防止复发**：从不可变目标 worktree 调用仓库自带 `scripts/Generate-BuildInfo.ps1`，将输出放入 `payload/build-info.json`，并在 V3 CI 中验证完整 commit SHA、`dirty=false`、118 个文件、目标 `services/lolban_service.py` 与 `services/api_parser_center.py` hash，以及该文件自身已纳入部署包 manifest。禁止手工拼装或改写 build-info。

## 2026-12-02 — Read TTL is not a storage lifecycle

The owner reported ~3.2 GB storage growth on 4e86369c2fd2. db.py at that commit and 9b4a0cf56a22 had the same blob: cross_query_snapshots had an age index but no reclamation or cardinality limit. Snapshot freshness had no maximum age. Updates of existing records may amplify binlog even when row count is stable. Distinguish actual MySQL configuration from engine defaults, and logical deletion from physical reclamation. Bound candidate payload as well as rows; oversized legacy payloads need an explicit maintenance plan. Never automatically compact or purge recovery data in an already pressured volume. Prune SQLite before new writes, bound WAL exposure, and keep optional storage failure out of live query results.

## 2026-12-02 — Moving updater staging into project/data can destroy the active deployment

The embedded V3 deployment script explicitly backs up the complete data directory after stopping production, checks out the new commit, then removes and restores each backed-up path. Staging inside that tree would recursively include the deployment itself and put its executable/logs in the restore path. Preserve a separate sibling deployment root, preserve old updater control state until older rollback releases are retired, and never infer safe migration from directory names alone. The first transition is launched by the old updater; the verified package itself must specify safe default backup and candidate paths. New storage inventory must report legacy/external paths rather than claiming all data has moved.


## 2026-12-07 — BDU green CI missed a product compatibility regression

- Symptom: the formal e40bef75ec02 release denied otherwise successful live
  responses unless profile metadata was exactly PUBLIC. The owner had not
  approved this new business gate.
- Cause: identity correctness, upstream response status and an undocumented
  privacy enum were conflated; tests encoded the newly invented policy
  instead of comparing prior legitimate success cases.
- Prevention: CPP in AGENTS.md. Validate identity independently, respect actual
  upstream refusal and applicable data-use restrictions, test old/new
  authorized success with varied optional metadata and failure with embedded
  data. Separate live delivery from historical storage/reuse; do not broaden
  snapshot eligibility as an incidental compatibility fix. CI success is
  evidence of test execution, not proof of a correct product contract.

## SBC — valid transport with the wrong business result

A released query route may ignore fields it predates. Use the versioned route
and verify returned view and mode. An ordinary overview may use the released
route after verified route absence. A player-not-found response, an upstream
refusal, a timeout or a rendering failure does not establish route absence.

## BDU-VQ — measure palette cost and treat unavailable data distinctly

Smaller images can still be slower. On the dense 15-match fixture, adaptive
quantization saved bytes but added render latency. Benchmark the palette
pass separately from acquisition and compare the JSON response as well as
PNG size. The fast octree pass met the list budget on the same fixture.
Maintain readable text and acceptable icon colors when changing quantization.
Treat an empty item slot, unknown metadata, missing metrics, and zero as
separate cases. Do not apply a two-team layout to Arena.

## SO1 — retired signed routes look like a transient outage

- Symptom: every battle query returned `so1 query rejected` and GroupGuard
  displayed `QUERY_UPSTREAM_UNAVAILABLE`, while `/health` reported
  `so1_session=down, reason=upstream_unavailable`.
- Cause: on 2026-12-29 the So1 web app migrated from signed
  `/user/login`, `/user/me`, `/league/player/*` routes to cookie-session
  `/api/sessions`, `/api/users/me`, `/api/league/players/resolve` and
  `/api/league/players/report`. The old routes returned HTTP 404 route-not-found,
  and the pure client logged every `So1ClientError` as a bare
  "so1 query rejected" without the HTTP status or error code.
- Prevention: verify the current frontend network traffic or its JS client
  contract before treating a sustained So1 rejection as a data-source outage.
  Log only the safe error code/status (never credentials); keep account-scoped
  membership/quota rejections separate from global upstream rejections so
  pooled-account failover can skip exhausted accounts without retrying a
  global refusal.
