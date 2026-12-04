# Architecture

## LolBan 账号处罚契约

`parse_response` 对已知 JudgeLogin 端点采用完整 instructions 的领域解析，`to_lolban_payload` 和 `clean_payload` 共同使用同一白名单重建 v2 数据。旧六个 data 键继续存在；WeGame 新增 `account_status`、`query_status`、`assessment_scope`、`punishments`、`notices`。保护性冻结不推算固定解冻日期。HTTP 查询和 GroupGuard delivery 共用 formatter。控制面显示有效 parser mode，并对该端点的通用测试输出安全化的领域结果。

## Query image latency boundary

Business/query data and decorative image assets have different freshness requirements and therefore different request boundaries.

1. Business services fetch player history, ranks, augment statistics and other query data through their existing upstream/snapshot policy. Image optimization must not replace current business data with a long-lived image cache.
2. Once a business payload is available, renderers resolve profile/champion/item/augment artwork from the local image cache first.
3. Missing decorative assets do **not** synchronously block the user query by default. The current render uses available local assets or a placeholder and schedules the missing CDN asset in a bounded process-wide background pool.
4. Background asset refresh uses single-flight per URL plus a short failure cooldown. Background failures are not written into the long-lived negative cache, so a temporary CDN failure can be retried later.
5. `IMAGE_ASSET_BLOCKING_FETCH_ENABLED=1` is an explicit maintenance/diagnostic escape hatch. Normal query rendering must not depend on it.
6. Battle PNGs use a short server-side final-image cache keyed only by fields that affect the visible render plus a renderer version and footer values. A changed business payload therefore gets a different cache key.
7. A battle render produced while required local image assets are still warming is returned immediately but is not stored in the final-image cache. After background refresh completes, the next query can render the complete artwork and then cache it.
8. HTTP responses remain `Cache-Control: no-store`; the server-side render cache is an implementation optimization and does not authorize clients or intermediaries to retain player query images.

The request path is therefore:

```text
third-party business/query data
        |
        v
short-lived final render cache ---- hit ---> return
        |
       miss
        v
local image asset cache
        | missing decorative asset
        +---------------------------> background CDN refresh
        |
        v
Pillow render -> latency-oriented PNG encode -> return
                                      |
                                      +-> cache only when required assets are complete
```

This boundary deliberately optimizes image latency without claiming that a slow third-party business API can be made sub-second locally.

## Release self-update execution boundary

The 6178 control process owns Release discovery, download, pause/resume/reconnect, SHA-256 verification, safe extraction, and V3 manifest validation.

After verification, the deployment boundary moves outside the NSSM service process tree:

1. The updater writes `Start-VerifiedReleaseUpdate.ps1` into the verified Release staging directory.
2. `release_task_scheduler.py` writes `Task-VerifiedReleaseUpdate.ps1` beside it.
3. Windows Task Scheduler creates/overwrites the fixed `LOLDataSystem-ReleaseDeploy` task and runs it as `SYSTEM` with highest privileges.
4. The Task Scheduler-owned PowerShell writes `deployment.pid` before any deployment delay, then writes `launch.log` and invokes the verified helper.
5. The verified helper starts the formal V3 deployer, whose transcript is `update.log`.
6. The V3 deployer may stop and replace the `LOLDataSystem` service without losing its own launcher, because Task Scheduler—not the service being replaced—owns the deployment process.
7. After 6178 returns, status reconciliation uses the real deployment PID plus current build commit to classify `deploying`, `complete`, or `failed`.

The task action contains no GitHub credential. GitHub Release Token use ends at the authenticated GitHub API/download boundary; the scheduler receives only local verified staging paths.

## SO1 HTTP candidate safety boundary (unreleased)

Separate worker-owned HTTP Sessions from private account cookie snapshots. Authentication refresh may serialize state updates, but the query body does not hold an account-wide lock. Readiness checks transport and authentication separately, without login or account rotation. Session initialization belongs to startup or the explicit existing admin action, not the readiness route. Preserve the existing V3 field names and readiness assertions; transport reachability alone is not authenticated readiness.


## Passive service quality

5001 ASGI middleware opens one scoped trace per supported business route, records completion after ASGI response send, and enqueues an allowlisted event. Context variables propagate to `asyncio.to_thread` and explicitly to ARAM worker tasks. A bounded daemon writes `data/service-quality.db` using SQLite WAL. The 6178 control process reads history without upstream calls and independently writes its own process heartbeat. `/service-quality` is the public UI shell; `/admin/service-quality` and `/admin/service-quality/trace/{request_id}` inherit the existing admin authentication. Aggregation uses mergeable histogram bins rather than averaging percentiles. Request IDs are random server UUIDs; raw payloads, URLs, usernames, QQ IDs and credential material are excluded. Resource gauges describe the Python processes, not whole-machine utilization or browser children.

## Storage governance

services/storage_governance.py defines canonical policy and an API-owned daemon started in lifespan after a 60-second grace. It observes the actual project and configured asset volumes, queries local MySQL metadata/binlog inventory without upstream calls, and records at most 168 hourly points in an atomically replaced data/storage-governance.json. Inventory is bounded by entry count/time and avoids following symlinks/reparse points; incomplete values are lower bounds. 6178 /storage-governance is a public shell, /admin/storage-governance is authenticated and reads the status file only. Database methods own snapshot admission and reaping; quality writer owns SQLite pruning and WAL pressure; image store owns regenerable cache eviction; updater owns its stale partials; no generic recursive deletion of arbitrary runtime assets. Protected business records, credentials, verified packages and rollback backups are inventory-only until recovery requirements are proven.

## Deployment storage layout

core/storage_paths.py is the common path registry for local runtime defaults, deployment paths and inventory. The existing project/data directory and project logs/config/state retain their physical paths for backward-compatible upgrade/rollback. The new deployment artifact root is a sibling of the checkout (<project>-data), containing updates, backups and candidates. A distinct control root preserves updater state and token across old/new releases, including Task Scheduler PID/exit marker reconciliation across both staging roots. Existing old staging/backup/candidate locations remain visible. MySQL remains a separately managed server; actual @@datadir and log_bin_basename are diagnostic metadata only. No new upstream requests or additional always-on service.
